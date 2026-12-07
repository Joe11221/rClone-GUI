"""Thin wrapper around the restic command line.

restic has no API, so unlike rclone it runs as a child process per command
(the documented exception to "the app never shells out"). Everything secret,
the repository location, its password and backend credentials, goes through
the child's environment, never its arguments, and is never logged.

restic prints JSON with ``--json``: one object per line for streaming
commands (backup, restore, ls, check, prune, init), a single document for
others (snapshots, forget, version, cat config). Errors go to stderr as JSON
``error`` lines and a final ``exit_error``. Text lines can appear on either
stream (warnings, rclone's own output), so everything is parsed loosely.
"""

import json
import logging
import os
import re
import socket
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import gevent
from gevent.queue import Queue

from app.services.restic_process import STOPPED_EXIT_CODE, ChildProcess

logger = logging.getLogger(__name__)

MIN_VERSION = (0, 20, 0)
MIN_VERSION_TEXT = "0.20.0"

# Lock retries are global; backup, forget and prune wait this long for a lock.
RETRY_LOCK = "5m"
# How often restic reports progress while streaming.
PROGRESS_FPS = "0.5"
# How long a stopped process gets to exit before it is killed (POSIX). restic
# can't cancel an upload that --limit-upload is throttling, so a graceful exit
# can take minutes; after the kill, a stale-only unlock clears its lock.
STOP_GRACE_SECONDS = 8
# How long Stop waits for a run to end: past the kill, with a margin.
STOP_WAIT_SECONDS = STOP_GRACE_SECONDS + 7
STDERR_TAIL_LINES = 50
# fail_fast=OPENING: give up on an unreachable repository only until restic
# reports its first progress, i.e. while it is still opening the repository.
OPENING = "opening"

# Exit codes -> outcome.
OUTCOMES = {
    0: "ok",
    3: "partial",  # snapshot made, but some source data couldn't be read
    10: "no_repo",
    11: "locked",
    12: "bad_password",
    130: "interrupted",
}

# Inherited variables that could point restic at another repo or password.
_INHERITED_RESTIC = re.compile(r"^RESTIC_")


@dataclass
class RepoTarget:
    """What restic needs to open a repository. Holds decrypted secrets."""

    kind: str
    location: str
    password: str
    env: dict = field(default_factory=dict)

    def __repr__(self):  # never show the password in tracebacks or logs
        return f"RepoTarget(kind={self.kind!r}, location={self.location!r})"


@dataclass
class ResticResult:
    code: int | None
    # ok | partial | no_repo | locked | bad_password | interrupted | timeout
    # | unreachable (stopped early by fail_fast) | failed
    outcome: str
    error: str = ""  # restic's exit_error message, or the last stderr line
    stderr_tail: list = field(default_factory=list)
    messages: list = field(default_factory=list)  # parsed stdout lines
    data: object = None  # stdout parsed as one JSON document, if it is one
    stopped: bool = False  # stop() was called
    # What went wrong reaching the repository, from classify_error(), if known.
    problem: dict | None = None

    @property
    def ok(self):
        return self.outcome == "ok"


class ResticNotAvailable(Exception):
    pass


# Errors restic prints while it can't reach a repository's server. restic
# retries most of them for many minutes, though the cause is already clear.
# Matched loosely: Go, the OS and rclone word them differently.
_NETWORK_PATTERNS = [
    ("auth", re.compile(r"\((401|403)\)|\b40[13] (Unauthorized|Forbidden)\b", re.I)),
    ("refused", re.compile(r"connection refused|actively refused", re.I)),
    ("no_host", re.compile(r"no such host|server misbehaving|name resolution|"
                           r"no address associated|getaddrinfo", re.I)),
    ("no_answer", re.compile(r"i/o timeout|connection timed out|network is unreachable|"
                             r"no route to host|host is down|did not properly respond|"
                             r"timeout awaiting response headers", re.I)),
    ("tls", re.compile(r"x509:|tls:|certificate", re.I)),
    ("network", re.compile(r"dial tcp|connection reset|connectex", re.I)),
]
_PROBLEM_TEXT = {
    "refused": "connection refused",
    "no_host": "the name could not be found",
    "no_answer": "no answer",
    "tls": "the server's certificate was not accepted",
    "network": "the connection failed",
}
_URL_HOST = re.compile(r"[a-z][a-z0-9+.-]*://(?:[^/@\s\"]*@)?([^/\s\"]+)", re.I)
_EMPTY_USERINFO = re.compile(r"://:\*\*\*@")


def tidy_text(text):
    """restic shows a blank REST login as ``http://:***@host``; drop it."""
    return _EMPTY_USERINFO.sub("://", text or "")


