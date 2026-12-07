import json
from datetime import datetime

from app.extensions import db


class Job(db.Model):
    """A reusable rclone job definition."""

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    source = db.Column(db.String(500), nullable=False)
    destination = db.Column(db.String(500), nullable=False)
    sync_type = db.Column(db.String(20), nullable=False, default="sync")
    transfers = db.Column(db.Integer, default=4)
    checkers = db.Column(db.Integer, default=8)
    fast_list = db.Column(db.Boolean, default=True)
    # Legacy free-text limit. rclone ignored it per job; startup converts it
    # into ``bandwidth_rules``, and nothing reads it afterwards.
    bwlimit = db.Column(db.String(50), default="")
    exclude_patterns = db.Column(db.Text, default="[]")
    retries = db.Column(db.Integer, default=3)
    order_by_field = db.Column(db.String(20), default="size")
    order_by_direction = db.Column(db.String(20), default="mixed")
    order_by_mixed_window = db.Column(db.Integer, default=50)
    compare_method = db.Column(db.String(20), default="default")
    extra_flags = db.Column(db.Text, default="{}")
    auto_resume = db.Column(db.Boolean, default=False)
    max_retries = db.Column(db.Integer, default=3)
    retry_delay_seconds = db.Column(db.Integer, default=60)
    # Stop a sync after this many deletions at the destination (-1 = no limit).
    max_delete = db.Column(db.Integer, default=1000)
    # Sync only: dry-run first and hold the run if it would delete more than
    # ``max_delete`` files, so a missing source is caught before anything goes.
    preview_deletes = db.Column(db.Boolean, default=True)
    # Expect a success at least this often (None = derive it from the schedule).
    max_age_hours = db.Column(db.Integer, nullable=True)
    health_state = db.Column(db.String(20), nullable=True)
    health_changed_at = db.Column(db.DateTime, nullable=True)
    # What the stored health_state came from, when it isn't the job's own
    # runs: "repo_check" or "maintenance" (restic only).
    health_cause = db.Column(db.String(20), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    # rclone (sync/copy/move through the RC API) | restic (a backup into a
    # repository). Fixed once the job exists. For restic jobs ``source`` holds
    # the first folder and ``destination`` is empty; the rclone-only columns
    # above are ignored.
    engine = db.Column(db.String(10), default="rclone")
    repository_id = db.Column(
        db.Integer, db.ForeignKey("repository.id"), nullable=True, index=True
    )
    # JSON list of the folders to back up (authoritative for restic).
    source_paths = db.Column(db.Text, nullable=True)
    # Random and stable, set when the job is created. Every snapshot gets it,
    # and retention only ever touches snapshots with this tag.
    snapshot_tag = db.Column(db.String(40), nullable=True)
    # Retention: None means "no rule of this kind". All None keeps everything.
    keep_last = db.Column(db.Integer, nullable=True)
    keep_hourly = db.Column(db.Integer, nullable=True)
    keep_daily = db.Column(db.Integer, nullable=True)
    keep_weekly = db.Column(db.Integer, nullable=True)
    keep_monthly = db.Column(db.Integer, nullable=True)
    keep_yearly = db.Column(db.Integer, nullable=True)
    # Keep every snapshot from the last N days (restic's --keep-within Nd).
    keep_within_days = db.Column(db.Integer, nullable=True)
    # JSON list of extra ``restic backup`` arguments, one flag per entry.
    restic_flags = db.Column(db.Text, nullable=True)
    # JSON object of the backup options: the checkboxes in
    # RESTIC_OPTION_DEFAULTS and the values in RESTIC_SETTING_DEFAULTS.
    restic_options = db.Column(db.Text, nullable=True)

    repository = db.relationship("Repository", backref="jobs")

    schedule = db.relationship(
        "Schedule", backref="job", uselist=False, cascade="all,delete-orphan"
    )
    runs = db.relationship(
        "RunHistory", backref="job", lazy="dynamic", cascade="all,delete-orphan"
    )
    bandwidth_rules = db.relationship(
        "BandwidthRule",
        backref="job",
        order_by="BandwidthRule.id",
        cascade="all,delete-orphan",
    )

    def get_excludes(self):
        return json.loads(self.exclude_patterns)

    def get_extra_flags(self):
        return json.loads(self.extra_flags)

    @property
    def is_restic(self):
        return self.engine == "restic"

    @property
    def type_label(self):
        """What the job does, in one word: sync, copy, move or backup."""
        return "backup" if self.is_restic else self.sync_type

    def get_source_paths(self):
        try:
            paths = json.loads(self.source_paths or "[]")
        except ValueError:
            paths = []
        if not paths and self.source and self.is_restic:
            paths = [self.source]
        return [p for p in paths if isinstance(p, str) and p]

    def get_restic_flags(self):
        try:
            flags = json.loads(self.restic_flags or "[]")
        except ValueError:
            return []
        return [str(f) for f in flags] if isinstance(flags, list) else []

    RESTIC_OPTION_DEFAULTS = {
        "exclude_caches": True,
        "one_file_system": False,
        "skip_if_unchanged": False,
        "iexclude": False,
        "exclude_cloud_files": False,
        "no_scan": False,
        "low_priority": False,
    }
    # Backup settings that aren't on/off. None or "" leaves restic's default.
    RESTIC_SETTING_DEFAULTS = {
        "compression": "auto",
        "read_concurrency": None,
        "exclude_larger_than": "",
        "exclude_if_present": [],
        "change_detection": "normal",
    }

    def get_restic_options(self):
        """The checkboxes (bools) and settings, defaults filled in."""
        try:
            saved = json.loads(self.restic_options or "{}")
        except ValueError:
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        options = {
            key: bool(saved.get(key, default))
            for key, default in self.RESTIC_OPTION_DEFAULTS.items()
        }
        for key, default in self.RESTIC_SETTING_DEFAULTS.items():
            value = saved.get(key, default)
            if isinstance(default, list):
                value = [str(v) for v in value] if isinstance(value, list) else []
            elif key == "read_concurrency":
                value = value if isinstance(value, int) and not isinstance(value, bool) else None
            else:
                value = value if isinstance(value, str) and value else default
            options[key] = value
        return options

    RETENTION_FIELDS = (
        "keep_last", "keep_hourly", "keep_daily",
        "keep_weekly", "keep_monthly", "keep_yearly", "keep_within_days",
    )

    def get_retention(self):
        """The keep-* rules that are set, e.g. {"keep_daily": 7}."""
        return {
            name: getattr(self, name)
            for name in self.RETENTION_FIELDS
            if getattr(self, name) is not None
        }

    @property
    def target_label(self):
        """Where the job writes: the repository name for restic jobs."""
        if self.is_restic:
            return self.repository.name if self.repository else "(no repository)"
        return self.destination

    @property
    def source_label(self):
        if self.is_restic:
            return ", ".join(self.get_source_paths())
        return self.source

    def to_rclone_config(self, dry_run=False):
        config = {
            "Transfers": self.transfers,
            "Checkers": self.checkers,
            "Retries": self.retries,
        }
        if self.order_by_field:
            order_by = self.order_by_field
            direction = (self.order_by_direction or "").lower().strip()
            if direction == "mixed":
                try:
                    mixed_window = int(self.order_by_mixed_window or 50)
                except (TypeError, ValueError):
                    mixed_window = 50
                mixed_window = max(0, min(100, mixed_window))
                order_by = f"{order_by},mixed,{mixed_window}"
            elif direction in ("asc", "desc"):
                order_by = f"{order_by},{direction}"
            config["OrderBy"] = order_by
        if self.fast_list:
            config["FastList"] = True
        if self.compare_method == "size_only":
            config["SizeOnly"] = True
        elif self.compare_method == "checksum":
            config["CheckSum"] = True
        elif self.compare_method == "ignore_existing":
            config["IgnoreExisting"] = True
        # A missing source makes a sync delete the whole destination; this caps
        # the damage. Before extra flags so an explicit flag still wins.
        if (
            self.sync_type == "sync"
            and self.max_delete is not None
            and self.max_delete >= 0
        ):
            config["MaxDelete"] = self.max_delete
        config.update(self.get_extra_flags())
        if dry_run:
            # Nothing is changed, so there is nothing to cap, and the full
            # count is the point. Also drops a MaxDelete from the extra flags.
            config["DryRun"] = True
            config.pop("MaxDelete", None)
        return config

    def to_rclone_filter(self):
        excludes = self.get_excludes()
        if excludes:
            return {"ExcludeRule": excludes}
        return None


class BandwidthRule(db.Model):
    """A speed cap that applies during a weekly time window.

    ``job_id`` set: applies whenever that job runs. ``job_id`` None: a global
    rule from Settings, narrowed by ``scope``. Rules only ever lower the speed;
    where several apply at once the lowest wins.
    """

    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(
        db.Integer, db.ForeignKey("job.id"), nullable=True, index=True
    )
    enabled = db.Column(db.Boolean, default=True)
    # Weekdays the window starts on, as "0,1,4" (Monday = 0).
    days = db.Column(db.String(20), nullable=False, default="0,1,2,3,4,5,6")
    # Minutes after midnight. Equal values mean all day; an end before the
    # start runs past midnight into the next day.
    start_minute = db.Column(db.Integer, nullable=False, default=0)
    end_minute = db.Column(db.Integer, nullable=False, default=0)
    limit_value = db.Column(db.Float, nullable=False)
    limit_unit = db.Column(db.String(8), nullable=False, default="MiB")
    # Global rules only: everything | all_remotes | remotes (named in ``remotes``).
    scope = db.Column(db.String(20), nullable=False, default="everything")
    remotes = db.Column(db.Text, nullable=False, default="[]")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def day_list(self):
        return [int(d) for d in (self.days or "").split(",") if d != ""]

    def remote_list(self):
        return json.loads(self.remotes or "[]")


class Schedule(db.Model):
    """Cron-like schedule attached to a Job."""

    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(
        db.Integer, db.ForeignKey("job.id"), nullable=False, unique=True
    )
    enabled = db.Column(db.Boolean, default=True)
    cron_expression = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Cron occurrences later than this count as missed (see SCHEDULE_CATCH_UP).
    catch_up_after = db.Column(db.DateTime, nullable=True)


class RunHistory(db.Model):
    """One record per job execution."""

    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.Integer, db.ForeignKey("job.id"), nullable=False)
    rclone_jobid = db.Column(db.Integer, nullable=True)
    stats_group = db.Column(db.String(50), nullable=True)
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    finished_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), default="running")
    bytes_transferred = db.Column(db.BigInteger, default=0)
    files_transferred = db.Column(db.Integer, default=0)
    errors = db.Column(db.Integer, default=0)
    error_message = db.Column(db.Text, nullable=True)
    triggered_by = db.Column(db.String(20), default="manual")
    retry_of_run_id = db.Column(
        db.Integer, db.ForeignKey("run_history.id"), nullable=True
    )
    retry_count = db.Column(db.Integer, default=0)
    deletes = db.Column(db.Integer, default=0)
    checks = db.Column(db.Integer, default=0)
    # JSON of what was dispatched to rclone, so the run can be explained later
    # even after the job is edited.
    config_snapshot = db.Column(db.Text, nullable=True)
    # Safety check that stopped the run: source_empty | source_unreachable |
    # delete_preview | preview_failed | delete_limit | source_contains_repo.
    guard = db.Column(db.String(30), nullable=True)
    # "preview" while the dry run that counts deletions is still going (the run
    # stays ``running``; rclone_jobid/stats_group then belong to that dry run).
    # "waiting" while a restic backup waits for maintenance on its repository.
    phase = db.Column(db.String(10), nullable=True)
    # rclone | restic, copied from the job when the run starts.
    engine = db.Column(db.String(10), default="rclone")
    # The snapshot a restic backup made (None for a dry run, or when
    # --skip-if-unchanged found nothing new).
    snapshot_id = db.Column(db.String(64), nullable=True)
    # Files a sync would delete, from the preview or from a dry run.
    would_delete = db.Column(db.Integer, nullable=True)
    # JSON list of up to 50 of those paths (rclone only reports the latest ~100).
    would_delete_paths = db.Column(db.Text, nullable=True)

    def get_config_snapshot(self):
        if not self.config_snapshot:
            return None
        try:
            return json.loads(self.config_snapshot)
        except ValueError:
            return None

    def get_would_delete_paths(self):
        try:
            return json.loads(self.would_delete_paths or "[]")
        except ValueError:
            return []

    @property
    def is_dry_run(self):
        return self.triggered_by == "dry_run"

    @property
    def is_restic(self):
        return self.engine == "restic"

    TRIGGER_LABELS = {
        "manual": "Manual",
        "schedule": "Schedule",
        "manual_override": "Run anyway",
        "startup_resume": "Resumed after restart",
        "auto_retry": "Automatic retry",
        "manual_resume": "Resumed",
        "dry_run": "Dry run",
    }

    @property
    def trigger_label(self):
        trigger = self.triggered_by or ""
        return self.TRIGGER_LABELS.get(trigger, trigger.replace("_", " ").capitalize())

    @property
    def can_resume(self):
        """Whether Resume is worth offering for this run.

        Not once a retry of it exists, and not for a restic backup that
        failed on a wrong password or a missing repository, unless the
        repository has since opened again (its status is ok).
        """
        if self.status not in ("failed", "interrupted") or self.is_dry_run:
            return False
        if self.guard or self.job is None:
            return False
        if RunHistory.query.filter_by(retry_of_run_id=self.id).first() is not None:
            return False
        if self.is_restic:
            code = (self.get_config_snapshot() or {}).get("exit_code")
            if code in (10, 12):
                repo = self.job.repository
                return repo is not None and repo.status == "ok"
        return True

    retry_of = db.relationship(
        "RunHistory", remote_side="RunHistory.id", uselist=False
    )
    # (``errors`` is already the int count of failures rclone reported.)
    error_log = db.relationship(
        "RunError", backref="run", lazy="dynamic", cascade="all,delete-orphan"
    )


