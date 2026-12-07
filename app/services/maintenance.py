"""Retention and repository maintenance: forget, prune and check.

- **forget** runs after each successful backup, scoped to that job's own
  snapshot tag, so it can never touch another job's snapshots.
- **prune** and **check** (plus a rotating read-data check) run from a
  15-minute tick, each when its interval has passed since it last ran. A
  sleeping PC catches up once when it wakes.

Every task is a ``RepoTask`` row and takes the repository's exclusive gate
(``RepoGate``): it waits for running backups to finish, and new backups wait
for it. A task that waited six hours gives up as ``skipped``; the next tick
tries again. Tasks run in greenlets, never on a request.

While a repository's last check found errors, nothing is deleted from it:
forget and prune are paused (old snapshots may be the only intact copies)
until a check passes.
"""

import json
import logging
import re
from datetime import datetime, timedelta

import gevent

from app.extensions import db
from app.models import Job, RepoTask, Repository, RunHistory
from app.services.restic_client import ResticNotAvailable
from app.services.secrets_store import SecretsError

logger = logging.getLogger(__name__)

TICK_MINUTES = 15
# How long a task waits for backups on its repository before it gives up.
MAX_WAIT_SECONDS = 6 * 3600
# A scheduled task that failed to run isn't tried again for this long.
RETRY_FAILED_AFTER = timedelta(hours=6)
# The read-data check reads one twelfth of the data each time.
READ_DATA_PARTS = 12
# Check errors kept for the repository page.
MAX_CHECK_ERRORS = 200
# Repository statuses that mean it can't be opened right now.
UNUSABLE = {
    "bad_password": "Skipped: the saved password doesn't open this repository. Will try again later.",
    "unreachable": "Skipped: the repository can't be reached. Will try again later.",
}
PAUSED_FOR_CHECK = (
    "Paused: the last check found errors. Old snapshots are kept until a check passes."
)
APPEND_ONLY_FORGET = (
    "The server is append-only, so old snapshots are removed on the server, not by this app."
)
REFUSED_DELETE = (
    "The server refused to delete data. If it runs in append-only mode, "
    "tick “Append-only server” on this repository."
)
TROUBLESHOOTING_URL = "https://restic.readthedocs.io/en/stable/077_troubleshooting.html"

# Task keys: what runs. A read-data check is stored as kind "check".
KEYS = ("forget", "prune", "check", "read_data", "forget_job")
LABELS = {
    "forget": "Remove old snapshots",
    # Every snapshot of a deleted job, when the user asked for that.
    "forget_job": "Delete a job's snapshots",
    "prune": "Prune",
    "check": "Check",
    "read_data": "Read-data check",
}
# Gate priority: a forget goes ahead of a waiting prune, so the prune frees
# the space of what the forget just removed.
PRIORITY = {"prune": -1}

RETENTION_FLAGS = {
    "keep_last": "--keep-last",
    "keep_hourly": "--keep-hourly",
    "keep_daily": "--keep-daily",
    "keep_weekly": "--keep-weekly",
    "keep_monthly": "--keep-monthly",
    "keep_yearly": "--keep-yearly",
}

# restic's --max-unused: a percentage, "unlimited", or a size like 5G.
_MAX_UNUSED = re.compile(
    r"^(?:(?:100|\d{1,2})(?:\.\d+)?%|unlimited|\d+(?:\.\d+)?\s*[KMGT]?(?:i?B)?)$",
    re.IGNORECASE,
)
MAX_INTERVAL_DAYS = 3650

# A delete the server refused: rest-server --append-only answers 403.
_REFUSED = re.compile(r"\b40[13]\b|forbidden|append[- ]only", re.IGNORECASE)
_DELETING = re.compile(r"\b(remove|delete|unable to remove)", re.IGNORECASE)


class MaintenanceFormError(ValueError):
    pass


def _now():
    return datetime.utcnow()


def _json(value):
    return json.dumps(value)


def shorten(text, limit):
    """``text`` cut to at most ``limit`` characters at a word boundary."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:") + "…"


def refused_delete(result):
    """True if restic failed because the server wouldn't delete files."""
    lines = list(result.stderr_tail or []) + [result.error or ""]
    return any(_REFUSED.search(line) and _DELETING.search(line) for line in lines)


def deletion_failure(result, repo):
    """Why a forget or prune failed, in plain words."""
    from app.services.restic_runner import failure_message

    if refused_delete(result):
        return REFUSED_DELETE
    return failure_message(result, repo)


