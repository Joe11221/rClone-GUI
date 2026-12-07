"""Running restic backup jobs.

``JobRunner`` keeps owning a run's record (one run per job, held runs,
retries, events) and hands restic jobs here. Each backup runs as one restic
child process, read by a greenlet until it exits.

Restic runs are tracked in ``ResticRunner.active``, never in
``JobRunner._active_runs``: that dict holds rclone job ids, and the desktop
watchdog clears it when rclone restarts, which must not touch a backup.
"""

import itertools
import logging
import os
import re
import stat
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace

import gevent
from gevent import GreenletExit

from app.extensions import db
from app.models import Job, Repository, RepoTask, RunHistory
from app.services.restic_client import (
    OPENING,
    STOP_WAIT_SECONDS,
    ResticNotAvailable,
    tidy_text,
)
from app.services.restic_jobs import compression_refusal, describe_settings
from app.services.run_errors import record_failures
from app.services.secrets_store import SecretsError

logger = logging.getLogger(__name__)

# Every snapshot the app makes carries this tag, plus the job's own one.
APP_TAG = "rcgui"
PREFLIGHT_TIMEOUT = 30
# How often errors restic reports are written to the database while it runs.
ERROR_FLUSH_SECONDS = 2
ERROR_FLUSH_COUNT = 200
# Speed is the byte rate over roughly this many seconds of status messages.
SPEED_WINDOW_SECONDS = 10
UNLOCK_TIMEOUT = 120
# Exits that a retry can't fix: no repository there, wrong password.
NO_RETRY_CODES = (10, 12)

_UNLOCK_IDS = itertools.count(1)
_MISSING_SOURCE = re.compile(r"^(?P<path>.+) does not exist, skipping$")
# Windows long-path prefix restic puts in front of file names.
_LONG_PATH = re.compile(r"\\\\\?\\")


class _StopWaiting(Exception):
    """Raised into a backup that is stopped while it waits for its repo."""


@dataclass
class ActiveBackup:
    run_id: int
    job_id: int
    repo_id: int
    dry_run: bool
    args: list
    # --no-scan: restic reports no totals, so there is no percent or ETA.
    no_scan: bool = False
    low_priority: bool = False
    greenlet: object = None
    process: object = None
    waiting: bool = False
    stop_requested: bool = False
    last_status: dict = None  # the latest restic status message
    speed: float = 0
    # Set while restic retries a repository it can't reach mid-backup.
    notice: str = None
    error_count: int = 0
    samples: deque = field(default_factory=lambda: deque(maxlen=32))


def _clean_message(text):
    return _LONG_PATH.sub("", tidy_text(text or "")).strip()


def _same_or_inside(inner, outer):
    try:
        return os.path.commonpath([inner, outer]) == outer
    except ValueError:  # different drives, or one is relative
        return False


def _norm(path):
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def overlap_reason(path, repo):
    """Why ``path`` can't be backed up into a local ``repo``, or None."""
    if repo is None or repo.kind != "local":
        return None
    repo_dir, source = _norm(repo.location), _norm(path)
    if _same_or_inside(repo_dir, source):
        return (
            f"The repository folder {repo.location} is inside {path}, so "
            "the backup would include its own repository. Move the "
            "repository or choose other folders."
        )
    if _same_or_inside(source, repo_dir):
        return (
            f"{path} is inside the repository folder {repo.location}. "
            "Choose folders outside the repository."
        )
    return None


