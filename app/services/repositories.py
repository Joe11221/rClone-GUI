"""Restic repositories: the add/edit form, connection tests and their records.

A repository is only ever created by an explicit "Create repository" click.
Everything else just opens it, so a dropped mount or an offline server shows
up as "No repository here" instead of silently becoming a new, empty repo.
"""

import json
import ntpath
import os
import posixpath
import re
import secrets
import string
from datetime import datetime

from app.extensions import db
from app.models import Job, RepoTask, Repository, RunHistory
from app.services.restic_client import RepoTarget, repo_id_from

KINDS = ("local", "rest", "rclone", "custom")
KIND_LABELS = {
    "local": "Folder on this machine",
    "rest": "Restic REST server",
    "rclone": "rclone remote",
    "custom": "Custom location",
}
# Seconds to wait for a connection test or init. restic keeps retrying an
# unreachable server for a long time on its own.
TEST_TIMEOUT = 30
INIT_TIMEOUT = 120

PASSWORD_LENGTH = 32
_PASSWORD_ALPHABET = string.ascii_letters + string.digits

REST_USERNAME = "RESTIC_REST_USERNAME"
REST_PASSWORD = "RESTIC_REST_PASSWORD"

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Set by the app for every run; a custom variable must not replace them.
_RESERVED_ENV = re.compile(
    r"^(RESTIC_REPOSITORY|RESTIC_PASSWORD|RESTIC_CACHE_DIR|RESTIC_PROGRESS_FPS"
    r"|RESTIC_HOST)",
    re.IGNORECASE,
)
_WINDOWS_ABSOLUTE = re.compile(r"^([A-Za-z]:[\\/]|\\\\|//)")
# "rest:", "sftp:", "b2:" and the like (two or more letters, so not a drive).
_BACKEND_PREFIX = re.compile(r"^[A-Za-z][A-Za-z0-9]+:")
_REMOTE_NAME = re.compile(r"^[\w.+@ -]+$")


class RepoFormError(ValueError):
    pass


def generate_password():
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(PASSWORD_LENGTH))


def _single_line(value, label):
    if "\n" in value or "\r" in value:
        raise RepoFormError(f"{label} must be on one line.")
    return value


def _local_location(path, windows):
    path = _single_line(path.strip(), "The folder")
    if not path:
        raise RepoFormError("Enter the folder for the repository.")
    if windows:
        absolute = bool(_WINDOWS_ABSOLUTE.match(path))
    else:
        absolute = path.startswith("/")
    if _BACKEND_PREFIX.match(path) or not absolute:
        example = r"D:\Backups\restic" if windows else "/repos/restic"
        raise RepoFormError(f"Enter a full folder path, such as {example}.")
    # One spelling per folder, whether typed (C:\x) or picked (C:/x).
    return ntpath.normpath(path) if windows else posixpath.normpath(path)


def _rest_location(url):
    url = _single_line(url.strip(), "The address")
    if url.lower().startswith("rest:"):
        url = url[len("rest:"):]
    if not re.match(r"^https?://[^/\s]+", url, re.IGNORECASE):
        raise RepoFormError(
            "Enter the server address starting with http:// or https://, "
            "such as http://pi:8000/home/."
        )
    if "@" in url.split("/", 3)[2]:
        raise RepoFormError(
            "Put the username and password in their own fields, not in the address."
        )
    return "rest:" + url


def _rclone_location(remote, path, known_remotes):
    remote = remote.strip().rstrip(":")
    path = _single_line(path.strip().lstrip("/"), "The path")
    if not remote:
        raise RepoFormError("Choose an rclone remote.")
    if not _REMOTE_NAME.match(remote) or (
        known_remotes is not None and remote not in known_remotes
    ):
        raise RepoFormError(f"There is no rclone remote called '{remote}'.")
    if not path:
        raise RepoFormError("Enter a folder on the remote, such as restic.")
    return f"rclone:{remote}:{path}"