# --- forget ---


def forget_args(job):
    """``restic forget`` arguments for ``job``'s own snapshots, or None.

    None when there is nothing to do: the job keeps every snapshot. Scoped by
    the job's tag only, never by host: the tag is random and unique to the
    job, and a renamed PC must not orphan older snapshots from retention.
    """
    tag = (job.snapshot_tag or "").strip()
    if not tag:
        # Without a tag filter forget would apply to every snapshot.
        return None
    keep = []
    for name, flag in RETENTION_FLAGS.items():
        value = getattr(job, name, None)
        if value:
            keep += [flag, str(int(value))]
    within = getattr(job, "keep_within_days", None)
    if within:
        keep += ["--keep-within", f"{int(within)}d"]
    if not keep:
        return None
    return ["--tag", tag, "--group-by", "", *keep]


# What a job's snapshot tag looks like (restic_jobs.new_snapshot_tag). A
# forget of everything is only ever run with a tag like this, never empty.
_JOB_TAG = re.compile(r"^rcgui-[A-Za-z0-9]{4,32}$")


def forget_job_args(tag):
    """``restic forget`` arguments that remove every snapshot with ``tag``,
    or None if ``tag`` isn't a job's own tag (an empty filter would remove
    every snapshot in the repository)."""
    tag = (tag or "").strip()
    if not _JOB_TAG.match(tag):
        return None
    return ["--tag", tag, "--unsafe-allow-remove-all"]


def delete_snapshots_refusal(repo):
    """Why a deleted job's snapshots can't be removed from ``repo``, or None."""
    if repo.append_only:
        return (
            "The repository is append-only, so the server refuses deletes. "
            "Remove the snapshots on the server instead."
        )
    if repo.status == "check_failed":
        return (
            "The repository's last check found errors, so nothing is deleted from "
            "it until a check passes: older snapshots may be the only intact copies."
        )
    return None


def forget_summary(data):
    """{"kept", "removed"} from ``forget --json`` (a list of groups)."""
    kept = removed = 0
    removed_ids = []
    if isinstance(data, list):
        for group in data:
            if not isinstance(group, dict):
                continue
            kept += len(group.get("keep") or [])
            gone = group.get("remove") or []
            removed += len(gone)
            removed_ids += [
                s.get("short_id") or (s.get("id") or "")[:8]
                for s in gone
                if isinstance(s, dict)
            ]
    return {"kept": kept, "removed": removed, "removed_ids": removed_ids[:50]}


# --- prune ---


def prune_summary(messages):
    """What ``prune --json`` freed, from its summary line (if any)."""
    summary = next(
        (m for m in reversed(messages or []) if m.get("message_type") == "summary"),
        None,
    )
    if not summary:
        return {}
    size = summary.get("bytes") if isinstance(summary.get("bytes"), dict) else {}
    packs = summary.get("packfiles") if isinstance(summary.get("packfiles"), dict) else {}
    freed = size.get("remove_total")
    if freed is None:
        freed = (size.get("remove") or 0) + (size.get("repack_remove") or 0)
    return {
        "freed_bytes": freed or 0,
        "remaining_bytes": size.get("remaining"),
        "unused_bytes": size.get("remaining_unused"),
        "packs_removed": packs.get("remove_total", packs.get("remove")),
    }


# --- check ---

_BOILERPLATE = (
    "the repository is damaged",
    "the repository contains damaged pack files",
    "damaged pack files can be caused",
    "restic repair ",
)


def check_errors(texts, limit=MAX_CHECK_ERRORS):
    """The useful lines of ``check``'s error messages, without the advice."""
    lines = []
    for text in texts:
        for line in (text or "").splitlines():
            line = " ".join(line.split())
            if not line or line.lower().startswith(_BOILERPLATE):
                continue
            if lines and lines[-1].endswith(":"):
                lines[-1] = f"{lines[-1]} {line}"
            else:
                lines.append(line)
    return lines[:limit]


def check_ran(result):
    """True if ``check`` got as far as checking.

    restic prints a summary with ``num_errors: 1`` even when it couldn't
    open the repository (exit 12 wrong password, 10 no repository), so the
    exit code decides: 0 is a clean check, and 1 counts as damage only with
    restic's own "repository contains errors" and no connection problem.
    """
    if result.code == 0:
        return True
    return (
        result.code == 1
        and result.problem is None
        and "contains errors" in (result.error or "").lower()
    )


