"""Backup health: is each job succeeding on time?

``evaluate_job`` and ``build_report`` are pure given explicit ``now`` (naive
UTC, like every DB datetime), the display timezone and the grace period.
``load_runs`` fetches only the runs the rules need, and
``evaluate_and_record`` stores state changes and emits ``health_changed``.
"""

import logging
import statistics
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from sqlalchemy import and_, or_

from app.services.cron_trigger import cron_trigger

logger = logging.getLogger(__name__)

FAILURE_STATUSES = ("failed", "held")
# triggered_by of a run that changed nothing; it says nothing about health.
DRY_RUN = "dry_run"
ATTENTION_STATES = ("failing", "overdue", "warning")
# "pending": scheduled (or time-limited) and waiting for a first success.
# "manual": no enabled schedule and no max age, so nothing is ever expected.
_STATE_ORDER = {
    "failing": 0,
    "overdue": 1,
    "warning": 2,
    "healthy": 3,
    "pending": 4,
    "manual": 5,
}
_TIME_FMT = "%Y-%m-%d %H:%M"


@dataclass
class JobHealth:
    job_id: int
    name: str
    source: str
    destination: str
    state: str
    detail: str
    running: bool
    consecutive_failures: int
    last_success: datetime = None
    last_run: datetime = None
    last_run_status: str = None
    next_run: datetime = None
    success_rate_7d: float = None
    engine: str = "rclone"
    # Why a restic job is failing or warned when the cause is its repository
    # rather than its runs: "repo_check" or "maintenance". The repository's
    # own notification covers those, so health_changed doesn't repeat them.
    cause: str = None

    def to_dict(self):
        data = asdict(self)
        for key in ("last_success", "last_run", "next_run"):
            data[key] = iso_z(data[key])
        return data


def iso_z(dt):
    return dt.isoformat() + "Z" if dt else None


def time_ago(dt, now):
    """'just now', '5 minutes ago', 'in 3 hours' for a naive-UTC datetime."""
    if dt is None:
        return "never"
    seconds = int((now - dt).total_seconds())
    future = seconds < 0
    seconds = abs(seconds)
    if seconds < 60:
        return "in a moment" if future and seconds >= 10 else "just now"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = seconds // size
            text = f"{n} {unit}{'' if n == 1 else 's'}"
            return f"in {text}" if future else f"{text} ago"


def _local_text(dt, tz):
    return dt.replace(tzinfo=dt_timezone.utc).astimezone(tz).strftime(_TIME_FMT)


def next_fire(cron_expression, after, tz):
    """First cron fire time strictly after ``after`` (naive UTC), as naive UTC."""
    try:
        trigger = cron_trigger(cron_expression, timezone=tz)
        fire = trigger.get_next_fire_time(
            None, after.replace(tzinfo=dt_timezone.utc) + timedelta(microseconds=1)
        )
    except Exception:
        logger.warning("Cannot evaluate cron %r", cron_expression)
        return None
    if fire is None:
        return None
    return fire.astimezone(dt_timezone.utc).replace(tzinfo=None)


def _run_key(run):
    return (run.started_at or datetime.min, run.id or 0)


def _finished(run):
    return run.finished_at or run.started_at