class RunError(db.Model):
    """One failed transfer or check captured while a run was in progress.

    rclone's RC API only keeps the most recent ~100 completed transfers, so the
    runner copies failures here as they happen. Runs can fail thousands of
    files, hence the indexes for grouping and cursor paging.
    """

    __table_args__ = (
        db.UniqueConstraint("run_id", "fingerprint", name="uq_run_error"),
        db.Index("ix_run_error_run_category", "run_id", "category"),
    )

    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(
        db.Integer, db.ForeignKey("run_history.id"), nullable=False, index=True
    )
    occurred_at = db.Column(db.DateTime, default=datetime.utcnow)
    path = db.Column(db.String(1000), nullable=True)
    kind = db.Column(db.String(10), default="transfer")  # transfer | check
    size = db.Column(db.BigInteger, nullable=True)
    message = db.Column(db.Text, nullable=False)
    # ``message`` with ids/urls/quoted names stripped, so thousands of failures
    # with the same cause collapse into one group.
    category = db.Column(db.String(200), nullable=False)
    fingerprint = db.Column(db.String(40), nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "occurred_at": (
                self.occurred_at.isoformat() + "Z" if self.occurred_at else None
            ),
            "path": self.path,
            "kind": self.kind,
            "size": self.size,
            "message": self.message,
            "category": self.category,
        }