# --- schedule ---


def _interval(days):
    return timedelta(days=days) if days and days > 0 else None


def blocked_reason(repo, key):
    """Why ``key`` can't run on ``repo`` right now, or None."""
    if repo.status in UNUSABLE:
        return UNUSABLE[repo.status]
    if key in ("prune", "forget") and repo.status == "check_failed":
        return PAUSED_FOR_CHECK
    return None


def schedule(repo, now=None, backed_up_at=None):
    """Each maintenance kind's interval, last run and next due time.

    Prune and the read-data check count from the repository's creation;
    the first structural check is due once a backup has been made.
    """
    now = now or _now()
    rows = []
    for key, every, last in (
        ("prune", repo.prune_every_days, repo.last_prune_at),
        ("check", repo.check_every_days, repo.last_check_at),
        ("read_data", repo.check_read_data_every_days, repo.last_read_data_at),
    ):
        interval = _interval(every)
        on_server = key == "prune" and repo.append_only
        next_at = None
        waiting_for_backup = False
        if interval and not on_server:
            if last is not None:
                next_at = last + interval
            elif key == "check":
                if backed_up_at is not None:
                    next_at = backed_up_at
                else:
                    waiting_for_backup = True
            else:
                next_at = (repo.created_at or now) + interval
        rows.append({
            "key": key,
            "label": LABELS[key],
            "every_days": every or 0,
            "off": interval is None,
            "on_server": on_server,
            "last_at": last,
            "next_at": next_at,
            "due": next_at is not None and next_at <= now,
            "waiting_for_backup": waiting_for_backup,
            "blocked": blocked_reason(repo, key) if interval and not on_server else None,
        })
    return rows


def due_keys(repo, now, backed_up_at=None):
    """The maintenance kinds due on ``repo`` now, by interval."""
    due = {row["key"] for row in schedule(repo, now, backed_up_at) if row["due"]}
    # A read-data check is also a structural check.
    if "read_data" in due:
        due.discard("check")
    return [key for key in ("prune", "read_data", "check") if key in due]


def parse_settings(form):
    """Maintenance intervals from the repository page's form."""
    values = {}
    for name, label in (
        ("prune_every_days", "Prune every"),
        ("check_every_days", "Check every"),
        ("check_read_data_every_days", "Read-data check every"),
    ):
        text = (form.get(name) or "").strip() or "0"
        try:
            number = int(text)
        except ValueError:
            raise MaintenanceFormError(f"{label}: enter a whole number of days (0 turns it off).") from None
        if number < 0 or number > MAX_INTERVAL_DAYS:
            raise MaintenanceFormError(
                f"{label}: enter between 0 and {MAX_INTERVAL_DAYS} days (0 turns it off)."
            )
        values[name] = number
    max_unused = (form.get("prune_max_unused") or "").strip() or "10%"
    if not _MAX_UNUSED.match(max_unused):
        raise MaintenanceFormError(
            "Unused space to allow: enter a percentage such as 10%, a size such as 5G, or unlimited."
        )
    values["prune_max_unused"] = max_unused.replace(" ", "")
    return values


# --- describing tasks for pages ---


def _bytes(value):
    value = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} PB"


def task_key(task):
    summary = task.get_summary() or {}
    if task.kind == "check" and isinstance(summary, dict) and summary.get("read_data"):
        return "read_data"
    if task.kind == "forget" and isinstance(summary, dict) and summary.get("all"):
        return "forget_job"
    return task.kind


def describe_task(task):
    """A short line about what a finished task did."""
    summary = task.get_summary() or {}
    if not isinstance(summary, dict):
        return ""
    kind = task_key(task)
    if task.status in ("waiting", "running", "skipped", "failed"):
        if kind == "read_data" and summary.get("subset"):
            return f"Part {summary['subset']}"
        return ""
    if kind == "forget_job":
        removed = summary.get("removed", 0)
        return f"Deleted {removed:,} snapshot{'' if removed == 1 else 's'}"
    if kind == "forget":
        kept, removed = summary.get("kept", 0), summary.get("removed", 0)
        return (
            f"Kept {kept:,} snapshot{'' if kept == 1 else 's'}, "
            f"removed {removed:,}"
        )
    if kind == "prune":
        freed = summary.get("freed_bytes")
        if freed is None:
            return ""
        return f"Freed {_bytes(freed)}" if freed else "Nothing to free"
    if kind in ("check", "read_data"):
        part = f"Part {summary['subset']}: " if summary.get("subset") else ""
        errors = summary.get("num_errors") or 0
        if errors:
            return f"{part}{errors:,} error{'' if errors == 1 else 's'}"
        return f"{part}No errors"
    if kind == "unlock":
        return {
            "stopped": "After a stopped backup",
            "restart": "After a restart",
            "stopped_restore": "After a stopped restore",
            "stopped_download": "After a cancelled download",
        }.get(summary.get("reason"), "")
    return ""


