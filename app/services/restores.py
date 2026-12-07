"""Restoring files and folders from a snapshot.

A restore is a ``Restore`` row, not a run: it never counts in health or
totals, may overlap its job's backup, and works for snapshots of deleted
jobs. It runs ``restic restore`` in a greenlet as a shared holder of the
repository's gate, so prune and check wait for it.

Files are restored without the folders above them:
``restore <id>:<parent> --target T --include /<name> ...`` puts
``<parent>/<name>`` at ``T/<name>``. Restoring to the original location is
the same with ``T`` = the parent's own path; a dry run with ``-vv`` first
counts what would be restored, replaced and left alone.
"""

import json
import logging
import os
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime

import gevent
from gevent import GreenletExit

from app.extensions import db
from app.models import Repository, Restore
from app.services.restic_client import OPENING, STOP_WAIT_SECONDS, ResticNotAvailable
from app.services.secrets_store import SecretsError
from app.services.snapshots import (
    clean_path,
    display_path,
    include_pattern,
    join,
    native_path,
    valid_name,
)

logger = logging.getLogger(__name__)

NEW = "new"
ORIGINAL = "original"
OVERWRITE_MODES = ("if-changed", "if-newer", "always", "never")
OVERWRITE_LABELS = {
    "if-changed": "Files that differ from the backup",
    "if-newer": "Only files older than the backup's copy",
    "always": "Every file, even identical ones",
    "never": "None: only restore missing files",
}
# One line each, shown next to the choice.
OVERWRITE_HELP = {
    "if-changed": "Brings back the backed-up version of every file that changed since. Identical files are skipped.",
    "if-newer": "Keeps files edited after the backup. Usually won't bring back an older version.",
    "always": "Rewrites every selected file, even ones that are already the same. Slowest.",
    "never": "Leaves every existing file alone and only adds the ones that are missing.",
}
ORIGINAL_OVERWRITE = "if-changed"
# A new folder: same-named files there are replaced, unless identical.
NEW_FOLDER_OVERWRITE = "if-changed"
# How long checking a target folder may take (a network share can hang).
TARGET_CHECK_TIMEOUT = 15
# Kept files counted as "newer on disk", at most (each is a stat).
MAX_KEPT_CHECKS = 5000
MAX_ITEMS = 1000
# Kept in the summary for the page: the first errors and replaced files.
KEEP_ERRORS = 100
KEEP_OVERWRITTEN = 50
SPEED_WINDOW_SECONDS = 10


class RestoreError(ValueError):
    pass


class SameAsOriginal(RestoreError):
    """A new-folder target that is the selected items' original folder."""


class _StopWaiting(Exception):
    """Raised into a restore that is stopped while it waits for its repo."""


def _norm(path):
    return os.path.normcase(os.path.normpath(path))


def _inside(inner, outer):
    try:
        return os.path.commonpath([_norm(inner), _norm(outer)]) == _norm(outer)
    except ValueError:  # different drives
        return False


def _in_pool(func, *args, timeout=TARGET_CHECK_TIMEOUT, default=None):
    """``func(*args)`` in gevent's thread pool: a hung network share mustn't
    freeze the server. ``default`` if it doesn't answer in time."""
    pool = gevent.get_hub().threadpool
    try:
        return pool.spawn(func, *args).get(timeout=timeout)
    except gevent.Timeout:
        return default


def _anchor(path):
    drive, rest = os.path.splitdrive(path)
    return drive + (os.sep if rest.startswith(("\\", "/")) else "") if drive else os.sep


def check_target(target, windows=os.name == "nt"):
    """``target`` normalised, or RestoreError: absolute, on one line, not a
    bare drive or root, and on a drive or share that exists."""
    text = (target or "").strip()
    if not text:
        raise RestoreError("Choose the folder to restore into.")
    if any(ch in text for ch in ("\x00", "\n", "\r")):
        raise RestoreError("The folder must be on one line.")
    if windows:
        text = text.replace("/", "\\")
    example = "D:\\Restored" if windows else "/mnt/restored"
    if not os.path.isabs(text) or (windows and not os.path.splitdrive(text)[0]):
        raise RestoreError(f"Enter a full path, such as {example}.")
    text = os.path.normpath(text)
    anchor = _anchor(text)
    if text.rstrip("\\/") == anchor.rstrip("\\/"):
        raise RestoreError(
            f"Restore into a folder, not straight onto {anchor}. For example {example}."
        )
    if not _in_pool(os.path.isdir, anchor, default=False):
        raise RestoreError(f"{anchor} isn't available on this machine. Choose another folder.")
    return text