class AppSetting(db.Model):
    """App-wide settings that are edited in the UI, stored as JSON values.

    Read and write through ``app.services.app_settings`` rather than directly.
    """

    key = db.Column(db.String(100), primary_key=True)
    value = db.Column(db.Text, nullable=False, default="null")
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class Repository(db.Model):
    """A restic repository that backup jobs write to.

    The password and any backend credentials are encrypted at rest (see
    ``app.services.secrets_store``) and decrypted only to build a restic
    child's environment, or when the user asks to see the password.
    """

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    # local | rest | rclone | custom
    kind = db.Column(db.String(10), nullable=False, default="local")
    # The restic repository string, e.g. "/mnt/zfs/restic",
    # "rest:http://pi:8000/home/" or "rclone:b2:bucket/restic".
    location = db.Column(db.String(1000), nullable=False)
    password_enc = db.Column(db.Text, nullable=False)
    # Encrypted JSON object of extra environment variables (REST server
    # login, S3 keys).
    env_enc = db.Column(db.Text, nullable=True)
    # The server refuses deletes, so forget and prune can't run from here.
    append_only = db.Column(db.Boolean, default=False)
    prune_every_days = db.Column(db.Integer, default=30)
    prune_max_unused = db.Column(db.String(20), default="10%")
    check_every_days = db.Column(db.Integer, default=7)
    check_read_data_every_days = db.Column(db.Integer, default=30)
    last_prune_at = db.Column(db.DateTime, nullable=True)
    last_check_at = db.Column(db.DateTime, nullable=True)
    last_read_data_at = db.Column(db.DateTime, nullable=True)
    # Which twelfth of the data the next read-data check reads (1-12).
    read_data_cursor = db.Column(db.Integer, default=1)
    # ok | check_failed | unreachable | bad_password | unknown
    status = db.Column(db.String(20), default="unknown")
    status_detail = db.Column(db.Text, nullable=True)
    # From "restic cat config"; tells a different repo at the same address apart.
    restic_repo_id = db.Column(db.String(64), nullable=True)
    # The repository format version from "restic cat config" (1 or 2), once
    # known. Version 1 can't compress.
    format_version = db.Column(db.Integer, nullable=True)
    # restic's --pack-size in MiB for backup and prune; None is restic's default.
    pack_size_mib = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    tasks = db.relationship(
        "RepoTask",
        backref="repository",
        lazy="dynamic",
        cascade="all,delete-orphan",
        order_by="RepoTask.id.desc()",
    )

    @property
    def display_location(self):
        """The location as the user typed it (a REST URL without "rest:")."""
        from app.services.repositories import display_location

        return display_location(self.kind, self.location)

    def set_password(self, password):
        from app.services import secrets_store

        self.password_enc = secrets_store.encrypt(password)

    def get_password(self):
        from app.services import secrets_store

        return secrets_store.decrypt(self.password_enc)

    def set_env(self, env):
        from app.services import secrets_store

        self.env_enc = secrets_store.encrypt_json(env) if env else None

    def get_env(self):
        from app.services import secrets_store

        return secrets_store.decrypt_json(self.env_enc, default={})

    def target(self):
        """Everything restic needs to open this repo, secrets decrypted."""
        from app.services.restic_client import RepoTarget

        return RepoTarget(
            kind=self.kind,
            location=self.location,
            password=self.get_password(),
            env=self.get_env(),
        )