def parse_env_lines(text):
    """``KEY=value`` lines into a dict, refusing the variables the app sets."""
    env = {}
    for number, line in enumerate((text or "").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or not _ENV_NAME.match(name):
            raise RepoFormError(
                f"Line {number} of the environment variables isn't NAME=value."
            )
        if _RESERVED_ENV.match(name):
            raise RepoFormError(
                f"{name} is set by the app and can't be changed here."
            )
        env[name] = value.strip()
    return env


def parse_location(form, existing=None, known_remotes=None, windows=os.name == "nt"):
    """The repo kind, location, extra env and append-only flag from a form.

    ``existing`` is the repository being edited: secret fields left blank
    keep their saved values, as long as the kind hasn't changed.
    """
    kind = (form.get("kind") or "").strip()
    if kind not in KINDS:
        raise RepoFormError("Choose where the repository is.")
    old_env = existing.get_env() if existing is not None and existing.kind == kind else {}
    env = {}
    append_only = False
    if kind == "local":
        location = _local_location(form.get("local_path") or "", windows)
    elif kind == "rest":
        location = _rest_location(form.get("rest_url") or "")
        username = (form.get("rest_username") or "").strip()
        password = form.get("rest_password") or ""
        if not password and username and username == old_env.get(REST_USERNAME):
            password = old_env.get(REST_PASSWORD, "")
        if password and not username:
            raise RepoFormError("Enter the REST server username too.")
        if username:
            env[REST_USERNAME] = username
            env[REST_PASSWORD] = password
        append_only = form.get("append_only") in ("1", "on", "true")
    elif kind == "rclone":
        location = _rclone_location(
            form.get("rclone_remote") or "", form.get("rclone_path") or "", known_remotes
        )
    else:
        location = _single_line((form.get("custom_location") or "").strip(), "The location")
        if not location:
            raise RepoFormError("Enter the restic repository location.")
        env_text = form.get("custom_env") or ""
        env = parse_env_lines(env_text) if env_text.strip() else old_env
    return kind, location, env, append_only


def form_fields(repo):
    """The form's field values for an existing repository (no secrets)."""
    fields = {
        "kind": repo.kind,
        "local_path": "",
        "rest_url": "",
        "rest_username": "",
        "rclone_remote": "",
        "rclone_path": "",
        "custom_location": "",
        "append_only": repo.append_only,
        "pack_size_mib": repo.pack_size_mib or "",
    }
    location = repo.location or ""
    if repo.kind == "local":
        fields["local_path"] = location
    elif repo.kind == "rest":
        fields["rest_url"] = location[len("rest:"):] if location.startswith("rest:") else location
        try:
            fields["rest_username"] = repo.get_env().get(REST_USERNAME, "")
        except Exception:
            fields["rest_username"] = ""
    elif repo.kind == "rclone":
        rest = location[len("rclone:"):] if location.startswith("rclone:") else location
        remote, _, path = rest.partition(":")
        fields["rclone_remote"], fields["rclone_path"] = remote, path
    else:
        fields["custom_location"] = location
    return fields


def env_names(repo):
    """Names of a repo's extra variables, for showing without their values."""
    try:
        return sorted(repo.get_env())
    except Exception:
        return []


ALREADY_THERE = (
    "There is already a repository here. Choose “Existing repository” to use it."
)


def _folder_missing(kind, location):
    return kind == "local" and bool(location) and not os.path.isdir(location)


def describe(result, location=None, mode=None, kind=None, known=False):
    """What opening a repository found, in the app's words.

    ``mode`` is "new" or "existing" on the add form; ``known`` means the
    repository opened here before, so a missing one points at an outage.
    Returns {"outcome", "level" (success | info | warning | danger),
    "message", "detail"}.
    """
    outcome = result.outcome
    shown = display_location(kind, location) if location else None
    if mode == "new" and outcome in ("ok", "bad_password"):
        return {"outcome": outcome, "level": "warning", "message": ALREADY_THERE, "detail": ""}
    if outcome == "ok":
        return {"outcome": outcome, "level": "success", "message": "Connected", "detail": ""}
    if outcome == "no_repo":
        missing = _folder_missing(kind, location)
        level = "warning"
        if mode == "new":
            level = "info"
            if missing:
                message = "This folder doesn't exist yet. Create repository will make it."
            elif kind == "local":
                message = "No repository in this folder yet. Click Create repository to make one."
            else:
                message = "No repository here yet. Click Create repository to make one."
        elif known:
            if missing:
                message = (
                    "This folder doesn't exist. If it's on a drive or network "
                    "mount, it may have been disconnected."
                )
            else:
                where = f" at {shown}" if shown else ""
                message = f"No repository{where}. It may be offline, or the mount dropped."
        elif missing:
            message = "This folder doesn't exist."
        elif kind == "local":
            message = "No repository in this folder."
        else:
            message = "No repository at this address."
        # restic's own text repeats the location and the OS error; not useful here.
        return {"outcome": outcome, "level": level, "message": message, "detail": ""}
    if outcome == "bad_password":
        return {"outcome": outcome, "level": "danger", "message": "Wrong password", "detail": ""}

    tail = result.stderr_tail[-1] if result.stderr_tail else ""
    if result.problem:
        detail = tail if tail and tail != result.problem["message"] else ""
        if result.problem["kind"] == "auth":
            detail = ""
        return {"outcome": outcome, "level": "danger", "message": result.problem["message"], "detail": detail}
    if outcome == "locked":
        message, detail = "Repository is locked by another operation", ""
    elif outcome == "timeout":
        message = (
            f"No answer after {TEST_TIMEOUT} seconds. Check that the "
            "repository is online and the address is right."
        )
        detail = tail
    else:
        message, detail = result.error or "restic reported an error", ""
    return {"outcome": outcome, "level": "danger", "message": message, "detail": detail}


def display_location(kind, location):
    """The location as the user typed it (a REST URL without "rest:")."""
    location = location or ""
    if kind == "rest" and location.startswith("rest:"):
        return location[len("rest:"):]
    return location


def format_version_from(result):
    """The repository format version from ``cat config`` output, or None."""
    data = result.data if isinstance(result.data, dict) else {}
    version = data.get("version")
    return version if isinstance(version, int) and not isinstance(version, bool) else None


def note_format_version(repo, result):
    """Record the format version ``cat config`` reported. True if it changed."""
    version = format_version_from(result)
    if version is None or version == repo.format_version:
        return False
    repo.format_version = version
    return True


# restic's own limits for --pack-size, in MiB.
MIN_PACK_SIZE = 4
MAX_PACK_SIZE = 128


def parse_pack_size(text):
    """The pack size in MiB from the form, or None for restic's default."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        number = int(text)
    except ValueError:
        number = 0
    if not MIN_PACK_SIZE <= number <= MAX_PACK_SIZE:
        raise RepoFormError(
            f"Pack size: enter a whole number of MiB from {MIN_PACK_SIZE} to "
            f"{MAX_PACK_SIZE}, or leave it empty for restic's default."
        )
    return number


def apply_test_result(repo, result):
    """Update the repo's status after it was opened (or not)."""
    if result.outcome == "ok":
        # A check failure stands until a check passes; opening proves less.
        if repo.status != "check_failed":
            repo.status = "ok"
            repo.status_detail = None
        found = repo_id_from(result)
        if found and not repo.restic_repo_id:
            repo.restic_repo_id = found
        note_format_version(repo, result)
        return
    if result.outcome == "bad_password":
        repo.status, repo.status_detail = "bad_password", "The saved password doesn't open this repository."
    elif result.outcome == "no_repo":
        repo.status = "unreachable"
        repo.status_detail = "No repository at this location"
    else:
        repo.status = "unreachable"
        repo.status_detail = describe(result, repo.location, kind=repo.kind)["message"]


def record_task(repo, kind, result, started_at, extra=None):
    """Store a finished test or init as a RepoTask row."""
    summary = {"outcome": result.outcome, "code": result.code}
    found = repo_id_from(result)
    if found:
        summary["repo_id"] = found
    if extra:
        summary.update(extra)
    task = RepoTask(
        repository_id=repo.id,
        kind=kind,
        status="completed" if result.ok else "failed",
        started_at=started_at,
        finished_at=datetime.utcnow(),
        summary_json=json.dumps(summary),
        error_message=None if result.ok else describe(
            result, repo.location, kind=repo.kind, known=bool(repo.restic_repo_id)
        )["message"],
    )
    db.session.add(task)
    return task


def jobs_using(repo):
    """Jobs that back up to this repository."""
    return (
        Job.query.filter(Job.repository_id == repo.id, Job.engine == "restic")
        .order_by(Job.name)
        .all()
    )


def last_backups(repo_ids=None):
    """{repository id: finish time of its newest successful backup}.

    Dry runs don't count: they save nothing.
    """
    query = (
        db.session.query(Job.repository_id, db.func.max(RunHistory.finished_at))
        .join(RunHistory, RunHistory.job_id == Job.id)
        .filter(
            Job.engine == "restic",
            RunHistory.status == "completed",
            RunHistory.triggered_by.is_distinct_from("dry_run"),
        )
        .group_by(Job.repository_id)
    )
    if repo_ids is not None:
        query = query.filter(Job.repository_id.in_(list(repo_ids)))
    return dict(query.all())


def target_for(kind, location, env, password):
    return RepoTarget(kind=kind, location=location, password=password, env=env)


def _same_location(a, b, kind):
    if kind == "local" and os.name == "nt":
        return a.lower() == b.lower()
    return a == b


def location_owner(kind, location, exclude_id=None):
    """Another repository entry already at this location, if any."""
    for repo in Repository.query.all():
        if repo.id == exclude_id:
            continue
        if _same_location(repo.location, location, kind):
            return repo
    return None


def repo_id_owner(restic_repo_id, exclude_id=None):
    """Another entry for the same restic repository (same id), if any."""
    if not restic_repo_id:
        return None
    query = Repository.query.filter(Repository.restic_repo_id == restic_repo_id)
    if exclude_id is not None:
        query = query.filter(Repository.id != exclude_id)
    return query.first()


def name_taken(name, exclude_id=None):
    query = Repository.query.filter(db.func.lower(Repository.name) == name.lower())
    if exclude_id is not None:
        query = query.filter(Repository.id != exclude_id)
    return query.first() is not None