def forget_result(task):
    """{"level", "text"} for showing a forget's outcome beside a backup."""
    if task is None:
        return None
    if task.status == "completed":
        return {"level": "success", "text": describe_task(task)}
    if task.status in ("waiting", "running"):
        return {"level": "info", "text": "Removing old snapshots…" if task.status == "running"
                else "Waiting to remove old snapshots"}
    if task.status == "skipped":
        return {"level": "secondary", "text": task.error_message or "Skipped"}
    return {"level": "warning", "text": "Couldn't remove old snapshots: "
            + (task.error_message or "see the repository page")}


def latest_forget(job_id):
    return (
        RepoTask.query.filter_by(kind="forget", job_id=job_id)
        .order_by(RepoTask.id.desc())
        .first()
    )


def forget_for_run(run):
    """The forget that followed ``run``, or the job's standing skip reason
    (append-only, paused) when no forget was queued for it."""
    task = (
        RepoTask.query.filter_by(kind="forget", run_id=run.id)
        .order_by(RepoTask.id.desc())
        .first()
    )
    if task is None and run.status == "completed" and not run.is_dry_run:
        latest = latest_forget(run.job_id)
        if latest is not None and latest.status == "skipped":
            task = latest
    return task


def task_label(task, job_names=None):
    key = task_key(task)
    if key == "forget_job":
        name = (task.get_summary() or {}).get("job_name")
        return f"Delete snapshots of {name}" if name else LABELS["forget_job"]
    if key == "forget":
        name = (job_names or {}).get(task.job_id)
        return f"Remove old snapshots ({name})" if name else "Remove old snapshots"
    return {
        "init": "Created",
        "test": "Connection test",
        "unlock": "Clear stale locks",
    }.get(key, LABELS.get(key, key))


def last_check_errors(repo):
    """The error lines of the repository's latest failed check."""
    task = (
        RepoTask.query.filter_by(repository_id=repo.id, kind="check", status="failed")
        .order_by(RepoTask.id.desc())
        .first()
    )
    summary = (task.get_summary() or {}) if task is not None else {}
    if not summary.get("errors_found"):
        return []
    return summary.get("errors") or []


# --- running ---