def check_sources(paths, repo):
    """(guard, reason) if the backup must not start, else None.

    A dropped NFS/SMB mount leaves an empty or missing mount-point folder. A
    snapshot of that would look like a success, and retention would then use
    it to rotate out good snapshots.
    """
    for path in paths:
        overlap = overlap_reason(path, repo)
        if overlap:
            return ("source_contains_repo", overlap)
        try:
            info = os.stat(path)
        except OSError as exc:
            return (
                "source_unreachable",
                f"{path} could not be read, so nothing was backed up: "
                f"{exc.strerror or exc}.",
            )
        if stat.S_ISDIR(info.st_mode):
            try:
                with os.scandir(path) as entries:
                    first = next(entries, None)
            except OSError as exc:
                return (
                    "source_unreachable",
                    f"{path} could not be read, so nothing was backed up: "
                    f"{exc.strerror or exc}.",
                )
            if first is None:
                return (
                    "source_empty",
                    f"{path} is empty. If it's a mounted drive or share, it may "
                    "have been disconnected. A backup now would record it as "
                    "empty, so it was not started.",
                )
    return None


def preflight(paths, repo, timeout=PREFLIGHT_TIMEOUT):
    """check_sources in gevent's thread pool, so a hung network mount can't
    freeze the server; one that doesn't answer in time counts as unreachable."""
    pool = gevent.get_hub().threadpool
    try:
        return pool.spawn(check_sources, paths, repo).get(timeout=timeout)
    except gevent.Timeout:
        return (
            "source_unreachable",
            f"The folders didn't answer within {timeout} seconds, so nothing "
            "was backed up. A network mount may be down.",
        )


def failure_message(result, repo):
    """Why a backup without a summary failed, in plain words."""
    code = result.code
    if code == 12 or result.outcome == "bad_password":
        return "Wrong repository password"
    if code == 10 or result.outcome == "no_repo":
        where = repo.display_location if repo is not None else "its location"
        return f"Repository not found at {where}. It may be offline, or the mount dropped."
    if code == 11 or result.outcome == "locked":
        return "Repository is locked by another operation"
    if result.problem:
        return result.problem["message"]
    if result.outcome == "interrupted":
        return "restic was interrupted before it finished."
    message = _clean_message(result.error)
    if message:
        return message
    if result.stderr_tail:
        return _clean_message(result.stderr_tail[-1])
    return f"restic exited with code {code}."


def added_bytes(summary):
    """Bytes a backup added to the repository: ``data_added_packed`` (after
    compression), else ``data_added`` (before it) from older summaries."""
    packed = summary.get("data_added_packed")
    if isinstance(packed, (int, float)) and not isinstance(packed, bool):
        return int(packed)
    return int(summary.get("data_added") or 0)


def progress_from(status, speed, notice=None, no_scan=False):
    """A restic status message in the fields the Running page reads.

    ``stage`` is "opening" before restic's first progress report, then
    "running", then "finishing" once everything has been read: restic counts
    bytes read, not bytes sent, so with a slow upload it reaches 100% well
    before it has finished uploading and saving the snapshot.
    """
    percent = status.get("percent_done") or 0
    if no_scan:
        # restic reports 0% throughout: without the scan it has no total.
        percent = 0
    if not status:
        stage = "opening"
    elif percent >= 1:
        stage = "finishing"
    else:
        stage = "running"
    return {
        "engine": "restic",
        "stage": stage,
        "notice": notice,
        "bytes": status.get("bytes_done") or 0,
        "totalBytes": status.get("total_bytes") or 0,
        "eta": status.get("seconds_remaining"),
        "transfers": status.get("files_done") or 0,
        "totalTransfers": status.get("total_files") or 0,
        "transferring": [
            {"name": name} for name in (status.get("current_files") or [])[:10]
        ],
        # Read speed means nothing once reading is done.
        "speed": 0 if stage == "finishing" else speed,
        "errors": status.get("error_count") or 0,
        "percent": round(percent * 100, 1),
        "noScan": bool(no_scan),
    }


def empty_progress():
    return progress_from({}, 0)


def retrying_notice(problem):
    return f"{problem['message']} restic is retrying…"