def evaluate_job(job, runs, now, tz, grace, repo=None, maintenance=None):
    """Health of one job from its relevant ``runs`` (any order).

    ``repo`` is a restic job's repository (anything with ``status`` and
    ``status_detail``); ``maintenance`` is why its retention or its
    repository's prune last failed, if it did. rclone jobs use neither.
    """
    restic = job.engine == "restic"
    runs = sorted(
        (r for r in runs if r.triggered_by != DRY_RUN), key=_run_key, reverse=True
    )
    schedule = job.schedule
    enabled_schedule = schedule if schedule is not None and schedule.enabled else None

    completed = [r for r in runs if r.status == "completed"]
    last_success = completed[0] if completed else None
    if last_success is None:
        newer = runs
    else:
        newer = [r for r in runs if _run_key(r) > _run_key(last_success)]
    failures = [r for r in newer if r.status in FAILURE_STATUSES]
    running = any(r.status == "running" for r in runs)
    last_run = runs[0] if runs else None

    week_ago = now - timedelta(days=7)
    recent = [r for r in runs if r.started_at and r.started_at >= week_ago]
    ok = sum(1 for r in recent if r.status == "completed")
    bad = sum(1 for r in recent if r.status in FAILURE_STATUSES)
    rate = ok / (ok + bad) if ok + bad else None

    next_run = None
    if enabled_schedule:
        next_run = next_fire(enabled_schedule.cron_expression, now, tz)

    state, detail, cause = None, "", None
    if failures:
        newest = failures[0]
        msg = (newest.error_message or "").strip()
        if newest.status == "held":
            detail = msg or "Held by a safety check."
        elif msg:
            detail = "Last run failed: " + msg[:120]
        elif newest.errors:
            detail = f"Last run failed: {newest.errors} errors"
        else:
            detail = "Last run failed"
        if running:
            detail += " (retrying now)"
        state = "failing"

    # Restoring from a repository that failed its check may not work.
    if state is None and restic and repo is not None and repo.status == "check_failed":
        state, cause = "failing", "repo_check"
        detail = (repo.status_detail or "The last repository check found errors.").strip()
        if not detail.endswith((".", "!", "?", "…")):
            detail += "."
        detail += " See the repository page."

    if state is None:
        overdue = _overdue_detail(
            job, enabled_schedule, last_success, running, now, tz, grace
        )
        if overdue:
            state, detail = "overdue", overdue

    # restic exit 3: a snapshot was made, but some files couldn't be read.
    if state is None and restic and last_success is not None and last_success.errors:
        count = last_success.errors
        state = "warning"
        detail = (
            f"Last backup skipped {count:,} unreadable "
            f"file{'' if count == 1 else 's'}."
        )

    # Old snapshots weren't removed: nothing is lost, but the repo grows.
    if state is None and restic and maintenance:
        state, cause = "warning", "maintenance"
        detail = maintenance.strip()

    if state is None and last_success is not None:
        previous = [r.deletes or 0 for r in completed[1:11]]
        if len(previous) >= 3:
            usual = statistics.median(previous)
            if (last_success.deletes or 0) > max(100, 10 * usual):
                state = "warning"
                detail = (
                    f"Last run deleted {last_success.deletes} files "
                    f"(usually about {int(usual)})."
                )

    if state is None and last_success is not None:
        state = "healthy"
        detail = "Last success " + time_ago(_finished(last_success), now)
    if state is None:
        expects_runs = bool(enabled_schedule or job.max_age_hours)
        state = "pending" if expects_runs else "manual"
        detail = _never_succeeded_detail(last_run, running, expects_runs, now)

    return JobHealth(
        job_id=job.id,
        name=job.name,
        source=job.source_label if restic else job.source,
        destination=job.target_label if restic else job.destination,
        state=state,
        detail=detail,
        running=running,
        consecutive_failures=len(failures),
        last_success=_finished(last_success) if last_success else None,
        last_run=last_run.started_at if last_run else None,
        last_run_status=last_run.status if last_run else None,
        next_run=next_run,
        success_rate_7d=rate,
        engine="restic" if restic else "rclone",
        cause=cause,
    )


def _never_succeeded_detail(last_run, running, expects_runs, now):
    if last_run is None:
        return "Waiting for its first run" if expects_runs else "Manual only, never run"
    if running:
        return "First run in progress"
    what = {"stopped": "was stopped", "interrupted": "was interrupted"}.get(
        last_run.status, f"was {last_run.status}"
    )
    return f"Last run {what} {time_ago(_finished(last_run), now)} · never succeeded"


def _overdue_detail(job, schedule, last_success, running, now, tz, grace):
    since = (
        f"since {_local_text(_finished(last_success), tz)}"
        if last_success
        else "since it was created"
    )
    if job.max_age_hours:
        reference = _finished(last_success) if last_success else job.created_at
        if reference and now - reference > timedelta(hours=job.max_age_hours):
            return (
                f"No successful run {since}; one was due at least every "
                f"{job.max_age_hours} hours."
            )
        return None
    if schedule is None or running:
        return None
    if last_success:
        baseline = last_success.started_at
    else:
        stamps = [d for d in (job.created_at, schedule.created_at) if d]
        baseline = max(stamps) if stamps else None
    if baseline is None:
        return None
    first_due = next_fire(schedule.cron_expression, baseline, tz)
    if first_due is not None and now > first_due + grace:
        return (
            f"No successful run {since}; one was due by "
            f"{_local_text(first_due, tz)}."
        )
    return None