class Maintenance:
    """Queues and runs maintenance tasks, one exclusive task per repository."""

    def __init__(self, app, gate):
        self.app = app
        self.gate = gate
        # {task id: {"repo_id", "key", "greenlet", "running"}}
        self.tasks = {}

    def _client(self):
        return self.app.config["RESTIC_CLIENT"]

    # --- what's queued ---

    def queued(self, repo_id):
        """Keys of tasks waiting or running on a repository."""
        return {t["key"] for t in self.tasks.values() if t["repo_id"] == repo_id}

    def busy(self):
        """True while a task is running (not just waiting)."""
        return any(t["running"] for t in self.tasks.values())

    def wait_idle(self, timeout=None):
        """Wait for every queued task to end (tests)."""
        greenlets = [t["greenlet"] for t in list(self.tasks.values()) if t["greenlet"]]
        gevent.joinall(greenlets, timeout=timeout)
        return not self.tasks

    def waiting_reason(self, repo_id):
        holders = self.gate.holders(repo_id)
        if holders["shared"]:
            if any(label.startswith(("Restore", "Download")) for label in holders["shared"]):
                return "Waiting for running backups, restores or downloads to finish"
            return "Waiting for running backups to finish"
        if holders["exclusive"]:
            return f"Waiting for “{holders['exclusive']}” to finish"
        return "Waiting its turn"

    # --- starting ---

    def forget_after_backup(self, run_id):
        """Queue the job's forget after a backup that made a snapshot.

        Nothing runs for a dry run or a job that keeps every snapshot. For an
        append-only repository, or one whose last check found errors, a
        skipped row says why (once per job, not after every backup).
        """
        run = db.session.get(RunHistory, run_id)
        if run is None or run.status != "completed" or run.is_dry_run:
            return None
        job = db.session.get(Job, run.job_id)
        repo = job.repository if job is not None else None
        if repo is None or forget_args(job) is None:
            return None
        if repo.append_only:
            self._record_skip(repo, "forget", APPEND_ONLY_FORGET, job_id=job.id, run_id=run.id)
            return None
        if repo.status == "check_failed":
            self._record_skip(repo, "forget", PAUSED_FOR_CHECK, job_id=job.id, run_id=run.id)
            return None
        return self._queue(repo, "forget", job_id=job.id, run_id=run.id)

    def forget_deleted_job(self, job):
        """Queue the removal of every snapshot of ``job``, which is being
        deleted. Returns the RepoTask; raises ValueError with the reason when
        it can't run (append-only, failed check, no usable tag)."""
        repo = job.repository
        if repo is None:
            raise ValueError("The job has no repository.")
        refusal = delete_snapshots_refusal(repo)
        if refusal:
            raise ValueError(refusal)
        if forget_job_args(job.snapshot_tag) is None:
            raise ValueError("This job has no snapshot tag, so its snapshots can't be told apart.")
        return self._queue(
            repo, "forget_job", job_id=job.id,
            extra={"all": True, "tag": job.snapshot_tag, "job_name": job.name},
        )

    def start(self, repo_id, key, manual=False):
        """Queue prune, check or read_data on a repository. Returns the
        RepoTask, or None if one of that kind is already queued."""
        repo = db.session.get(Repository, repo_id)
        if repo is None or key not in ("prune", "check", "read_data"):
            return None
        if key == "prune" and repo.append_only:
            return None
        if key in self.queued(repo_id):
            return None
        return self._queue(repo, key, manual=manual)

    def _queue(self, repo, key, job_id=None, run_id=None, manual=False, extra=None):
        summary = {"manual": manual} if manual else {}
        summary.update(extra or {})
        if key == "read_data":
            summary.update(read_data=True, subset=f"{_cursor(repo)}/{READ_DATA_PARTS}")
        task = RepoTask(
            repository_id=repo.id,
            kind=_kind(key),
            status="waiting",
            started_at=_now(),
            job_id=job_id,
            run_id=run_id,
            summary_json=_json(summary),
        )
        db.session.add(task)
        db.session.commit()
        entry = {"repo_id": repo.id, "key": key, "greenlet": None, "running": False}
        self.tasks[task.id] = entry
        entry["greenlet"] = gevent.spawn(self._run, task.id, entry)
        logger.info("Queued %s on repository %d (task %d)", key, repo.id, task.id)
        return task

    def tick(self, now=None):
        """Queue whatever maintenance is due. Returns (repo id, key) pairs.

        Does nothing while schedules are paused or restic is unusable.
        """
        from app.services.repositories import last_backups

        started = []
        with self.app.app_context():
            scheduler = self.app.config.get("SCHEDULER_SERVICE")
            if scheduler is not None and scheduler.paused:
                return started
            if not self._client().status()["ok"]:
                return started
            now = now or _now()
            backed_up = last_backups()
            for repo in Repository.query.order_by(Repository.id).all():
                for key in due_keys(repo, now, backed_up.get(repo.id)):
                    if key in self.queued(repo.id):
                        continue
                    if self._failed_recently(repo.id, key, now):
                        continue
                    reason = blocked_reason(repo, key)
                    if reason:
                        self._record_skip(repo, key, reason)
                        continue
                    if self.start(repo.id, key) is not None:
                        started.append((repo.id, key))
        return started

    def _recent(self, repo_id, key, statuses, limit=20, job_id=None):
        kind = _kind(key)
        query = RepoTask.query.filter_by(repository_id=repo_id, kind=kind).filter(
            RepoTask.status.in_(statuses)
        )
        if job_id is not None:
            query = query.filter(RepoTask.job_id == job_id)
        rows = query.order_by(RepoTask.id.desc()).limit(limit).all()
        return [row for row in rows if task_key(row) == key]

    def _failed_recently(self, repo_id, key, now):
        rows = self._recent(repo_id, key, ("completed", "failed"))
        last = rows[0] if rows else None
        return (
            last is not None
            and last.status == "failed"
            and not (last.get_summary() or {}).get("errors_found")
            and (last.finished_at or last.started_at) > now - RETRY_FAILED_AFTER
        )

    def _record_skip(self, repo, key, reason, job_id=None, run_id=None):
        """A skipped row, unless the latest task of this kind (for this job,
        for forget) already says the same."""
        rows = self._recent(
            repo.id, key, ("completed", "failed", "skipped"), limit=5, job_id=job_id
        )
        if rows and rows[0].status == "skipped" and rows[0].error_message == reason:
            return
        now = _now()
        summary = {"read_data": True} if key == "read_data" else {}
        db.session.add(RepoTask(
            repository_id=repo.id,
            kind=_kind(key),
            status="skipped",
            started_at=now,
            finished_at=now,
            job_id=job_id,
            run_id=run_id,
            summary_json=_json(summary),
            error_message=reason,
        ))
        db.session.commit()

    # --- the task greenlet ---

    def _run(self, task_id, entry):
        with self.app.app_context():
            try:
                self._execute(task_id, entry)
            except Exception:
                logger.exception("Repository task %d crashed", task_id)
                db.session.rollback()
                task = db.session.get(RepoTask, task_id)
                if task is not None and task.status in ("waiting", "running"):
                    self._end(task, "failed", error="The task stopped unexpectedly. See the app log.")
            finally:
                self.tasks.pop(task_id, None)
                db.session.remove()

    def _execute(self, task_id, entry):
        task = db.session.get(RepoTask, task_id)
        repo_id = task.repository_id
        holder = ("maintenance", task_id)
        key = entry["key"]
        acquired = self.gate.acquire_exclusive(
            repo_id, holder, label=LABELS[key], timeout=MAX_WAIT_SECONDS,
            priority=PRIORITY.get(key, 0),
        )
        if not acquired:
            db.session.expire_all()
            task = db.session.get(RepoTask, task_id)
            hours = round(MAX_WAIT_SECONDS / 3600)
            self._end(
                task, "skipped",
                error=f"Waited {hours} hours for backups on this repository to finish. Will try again later.",
            )
            return
        try:
            entry["running"] = True
            db.session.expire_all()
            task = db.session.get(RepoTask, task_id)
            repo = db.session.get(Repository, repo_id)
            if task is None or repo is None:
                return
            # The repository may have changed while this waited.
            if key == "forget_job":
                reason = delete_snapshots_refusal(repo)
                if reason:
                    self._end(task, "failed", error=reason)
                    return
            if key in ("forget", "prune"):
                reason = (
                    APPEND_ONLY_FORGET if repo.append_only and key == "forget"
                    else "Append-only: prune runs on the server." if repo.append_only
                    else PAUSED_FOR_CHECK if repo.status == "check_failed"
                    else None
                )
                if reason:
                    self._end(task, "skipped", error=reason)
                    return
            task.status = "running"
            task.started_at = _now()
            db.session.commit()
            try:
                target = repo.target()
                {
                    "forget": self._forget,
                    "forget_job": self._forget_job,
                    "prune": self._prune,
                    "check": self._check,
                    "read_data": self._check,
                }[key](task, repo, target)
            except (ResticNotAvailable, SecretsError) as exc:
                self._end(task, "failed", error=str(exc))
        finally:
            entry["running"] = False
            self.gate.release_exclusive(repo_id, holder)
            if key in ("forget", "forget_job", "prune"):
                self._snapshots_changed(repo_id)

    def _end(self, task, status, error=None, summary=None):
        task.status = status
        task.finished_at = _now()
        task.error_message = error
        if summary:
            merged = task.get_summary() or {}
            merged.update(summary)
            task.summary_json = _json(merged)
        db.session.commit()

    def _previous(self, task, key):
        """The task of the same kind (and job, for forget) before this one."""
        query = RepoTask.query.filter(
            RepoTask.repository_id == task.repository_id,
            RepoTask.kind == task.kind,
            RepoTask.id < task.id,
            RepoTask.status.in_(("completed", "failed")),
        )
        if key in ("forget", "forget_job"):
            query = query.filter(RepoTask.job_id == task.job_id)
        for row in query.order_by(RepoTask.id.desc()).limit(20):
            if task_key(row) == key:
                return row
        return None

    def _snapshots_changed(self, repo_id):
        snapshots = self.app.config.get("SNAPSHOTS")
        if snapshots is not None:
            snapshots.invalidate(repo_id)

    def _emit(self, event, **data):
        events = self.app.config.get("EVENTS")
        if events is not None:
            events.emit(event, **data)

    def _failed(self, task, repo, key, message, result=None, summary=None, job=None, notify=True):
        """Record a failed task, update the repo's status, and notify once."""
        from app.services.restic_runner import note_repo_status

        if result is not None and not refused_delete(result):
            note_repo_status(repo, result, False)
        self._end(task, "failed", error=message, summary=summary)
        if not notify:
            return
        previous = self._previous(task, key)
        if previous is not None and previous.status == "failed":
            return  # already told
        self._emit(
            "repo_maintenance_failed",
            repo_id=repo.id,
            repo_name=repo.name,
            task=key,
            job_id=job.id if job is not None else task.job_id,
            job_name=job.name if job is not None else (task.get_summary() or {}).get("job_name"),
            detail=message,
        )

    @staticmethod
    def _completed(repo, result):
        from app.services.restic_runner import note_repo_status

        note_repo_status(repo, result, True)

    def _forget(self, task, repo, target):
        job = db.session.get(Job, task.job_id) if task.job_id else None
        if job is None:
            self._end(task, "skipped", error="The job was deleted.")
            return
        args = forget_args(job)
        if args is None:
            self._end(task, "skipped", error="Nothing to remove: the job keeps every snapshot.")
            return
        result = self._client().run(target, ["forget"], args, retry_lock=True)
        if result.outcome == "ok":
            self._completed(repo, result)
            self._end(task, "completed", summary=forget_summary(result.data))
            return
        if refused_delete(result):
            message = REFUSED_DELETE
        elif result.outcome == "partial":
            message = "Some old snapshots couldn't be removed."
            detail = deletion_failure(result, repo)
            if detail and not detail.startswith("restic exited"):
                message = f"Some old snapshots couldn't be removed: {detail}"
        else:
            message = deletion_failure(result, repo)
        self._failed(task, repo, "forget", message, result=result, job=job)

    def _forget_job(self, task, repo, target):
        summary = task.get_summary() or {}
        args = forget_job_args(summary.get("tag"))
        if args is None:
            self._end(task, "failed", error="No usable snapshot tag; nothing was deleted.")
            return
        result = self._client().run(target, ["forget"], args, retry_lock=True)
        if result.outcome == "ok":
            self._completed(repo, result)
            removed = forget_summary(result.data)
            self._end(task, "completed", summary={
                "removed": removed["removed"], "removed_ids": removed["removed_ids"],
            })
            return
        message = deletion_failure(result, repo)
        self._failed(task, repo, "forget_job", message, result=result)

    def _prune(self, task, repo, target):
        max_unused = repo.prune_max_unused or "10%"
        args = ["--max-unused", max_unused]
        if repo.pack_size_mib:
            # Repacked data goes into packs of the repository's chosen size.
            args += ["--pack-size", str(repo.pack_size_mib)]
        result = self._client().run(target, ["prune"], args, retry_lock=True)
        summary = prune_summary(result.messages)
        summary["max_unused"] = max_unused
        if result.ok:
            repo.last_prune_at = _now()
            self._completed(repo, result)
            self._end(task, "completed", summary=summary)
            return
        self._failed(
            task, repo, "prune", deletion_failure(result, repo), result=result, summary=summary
        )

    def _check(self, task, repo, target):
        from app.services.restic_runner import failure_message

        key = task_key(task)
        read_data = key == "read_data"
        args = []
        subset = None
        if read_data:
            subset = f"{_cursor(repo)}/{READ_DATA_PARTS}"
            args = ["--read-data-subset", subset]
        process = self._client().spawn(target, ["check"], args, retry_lock=True)
        errors = []
        for message in process.messages:
            if message.get("message_type") == "error" and message.get("stream") == "stderr":
                text = message.get("message")
                if text is None and isinstance(message.get("error"), dict):
                    text = message["error"].get("message")
                errors.append(str(text or ""))
        result = process.wait()
        found = process.summary or {}

        if not check_ran(result):
            # It couldn't open or lock the repository: nothing was checked,
            # so the schedule stands and it is tried again later.
            # The repository's status (wrong password, unreachable) says why;
            # backups to it fail and notify on their own.
            self._failed(task, repo, key, failure_message(result, repo), result=result,
                         summary={"read_data": read_data, "subset": subset}, notify=False)
            return

        now = _now()
        lines = check_errors(errors)
        num_errors = found.get("num_errors") or 0
        if result.code != 0 and not num_errors:
            num_errors = max(1, len(lines))
        summary = {
            "read_data": read_data,
            "subset": subset,
            "num_errors": num_errors,
            "broken_packs": len(found.get("broken_packs") or []),
            "suggest_repair_index": bool(found.get("suggest_repair_index")),
            "suggest_prune": bool(found.get("suggest_prune")),
        }
        repo.last_check_at = now
        if read_data:
            repo.last_read_data_at = now
        if num_errors:
            plural = "" if num_errors == 1 else "s"
            where = f" in part {subset} of the data" if read_data else ""
            detail = f"The last check found {num_errors:,} error{plural}{where}."
            summary["errors"] = lines
            summary["errors_found"] = True
            # The cursor stays: the same part is read again next time.
            was_failed = repo.status == "check_failed"
            repo.status = "check_failed"
            repo.status_detail = detail
            self._end(task, "failed", error=detail, summary=summary)
            if not was_failed:
                self._emit("repo_check_failed", repo_id=repo.id, repo_name=repo.name, detail=detail)
            return
        if read_data:
            repo.read_data_cursor = _cursor(repo) % READ_DATA_PARTS + 1
        recovered = False
        if repo.status == "check_failed":
            if self._clears_failure(task, read_data):
                repo.status, repo.status_detail = "ok", None
                recovered = True
        else:
            self._completed(repo, result)
        self._end(task, "completed", summary=summary)
        if recovered:
            self._emit("repo_check_passed", repo_id=repo.id, repo_name=repo.name)

    def _clears_failure(self, task, read_data):
        """A passing check clears a failed one if it was at least as thorough:
        a structural check can't vouch for data a read-data check found bad."""
        if read_data:
            return True
        for row in (
            RepoTask.query.filter(
                RepoTask.repository_id == task.repository_id,
                RepoTask.kind == "check",
                RepoTask.status == "failed",
                RepoTask.id < task.id,
            )
            .order_by(RepoTask.id.desc())
            .limit(20)
        ):
            summary = row.get_summary() or {}
            if summary.get("errors_found"):
                return not summary.get("read_data")
        return True

    # --- startup ---

    def recover(self):
        """Tasks the app was waiting on or running when it stopped are failed.

        Returns the repositories whose task was running, so their stale locks
        can be cleared.
        """
        repos = {}
        for task in RepoTask.query.filter(RepoTask.status.in_(("waiting", "running"))).all():
            if task.id in self.tasks:
                continue
            if task.status == "running" and task.repository is not None:
                repos[task.repository_id] = task.repository
            task.status = "failed"
            task.finished_at = task.finished_at or _now()
            task.error_message = "Interrupted: the app stopped before this finished."
        db.session.commit()
        return list(repos.values())


