"""Listing and browsing snapshots, and streaming downloads out of them.

Browsing uses ``--no-lock`` and never takes the repository gate: it only
reads. A listing that runs into a prune can fail; the page then says the
repository is busy. Snapshot lists are cached per repository and cleared
after anything that adds or removes snapshots (backup, forget, prune).
Directory listings never change for a snapshot, so they sit in a small LRU.

Paths inside a snapshot are POSIX-style. A snapshot made on Windows stores
``C:\\Users\\me`` as ``/C/Users/me``; pages show the Windows form and restic
is always given the snapshot form.
"""

import itertools
import logging
import os
import posixpath
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

import gevent
from gevent.event import AsyncResult

from app.services.restic_client import ResticNotAvailable, tidy_text
from app.services.restic_process import ChildProcess
from app.services.secrets_store import SecretsError

logger = logging.getLogger(__name__)

# How long a repository's snapshot list is reused before restic is asked again.
SNAPSHOTS_TTL_SECONDS = 300
LIST_TIMEOUT = 300
# Directory listings kept in memory, across all repositories.
LISTING_CACHE_SIZE = 64
# Entries kept from one directory; a bigger one shows the first ones.
MAX_ENTRIES = 5000
PAGE_SIZE = 500
BUSY_MESSAGE = "Repository busy (maintenance is running), try again in a few minutes."

# Downloads: at most this many at once per repository.
MAX_DOWNLOADS_PER_REPO = 2
# How long a download waits for maintenance to finish before giving up.
DOWNLOAD_GATE_WAIT = 5
# A download that sends nothing for this long, or runs this long in total,
# is ended, so a stalled client can't hold the repository forever.
DOWNLOAD_IDLE_SECONDS = 15 * 60
DOWNLOAD_MAX_SECONDS = 12 * 3600
CHUNK_SIZE = 64 * 1024

_SNAPSHOT_ID = re.compile(r"^[0-9a-f]{8,64}$")
_WINDOWS_PATH = re.compile(r"^[A-Za-z]:[\\/]?")
_DRIVE = re.compile(r"^/([A-Za-z])(/|$)")
_TIME = re.compile(
    r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)?$"
)
_DOWNLOAD_IDS = itertools.count(1)


class SnapshotError(Exception):
    """restic couldn't list something. ``busy``: maintenance was running."""

    def __init__(self, message, busy=False, missing=False, bad_password=False):
        super().__init__(message)
        self.busy = busy
        self.missing = missing
        # The saved password doesn't open the repository.
        self.bad_password = bad_password


# --- validation ---


def valid_snapshot_id(value):
    return isinstance(value, str) and bool(_SNAPSHOT_ID.match(value))


def clean_path(value):
    """A snapshot path, checked: absolute, normalised, one line. Or None.

    Everything handed to restic starts with "/", so nothing can be read as
    an option.
    """
    if not isinstance(value, str) or not value.startswith("/") or len(value) > 4096:
        return None
    if any(ch in value for ch in ("\x00", "\n", "\r")):
        return None
    if value == "/":
        return value
    if value.startswith("//") or posixpath.normpath(value) != value:
        return None
    return value


def valid_name(name):
    return (
        isinstance(name, str)
        and name not in ("", ".", "..")
        and "/" not in name
        and not any(ch in name for ch in ("\x00", "\n", "\r"))
        and len(name) <= 1024
    )


def join(parent, name):
    return "/" + name if parent == "/" else f"{parent}/{name}"


# --- Windows paths ---


def is_windows_snapshot(paths):
    return any(_WINDOWS_PATH.match(p or "") for p in paths or [])


def display_path(path, windows):
    """``/C/Users/me`` as ``C:\\Users\\me`` for a Windows snapshot."""
    if not windows:
        return path
    match = _DRIVE.match(path or "")
    if not match:
        return path
    rest = path[len(match.group(0)):]
    return f"{match.group(1).upper()}:\\" + rest.replace("/", "\\")