def sort_entries(entries):
    return sorted(entries, key=lambda e: (_STATE_ORDER[e.state], e.name.lower()))


def build_report(jobs, runs_by_job, now, tz, grace, repos=None, maintenance=None):
    """Per-job entries (attention first) plus summary counts.

    ``repos`` maps repository id to repository, for restic jobs;
    ``maintenance`` maps job id to a failed forget or prune's detail.
    """
    repos = repos or {}
    maintenance = maintenance or {}
    entries = sort_entries(
        [
            evaluate_job(
                job,
                runs_by_job.get(job.id, []),
                now,
                tz,
                grace,
                repo=repos.get(getattr(job, "repository_id", None)),
                maintenance=maintenance.get(job.id),
            )
            for job in jobs
        ]
    )
    ok = bad = 0
    week_ago = now - timedelta(days=7)
    for runs in runs_by_job.values():
        for r in runs:
            if r.triggered_by == DRY_RUN:
                continue
            if r.started_at and r.started_at >= week_ago:
                if r.status == "completed":
                    ok += 1
                elif r.status in FAILURE_STATUSES:
                    bad += 1
    return {
        "generated_at": now,
        "total": len(entries),
        "healthy": sum(1 for e in entries if e.state == "healthy"),
        "attention": sum(1 for e in entries if e.state in ATTENTION_STATES),
        "pending": sum(1 for e in entries if e.state == "pending"),
        "manual": sum(1 for e in entries if e.state == "manual"),
        "success_rate_7d": ok / (ok + bad) if ok + bad else None,
        "recent_ok": ok,
        "recent_runs": ok + bad,
        "jobs": entries,
    }


def report_to_dict(report):
    return {
        "generated_at": iso_z(report["generated_at"]),
        "total": report["total"],
        "healthy": report["healthy"],
        "attention": report["attention"],
        "pending": report["pending"],
        "manual": report["manual"],
        "success_rate_7d": report["success_rate_7d"],
        "jobs": [e.to_dict() for e in report["jobs"]],
    }


def when_text(dt, now, tz):
    """'today at 02:00', 'tomorrow at 02:00' or 'Mon 10 Nov at 02:00' (local)."""
    local = dt.replace(tzinfo=dt_timezone.utc).astimezone(tz)
    today = now.replace(tzinfo=dt_timezone.utc).astimezone(tz).date()
    days = (local.date() - today).days
    clock = local.strftime("%H:%M")
    if days == 0:
        return f"today at {clock}"
    if days == 1:
        return f"tomorrow at {clock}"
    return f"{local.strftime('%a')} {local.day} {local.strftime('%b')} at {clock}"


def verdict(report, now, tz):
    """One sentence answering 'did my backups run?' plus a quieter second line.

    ``level`` is ok | attention | neutral | empty and drives the icon.
    """
    jobs = report["jobs"]
    total = report["total"]
    if not total:
        return {
            "level": "empty",
            "headline": "No backups set up yet",
            "detail": "",
        }
    problems = [e for e in jobs if e.state in ATTENTION_STATES]
    plural = lambda n, one, many: one if n == 1 else many  # noqa: E731
    if problems:
        level = "attention"
        headline = (
            f"{len(problems)} of {total} {plural(total, 'backup', 'backups')} "
            f"{plural(len(problems), 'needs', 'need')} attention"
        )
        detail = "Check " + ", ".join(e.name for e in problems[:3])
        if len(problems) > 3:
            detail += f" and {len(problems) - 3} more"
        detail += "."
    elif report["healthy"] == total:
        level = "ok"
        headline = (
            "The backup is healthy"
            if total == 1
            else f"All {total} backups are healthy"
        )
        detail = ""
    else:
        level = "neutral"
        headline = (
            f"{report['healthy']} of {total} "
            f"{plural(total, 'backup is', 'backups are')} healthy"
        )
        detail = "No problems found. The others are manual or waiting for a first run."
    upcoming = [e for e in jobs if e.next_run]
    if upcoming:
        nxt = min(upcoming, key=lambda e: e.next_run)
        line = f"Next: {nxt.name} {when_text(nxt.next_run, now, tz)}"
        detail = f"{detail} {line}" if detail else line
    if report["recent_runs"]:
        line = (
            f"{report['recent_ok']} of {report['recent_runs']} "
            f"{plural(report['recent_runs'], 'run', 'runs')} succeeded this week"
        )
        detail = f"{detail} · {line}" if detail else line
    return {"level": level, "headline": headline, "detail": detail}


