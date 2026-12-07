"""Phone notifications (through Apprise) and the heartbeat ping.

The Notifier listens to the EventBus, decides whether an event is worth a
message, builds it inside the app context and sends it off the request path.
Settings live in AppSetting: notify_urls, notify_on, public_url,
heartbeat_url, heartbeat_minutes.
"""

import logging
import time
from urllib.parse import urlsplit

import requests
from sqlalchemy import func

from app.extensions import db
from app.models import Job, RunError
from app.services.app_settings import get_setting

logger = logging.getLogger(__name__)

DEFAULT_NOTIFY_ON = {
    "failed": True,
    "held": True,
    "skipped": True,
    "overdue": True,
    "recovered": True,
    "warning": True,
    "succeeded": False,
    # Restoring from a repository with errors may not work.
    "repo_check_failed": True,
    # Removing old snapshots (forget) or pruning failed.
    "repo_maintenance_failed": True,
    # A restore finished or failed. Off by default: the user started it.
    "restore_finished": False,
}

NOTIFY_TYPES = {
    "failed": "failure",
    "held": "failure",
    "overdue": "failure",
    "skipped": "warning",
    "warning": "warning",
    "recovered": "success",
    "succeeded": "success",
    "repo_check_failed": "failure",
    "repo_maintenance_failed": "warning",
    "restore_finished": "success",
}

DEFAULT_HEARTBEAT_MINUTES = 5


def _service(url):
    """Scheme only: URLs carry tokens and must never be logged."""
    return str(url).split("://", 1)[0] if "://" in str(url) else "unknown"


def apprise_send(urls, title, body, notify_type):
    """Send through Apprise. Returns True if every service accepted it."""
    import apprise

    sender = apprise.Apprise()
    added = 0
    for url in urls:
        if sender.add(url):
            added += 1
        else:
            logger.warning("Ignoring invalid notification URL (%s)", _service(url))
    if not added:
        return False
    return bool(sender.notify(title=title, body=body, notify_type=notify_type))


def _spawn(func_, *args):
    import gevent

    gevent.spawn(func_, *args)


def get_urls():
    urls = get_setting("notify_urls", []) or []
    return [u.strip() for u in urls if isinstance(u, str) and u.strip()]


def get_notify_on():
    chosen = get_setting("notify_on", {}) or {}
    return {k: bool(chosen.get(k, default)) for k, default in DEFAULT_NOTIFY_ON.items()}


def get_public_url(app):
    value = (get_setting("public_url", "") or "").strip()
    if not value:
        value = (app.config.get("PUBLIC_URL") or "").strip()
    return value.rstrip("/")


def get_heartbeat():
    url = (get_setting("heartbeat_url", "") or "").strip()
    try:
        minutes = int(get_setting("heartbeat_minutes", DEFAULT_HEARTBEAT_MINUTES))
    except (TypeError, ValueError):
        minutes = DEFAULT_HEARTBEAT_MINUTES
    return url, max(1, minutes)