class Restore(db.Model):
    """One restore (or restore preview) from a snapshot.

    Not a RunHistory row: a restore never counts in health or dashboard
    totals, may overlap its job's backup, and works for snapshots whose job
    was deleted (``job_id`` is a plain id, not a foreign key).
    """

    id = db.Column(db.Integer, primary_key=True)
    repository_id = db.Column(
        db.Integer, db.ForeignKey("repository.id"), nullable=False, index=True
    )
    job_id = db.Column(db.Integer, nullable=True, index=True)
    # The job's name when the restore started, so it outlives the job.
    job_name = db.Column(db.String(200), nullable=True)
    snapshot_id = db.Column(db.String(64), nullable=False)
    # JSON: mode (new | original), parent, items, target, overwrite, windows.
    spec_json = db.Column(db.Text, nullable=False, default="{}")
    # A preview (restic restore --dry-run) for an original-location restore.
    dry_run = db.Column(db.Boolean, default=False)
    # running | completed | failed | stopped
    status = db.Column(db.String(20), default="running")
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    finished_at = db.Column(db.DateTime, nullable=True)
    files_restored = db.Column(db.Integer, default=0)
    bytes_restored = db.Column(db.BigInteger, default=0)
    errors = db.Column(db.Integer, default=0)
    error_message = db.Column(db.Text, nullable=True)
    # JSON: restic's summary counts, the preview's actions, the first errors.
    summary_json = db.Column(db.Text, nullable=True)

    repository = db.relationship(
        "Repository",
        backref=db.backref("restores", lazy="dynamic", cascade="all,delete-orphan"),
    )

    def get_spec(self):
        try:
            value = json.loads(self.spec_json or "{}")
        except ValueError:
            value = {}
        return value if isinstance(value, dict) else {}

    def get_summary(self):
        try:
            value = json.loads(self.summary_json or "{}")
        except ValueError:
            value = {}
        return value if isinstance(value, dict) else {}