def classify_error(lines, location=None):
    """What a restic error says about reaching the repository, or None.

    Returns {"kind": auth | refused | no_host | no_answer | tls | network,
    "host": host or None, "message": plain words for the user}. Shared by
    connection tests and runs, which see the same stderr text.
    """
    if isinstance(lines, str):
        lines = [lines]
    for line in reversed([line for line in lines if line]):
        for kind, pattern in _NETWORK_PATTERNS:
            if not pattern.search(line):
                continue
            match = _URL_HOST.search(location or "") or _URL_HOST.search(line)
            host = match.group(1) if match else None
            if kind == "auth":
                message = (
                    "The REST server refused the username or server password "
                    "(this is the server login, not the repository password)."
                )
            else:
                where = host or "the repository"
                message = f"Couldn't reach {where}: {_PROBLEM_TEXT[kind]}."
                if kind == "tls":
                    message += " Check the address uses the right http or https."
                else:
                    message += (
                        " Is the server running and reachable (for example over Tailscale)?"
                    )
            return {"kind": kind, "host": host, "message": message}
    return None


def outcome_for(code, stopped=False, timed_out=False, unreachable=False):
    if unreachable:
        return "unreachable"
    if timed_out:
        return "timeout"
    if code in OUTCOMES:
        return OUTCOMES[code]
    # Killed by a signal after a stop (POSIX reports it as a negative code).
    if stopped and code is not None and (code < 0 or code == STOPPED_EXIT_CODE):
        return "interrupted"
    return "failed"


def clean_error(message):
    """restic prefixes fatal errors with 'Fatal: ', sometimes twice."""
    text = (message or "").strip()
    while text.startswith("Fatal: "):
        text = text[len("Fatal: "):]
    # Some errors carry a Go stack trace ("main.init", then tab-indented frames).
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if index + 1 < len(lines) and lines[index + 1].startswith("\t"):
            text = "\n".join(lines[:index]).strip()
            break
    return text


def parse_line(line):
    """A JSON object from one output line, or a text message."""
    text = line.rstrip("\r\n")
    if text.startswith("{"):
        try:
            value = json.loads(text)
        except ValueError:
            pass
        else:
            if isinstance(value, dict):
                return value
    return {"message_type": "text", "text": text}


def parse_version(text):
    match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", (text or "").strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def _option_value(key, value):
    """An ``-o`` value: restic reads it as CSV, then splits it like a shell.

    So a path with spaces must be shell-quoted, and the whole field
    CSV-quoted around that.
    """
    shell_quoted = '"' + value.replace('"', '\\"') + '"'
    field_text = f"{key}={shell_quoted}"
    return '"' + field_text.replace('"', '""') + '"'