def _truncate(text, limit=300):
    """``text`` cut at a word boundary, never mid-word."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:") + "…"


class Notifier:
    def __init__(self, app, sender=apprise_send, spawner=_spawn):
        self.app = app
        self.sender = sender
        self.spawner = spawner
        self._last_ping = None  # monotonic time of the last successful ping

    # --- events ---

    def __call__(self, event, data):
        try:
            self.handle(event, data)
        except Exception:
            logger.exception("Could not process notification for %s", event)

    def handle(self, event, data):
        with self.app.app_context():
            message = self.build(event, data)
            if message is None:
                return
            category, title, body = message[:3]
            urls = get_urls()
            if not urls or not get_notify_on().get(category):
                return
            # A message may set its own type (a restore that failed).
            notify_type = message[3] if len(message) > 3 else NOTIFY_TYPES[category]
        self.spawner(self._send, urls, title, body, notify_type)

    def _send(self, urls, title, body, notify_type):
        try:
            ok = self.sender(urls, title, body, notify_type)
            if not ok:
                logger.warning(
                    "Notification not delivered (%s)",
                    ", ".join(sorted({_service(u) for u in urls})),
                )
        except Exception:
            logger.exception("Sending notification failed")

    # --- message building (needs app context) ---

    def build(self, event, data):
        """Return (category, title, body) or None when nothing should be sent."""
        name = data.get("job_name") or "Unknown job"
        if event == "run_finished":
            status = data.get("status")
            if data.get("will_retry"):
                return None
            if status in ("failed", "interrupted"):
                if data.get("guard") == "delete_limit":
                    reason = data.get("error_message") or (
                        "The delete limit was reached, so the sync was stopped "
                        "before deleting more."
                    )
                    return (
                        "held",
                        f"Backup stopped at delete limit: {name}",
                        self._body(data, reason, run=True),
                    )
                reason = data.get("error_message") or f"Run {status}."
                return (
                    "failed",
                    f"Backup failed: {name}",
                    self._body(data, reason, run=True, causes=True),
                )
            if status == "completed":
                reason = "Finished without errors."
                if data.get("engine") == "restic" and data.get("errors"):
                    # exit 3: the snapshot was made without some files
                    reason = data.get("error_message") or (
                        f"Backed up, but {data['errors']} files couldn't be read."
                    )
                damaged = self._damaged_repo(data)
                if damaged is not None:
                    reason = (
                        f"Backup completed, but repository {damaged} had errors at "
                        "its last check."
                    )
                return (
                    "succeeded",
                    f"Backup succeeded: {name}",
                    self._body(data, reason, run=True),
                )
            return None
        if event == "run_held":
            return (
                "held",
                f"Backup held: {name}",
                self._body(data, data.get("reason") or "Held by a safety check.", run=True),
            )
        if event == "run_skipped":
            return (
                "skipped",
                f"Scheduled run skipped: {name}",
                self._body(data, data.get("reason") or "Skipped.", run=True),
            )
        if event == "repo_check_failed":
            repo = data.get("repo_name") or "Unknown repository"
            return (
                "repo_check_failed",
                f"Repository check found errors: {repo}",
                self._repo_body(
                    data,
                    (data.get("detail") or "The last check found errors.")
                    + " Restoring from this repository may not work. See the repository page.",
                ),
            )
        if event == "repo_check_passed":
            repo = data.get("repo_name") or "Unknown repository"
            return (
                "recovered",
                f"Repository check passed: {repo}",
                self._repo_body(data, "The repository checked out without errors again."),
            )
        if event == "repo_maintenance_failed":
            repo = data.get("repo_name") or "Unknown repository"
            if data.get("task") == "forget":
                what = "Couldn't remove old snapshots"
                if data.get("job_name"):
                    what += f" of {data['job_name']}"
            elif data.get("task") == "forget_job":
                what = "Couldn't delete the snapshots of deleted job"
                what += f" {data['job_name']}" if data.get("job_name") else ""
            else:
                what = "Couldn't prune the repository"
            reason = (data.get("detail") or "").strip()
            text = f"{what}: {reason}" if reason else what + "."
            return (
                "repo_maintenance_failed",
                f"Repository maintenance failed: {repo}",
                self._repo_body(data, text + " See the repository page."),
            )
        if event == "restore_finished":
            return self._restore_message(data)
        if event == "health_changed":
            new, old = data.get("new_state"), data.get("old_state")
            detail = data.get("detail") or ""
            # A repository problem has its own notification (and recovery,
            # for a failed check); don't repeat it for every job on the repo.
            if new == "warning" and data.get("cause") == "maintenance":
                return None
            if new == "healthy" and data.get("old_cause") == "repo_check":
                return None
            if new == "overdue":
                return "overdue", f"Backup overdue: {name}", self._body(data, detail)
            if new == "warning":
                return "warning", f"Backup warning: {name}", self._body(data, detail)
            if new == "healthy" and old in ("failing", "overdue", "warning"):
                return (
                    "recovered",
                    f"Backup recovered: {name}",
                    self._body(data, detail),
                )
        return None

    def _restore_message(self, data):
        repo = data.get("repo_name") or "a repository"
        where = data.get("target") or ""
        source = data.get("job_name") or repo
        lines = []
        if data.get("status") == "completed":
            title = f"Restore finished: {source}"
            files = data.get("files_restored") or 0
            lines.append(
                f"Restored {files:,} file{'' if files == 1 else 's'} from snapshot "
                f"{data.get('snapshot_short') or ''} to {where}".rstrip()
            )
            notify_type = "success"
        elif data.get("status") == "failed":
            title = f"Restore failed: {source}"
            lines.append(f"From repository {repo} to {where}")
            if data.get("error_message"):
                lines.append(_truncate(data["error_message"]))
            notify_type = "failure"
        else:
            return None
        base = get_public_url(self.app)
        if base and data.get("repo_id"):
            lines.append(f"{base}/settings/repositories/{data['repo_id']}/snapshots")
        return "restore_finished", title, "\n".join(lines), notify_type

    def _body(self, data, reason, run=False, causes=False):
        lines = []
        job = db.session.get(Job, data["job_id"]) if data.get("job_id") else None
        if job is not None and job.is_restic:
            lines.append(f"{job.source_label} → repository {job.target_label}")
        elif job is not None:
            lines.append(f"{job.source} → {job.destination}")
        if reason:
            lines.append(_truncate(reason))
        run_id = data.get("run_id")
        if causes and run_id:
            lines.extend(self._top_causes(run_id))
        base = get_public_url(self.app)
        if base:
            lines.append(f"{base}/history/{run_id}" if run and run_id else f"{base}/")
        return "\n".join(lines)

    def _repo_body(self, data, reason):
        from app.models import Repository

        lines = []
        repo = db.session.get(Repository, data["repo_id"]) if data.get("repo_id") else None
        if repo is not None:
            lines.append(f"Repository {repo.name} at {repo.display_location}")
        lines.append(_truncate(reason, 600))
        base = get_public_url(self.app)
        if base and data.get("repo_id"):
            lines.append(f"{base}/settings/repositories/{data['repo_id']}")
        return "\n".join(lines)

    @staticmethod
    def _damaged_repo(data):
        """The repository's name if a restic run's repo failed its last check."""
        if data.get("engine") != "restic" or not data.get("job_id"):
            return None
        job = db.session.get(Job, data["job_id"])
        repo = job.repository if job is not None else None
        if repo is not None and repo.status == "check_failed":
            return repo.name
        return None

    @staticmethod
    def _top_causes(run_id):
        rows = (
            db.session.query(RunError.category, func.count(RunError.id))
            .filter(RunError.run_id == run_id)
            .group_by(RunError.category)
            .order_by(func.count(RunError.id).desc())
            .limit(3)
            .all()
        )
        return [f"{count:,} × {_truncate(category, 100)}" for category, count in rows]

    # --- test message ---

    def send_test(self, urls):
        return bool(
            self.sender(
                urls,
                "rClone GUI test",
                "Notifications are working.",
                "success",
            )
        )

    # --- heartbeat ---

    def heartbeat_tick(self, now=None):
        """Ping the external monitor if due and rclone is alive."""
        with self.app.app_context():
            url, minutes = get_heartbeat()
        if not url:
            return False
        now = time.monotonic() if now is None else now
        if self._last_ping is not None and now - self._last_ping < minutes * 60:
            return False
        try:
            self.app.config["RCLONE_CLIENT"].noop()
        except Exception as exc:
            logger.warning("Heartbeat skipped: rclone is not responding (%s)", exc)
            return False
        try:
            resp = requests.get(url, timeout=10)
            resp.raise_for_status()
        except Exception as exc:
            logger.warning(
                "Heartbeat ping to %s failed: %s",
                urlsplit(url).netloc or "?",
                type(exc).__name__,
            )
            return False
        self._last_ping = now
        return True