class ResticRunner:
    def __init__(self, app, job_runner, gate):
        self.app = app
        self.job_runner = job_runner
        self.gate = gate
        self.active = {}  # {run_id: ActiveBackup}

    # --- what's running ---

    def is_active(self, run_id):
        return run_id in self.active

    def has_active(self):
        return bool(self.active)

    def phase(self, run_id):
        entry = self.active.get(run_id)
        return "waiting" if entry is not None and entry.waiting else None

    def progress(self, run_id):
        entry = self.active.get(run_id)
        if entry is None:
            return None
        return progress_from(
            entry.last_status or {}, entry.speed, entry.notice, no_scan=entry.no_scan
        )

    def wait(self, run_id, timeout=None):
        """Block until a backup's greenlet ends (tests, Stop)."""
        entry = self.active.get(run_id)
        if entry is not None and entry.greenlet is not None:
            entry.greenlet.join(timeout=timeout)

    def _client(self):
        return self.app.config["RESTIC_CLIENT"]

    # --- starting ---

    def build_args(self, job, repo, dry_run, limit_kib):
        client = self._client()
        if not job.snapshot_tag:
            from app.services.restic_jobs import new_snapshot_tag

            job.snapshot_tag = new_snapshot_tag()
        args = ["--host", client.host, "--tag", APP_TAG, "--tag", job.snapshot_tag]
        options = job.get_restic_options()
        if options["exclude_caches"]:
            args.append("--exclude-caches")
        if options["one_file_system"]:
            args.append("--one-file-system")
        if options["skip_if_unchanged"]:
            args.append("--skip-if-unchanged")
        if options["compression"] != "auto":
            args += ["--compression", options["compression"]]
        if repo is not None and repo.pack_size_mib:
            args += ["--pack-size", str(repo.pack_size_mib)]
        if options["read_concurrency"]:
            args += ["--read-concurrency", str(options["read_concurrency"])]
        if options["exclude_larger_than"]:
            args += ["--exclude-larger-than", options["exclude_larger_than"]]
        for name in options["exclude_if_present"]:
            args += ["--exclude-if-present", name]
        if options["exclude_cloud_files"] and os.name == "nt":
            args.append("--exclude-cloud-files")
        if options["change_detection"] == "ignore_ctime":
            args.append("--ignore-ctime")
        elif options["change_detection"] == "ignore_inode":
            args.append("--ignore-inode")
        if options["no_scan"]:
            args.append("--no-scan")
        exclude_flag = "--iexclude" if options["iexclude"] else "--exclude"
        for pattern in job.get_excludes():
            args += [exclude_flag, pattern]
        if limit_kib:
            args += ["--limit-upload", str(limit_kib)]
        if dry_run:
            args.append("--dry-run")
        args += job.get_restic_flags()
        args += ["--", *job.get_source_paths()]
        return args

    def _limit_kib(self, job, repo):
        bandwidth = self.job_runner.bandwidth
        if bandwidth is None:
            return None
        try:
            limit = bandwidth.restic_limit(job, repo)
        except Exception as exc:
            logger.warning("Could not work out the bandwidth limit: %s", exc)
            return None
        if limit is None:
            return None
        return max(1, limit.bytes_per_second // 1024)

    def dispatch(self, run, job, override=False):
        """Preflight, record the settings and start the backup in a greenlet.

        Returns True once the backup is under way. False if a safety check
        held it, or it failed before restic started (the run says why).
        """
        run.engine = "restic"
        dry_run = run.is_dry_run
        repo = job.repository
        if repo is None:
            return self._fail_at_start(
                run, "This job has no repository. Edit the job and choose one."
            )
        status = self._client().status()
        if not status["ok"]:
            return self._fail_at_start(run, f"restic isn't available: {status['detail']}")
        paths = job.get_source_paths()
        if not paths:
            return self._fail_at_start(
                run, "This job has no folders to back up. Edit the job and add one."
            )
        options = job.get_restic_options()
        refusal = compression_refusal(options["compression"], repo)
        if refusal:
            return self._fail_at_start(run, refusal)

        if not dry_run and not override:
            held = preflight(paths, repo)
            if held:
                self.job_runner._hold(run, job, *held)
                return False

        limit_kib = self._limit_kib(job, repo)
        args = self.build_args(job, repo, dry_run, limit_kib)
        client = self._client()
        argv = client.build_argv(
            SimpleNamespace(kind=repo.kind, location=None),
            ["backup"], args, retry_lock=True,
        )
        prefix_len = len(client._prefix())
        run.config_snapshot = _snapshot_json(job, repo, ["restic", *argv[prefix_len:]], limit_kib, dry_run)

        entry = ActiveBackup(
            run_id=run.id, job_id=job.id, repo_id=repo.id, dry_run=dry_run, args=args,
            no_scan=options["no_scan"], low_priority=options["low_priority"],
        )
        if self.gate.shared_blocked(repo.id):
            run.phase = "waiting"
            entry.waiting = True
        self.active[run.id] = entry
        db.session.commit()
        entry.greenlet = gevent.spawn(self._run, entry)
        logger.info("Started restic backup Run #%d of '%s'", run.id, job.name)
        return True

    def _fail_at_start(self, run, message):
        run.status = "failed"
        run.finished_at = datetime.utcnow()
        run.error_message = message
        db.session.commit()
        logger.warning("Run #%d could not start: %s", run.id, message)
        self.job_runner._emit_finished(run)
        return False

    # --- the backup greenlet ---

    def _run(self, entry):
        with self.app.app_context():
            try:
                self._execute(entry)
            except _StopWaiting:
                self._finish_stopped_early(entry)
            except GreenletExit:
                raise
            except Exception:
                logger.exception("Restic backup Run #%d crashed", entry.run_id)
                self._finish_crashed(entry)
            finally:
                self.active.pop(entry.run_id, None)
                db.session.remove()

    def _set_waiting(self, entry):
        run = db.session.get(RunHistory, entry.run_id)
        if run is not None and run.phase != "waiting":
            run.phase = "waiting"
            db.session.commit()
        entry.waiting = True

    def _execute(self, entry):
        holder = ("backup", entry.run_id)
        job = db.session.get(Job, entry.job_id)
        self.gate.acquire_shared(
            entry.repo_id,
            holder,
            label=f"Backup of {job.name if job else 'a deleted job'}",
            on_wait=lambda: self._set_waiting(entry),
        )
        entry.waiting = False
        try:
            self._backup(entry)
        finally:
            self.gate.release_shared(entry.repo_id, holder)

    def _backup(self, entry):
        run = db.session.get(RunHistory, entry.run_id)
        job = db.session.get(Job, entry.job_id)
        repo = db.session.get(Repository, entry.repo_id)
        if run.phase:
            run.phase = None
            db.session.commit()
        if entry.stop_requested:
            self._finish(entry, run, job, repo, None, None)
            return
        if repo is None:
            self._finish_failed(run, "The repository was removed from the app.", retry=False)
            return
        try:
            target = repo.target()
            refusal = self._check_compression(job, repo, target)
            if refusal:
                self._finish_failed(run, refusal, retry=False)
                return
            # Fail fast while the repository is being opened: an offline
            # server shouldn't keep a backup at 0% while restic retries for
            # a quarter of an hour. Once under way, restic's retries stand.
            process = self._client().spawn(
                target, ["backup"], entry.args, keep_output=False, retry_lock=True,
                fail_fast=OPENING, low_priority=entry.low_priority,
            )
        except (ResticNotAvailable, SecretsError) as exc:
            self._finish_failed(run, str(exc), retry=False)
            return
        entry.process = process
        if entry.stop_requested:
            process.stop()

        pending = []
        last_flush = time.monotonic()
        for message in process.messages:
            kind = message.get("message_type")
            if kind == "status":
                previous = entry.last_status or {}
                entry.speed = self._speed(entry, message)
                entry.last_status = message
                moved = (message.get("bytes_done"), message.get("files_done")) != (
                    previous.get("bytes_done"), previous.get("files_done")
                )
                if entry.notice and moved:
                    entry.notice = None
            elif kind == "error":
                entry.error_count += 1
                pending.append(self._error_entry(message))
            elif kind == "text" and message.get("stream") == "stderr":
                if message.get("problem"):
                    entry.notice = retrying_notice(message["problem"])
                missing = _MISSING_SOURCE.match(message.get("text", "").strip())
                if missing:
                    entry.error_count += 1
                    pending.append({
                        "name": missing.group("path"),
                        "error": "Folder or file does not exist, skipped",
                        "completed_at": _stamp(),
                    })
            now = time.monotonic()
            if pending and (
                len(pending) >= ERROR_FLUSH_COUNT or now - last_flush >= ERROR_FLUSH_SECONDS
            ):
                self._flush_errors(run, pending)
                pending = []
                last_flush = now
        result = process.wait()
        if pending:
            self._flush_errors(run, pending)
        self._finish(entry, run, job, repo, process, result)

    def _check_compression(self, job, repo, target):
        """Why the backup can't compress as asked, or None.

        A repository whose format version isn't known yet (added before the
        app recorded it) is asked once; restic itself would quietly store
        the data uncompressed on a version 1 repository.
        """
        if job is None:
            return None
        compression = job.get_restic_options()["compression"]
        if compression == "auto":
            return None
        if repo.format_version is None:
            from app.services.repositories import note_format_version

            result = self._client().cat_config(target, timeout=PREFLIGHT_TIMEOUT)
            if result.ok and note_format_version(repo, result):
                db.session.commit()
        return compression_refusal(compression, repo)

    @staticmethod
    def _speed(entry, status):
        now = time.monotonic()
        done = status.get("bytes_done") or 0
        entry.samples.append((now, done))
        while len(entry.samples) > 2 and now - entry.samples[0][0] > SPEED_WINDOW_SECONDS:
            entry.samples.popleft()
        first_time, first_bytes = entry.samples[0]
        if now - first_time <= 0:
            return 0
        return max(0, (done - first_bytes) / (now - first_time))

    @staticmethod
    def _error_entry(message):
        error = message.get("error")
        text = error.get("message") if isinstance(error, dict) else error
        return {
            "name": _clean_message(message.get("item")) or None,
            "error": _clean_message(str(text or "restic reported an error")),
            "completed_at": _stamp(),
        }

    @staticmethod
    def _flush_errors(run, pending):
        try:
            record_failures(run, pending)
        except Exception as exc:
            db.session.rollback()
            logger.warning("Could not store errors for Run #%d: %s", run.id, exc)

    # --- finishing ---

    def _finish(self, entry, run, job, repo, process, result):
        summary = process.summary if process is not None else None
        last = (process.last_status if process is not None else None) or {}
        errors = max(entry.error_count, last.get("error_count") or 0)
        run.finished_at = datetime.utcnow()
        run.phase = None
        if summary:
            # What the repository grew by: after compression, when restic says.
            run.bytes_transferred = added_bytes(summary)
            run.files_transferred = (summary.get("files_new") or 0) + (
                summary.get("files_changed") or 0
            )
            run.checks = summary.get("total_files_processed") or 0
        run.errors = errors

        retry = False
        if result is not None:
            snapshot = run.get_config_snapshot() or {}
            snapshot["exit_code"] = result.code
            snapshot["outcome"] = result.outcome
            if summary:
                snapshot["data_added"] = summary.get("data_added")
                snapshot["data_added_packed"] = summary.get("data_added_packed")
            run.config_snapshot = _json(snapshot)
        if entry.stop_requested:
            run.status = "stopped"
        elif summary and result.outcome in ("ok", "partial"):
            run.status = "completed"
            # A dry run reports the id the snapshot would have had.
            if not entry.dry_run and not summary.get("dry_run"):
                run.snapshot_id = summary.get("snapshot_id")
            if result.outcome == "partial":
                run.errors = errors = max(errors, 1)
                what = "Checked" if entry.dry_run else "Backed up"
                run.error_message = (
                    f"{what}, but {errors:,} file{'' if errors == 1 else 's'} "
                    "couldn't be read."
                )
        else:
            run.status = "failed"
            run.error_message = failure_message(result, repo)
            retry = result.code not in NO_RETRY_CODES
        if repo is not None and result is not None and not entry.stop_requested:
            note_repo_status(repo, result, run.status == "completed")
        db.session.commit()
        logger.info(
            "Restic Run #%d finished: %s (exit %s)",
            run.id, run.status, result.code if result else None,
        )
        if run.status == "stopped" and repo is not None and process is not None:
            # A killed restic leaves its lock behind. It is stale (dead PID on
            # this host), so a plain unlock removes it without touching others.
            self.unlock(repo, reason="stopped")
        if run.status == "completed" and not entry.dry_run:
            snapshots = self.app.config.get("SNAPSHOTS")
            if snapshots is not None:
                snapshots.invalidate(entry.repo_id)
        self._after_finish(run, job, retry)
        if run.status == "completed" and not entry.dry_run:
            # Retention: queued now, it starts once this backup lets go of
            # the repository (and any other backup on it has finished).
            self._forget_after(run.id)

    def _forget_after(self, run_id):
        maintenance = self.app.config.get("MAINTENANCE")
        if maintenance is None:
            return
        try:
            maintenance.forget_after_backup(run_id)
        except Exception:
            db.session.rollback()
            logger.exception("Could not queue forget after Run #%d", run_id)

    def _after_finish(self, run, job, retry):
        will_retry = False
        if (
            retry
            and run.status == "failed"
            and not run.is_dry_run
            and job is not None
            and job.auto_resume
            and (run.retry_count or 0) < (job.max_retries or 0)
            and run.id not in self.job_runner._pending_retries
        ):
            self.job_runner._schedule_retry(run, job.retry_delay_seconds or 0)
            will_retry = True
        self.job_runner._emit_finished(run, will_retry=will_retry)

    def _finish_failed(self, run, message, retry=True):
        run.status = "failed"
        run.phase = None
        run.finished_at = datetime.utcnow()
        run.error_message = message
        db.session.commit()
        self._after_finish(run, db.session.get(Job, run.job_id), retry)

    def _finish_stopped_early(self, entry):
        """Stopped while it waited for maintenance: restic never started."""
        db.session.rollback()
        run = db.session.get(RunHistory, entry.run_id)
        if run is None or run.status != "running":
            return
        run.status = "stopped"
        run.phase = None
        run.finished_at = datetime.utcnow()
        db.session.commit()
        self.job_runner._emit_finished(run)

    def _finish_crashed(self, entry):
        try:
            db.session.rollback()
            run = db.session.get(RunHistory, entry.run_id)
            if run is not None and run.status == "running":
                self._finish_failed(
                    run, "The backup stopped unexpectedly. See the app log.", retry=False
                )
        except Exception:
            logger.exception("Could not record the end of Run #%d", entry.run_id)

    # --- stopping ---

    def stop(self, run, wait=STOP_WAIT_SECONDS):
        """Stop a backup: end restic (and anything it started), then let the
        greenlet record the run as stopped and clear restic's lock."""
        entry = self.active.get(run.id)
        if entry is None:
            # Not running here (lost track of it): just record the stop.
            run.status = "stopped"
            run.phase = None
            run.finished_at = run.finished_at or datetime.utcnow()
            db.session.commit()
            self.job_runner._emit_finished(run)
            return
        entry.stop_requested = True
        if entry.process is not None:
            entry.process.stop()
        elif entry.waiting and entry.greenlet is not None:
            entry.greenlet.kill(_StopWaiting, block=False)
        if wait and entry.greenlet is not None:
            entry.greenlet.join(timeout=wait)
        db.session.expire(run)

    # --- recovery ---

    def unlock(self, repo, reason=None):
        """Clear stale locks on ``repo`` in the background, recorded as a task.

        Takes the repository's exclusive gate like other maintenance, so it
        never runs beside a backup the app is running.
        """
        repo_id = repo.id

        def _unlock():
            from app.services.maintenance import MAX_WAIT_SECONDS

            holder = ("unlock", next(_UNLOCK_IDS))
            acquired = self.gate.acquire_exclusive(
                repo_id, holder, label="Clearing stale locks", timeout=MAX_WAIT_SECONDS
            )
            if not acquired:
                logger.warning("Gave up waiting to unlock repository %d", repo_id)
                return
            try:
                _unlock_now()
            finally:
                self.gate.release_exclusive(repo_id, holder)

        def _unlock_now():
            with self.app.app_context():
                try:
                    repo_row = db.session.get(Repository, repo_id)
                    if repo_row is None:
                        return
                    started = datetime.utcnow()
                    try:
                        result = self._client().unlock(repo_row.target(), timeout=UNLOCK_TIMEOUT)
                    except (ResticNotAvailable, SecretsError) as exc:
                        logger.warning("Could not unlock repository %d: %s", repo_id, exc)
                        return
                    db.session.add(RepoTask(
                        repository_id=repo_id,
                        kind="unlock",
                        status="completed" if result.ok else "failed",
                        started_at=started,
                        finished_at=datetime.utcnow(),
                        summary_json=_json({"outcome": result.outcome, "code": result.code, "reason": reason}),
                        error_message=None if result.ok else failure_message(result, repo_row),
                    ))
                    db.session.commit()
                except Exception:
                    logger.exception("Unlocking repository %d failed", repo_id)
                finally:
                    db.session.remove()

        return gevent.spawn(_unlock)

    def reap_orphans(self):
        """Fail restic runs still marked running that nothing here is running.

        A safety net: the backup greenlet records its own end, and startup
        recovery handles a restart. Without it, a run whose end was never
        recorded would block its job from starting again.
        """
        orphans = RunHistory.query.filter_by(status="running", engine="restic").all()
        for run in orphans:
            if run.id in self.active:
                continue
            db.session.refresh(run)
            if run.status != "running" or run.id in self.active:
                continue
            logger.warning("Restic Run #%d is no longer running; marking it failed", run.id)
            run.status = "failed"
            run.phase = None
            run.finished_at = datetime.utcnow()
            run.error_message = "Lost track of this backup."
            db.session.commit()
            self.job_runner._emit_finished(run)


def note_repo_status(repo, result, completed):
    """What a backup learned about its repository, for the repo's status.

    A completed backup proves it opens (a failed check still stands); a
    wrong password or an unreachable repository is shown on the repo's page
    until a later backup or test succeeds. Other failures say nothing about
    the repository.
    """
    from app.services import repositories as repo_service

    if completed:
        if repo.status != "check_failed":
            repo.status, repo.status_detail = "ok", None
    elif result.code in (10, 12) or result.outcome in ("bad_password", "no_repo", "unreachable"):
        repo_service.apply_test_result(repo, result)
    elif result.problem is not None:
        repo_service.apply_test_result(repo, result)


def _stamp():
    return datetime.utcnow().isoformat(timespec="microseconds") + "Z"


def _json(value):
    import json

    return json.dumps(value)


def _snapshot_json(job, repo, argv, limit_kib, dry_run):
    """What the run used, for its History page. No secrets: the repository
    location and password only ever go through restic's environment."""
    options = job.get_restic_options()
    return _json({
        "engine": "restic",
        "repository": {"id": repo.id, "name": repo.name},
        "paths": job.get_source_paths(),
        "excludes": job.get_excludes(),
        "argv": argv,
        "retention": job.get_retention(),
        "limit_upload_kib": limit_kib,
        "dry_run": dry_run,
        "options": options,
        "pack_size_mib": repo.pack_size_mib,
        "format_version": repo.format_version,
        "settings": describe_settings(options, repo),
    })