class ResticProcess:
    """A running restic command, read as a stream of messages."""

    def __init__(self, child, timeout=None, fail_fast=False, location=None, keep_output=True):
        self._child = child
        # A backup streams a status line every few seconds for hours. Streaming
        # consumers pass keep_output=False: only the summary, the latest status
        # and an error count are kept, not every line.
        self._keep_output = keep_output
        # Stop as soon as stderr shows the repository can't be reached,
        # instead of letting restic retry for minutes (connection tests).
        self._fail_fast = fail_fast
        self._location = location
        self.problem = None
        self.gave_up = False
        self._queue = Queue()
        self._stderr_tail = deque(maxlen=STDERR_TAIL_LINES)
        self._exit_error = None
        self._stdout_messages = []
        self._stdout_text = []
        self.summary = None  # the last "summary" message
        self.last_status = None  # the latest "status" message
        self.error_count = 0  # "error" messages seen on stderr
        self.stopped = False
        self.timed_out = False
        self._readers = [
            gevent.spawn(self._read, child.popen.stdout, "stdout"),
            gevent.spawn(self._read, child.popen.stderr, "stderr"),
        ]
        self._timer = gevent.spawn_later(timeout, self._time_out) if timeout else None
        self._grace = None
        self._result = None

    def _read(self, stream, name):
        try:
            for raw in stream:
                line = raw.decode("utf-8", errors="replace")
                message = parse_line(line)
                message["stream"] = name
                kind = message.get("message_type")
                if kind == "summary":
                    self.summary = message
                elif kind == "status":
                    self.last_status = message
                    if self._fail_fast == OPENING:
                        # The repository is open and the backup under way:
                        # from here restic's own retries ride out short blips.
                        self._fail_fast = False
                if name == "stdout":
                    if self._keep_output:
                        self._stdout_text.append(line)
                        self._stdout_messages.append(message)
                else:
                    if kind == "error":
                        self.error_count += 1
                    if kind == "exit_error":
                        self._exit_error = message
                    elif kind == "text" and message["text"].strip():
                        text = tidy_text(message["text"].strip())
                        self._stderr_tail.append(text)
                        if self._fail_fast and not self.gave_up:
                            problem = classify_error(text, self._location)
                            # restic exits on its own after a refused login.
                            if problem is not None and problem["kind"] != "auth":
                                self.problem = problem
                                self.gave_up = True
                                self._terminate()
                        else:
                            # For the consumer: restic is retrying a connection.
                            message["problem"] = classify_error(text, self._location)
                self._queue.put(message)
        except (OSError, ValueError):
            pass
        finally:
            self._queue.put(None)

    def _time_out(self):
        self.timed_out = True
        self._terminate()

    @property
    def pid(self):
        return self._child.pid

    @property
    def messages(self):
        """Yield messages from both streams until restic closes them."""
        open_streams = len(self._readers)
        while open_streams:
            message = self._queue.get()
            if message is None:
                open_streams -= 1
                continue
            yield message

    def _terminate(self):
        self._child.terminate()
        # POSIX: restic gets SIGTERM first, then SIGKILL if it hangs on.
        if self._grace is None:
            self._grace = gevent.spawn_later(STOP_GRACE_SECONDS, self._child.kill)

    def stop(self):
        self.stopped = True
        self._terminate()

    def wait(self, timeout=None):
        """Wait for exit and return the ResticResult (None on timeout)."""
        if self._result is not None:
            return self._result
        try:
            code = self._child.popen.wait(timeout=timeout)
        except Exception:  # gevent raises subprocess.TimeoutExpired
            return None
        gevent.joinall(self._readers)
        for timer in (self._timer, self._grace):
            if timer is not None:
                timer.kill()
        self._child.release()

        stdout = "".join(self._stdout_text).strip()
        data = None
        if stdout:
            try:
                data = json.loads(stdout)
            except ValueError:
                data = None
        error = ""
        if self._exit_error:
            error = tidy_text(clean_error(self._exit_error.get("message")))
        elif code != 0 and self._stderr_tail:
            error = self._stderr_tail[-1]
        problem = self.problem
        if problem is None and code != 0 and not self.stopped:
            problem = classify_error(list(self._stderr_tail) + [error], self._location)
        self._result = ResticResult(
            code=code,
            outcome=outcome_for(
                code,
                stopped=self.stopped,
                timed_out=self.timed_out,
                unreachable=self.gave_up,
            ),
            problem=problem,
            error=error,
            stderr_tail=list(self._stderr_tail),
            messages=(
                [m for m in self._stdout_messages if m.get("message_type") != "text"]
                if self._keep_output
                else [self.summary] if self.summary else []
            ),
            data=data,
            stopped=self.stopped,
        )
        return self._result