def folder_has_files(path):
    """True if ``path`` exists and isn't empty (or can't be read)."""

    def check():
        try:
            with os.scandir(path) as entries:
                return next(entries, None) is not None
        except FileNotFoundError:
            return False
        except NotADirectoryError:
            return True
        except OSError:
            return True

    return _in_pool(check, default=True)


def needs_preview(spec):
    """An original-location restore, or one into a folder that already has
    files, is previewed first: it may replace files."""
    return spec["mode"] == ORIGINAL or folder_has_files(spec["target"])


def same_folder(a, b):
    return bool(a and b) and _norm(a) == _norm(b)


def build_spec(snapshot, parent, items, mode, target=None, overwrite=None, repo=None):
    """What to restore and where, checked. Raises RestoreError.

    ``items`` are ``{"name", "type"}`` entries directly inside ``parent``.
    """
    parent = clean_path(parent)
    if parent is None:
        raise RestoreError("That folder isn't a valid path in the snapshot.")
    clean = []
    seen = set()
    for item in items or []:
        name = item.get("name") if isinstance(item, dict) else None
        if not valid_name(name) or name in seen:
            raise RestoreError("One of the selected items isn't valid.")
        seen.add(name)
        clean.append({"name": name, "type": "dir" if item.get("type") == "dir" else "file"})
    if not clean:
        raise RestoreError("Select at least one file or folder to restore.")
    if len(clean) > MAX_ITEMS:
        raise RestoreError(f"Select at most {MAX_ITEMS:,} items, or restore their folder.")
    windows = bool(snapshot.get("windows"))
    if mode == ORIGINAL:
        if parent == "/":
            raise RestoreError(
                "Whole drives or the root folder can't be restored to their original "
                "location. Open a folder and select what's in it."
            )
        original = native_path(parent, windows)
        if original is None:
            raise RestoreError(
                "This snapshot was made on a different kind of system, so its original "
                "location doesn't exist here. Restore to a new folder instead."
            )
        target = original
        if overwrite not in OVERWRITE_MODES:
            raise RestoreError("Choose when existing files are replaced.")
    elif mode == NEW:
        target = check_target(target)
        overwrite = NEW_FOLDER_OVERWRITE
        if parent != "/" and same_folder(target, native_path(parent, windows)):
            raise SameAsOriginal(
                "That folder is where these items came from. Restoring there replaces "
                "the files on disk, so it's done as a restore to the original location, "
                "with a preview first."
            )
    else:
        raise RestoreError("Choose where to restore to.")
    if repo is not None and repo.kind == "local":
        repo_dir = repo.location
        if _inside(target, repo_dir) or any(
            _inside(repo_dir, os.path.join(target, item["name"])) for item in clean
        ):
            raise RestoreError(
                "That would restore into the repository's own folder. Choose another folder."
            )
    return {
        "mode": mode,
        "parent": parent,
        "items": clean,
        "target": target,
        "overwrite": overwrite,
        "windows": windows,
        "snapshot_short": snapshot.get("short_id"),
        "snapshot_time": snapshot["time"].isoformat() if snapshot.get("time") else None,
    }


def restore_args(spec, snapshot_id, dry_run=False):
    args = []
    if dry_run:
        args += ["--dry-run", "-vv"]
    args += ["--target", spec["target"], "--overwrite", spec["overwrite"]]
    for item in spec["items"]:
        args += ["--include", include_pattern(item["name"])]
    parent = spec["parent"]
    args += ["--", snapshot_id if parent == "/" else f"{snapshot_id}:{parent}"]
    return args


def describe_items(spec, limit=3):
    """"photos, docs and 3 more" for pages and notifications."""
    names = [item["name"] for item in spec.get("items") or []]
    if len(names) <= limit:
        return ", ".join(names)
    return ", ".join(names[:limit]) + f" and {len(names) - limit:,} more"


def original_paths(spec):
    """Where each selected item is restored to, as the user sees paths."""
    windows = spec.get("windows")
    return [
        display_path(join(spec["parent"], item["name"]), windows)
        for item in spec.get("items") or []
    ]