class DeletedJob(db.Model):
    """The name a deleted restic job had, by its snapshot tag, so its
    snapshots (kept in the repository) still say whose they were."""

    id = db.Column(db.Integer, primary_key=True)
    snapshot_tag = db.Column(db.String(40), nullable=False, unique=True)
    name = db.Column(db.String(200), nullable=False)
    repository_id = db.Column(db.Integer, nullable=True)
    deleted_at = db.Column(db.DateTime, default=datetime.utcnow)


class RepoTask(db.Model):
    """One maintenance or utility operation on a repository."""

    id = db.Column(db.Integer, primary_key=True)
    repository_id = db.Column(
        db.Integer, db.ForeignKey("repository.id"), nullable=False, index=True
    )
    # init | forget | prune | check | unlock | test. A forget that deletes
    # every snapshot of a deleted job is a "forget" with "all" in its summary.
    kind = db.Column(db.String(10), nullable=False)
    # running | completed | failed | skipped
    status = db.Column(db.String(20), default="running")
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    finished_at = db.Column(db.DateTime, nullable=True)
    # Set for a forget that follows a backup. Plain ids, not foreign keys, so
    # the record outlives a deleted job.
    job_id = db.Column(db.Integer, nullable=True)
    run_id = db.Column(db.Integer, nullable=True)
    summary_json = db.Column(db.Text, nullable=True)
    error_message = db.Column(db.Text, nullable=True)

    def get_summary(self):
        try:
            return json.loads(self.summary_json or "null")
        except ValueError:
            return None