def dashboard_rows(report, now, tz):
    """Job entries with display text for the dashboard rows."""
    rows = []
    for e in report["jobs"]:
        rows.append(
            {
                "entry": e,
                # The Last success column already says it for healthy jobs.
                "reason": "" if e.state == "healthy" else e.detail,
                "last_success_text": time_ago(e.last_success, now)
                if e.last_success
                else "never",
                "last_success_title": _local_text(e.last_success, tz)
                if e.last_success
                else "",
                "next_text": when_text(e.next_run, now, tz) if e.next_run else "",
                "next_title": _local_text(e.next_run, tz) if e.next_run else "",
            }
        )
    return rows


def load_runs(jobs, now):
    """Only the runs the rules need, per job id: failures since the last
    success, the last 11 completed runs, running runs, the last 7 days and the
    newest run."""
    from app.models import RunHistory

    result = {}
    week_ago = now - timedelta(days=7)
    newest_first = (RunHistory.started_at.desc(), RunHistory.id.desc())
    for job in jobs:
        base = RunHistory.query.filter_by(job_id=job.id).filter(
            RunHistory.triggered_by.is_distinct_from(DRY_RUN)
        )
        completed = base.filter_by(status="completed").order_by(*newest_first)
        last_ok = completed.first()
        since = base.filter(RunHistory.status.in_(FAILURE_STATUSES))
        if last_ok is not None:
            since = since.filter(
                or_(
                    RunHistory.started_at > last_ok.started_at,
                    and_(
                        RunHistory.started_at == last_ok.started_at,
                        RunHistory.id > last_ok.id,
                    ),
                )
            )
        queries = [
            completed.limit(11),
            base.filter(
                or_(
                    RunHistory.status == "running",
                    RunHistory.started_at >= week_ago,
                )
            ),
            base.order_by(*newest_first).limit(1),
            since.limit(1000),
        ]
        found = {}
        for query in queries:
            for run in query.all():
                found[run.id] = run
        result[job.id] = list(found.values())
    return result


def current_report(tz_name, grace_minutes, now=None):
    """(report, jobs) for the current database contents."""
    from zoneinfo import ZoneInfo

    from app.models import Job, Repository

    now = now or datetime.utcnow()
    jobs = Job.query.order_by(Job.name).all()
    from app.services.maintenance import jobs_with_failed_maintenance

    repos = {repo.id: repo for repo in Repository.query.all()}
    report = build_report(
        jobs,
        load_runs(jobs, now),
        now,
        ZoneInfo(tz_name),
        timedelta(minutes=grace_minutes),
        repos=repos,
        maintenance=jobs_with_failed_maintenance(jobs),
    )
    return report, jobs


def evaluate_and_record(app, events=None, now=None):
    """Re-evaluate every job; store and announce state changes.

    The first evaluation of a job (stored state None) is recorded silently.
    """
    from app.extensions import db

    with app.app_context():
        events = events or app.config.get("EVENTS")
        now = now or datetime.utcnow()
        report, jobs = current_report(
            app.config["TIMEZONE"], app.config["HEALTH_GRACE_MINUTES"], now
        )
        by_id = {j.id: j for j in jobs}
        changes = []
        for entry in report["jobs"]:
            job = by_id[entry.job_id]
            if job.health_state != entry.state:
                old, old_cause = job.health_state, job.health_cause
                job.health_state = entry.state
                job.health_changed_at = now
                if old is not None:
                    changes.append((entry, old, old_cause))
            job.health_cause = entry.cause
        db.session.commit()
        if events is not None:
            for entry, old, old_cause in changes:
                # Only restic jobs have causes; rclone events stay as they were.
                causes = {
                    key: value
                    for key, value in (("cause", entry.cause), ("old_cause", old_cause))
                    if value is not None
                }
                events.emit(
                    "health_changed",
                    job_id=entry.job_id,
                    job_name=entry.name,
                    old_state=old,
                    new_state=entry.state,
                    detail=entry.detail,
                    **causes,
                )
        return report
