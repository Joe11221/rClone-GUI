import json
import os
import re
from datetime import datetime

from flask import (
    Blueprint,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from app.extensions import db
from app.models import Job, Repository, Schedule
from app.services import bandwidth, extra_flags, restic_jobs
from app.services.cron_trigger import cron_trigger
from app.services.job_runner import JobAlreadyRunning

jobs_bp = Blueprint("jobs", __name__)

_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:(/|$)")
# How rclone reports listing a folder that isn't there.
_MISSING_DIR = re.compile(
    r"directory not found|cannot find the (path|file)|no such file or directory", re.I
)


def _split_browse_path(path, windows=os.name == "nt"):
    """Split a browser path into the fs and remote rclone's list call expects.

    On Windows rclone reads "C:" as a drive, never as a remote called C, and
    "//server/share" as a network path.
    """
    if windows:
        normalized = path.replace("\\", "/")
        if _WINDOWS_DRIVE.match(normalized) or normalized.startswith("//"):
            return normalized.rstrip("/") + "/", ""

    colon_idx = path.find(":")
    if colon_idx != -1:
        # Remote path: "gdrive:" or "gdrive:Backups/photos"
        fs = path[: colon_idx + 1]  # "gdrive:"
        remote = path[colon_idx + 1 :].lstrip("/")  # "Backups/photos" or ""
        return fs, remote
    # Local path: "/mnt/storage" or "/"
    return path.rstrip("/") + "/", ""


def _browser_context():
    """Template values for the directory browser on the job form."""
    windows = os.name == "nt"
    if windows:
        local_roots = [drive.replace("\\", "/") for drive in os.listdrives()]
    else:
        local_roots = ["/"]
    return {"is_windows": windows, "local_roots": local_roots}


def _parse_order_by(form):
    field = form.get("order_by_field", "size").strip().lower()
    if field not in {"size", "name", "modtime"}:
        field = "size"

    direction = form.get("order_by_direction", "mixed").strip().lower()
    if direction not in {"asc", "desc", "mixed"}:
        direction = "mixed"

    try:
        mixed_window = int(form.get("order_by_mixed_window", 50))
    except (TypeError, ValueError):
        mixed_window = 50
    mixed_window = max(0, min(100, mixed_window))

    return field, direction, mixed_window


def _parse_compare_method(form):
    method = form.get("compare_method", "default").strip().lower()
    if method not in {"default", "size_only", "checksum", "ignore_existing"}:
        method = "default"
    return method


def _parse_max_delete(form):
    """Delete limit: an int >= -1 (-1 = no limit); 1000 if missing or invalid."""
    try:
        value = int(form.get("max_delete", 1000))
    except (TypeError, ValueError):
        return 1000
    return value if value >= -1 else 1000


def _parse_max_age_hours(form):
    """Hours a job may go without a success; None if blank, invalid or <= 0."""
    try:
        value = int(form.get("max_age_hours", "").strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _parse_bandwidth_rules(form):
    """The job form's bandwidth rules: a list of rule values, None if the form
    didn't include any (leave them alone), or ValueError."""
    raw = form.get("bandwidth_rules")
    if raw is None:
        return None
    return bandwidth.parse_rules(raw, allow_remote_scope=False)


# Form fields that live inside the collapsed "Advanced rclone options" section,
# so a validation error on one of them opens it.
ADVANCED_FIELDS = {"extra_flags"}
# The same for "Advanced restic options".
RESTIC_ADVANCED_FIELDS = {
    "restic_flags", "compression", "read_concurrency", "exclude_larger_than",
    "exclude_if_present", "change_detection",
}
ENGINES = ("rclone", "restic")

_TEXT_FIELDS = (
    "name", "source", "destination", "sync_type", "transfers", "checkers",
    "retries", "order_by_field", "order_by_direction", "order_by_mixed_window",
    "compare_method", "max_delete", "max_age_hours", "max_retries",
    "retry_delay_seconds", "excludes", "extra_flags", "schedule_cron",
)


def _engine_of(job, form=None):
    """The job's engine: fixed once it exists, else what the form chose."""
    if job is not None and job.id is not None:
        return job.engine or "rclone"
    chosen = (form or {}).get("engine") or "rclone"
    return chosen if chosen in ENGINES else "rclone"


def _restic_values(job=None, form=None):
    """The restic fields of the job form, like _form_values."""
    if form is not None:
        options = {
            key: key in form for key in Job.RESTIC_OPTION_DEFAULTS
        }
        return {
            "source_paths": [p for p in form.getlist("source_paths")] or [""],
            "repository_id": form.get("repository_id", type=int),
            "keep_preset": form.get("keep_preset") or "recommended",
            **{name: form.get(name, "") for name in Job.RETENTION_FIELDS},
            "restic_flags": form.get("restic_flags", ""),
            "restic_excludes": form.get("restic_excludes", ""),
            **options,
            **{key: form.get(key, "") for key in Job.RESTIC_SETTING_DEFAULTS},
        }
    if job is not None and job.is_restic:
        retention = {name: getattr(job, name) for name in Job.RETENTION_FIELDS}
        return {
            "source_paths": job.get_source_paths() or [""],
            "repository_id": job.repository_id,
            "keep_preset": restic_jobs.retention_preset(retention),
            **{name: "" if value is None else value for name, value in retention.items()},
            "restic_flags": restic_jobs.format_flags(job.get_restic_flags()),
            "restic_excludes": "\n".join(job.get_excludes()),
            **_setting_texts(job.get_restic_options()),
        }
    return {
        "source_paths": [""],
        "repository_id": None,
        "keep_preset": "recommended",
        **{name: restic_jobs.DEFAULT_RETENTION.get(name, "") for name in Job.RETENTION_FIELDS},
        "restic_flags": "",
        "restic_excludes": "",
        **Job.RESTIC_OPTION_DEFAULTS,
        **_setting_texts(Job.RESTIC_SETTING_DEFAULTS),
    }


def _setting_texts(options):
    """Saved restic options as the form shows them (lists as lines)."""
    values = dict(options)
    values["exclude_if_present"] = "\n".join(options.get("exclude_if_present") or [])
    values["read_concurrency"] = options.get("read_concurrency") or ""
    return values


def _form_values(job=None, form=None):
    """What each field on the job form shows: the submitted text after a
    validation error, else the saved job, else the defaults for a new job."""
    if form is not None:
        return {
            **{k: form.get(k, "") for k in _TEXT_FIELDS},
            "fast_list": "fast_list" in form,
            "preview_deletes": "preview_deletes" in form,
            "auto_resume": "auto_resume" in form,
            "schedule_enabled": "schedule_enabled" in form,
            "engine": _engine_of(job, form),
            **_restic_values(form=form),
        }
    schedule = job.schedule if job else None
    return {
        "engine": _engine_of(job),
        **_restic_values(job),
        "name": job.name if job else "",
        "source": job.source if job else "",
        "destination": job.destination if job else "",
        # Copy never deletes anything, so it is the safe thing to start from.
        "sync_type": job.sync_type if job else "copy",
        "transfers": job.transfers if job else 4,
        "checkers": job.checkers if job else 8,
        "retries": job.retries if job else 3,
        "fast_list": bool(job.fast_list) if job else True,
        "order_by_field": (job.order_by_field if job else None) or "size",
        "order_by_direction": (job.order_by_direction if job else None) or "mixed",
        "order_by_mixed_window": (
            job.order_by_mixed_window
            if job and job.order_by_mixed_window is not None else 50
        ),
        "compare_method": (job.compare_method if job else None) or "default",
        "max_delete": job.max_delete if job and job.max_delete is not None else 1000,
        "max_age_hours": job.max_age_hours if job and job.max_age_hours else "",
        "preview_deletes": job.preview_deletes is not False if job else True,
        "auto_resume": bool(job.auto_resume) if job else False,
        "max_retries": job.max_retries if job else 3,
        "retry_delay_seconds": job.retry_delay_seconds if job else 60,
        "excludes": "\n".join(job.get_excludes()) if job and not job.is_restic else "",
        "extra_flags": _saved_flags_text(job),
        "schedule_cron": schedule.cron_expression if schedule else "",
        "schedule_enabled": schedule.enabled if schedule else True,
    }


def _saved_flags_text(job):
    """The job's saved extra options as flag lines."""
    saved = job.get_extra_flags() if job and not job.is_restic else {}
    if not saved:
        return ""
    try:
        options = extra_flags.load_options(current_app.config["RCLONE_CLIENT"])
    except extra_flags.OptionsUnavailable:
        options = None
    return extra_flags.format_flags(saved, options)


def _available_remotes():
    try:
        rclone = current_app.config["RCLONE_CLIENT"]
        return rclone.list_remotes().get("remotes", [])
    except Exception:
        return []


def _render_form(job, values, errors=None, rules=None, status=200):
    if rules is None:
        rules = (
            [bandwidth.rule_to_dict(r) for r in job.bandwidth_rules] if job else []
        )
    errors = errors or {}
    timezone = current_app.config["SCHEDULER_SERVICE"].timezone
    html = render_template(
        "jobs/form.html",
        job=job,
        f=values,
        errors=errors,
        advanced_open=bool(ADVANCED_FIELDS & set(errors)),
        restic_advanced_open=bool(RESTIC_ADVANCED_FIELDS & set(errors)),
        remotes=_available_remotes(),
        repositories=Repository.query.order_by(Repository.name).all(),
        retention_labels=restic_jobs.RETENTION_LABELS,
        retention_text=restic_jobs.describe_retention,
        compression_modes=restic_jobs.COMPRESSION_MODES,
        compression_help=restic_jobs.COMPRESSION_HELP,
        change_detection=restic_jobs.CHANGE_DETECTION,
        change_detection_help=restic_jobs.CHANGE_DETECTION_HELP,
        bandwidth_rules=rules,
        schedule_tz=str(timezone) if timezone else "the server's local time",
        **_browser_context(),
    )
    return html, status


def _parse_extra_flags(form):
    """(config, errors); config is None to leave the saved flags alone. Fails
    closed: flags are only stored once rclone has confirmed it knows them."""
    if "extra_flags" not in form:
        return None, []
    text = form["extra_flags"]
    if not text.strip():
        return {}, []
    try:
        options = extra_flags.load_options(current_app.config["RCLONE_CLIENT"])
    except extra_flags.OptionsUnavailable:
        return None, [
            "rclone isn't reachable, so these options can't be checked and "
            "weren't saved. Try again once rclone is running, or clear the field."
        ]
    return extra_flags.parse(text, options)


def _parse_schedule(form):
    """(cron text, error); cron is None to leave the schedule alone and ""
    to remove it."""
    if "schedule_cron" not in form:
        return None, None
    cron = " ".join(form["schedule_cron"].split())
    if not cron:
        return "", None
    try:
        cron_trigger(
            cron, timezone=current_app.config["SCHEDULER_SERVICE"].timezone
        )
    except ValueError:
        return cron, (
            "Not a valid cron expression. Use five fields: minute hour "
            "day-of-month month day-of-week, for example 0 2 * * *."
        )
    return cron, None


def _apply_schedule(job, cron, enabled):
    """Create, update or remove the job's schedule the way the Schedules page
    does, so the APScheduler entry follows. The job is already committed."""
    if cron is None:
        return
    svc = current_app.config["SCHEDULER_SERVICE"]
    sched = job.schedule
    if not cron:
        if sched:
            svc.remove_schedule(sched.id)
            db.session.delete(sched)
            db.session.commit()
        return
    if sched is None:
        sched = Schedule(job_id=job.id, cron_expression=cron, enabled=enabled)
        db.session.add(sched)
    elif sched.cron_expression != cron or sched.enabled != enabled:
        sched.cron_expression = cron
        sched.enabled = enabled
        # Changing a schedule shouldn't replay what came due under the old one.
        sched.catch_up_after = datetime.utcnow()
    db.session.commit()
    if sched.enabled:
        svc.add_schedule(sched)
    else:
        svc.remove_schedule(sched.id)


def _parse_restic(form, job):
    """(values to set on the job, errors) for a restic job's own fields."""
    errors = {}
    values = {}
    try:
        values["source_paths"] = restic_jobs.parse_sources(form.getlist("source_paths"))
    except restic_jobs.ResticFormError as exc:
        errors["source_paths"] = str(exc)
    repo = None
    repo_id = form.get("repository_id", type=int)
    if repo_id is not None:
        repo = db.session.get(Repository, repo_id)
    if repo is None:
        errors["repository_id"] = "Choose the repository to back up to."
    values["repository"] = repo
    if repo is not None and repo.kind == "local" and "source_paths" in values:
        from app.services.restic_runner import overlap_reason

        for path in values["source_paths"]:
            reason = overlap_reason(path, repo)
            if reason:
                errors["source_paths"] = reason
                break
    try:
        values["retention"] = restic_jobs.parse_retention(form)
    except restic_jobs.ResticFormError as exc:
        errors["retention"] = str(exc)
    flags, flag_errors = restic_jobs.parse_flags(form.get("restic_flags", ""))
    if flag_errors:
        errors["restic_flags"] = flag_errors
    values["flags"] = flags
    options = {key: key in form for key in Job.RESTIC_OPTION_DEFAULTS}
    if os.name == "nt":
        options["one_file_system"] = False  # restic doesn't support it on Windows
    else:
        options["exclude_cloud_files"] = False  # Windows only
    settings, setting_errors = restic_jobs.parse_backup_settings(form)
    errors.update(setting_errors)
    if "compression" not in errors:
        refusal = restic_jobs.compression_refusal(settings["compression"], repo)
        if refusal:
            errors["compression"] = refusal
    options.update(settings)
    values["options"] = options
    values["excludes"] = [
        p.strip() for p in form.get("restic_excludes", "").split("\n") if p.strip()
    ]
    return values, errors


def _apply_restic(job, values):
    paths = values["source_paths"]
    job.engine = "restic"
    job.source_paths = json.dumps(paths)
    # Code that expects strings keeps working; the UI shows the repository.
    job.source = paths[0]
    job.destination = ""
    job.repository = values["repository"]
    for name, value in values["retention"].items():
        setattr(job, name, value)
    job.restic_flags = json.dumps(values["flags"])
    job.restic_options = json.dumps(values["options"])
    job.exclude_patterns = json.dumps(values["excludes"])
    if not job.snapshot_tag:
        job.snapshot_tag = restic_jobs.new_snapshot_tag()


def _save_job(job):
    """Validate the posted form and write it to ``job`` (a new, unsaved Job on
    create). Returns a response when the form needs fixing, else None."""
    form = request.form
    if _engine_of(job, form) == "restic":
        return _save_restic_job(job)
    excludes = [p.strip() for p in form.get("excludes", "").split("\n") if p.strip()]
    order_by_field, order_by_direction, order_by_mixed_window = _parse_order_by(form)
    try:
        rules = _parse_bandwidth_rules(form)
    except ValueError as exc:
        flash(str(exc), "danger")
        if job.id is None:
            return redirect(url_for("jobs.create_job"))
        return redirect(url_for("jobs.edit_job", job_id=job.id))

    flags, flag_errors = _parse_extra_flags(form)
    cron, cron_error = _parse_schedule(form)
    errors = {}
    if flag_errors:
        errors["extra_flags"] = flag_errors
    if cron_error:
        errors["schedule_cron"] = cron_error
    if errors:
        try:
            editor_rules = json.loads(form.get("bandwidth_rules") or "")
        except ValueError:
            editor_rules = None
        return _render_form(
            job if job.id is not None else None,
            _form_values(form=form),
            errors,
            rules=editor_rules,
            status=400,
        )

    is_new = job.id is None
    job.name = form["name"]
    job.source = form["source"]
    job.destination = form["destination"]
    job.sync_type = form["sync_type"]
    job.transfers = int(form.get("transfers", 4))
    job.checkers = int(form.get("checkers", 8))
    job.fast_list = "fast_list" in form
    job.exclude_patterns = json.dumps(excludes)
    job.retries = int(form.get("retries", 3))
    job.order_by_field = order_by_field
    job.order_by_direction = order_by_direction
    job.order_by_mixed_window = order_by_mixed_window
    job.compare_method = _parse_compare_method(form)
    job.max_delete = _parse_max_delete(form)
    job.preview_deletes = "preview_deletes" in form
    job.max_age_hours = _parse_max_age_hours(form)
    job.auto_resume = "auto_resume" in form
    job.max_retries = int(form.get("max_retries", 3))
    job.retry_delay_seconds = int(form.get("retry_delay_seconds", 60))
    if flags is not None:
        job.extra_flags = json.dumps(flags)
    if rules is not None:
        bandwidth.replace_rules(rules, job=job)
    if is_new:
        db.session.add(job)
    db.session.commit()
    _apply_schedule(job, cron, "schedule_enabled" in form)
    if not is_new:
        current_app.config["BANDWIDTH"].reconcile()
    return None


def _save_restic_job(job):
    """_save_job for a restic backup job."""
    form = request.form
    try:
        rules = _parse_bandwidth_rules(form)
    except ValueError as exc:
        flash(str(exc), "danger")
        if job.id is None:
            return redirect(url_for("jobs.create_job"))
        return redirect(url_for("jobs.edit_job", job_id=job.id))

    values, errors = _parse_restic(form, job)
    cron, cron_error = _parse_schedule(form)
    if cron_error:
        errors["schedule_cron"] = cron_error
    if not form.get("name", "").strip():
        errors["name"] = "Give the job a name."
    if errors:
        try:
            editor_rules = json.loads(form.get("bandwidth_rules") or "")
        except ValueError:
            editor_rules = None
        return _render_form(
            job if job.id is not None else None,
            _form_values(job if job.id is not None else None, form=form),
            errors,
            rules=editor_rules,
            status=400,
        )

    is_new = job.id is None
    job.name = form["name"].strip()
    _apply_restic(job, values)
    job.max_age_hours = _parse_max_age_hours(form)
    job.auto_resume = "auto_resume" in form
    job.max_retries = int(form.get("max_retries", 3))
    job.retry_delay_seconds = int(form.get("retry_delay_seconds", 60))
    if rules is not None:
        bandwidth.replace_rules(rules, job=job)
    if is_new:
        db.session.add(job)
    db.session.commit()
    _apply_schedule(job, cron, "schedule_enabled" in form)
    return None


@jobs_bp.route("/")
def list_jobs():
    from app.services import maintenance

    jobs = Job.query.order_by(Job.created_at.desc()).all()
    forgets = {
        job.id: maintenance.forget_result(maintenance.latest_forget(job.id))
        for job in jobs
        if job.is_restic
    }
    # Why a restic job's snapshots can't be deleted along with it, if so.
    refusals = {
        job.id: maintenance.delete_snapshots_refusal(job.repository)
        for job in jobs
        if job.is_restic and job.repository is not None
    }
    return render_template(
        "jobs/list.html",
        jobs=jobs,
        forgets=forgets,
        refusals={k: v for k, v in refusals.items() if v},
    )


@jobs_bp.route("/create", methods=["GET", "POST"])
def create_job():
    if request.method == "POST":
        job = Job()
        response = _save_job(job)
        if response is not None:
            return response
        flash(f"Job '{job.name}' created.", "success")
        return redirect(url_for("jobs.list_jobs"))
    return _render_form(None, _form_values())


@jobs_bp.route("/<int:job_id>/edit", methods=["GET", "POST"])
def edit_job(job_id):
    job = Job.query.get_or_404(job_id)
    if request.method == "POST":
        response = _save_job(job)
        if response is not None:
            return response
        flash(f"Job '{job.name}' updated.", "success")
        return redirect(url_for("jobs.list_jobs"))
    return _render_form(job, _form_values(job))


@jobs_bp.route("/<int:job_id>/dry-run", methods=["POST"])
def dry_run_job(job_id):
    """Run the job with rclone's --dry-run: shows what would change, changes nothing."""
    job = Job.query.get_or_404(job_id)
    runner = current_app.config["JOB_RUNNER"]
    try:
        run = runner.start_job(job, dry_run=True)
        if run.status == "failed":
            flash(f"The dry run of '{job.name}' could not start. {run.error_message}", "danger")
        else:
            flash(
                f"Dry run of '{job.name}' started. Nothing will be changed.", "info"
            )
    except JobAlreadyRunning as e:
        flash(str(e), "warning")
    except Exception as e:
        flash(f"Failed to start the dry run: {e}", "danger")
    return redirect(url_for("ops.running"))


_NO_REMOTE = re.compile(r"didn't find section in config file(?: \(\"([^\"]*)\"\))?", re.I)
_BAD_PATH = re.compile(
    r"config name needs a trailing|not a valid|invalid (remote|path|name)|couldn't parse|"
    r"failed to parse|unknown backend|didn't find backend",
    re.I,
)


def _rclone_problem(exc):
    """(message, status) for an rclone error while browsing or creating."""
    import requests

    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return "rclone isn't reachable. Check that it's running, then try again.", 503
    text = str(exc)
    missing_remote = _NO_REMOTE.search(text)
    if missing_remote:
        name = missing_remote.group(1)
        return (f"There's no rclone remote called “{name}”." if name
                else "There's no rclone remote with that name."), 400
    if _BAD_PATH.search(text):
        return (
            "rclone can't open this path. Use a remote and a folder, such as "
            "gdrive:Backups, or a folder on this machine."
        ), 400
    return f"rclone couldn't open this folder: {text}", 502


@jobs_bp.route("/api/browse")
def browse_dirs():
    """Return subdirectories of a local or remote path via rclone."""
    path = request.args.get("path", "").strip()
    if not path:
        return jsonify({"error": "path is required"}), 400

    rclone = current_app.config.get("RCLONE_CLIENT")
    if not rclone:
        return jsonify({"error": "rclone not available"}), 503

    try:
        fs, remote = _split_browse_path(path)
        result = rclone.list_dirs(fs, remote)
        # dirsOnly=True already filters to directories, so just extract names
        dirs = sorted(
            item.get("Name") or item.get("Path", "")
            for item in result.get("list", [])
        )
        return jsonify({"dirs": dirs, "path": path})
    except Exception as e:
        # A path typed ahead of time (a folder to be created) is normal; the
        # picker then opens the nearest folder that exists.
        if _MISSING_DIR.search(str(e)):
            return jsonify({"error": "This folder doesn't exist.", "missing": True}), 404
        message, status = _rclone_problem(e)
        return jsonify({"error": message}), status


# Names Windows reserves for devices, with or without an extension.
_RESERVED_NAMES = re.compile(r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?$", re.I)
_BAD_NAME_CHARS = set('/\\<>:"|?*')
MAX_FOLDER_NAME = 255


def folder_name_problem(name):
    """Why ``name`` can't be a new folder's name, or None.

    Strict on every platform: a folder made on a remote may later be
    restored to, or synced with, a Windows PC.
    """
    if not name:
        return "Enter a name for the folder."
    if len(name) > MAX_FOLDER_NAME:
        return f"Keep the name under {MAX_FOLDER_NAME} characters."
    if name in (".", ".."):
        return "Choose another name: . and .. aren't folder names."
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return "The name can't contain control characters."
    if "/" in name or "\\" in name:
        return "The name can't contain / or \\. Create one folder at a time."
    bad = sorted(set(name) & (_BAD_NAME_CHARS - {"/", "\\"}))
    if bad:
        return (
            "The name can't contain " + " ".join(bad)
            + ". Windows doesn't allow these characters in folder names."
        )
    if name != name.rstrip(" ."):
        return "The name can't end with a space or a dot."
    if name != name.lstrip(" "):
        return "The name can't start with a space."
    if _RESERVED_NAMES.match(name):
        return f"{name} is a name Windows reserves. Choose another."
    return None


@jobs_bp.route("/api/mkdir", methods=["POST"])
def make_dir():
    """Create a folder inside the one the picker shows, through rclone."""
    data = request.get_json(silent=True) or request.form
    path = (data.get("path") or "").strip()
    name = data.get("name") or ""
    if not path:
        return jsonify({"error": "Open a folder first."}), 400
    problem = folder_name_problem(name)
    if problem:
        return jsonify({"error": problem}), 400

    rclone = current_app.config.get("RCLONE_CLIENT")
    if not rclone:
        return jsonify({"error": "rclone not available"}), 503
    fs, remote = _split_browse_path(path)
    # A remote's fs is "name:"; a local one is a folder path ending in "/".
    is_local = not fs.endswith(":")
    try:
        listed = rclone.list_dirs(fs, remote).get("list", [])
    except Exception as e:
        if _MISSING_DIR.search(str(e)):
            return jsonify({"error": "The folder being viewed doesn't exist any more."}), 404
        message, status = _rclone_problem(e)
        return jsonify({"error": message}), status
    names = [item.get("Name") or item.get("Path", "") for item in listed]
    windows_local = is_local and os.name == "nt"
    match = next(
        (n for n in names if (n.lower() == name.lower() if windows_local else n == name)),
        None,
    )
    if match is not None:
        return jsonify({"exists": True, "name": match})

    target = f"{remote.rstrip('/')}/{name}" if remote else name
    try:
        rclone.mkdir(fs, target)
    except Exception as e:
        message, status = _rclone_problem(e)
        return jsonify({"error": f"The folder couldn't be created. {message}"}), status

    bucket_based = False
    if not is_local:
        try:
            info = rclone.fsinfo(fs)
            bucket_based = bool((info.get("Features") or {}).get("BucketBased"))
        except Exception:
            bucket_based = False
    return jsonify({"created": True, "name": name, "bucket_based": bucket_based}), 201


@jobs_bp.route("/<int:job_id>/delete", methods=["POST"])
def delete_job(job_id):
    job = Job.query.get_or_404(job_id)
    name = job.name
    repo = job.repository if job.is_restic else None
    # A restic job's snapshots stay in the repository unless the user ticked
    # the box and then confirmed again.
    forget_task = None
    if job.is_restic and request.form.get("delete_snapshots") == "1":
        if request.form.get("confirm_delete_snapshots") != "1":
            flash(
                f"Job '{name}' was not deleted. Confirm that its snapshots should be "
                "deleted too, or untick that box.",
                "warning",
            )
            return redirect(url_for("jobs.list_jobs"))
        status = current_app.config["RESTIC_CLIENT"].status()
        if not status["ok"]:
            flash(f"Job '{name}' was not deleted. restic isn't available: {status['detail']}", "danger")
            return redirect(url_for("jobs.list_jobs"))
        try:
            forget_task = current_app.config["MAINTENANCE"].forget_deleted_job(job)
        except ValueError as exc:
            flash(f"Job '{name}' was not deleted. Its snapshots can't be deleted: {exc}", "danger")
            return redirect(url_for("jobs.list_jobs"))
    # Deleting the row doesn't touch the in-memory scheduler; without this the
    # cron entry would keep firing for a job that no longer exists.
    if job.schedule:
        current_app.config["SCHEDULER_SERVICE"].remove_schedule(job.schedule.id)
    if job.is_restic and job.snapshot_tag:
        # Its snapshots stay (unless deleted above): remember whose they were.
        from app.models import DeletedJob

        record = DeletedJob.query.filter_by(snapshot_tag=job.snapshot_tag).first()
        if record is None:
            record = DeletedJob(snapshot_tag=job.snapshot_tag, name=job.name)
            db.session.add(record)
        record.name = job.name
        record.repository_id = job.repository_id
    db.session.delete(job)
    db.session.commit()
    if forget_task is not None:
        flash(
            f"Job '{name}' deleted. Its snapshots are being deleted from repository "
            f"'{repo.name}'; the repository's maintenance history shows when that's done. "
            "The next prune frees the space they used.",
            "success",
        )
    elif repo is not None:
        flash(
            f"Job '{name}' deleted. Its snapshots are kept in repository '{repo.name}', "
            "under All snapshots.",
            "success",
        )
    else:
        flash(f"Job '{name}' deleted.", "success")
    return redirect(url_for("jobs.list_jobs"))