def target_paths(spec):
    sep = os.sep
    target = spec.get("target") or ""
    return [target.rstrip("\\/") + sep + item["name"] for item in spec.get("items") or []]


@dataclass
class ActiveRestore:
    restore_id: int
    repo_id: int
    snapshot_id: str
    dry_run: bool
    args: list
    spec: dict = None
    greenlet: object = None
    process: object = None
    waiting: bool = False
    stop_requested: bool = False
    last_status: dict = None
    speed: float = 0
    actions: Counter = field(default_factory=Counter)
    overwritten: list = field(default_factory=list)
    kept: list = field(default_factory=list)  # "unchanged" items (dry run)
    # "restored" items (dry run): restic also says this of folders that exist.
    restored: list = field(default_factory=list)
    waiting_for: str = None
    errors: list = field(default_factory=list)
    error_count: int = 0
    samples: deque = field(default_factory=lambda: deque(maxlen=32))


def progress_from(entry):
    status = entry.last_status or {}
    if entry.waiting:
        stage = "waiting"
    elif not status:
        stage = "opening"
    else:
        stage = "running"
    percent = status.get("percent_done") or 0
    return {
        "stage": stage,
        "percent": round(percent * 100, 1),
        "files_restored": status.get("files_restored") or 0,
        "files_skipped": status.get("files_skipped") or 0,
        "total_files": status.get("total_files") or 0,
        "bytes_restored": status.get("bytes_restored") or 0,
        "bytes_skipped": status.get("bytes_skipped") or 0,
        "total_bytes": status.get("total_bytes") or 0,
        "errors": entry.error_count,
        "speed": entry.speed,
        "waiting_for": entry.waiting_for if entry.waiting else None,
    }