def native_path(path, windows):
    """Where a snapshot path was on the machine that made it, or None when
    that machine's paths don't fit this one (a Windows snapshot in Docker)."""
    if windows != (os.name == "nt"):
        return None
    if not windows:
        return path
    if not _DRIVE.match(path or ""):
        return None
    return display_path(path, True)


def snapshot_path(native, windows):
    """A path as the backup saw it, in snapshot form (``C:\\x`` -> ``/C/x``)."""
    if not windows:
        return native
    text = native.replace("\\", "/")
    match = re.match(r"^([A-Za-z]):/?(.*)$", text)
    if not match:
        return text
    rest = match.group(2).strip("/")
    return f"/{match.group(1).upper()}" + (f"/{rest}" if rest else "")


def breadcrumbs(path, windows):
    """[(label, path)] from the snapshot root to ``path``."""
    crumbs = [("Snapshot", "/")]
    if path == "/":
        return crumbs
    current = ""
    for index, part in enumerate(path.strip("/").split("/")):
        current += "/" + part
        label = f"{part.upper()}:" if windows and index == 0 and len(part) == 1 else part
        crumbs.append((label, current))
    return crumbs


def include_pattern(name, windows_host=os.name == "nt"):
    """``--include`` for one name directly under the restored folder.

    restic reads includes as glob patterns, so characters with a meaning
    there are put in brackets, which matches them literally.
    """
    out = []
    for ch in name:
        if ch in "*?[":
            out.append(f"[{ch}]")
        elif ch == "\\" and not windows_host:
            out.append("\\\\")
        else:
            out.append(ch)
    return "/" + "".join(out)


# --- parsing restic output ---


def parse_time(text):
    """restic's RFC 3339 time (nanoseconds, any offset) as naive UTC."""
    match = _TIME.match(text or "")
    if not match:
        return None
    fraction = (match.group(2) or "")[:7]
    zone = (match.group(3) or "Z").replace("Z", "+00:00")
    try:
        value = datetime.fromisoformat(match.group(1) + fraction + zone)
    except ValueError:
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def parse_snapshot(raw):
    if not isinstance(raw, dict) or not valid_snapshot_id(raw.get("id") or ""):
        return None
    paths = [p for p in raw.get("paths") or [] if isinstance(p, str)]
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    windows = is_windows_snapshot(paths)
    return {
        "id": raw["id"],
        "short_id": raw.get("short_id") or raw["id"][:8],
        "time": parse_time(raw.get("time")),
        "host": raw.get("hostname") or "",
        "username": raw.get("username") or "",
        "tags": [t for t in raw.get("tags") or [] if isinstance(t, str)],
        "paths": paths,
        "windows": windows,
        "files_new": summary.get("files_new"),
        "files_changed": summary.get("files_changed"),
        # Stored size (after compression) when restic recorded it.
        "data_added": (
            summary.get("data_added_packed")
            if summary.get("data_added_packed") is not None
            else summary.get("data_added")
        ),
        "data_added_raw": summary.get("data_added"),
        "total_files": summary.get("total_files_processed"),
        "total_bytes": summary.get("total_bytes_processed"),
    }


def _entry(node, windows):
    return {
        "name": node.get("name") or posixpath.basename(node.get("path") or ""),
        "path": node.get("path"),
        "type": node.get("type") or "file",
        "size": node.get("size"),
        "mtime": parse_time(node.get("mtime")),
        "display": display_path(node.get("path"), windows),
    }


@dataclass
class Listing:
    path: str
    entries: list
    total: int  # entries in the folder, including any beyond MAX_ENTRIES
    windows: bool = False

    @property
    def truncated(self):
        return self.total > len(self.entries)


def job_for_tags(tags, jobs_by_tag):
    for tag in tags or []:
        if tag in jobs_by_tag:
            return jobs_by_tag[tag]
    return None