def _kind(key):
    """The RepoTask kind a task key is stored as."""
    return {"read_data": "check", "forget_job": "forget"}.get(key, key)


def _cursor(repo):
    part = repo.read_data_cursor or 1
    return part if 1 <= part <= READ_DATA_PARTS else 1


def jobs_with_failed_maintenance(jobs):
    """{job id: detail} for restic jobs whose latest forget, or whose
    repository's latest prune, failed. Health shows them as warnings."""
    restic_jobs = [job for job in jobs if job.engine == "restic"]
    if not restic_jobs:
        return {}
    problems = {}
    repo_ids = {job.repository_id for job in restic_jobs if job.repository_id}
    prune_failed = {}
    for repo_id in repo_ids:
        last = (
            RepoTask.query.filter_by(repository_id=repo_id, kind="prune")
            .filter(RepoTask.status.in_(("completed", "failed")))
            .order_by(RepoTask.id.desc())
            .first()
        )
        if last is not None and last.status == "failed":
            prune_failed[repo_id] = last.error_message
    for job in restic_jobs:
        last = (
            RepoTask.query.filter_by(kind="forget", job_id=job.id)
            .filter(RepoTask.status.in_(("completed", "failed")))
            .order_by(RepoTask.id.desc())
            .first()
        )
        if last is not None and last.status == "failed":
            problems[job.id] = _problem("Couldn't remove old snapshots", last.error_message)
        elif job.repository_id in prune_failed:
            problems[job.id] = _problem(
                "Couldn't prune the repository", prune_failed[job.repository_id]
            )
    return problems


def _problem(what, reason):
    reason = shorten(reason, 160)
    if not reason:
        return f"{what}. See the repository page."
    if not reason.endswith((".", "…")):
        reason += "."
    return f"{what}: {reason} See the repository page."