class RestoreRunner:
    def __init__(self, app, gate):
        self.app = app
        self.gate = gate
        self.active = {}  # restore id -> ActiveRestore

    def _client(self):
        return self.app.config["RESTIC_CLIENT"]

    def busy(self):
        return bool(self.active)

    def progress(self, restore_id):
        entry = self.active.get(restore_id)
        if entry is None:
            return None
        if entry.waiting:
            holders = self.gate.holders(entry.repo_id)
            entry.waiting_for = holders["exclusive"] or (holders["waiting"] or [None])[0]
        return progress_from(entry)

    def running_ids(self, include_dry_runs=False):
        return [
            rid for rid, entry in self.active.items()
            if include_dry_runs or not entry.dry_run
        ]

    def wait(self, restore_id, timeout=None):
        entry = self.active.get(restore_id)
        if entry is not None and entry.greenlet is not None:
            entry.greenlet.join(timeout=timeout)

    # --- starting ---

    def start(self, repo, snapshot, spec, job_id=None, dry_run=False, job_name=None):
        """Record the restore and start it in a greenlet. Returns the row."""
        row = Restore(
            repository_id=repo.id,
            job_id=job_id,
            job_name=job_name,
            snapshot_id=snapshot["id"],
            spec_json=json.dumps(spec),
            dry_run=dry_run,
            status="running",
        )
        db.session.add(row)
        db.session.commit()
        entry = ActiveRestore(
            restore_id=row.id,
            repo_id=repo.id,
            snapshot_id=snapshot["id"],
            dry_run=dry_run,
            args=restore_args(spec, snapshot["id"], dry_run=dry_run),
            spec=spec,
            waiting=self.gate.shared_blocked(repo.id),
        )
        self.active[row.id] = entry
        entry.greenlet = gevent.spawn(self._run, entry)
        logger.info("Started %s #%d from repository %d",
                    "restore preview" if dry_run else "restore", row.id, repo.id)
        return row

    # --- the restore greenlet ---

    def _run(self, entry):
        with self.app.app_context():
            try:
                self._execute(entry)
            except _StopWaiting:
                self._end_early(entry, "stopped", None)
            except GreenletExit:
                raise
            except Exception:
                logger.exception("Restore #%d crashed", entry.restore_id)
                self._end_early(entry, "failed", "The restore stopped unexpectedly. See the app log.")
            finally:
                self.active.pop(entry.restore_id, None)
                db.session.remove()

    def _execute(self, entry):
        holder = ("restore", entry.restore_id)
        self.gate.acquire_shared(
            entry.repo_id, holder,
            label="Restore preview" if entry.dry_run else "Restore",
            on_wait=lambda: setattr(entry, "waiting", True),
        )
        entry.waiting = False
        try:
            self._restore(entry)
        finally:
            self.gate.release_shared(entry.repo_id, holder)

    def _restore(self, entry):
        row = db.session.get(Restore, entry.restore_id)
        repo = db.session.get(Repository, entry.repo_id)
        if entry.stop_requested:
            self._finish(entry, row, repo, None, None)
            return
        if repo is None:
            self._end_early(entry, "failed", "The repository was removed from the app.")
            return
        try:
            process = self._client().spawn(
                repo.target(), ["restore"], entry.args, keep_output=False,
                retry_lock=True, fail_fast=OPENING,
            )
        except (ResticNotAvailable, SecretsError) as exc:
            self._end_early(entry, "failed", str(exc))
            return
        entry.process = process
        if entry.stop_requested:
            process.stop()
        for message in process.messages:
            kind = message.get("message_type")
            if kind == "status":
                entry.speed = self._speed(entry, message)
                entry.last_status = message
            elif kind == "verbose_status":
                action = message.get("action") or "other"
                entry.actions[action] += 1
                if action == "updated" and len(entry.overwritten) < KEEP_OVERWRITTEN:
                    entry.overwritten.append(str(message.get("item") or ""))
                elif action == "unchanged" and len(entry.kept) < MAX_KEPT_CHECKS:
                    entry.kept.append(str(message.get("item") or ""))
                elif action == "restored" and entry.dry_run and len(entry.restored) < MAX_KEPT_CHECKS:
                    entry.restored.append(str(message.get("item") or ""))
            elif kind == "error" and message.get("stream") == "stderr":
                entry.error_count += 1
                if len(entry.errors) < KEEP_ERRORS:
                    error = message.get("error")
                    text = error.get("message") if isinstance(error, dict) else error
                    entry.errors.append({
                        "item": str(message.get("item") or ""),
                        "message": str(text or "restic reported an error"),
                    })
        result = process.wait()
        self._finish(entry, row, repo, process, result)

    @staticmethod
    def _speed(entry, status):
        now = time.monotonic()
        done = status.get("bytes_restored") or 0
        entry.samples.append((now, done))
        while len(entry.samples) > 2 and now - entry.samples[0][0] > SPEED_WINDOW_SECONDS:
            entry.samples.popleft()
        first_time, first_bytes = entry.samples[0]
        if now - first_time <= 0:
            return 0
        return max(0, (done - first_bytes) / (now - first_time))

    # --- finishing ---

    def _finish(self, entry, row, repo, process, result):
        from app.services.restic_runner import failure_message

        summary = (process.summary if process is not None else None) or {}
        if not summary and entry.last_status:
            # Stopped (or failed) part way: keep how far it got.
            summary = entry.last_status
        counts = {
            key: summary.get(key) or 0
            for key in (
                "total_files", "files_restored", "files_skipped", "total_bytes",
                "bytes_restored", "bytes_skipped",
            )
        }
        details = dict(counts)
        details["actions"] = dict(entry.actions)
        details["overwritten"] = entry.overwritten
        details["errors"] = entry.errors
        if entry.dry_run and entry.kept and entry.spec:
            details["newer_on_disk"] = _in_pool(
                _count_newer, entry.spec, entry.kept, timeout=60, default=None
            )
        if entry.dry_run and entry.restored and entry.spec:
            details["existing_dirs"] = _in_pool(
                _count_existing_dirs, entry.spec, entry.restored, timeout=60, default=0
            )
        if result is not None:
            details["exit_code"] = result.code
        row.summary_json = json.dumps(details)
        row.files_restored = counts["files_restored"]
        row.bytes_restored = counts["bytes_restored"]
        row.errors = entry.error_count
        row.finished_at = datetime.utcnow()
        if entry.stop_requested:
            row.status = "stopped"
        elif result is not None and result.ok and not entry.error_count:
            row.status = "completed"
        else:
            row.status = "failed"
            if entry.error_count and summary:
                count = entry.error_count
                row.error_message = (
                    f"{count:,} file{'' if count == 1 else 's'} couldn't be restored."
                )
            else:
                row.error_message = failure_message(result, repo)
        db.session.commit()
        logger.info("Restore #%d finished: %s", row.id, row.status)
        if row.status == "stopped" and process is not None and repo is not None:
            # A killed restic leaves its (non-exclusive) lock behind; it is
            # stale (dead PID on this host), so a plain unlock clears it.
            runner = self.app.config["JOB_RUNNER"].restic
            if runner is not None:
                runner.unlock(repo, reason="stopped_restore")
        self._notify(row, repo)

    def _end_early(self, entry, status, message):
        """Ended before restic ran (stopped while waiting, or couldn't start)."""
        db.session.rollback()
        row = db.session.get(Restore, entry.restore_id)
        if row is None or row.status != "running":
            return
        row.status = status
        row.error_message = message
        row.finished_at = datetime.utcnow()
        db.session.commit()
        self._notify(row, db.session.get(Repository, entry.repo_id))

    def _notify(self, row, repo):
        if row.dry_run or row.status not in ("completed", "failed"):
            return
        events = self.app.config.get("EVENTS")
        if events is None:
            return
        from app.models import Job

        spec = row.get_spec()
        job = db.session.get(Job, row.job_id) if row.job_id else None
        events.emit(
            "restore_finished",
            restore_id=row.id,
            status=row.status,
            repo_id=row.repository_id,
            repo_name=repo.name if repo is not None else None,
            job_name=job.name if job is not None else None,
            target=spec.get("target"),
            snapshot_short=spec.get("snapshot_short"),
            files_restored=row.files_restored,
            error_message=row.error_message,
        )

    # --- stopping ---

    def stop(self, restore_id, wait=STOP_WAIT_SECONDS):
        entry = self.active.get(restore_id)
        if entry is None:
            row = db.session.get(Restore, restore_id)
            if row is not None and row.status == "running":
                row.status = "stopped"
                row.finished_at = row.finished_at or datetime.utcnow()
                db.session.commit()
            return
        entry.stop_requested = True
        if entry.process is not None:
            entry.process.stop()
        elif entry.waiting and entry.greenlet is not None:
            entry.greenlet.kill(_StopWaiting, block=False)
        if wait and entry.greenlet is not None:
            entry.greenlet.join(timeout=wait)

    # --- startup ---

    def recover(self):
        """Restores the app was running when it stopped are failed.

        Returns the repositories they used, so stale locks can be cleared.
        """
        repos = {}
        for row in Restore.query.filter_by(status="running").all():
            if row.id in self.active:
                continue
            row.status = "failed"
            row.finished_at = row.finished_at or datetime.utcnow()
            row.error_message = "Interrupted by restart"
            if row.repository is not None:
                repos[row.repository_id] = row.repository
        db.session.commit()
        return list(repos.values())