# --- the cache ---


@dataclass
class _Download:
    repo_id: int
    holder: tuple
    child: object = None
    started: float = field(default_factory=time.monotonic)
    last_sent: float = field(default_factory=time.monotonic)
    closed: bool = False


class Snapshots:
    """Snapshot lists, folder listings and downloads for every repository."""

    def __init__(self, app, gate):
        self.app = app
        self.gate = gate
        self._lists = {}  # repo id -> (monotonic time, [snapshot])
        self._loading = {}  # repo id -> AsyncResult, so one restic run serves all
        self._generation = {}  # repo id -> int, bumped on invalidate
        self._listings = OrderedDict()  # (repo id, snapshot id, path) -> Listing
        self.downloads = {}  # download id -> _Download

    def _client(self):
        return self.app.config["RESTIC_CLIENT"]

    # --- snapshot lists ---

    def invalidate(self, repo_id):
        """Forget what's cached for a repository (snapshots added or removed)."""
        self._lists.pop(repo_id, None)
        self._generation[repo_id] = self._generation.get(repo_id, 0) + 1
        for key in [k for k in self._listings if k[0] == repo_id]:
            self._listings.pop(key, None)

    def cached_at(self, repo_id):
        entry = self._lists.get(repo_id)
        return entry[0] if entry else None

    def known_ids(self, repo, max_age=1800, timeout=20):
        """The ids of every snapshot in ``repo``, or None if unknown.

        From the cache when it is at most ``max_age`` seconds old, else one
        quick listing; None if that fails (no claim is made then).
        """
        entry = self._lists.get(repo.id)
        if entry is not None and time.monotonic() - entry[0] < max_age:
            return {s["id"] for s in entry[1]}
        try:
            return {s["id"] for s in self.snapshots(repo, timeout=timeout)}
        except SnapshotError:
            return None

    def snapshots(self, repo, refresh=False, timeout=LIST_TIMEOUT):
        """Every snapshot in ``repo``, newest first. Raises SnapshotError."""
        if refresh:
            self.invalidate(repo.id)
        entry = self._lists.get(repo.id)
        if entry is not None and time.monotonic() - entry[0] < SNAPSHOTS_TTL_SECONDS:
            return entry[1]
        pending = self._loading.get(repo.id)
        if pending is not None:
            return pending.get()
        pending = self._loading[repo.id] = AsyncResult()
        generation = self._generation.get(repo.id, 0)
        try:
            value = self._load(repo, timeout)
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        else:
            pending.set(value)
            # A backup or forget that finished meanwhile makes this stale.
            if self._generation.get(repo.id, 0) == generation:
                self._lists[repo.id] = (time.monotonic(), value)
            return value
        finally:
            self._loading.pop(repo.id, None)

    def _load(self, repo, timeout=LIST_TIMEOUT):
        try:
            result = self._client().run(
                repo.target(), ["snapshots"], ["--no-lock"],
                timeout=timeout, fail_fast=True,
            )
        except (ResticNotAvailable, SecretsError) as exc:
            raise SnapshotError(str(exc)) from exc
        if not result.ok:
            raise self._error(repo, result)
        if not isinstance(result.data, list):
            # Never read unparseable output as "no snapshots".
            raise SnapshotError("restic's list of snapshots couldn't be read.")
        raw = result.data
        snapshots = [s for s in (parse_snapshot(item) for item in raw) if s]
        snapshots.sort(key=lambda s: s["time"] or datetime.min, reverse=True)
        return snapshots

    def find(self, repo, snapshot_id):
        """One snapshot by full or short id, or None."""
        for snapshot in self.snapshots(repo):
            if snapshot["id"] == snapshot_id or snapshot["short_id"] == snapshot_id:
                return snapshot
        return None

    def _busy(self, repo):
        holders = self.gate.holders(repo.id)
        return bool(holders["exclusive"])

    def _error(self, repo, result):
        return SnapshotError(
            self._failure(repo, result),
            busy=self._busy(repo),
            bad_password=result.code == 12 or result.outcome == "bad_password",
        )

    def _failure(self, repo, result):
        from app.services.restic_runner import failure_message

        if self._busy(repo):
            return BUSY_MESSAGE
        return failure_message(result, repo)

    # --- folder listings ---

    def listing(self, repo, snapshot, path):
        """The entries directly inside ``path``, folders first."""
        key = (repo.id, snapshot["id"], path)
        cached = self._listings.get(key)
        if cached is not None:
            self._listings.move_to_end(key)
            return cached
        listing = self._list(repo, snapshot, path)
        self._listings[key] = listing
        while len(self._listings) > LISTING_CACHE_SIZE:
            self._listings.popitem(last=False)
        return listing

    def _list(self, repo, snapshot, path):
        windows = snapshot["windows"]
        try:
            process = self._client().spawn(
                repo.target(), ["ls"], ["--no-lock", "--", snapshot["id"], path],
                timeout=LIST_TIMEOUT, fail_fast=True, keep_output=False,
            )
        except (ResticNotAvailable, SecretsError) as exc:
            raise SnapshotError(str(exc)) from exc
        folders, files = [], []
        total = 0
        itself = None
        for message in process.messages:
            if message.get("stream") != "stdout" or message.get("message_type") != "node":
                continue
            node_path = message.get("path")
            if not isinstance(node_path, str):
                continue
            if node_path == path:
                itself = message
                continue
            if posixpath.dirname(node_path) != path:
                continue
            total += 1
            bucket = folders if message.get("type") == "dir" else files
            if len(folders) + len(files) < MAX_ENTRIES or bucket is folders:
                bucket.append(_entry(message, windows))
        result = process.wait()
        if not result.ok:
            raise self._error(repo, result)
        if itself is not None and itself.get("type") != "dir":
            raise SnapshotError("That is a file, not a folder.", missing=True)
        if itself is None and path != "/" and total == 0:
            raise SnapshotError("This folder isn't in the snapshot.", missing=True)
        folders.sort(key=lambda e: e["name"].casefold())
        files.sort(key=lambda e: e["name"].casefold())
        entries = (folders + files)[:MAX_ENTRIES]
        return Listing(path=path, entries=entries, total=total, windows=windows)

    def node(self, repo, snapshot, path):
        """The entry for ``path`` itself (its type), from its parent's listing."""
        if path == "/":
            return {"type": "dir", "name": "", "path": "/"}
        listing = self.listing(repo, snapshot, posixpath.dirname(path))
        for entry in listing.entries:
            if entry["path"] == path:
                return entry
        return None

    # --- downloads ---

    def active_downloads(self, repo_id):
        return sum(1 for d in self.downloads.values() if d.repo_id == repo_id)

    def open_download(self, repo, snapshot, path, is_dir):
        """Start ``restic dump`` and return (first chunk, iterator) to stream.

        A folder comes out as a zip of its contents (``dump --archive zip
        <id>:<parent> /<name>``, so the zip holds ``name/...`` rather than
        the whole path); a file comes out as itself. Holds the repository's
        gate as a shared holder until the stream ends or the client goes
        away. Raises SnapshotError if it can't start.
        """
        if self.active_downloads(repo.id) >= MAX_DOWNLOADS_PER_REPO:
            raise SnapshotError(
                f"{MAX_DOWNLOADS_PER_REPO} downloads from this repository are already "
                "running. Try again when one has finished."
            )
        download_id = next(_DOWNLOAD_IDS)
        holder = ("download", download_id)
        if not self.gate.acquire_shared(
            repo.id, holder, label="Download", timeout=DOWNLOAD_GATE_WAIT
        ):
            raise SnapshotError(BUSY_MESSAGE, busy=True)
        download = _Download(repo_id=repo.id, holder=holder)
        self.downloads[download_id] = download
        try:
            client = self._client()
            target = repo.target()
            parent = posixpath.dirname(path)
            name = posixpath.basename(path)
            ref = snapshot["id"] if parent == "/" else f"{snapshot['id']}:{parent}"
            if is_dir:
                args = ["--archive", "zip", "--", ref, "/" + name]
            else:
                args = ["--", ref, "/" + name]
            argv = client.build_argv(target, ["dump"], args, json_output=False)
            download.child = ChildProcess(argv, client.build_env(target))
        except (ResticNotAvailable, SecretsError, OSError) as exc:
            self._close_download(download_id)
            raise SnapshotError(f"restic could not be started: {exc}") from exc
        except BaseException:
            self._close_download(download_id)
            raise

        stderr = deque(maxlen=20)
        popen = download.child.popen
        reader = gevent.spawn(_drain, popen.stderr, stderr)
        watchdog = gevent.spawn(self._watch_download, download_id)

        def finish():
            watchdog.kill(block=False)
            self._close_download(download_id)
            reader.kill(block=False)

        try:
            first = popen.stdout.read(CHUNK_SIZE)
        except BaseException:
            finish()
            raise
        if not first:
            code = popen.wait()
            reader.join(timeout=5)
            finish()
            if code != 0:
                text = tidy_text(stderr[-1] if stderr else f"restic exited with code {code}")
                if text.startswith("Fatal: "):
                    text = text[len("Fatal: "):]
                if self._busy(repo):
                    text = BUSY_MESSAGE
                raise SnapshotError(
                    f"The download failed: {text}",
                    bad_password="wrong password" in text.lower(),
                )
        download.last_sent = time.monotonic()

        def stream():
            try:
                if first:
                    yield first
                while True:
                    chunk = popen.stdout.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    download.last_sent = time.monotonic()
                    yield chunk
                    download.last_sent = time.monotonic()
                popen.wait()
            finally:
                # Runs on the end of the stream, and when the server closes
                # the response because the client went away.
                finish()

        return stream()

    def _watch_download(self, download_id):
        while True:
            gevent.sleep(30)
            download = self.downloads.get(download_id)
            if download is None:
                return
            now = time.monotonic()
            if (
                now - download.last_sent > DOWNLOAD_IDLE_SECONDS
                or now - download.started > DOWNLOAD_MAX_SECONDS
            ):
                logger.warning("Ending a download that stalled or ran too long")
                self._close_download(download_id)
                return

    def _close_download(self, download_id):
        download = self.downloads.pop(download_id, None)
        if download is None or download.closed:
            return
        download.closed = True
        child = download.child
        if child is not None:
            try:
                if child.poll() is None:
                    child.kill()
                    try:
                        child.popen.wait(timeout=10)
                    except Exception:
                        pass
                    stopped = True
                else:
                    stopped = False
                child.release()
            except Exception:
                logger.exception("Could not stop a download's restic")
                stopped = False
        else:
            stopped = False
        self.gate.release_shared(download.repo_id, download.holder)
        if stopped:
            # dump takes a read lock; a killed restic leaves it behind.
            self._unlock_later(download.repo_id)

    def _unlock_later(self, repo_id):
        runner = self.app.config["JOB_RUNNER"].restic
        if runner is None:
            return
        with self.app.app_context():
            from app.extensions import db
            from app.models import Repository

            repo = db.session.get(Repository, repo_id)
            if repo is not None:
                runner.unlock(repo, reason="stopped_download")


def _drain(stream, tail):
    try:
        for raw in stream:
            text = raw.decode("utf-8", errors="replace").strip()
            if text:
                tail.append(text)
    except (OSError, ValueError):
        pass


def get_snapshots(app=None):
    from flask import current_app

    return (app or current_app).config["SNAPSHOTS"]