class ResticClient:
    """Builds restic command lines and environments, and runs them."""

    def __init__(self, binary="restic", cache_dir=None, host=None, rclone_binary=None):
        # A list is a command prefix (tests run a Python stand-in this way).
        self.binary = binary
        self.cache_dir = cache_dir
        self.host = host or socket.gethostname()
        self.rclone_binary = rclone_binary
        self._status = {"until": 0.0, "value": None}

    @classmethod
    def from_config(cls, config, instance_path):
        cache_dir = config.get("RESTIC_CACHE_DIR") or str(
            Path(instance_path) / "restic-cache"
        )
        return cls(
            binary=config.get("RESTIC_BINARY") or "restic",
            cache_dir=cache_dir,
            host=config.get("RESTIC_HOST") or None,
            rclone_binary=config.get("RCLONE_BINARY") or None,
        )

    # --- building ---

    def _prefix(self):
        if isinstance(self.binary, (list, tuple)):
            return [str(part) for part in self.binary]
        return [str(self.binary)]

    def build_env(self, target):
        """The child's environment. Contains secrets: never log it."""
        env = {
            key: value
            for key, value in os.environ.items()
            if not _INHERITED_RESTIC.match(key)
        }
        # Extra variables first, so they can't replace the ones below.
        env.update({str(k): str(v) for k, v in (target.env or {}).items()})
        env.update({
            "RESTIC_REPOSITORY": target.location,
            "RESTIC_PASSWORD": target.password,
            "RESTIC_PASSWORD_FILE": "",
            "RESTIC_PASSWORD_COMMAND": "",
            "RESTIC_REPOSITORY_FILE": "",
            "RESTIC_PROGRESS_FPS": PROGRESS_FPS,
        })
        if self.cache_dir:
            env["RESTIC_CACHE_DIR"] = str(self.cache_dir)
        return env

    def build_argv(self, target, command, args=(), json_output=True, retry_lock=False):
        """``restic <command> [common flags] <args>``.

        ``--host`` isn't a global flag, and for snapshots it filters, so
        callers add it (``self.host``) to the commands that need it.
        """
        argv = self._prefix() + list(command)
        if json_output:
            argv.append("--json")
        if retry_lock:
            argv += ["--retry-lock", RETRY_LOCK]
        if target is not None and target.kind == "rclone" and self.rclone_binary:
            # The same rclone, and so the same remotes, as the app uses.
            argv += ["-o", _option_value("rclone.program", str(self.rclone_binary))]
        argv += list(args)
        return argv

    # --- running ---

    def spawn(
        self, target, command, args=(), timeout=None, fail_fast=False,
        keep_output=True, low_priority=False, **build,
    ):
        """Start a command and return a ResticProcess to stream it.

        ``fail_fast`` stops it as soon as the repository proves unreachable.
        ``keep_output=False`` is for long streams (backups): the caller reads
        ``messages`` as they come, and only the summary is kept.
        ``low_priority`` runs it, and anything it starts, at lower CPU (and on
        Linux, IO) priority.
        """
        argv = self.build_argv(target, command, args, **build)
        env = self.build_env(target) if target is not None else self._bare_env()
        logger.debug("Starting restic %s", " ".join(command))
        try:
            child = ChildProcess(argv, env, low_priority=low_priority)
        except (FileNotFoundError, PermissionError) as exc:
            raise ResticNotAvailable(
                f"restic could not be started ({self._prefix()[-1]}): {exc}"
            ) from exc
        return ResticProcess(
            child,
            timeout=timeout,
            fail_fast=fail_fast,
            location=target.location if target is not None else None,
            keep_output=keep_output,
        )

    spawn_stream = spawn

    def run(self, target, command, args=(), timeout=None, fail_fast=False, **build):
        """Run a command to the end and return its ResticResult."""
        process = self.spawn(
            target, command, args, timeout=timeout, fail_fast=fail_fast, **build
        )
        for _ in process.messages:
            pass
        return process.wait()

    run_json = run

    def _bare_env(self):
        env = {
            key: value
            for key, value in os.environ.items()
            if not _INHERITED_RESTIC.match(key)
        }
        return env

    # --- commands ---

    def version(self):
        """restic's version string. Raises ResticNotAvailable."""
        result = self.run(None, ["version"], timeout=30)
        data = result.data if isinstance(result.data, dict) else {}
        value = data.get("version")
        if not result.ok or not value:
            raise ResticNotAvailable(result.error or "restic did not report a version")
        return value

    def status(self):
        """{'version', 'ok', 'problem', 'detail'} for display. Never raises.

        Cached: the dashboard asks often. A missing restic is asked about
        again sooner, so installing it shows up within a minute.
        """
        cached = self._status
        if cached["value"] and time.monotonic() < cached["until"]:
            return cached["value"]
        try:
            version = self.version()
        except ResticNotAvailable as exc:
            value = {"version": None, "ok": False, "problem": "not_found", "detail": str(exc)}
        else:
            parsed = parse_version(version)
            if parsed is None or parsed < MIN_VERSION:
                value = {
                    "version": version,
                    "ok": False,
                    "problem": "too_old",
                    "detail": f"restic {version} is too old; {MIN_VERSION_TEXT} or newer is needed.",
                }
            else:
                value = {"version": version, "ok": True, "problem": None, "detail": ""}
        cached.update(value=value, until=time.monotonic() + (600 if value["ok"] else 60))
        return value

    def require_usable(self):
        """Raise ResticNotAvailable unless a recent enough restic is present."""
        status = self.status()
        if not status["ok"]:
            raise ResticNotAvailable(status["detail"])

    def cat_config(self, target, timeout=None):
        """Open the repo and read its config: the connection test."""
        return self.run(target, ["cat", "config"], timeout=timeout, fail_fast=True)

    def init(self, target, timeout=None):
        return self.run(target, ["init"], timeout=timeout, fail_fast=True)

    def unlock(self, target, timeout=None):
        """Remove stale locks only (never ``--remove-all``)."""
        return self.run(target, ["unlock"], timeout=timeout, fail_fast=True)


def repo_id_from(result):
    """The repository id from ``cat config`` or ``init`` output."""
    if isinstance(result.data, dict) and result.data.get("id"):
        return result.data["id"]
    for message in result.messages:
        if message.get("message_type") == "initialized" and message.get("id"):
            return message["id"]
    return None


def get_client(app=None):
    from flask import current_app

    return (app or current_app).config["RESTIC_CLIENT"]