def _count_newer(spec, items):
    """How many kept files were changed on disk after the snapshot was made.

    restic's dry run calls every file it leaves alone "unchanged", whether it
    is identical or was edited since. A file modified after the snapshot's
    time is certainly newer than the backup's copy.
    """
    from datetime import timezone

    when = spec.get("snapshot_time")
    if not when:
        return None
    try:
        cutoff = datetime.fromisoformat(when).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    target = spec.get("target") or ""
    newer = 0
    for item in items:
        path = os.path.join(target, item.lstrip("\\/").replace("/", os.sep))
        try:
            info = os.stat(path)
        except OSError:
            continue
        if not os.path.isdir(path) and info.st_mtime > cutoff + 1:
            newer += 1
    return newer


def _count_existing_dirs(spec, items):
    """How many "restored" items of a dry run are folders already on disk.

    restic's dry run reports every folder it would enter as "restored", even
    one that exists, so these aren't missing items.
    """
    target = spec.get("target") or ""
    return sum(
        1 for item in items
        if os.path.isdir(os.path.join(target, item.lstrip("\\/").replace("/", os.sep)))
    )


def recent(repo_id=None, job_id=None, limit=10):
    query = Restore.query.filter(Restore.dry_run.is_(False))
    if repo_id is not None:
        query = query.filter(Restore.repository_id == repo_id)
    if job_id is not None:
        query = query.filter(Restore.job_id == job_id)
    return query.order_by(Restore.id.desc()).limit(limit).all()
