from datetime import datetime

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from app.extensions import db
from app.models import Job, Repository
from app.routes.jobs import _browser_context
from app.services import maintenance
from app.services import repositories as repo_service
from app.services.restic_client import ResticNotAvailable, get_client, repo_id_from
from app.services.secrets_store import SecretsError

repositories_bp = Blueprint("repositories", __name__)


def _known_remotes():
    """rclone's remotes, or None when rclone can't be asked."""
    try:
        return current_app.config["RCLONE_CLIENT"].list_remotes().get("remotes", [])
    except Exception:
        return None


def _restic():
    """The restic client, if a usable restic is installed."""
    client = get_client()
    client.require_usable()
    return client


def _render_form(template, status=200, **values):
    remotes = _known_remotes()
    return (
        render_template(
            template,
            kinds=repo_service.KINDS,
            kind_labels=repo_service.KIND_LABELS,
            remotes=remotes or [],
            restic=get_client().status(),
            **_browser_context(),
            **values,
        ),
        status,
    )


def _new_form_values(form=None):
    form = form or {}
    return {
        "kind": form.get("kind") or "local",
        "name": form.get("name", ""),
        "local_path": form.get("local_path", ""),
        "rest_url": form.get("rest_url", ""),
        "rest_username": form.get("rest_username", ""),
        "rclone_remote": form.get("rclone_remote", ""),
        "rclone_path": form.get("rclone_path", "restic"),
        "custom_location": form.get("custom_location", ""),
        "custom_env": form.get("custom_env", ""),
        "append_only": form.get("append_only") in ("1", "on"),
        "mode": form.get("mode") if form.get("mode") in ("new", "existing") else "new",
        "password": form.get("password") or "",
        "saved_password": form.get("saved_password") in ("1", "on"),
    }


@repositories_bp.route("/new")
def new_repository():
    values = _new_form_values()
    values["password"] = repo_service.generate_password()
    return _render_form("repositories/new.html", values=values)


@repositories_bp.route("/new", methods=["POST"])
def create_repository():
    form = request.form
    values = _new_form_values(form)

    def fail(message):
        flash(message, "danger")
        return _render_form("repositories/new.html", status=400, values=values)

    name = values["name"].strip()
    if not name:
        return fail("Give the repository a name.")
    if len(name) > 100:
        return fail("Keep the name under 100 characters.")
    if repo_service.name_taken(name):
        return fail(f"A repository called '{name}' already exists.")
    try:
        kind, location, env, append_only = repo_service.parse_location(
            form, known_remotes=_known_remotes()
        )
    except repo_service.RepoFormError as exc:
        return fail(str(exc))
    owner = repo_service.location_owner(kind, location)
    if owner is not None:
        return fail(f"Repository '{owner.name}' already uses this location.")
    password = values["password"]
    if not password:
        return fail("Enter the repository password.")
    if values["mode"] == "new" and not values["saved_password"]:
        return fail("Confirm that you've saved the password somewhere other than this app.")

    try:
        restic = _restic()
    except ResticNotAvailable as exc:
        return fail(f"restic isn't available: {exc}")

    target = repo_service.target_for(kind, location, env, password)
    started = datetime.utcnow()
    opened = restic.cat_config(target, timeout=repo_service.TEST_TIMEOUT)
    init_result = None
    if values["mode"] == "new":
        # Look before creating: never init over (or next to) an existing repo.
        if opened.outcome in ("ok", "bad_password"):
            return fail(repo_service.ALREADY_THERE)
        if opened.outcome != "no_repo":
            return fail(repo_service.describe(opened, location, mode="new", kind=kind)["message"])
        init_result = restic.init(target, timeout=repo_service.INIT_TIMEOUT)
        if not init_result.ok:
            message = repo_service.describe(init_result, location, kind=kind)["message"]
            return fail(f"The repository could not be created: {message}")
    elif not opened.ok:
        info = repo_service.describe(opened, location, mode="existing", kind=kind)
        if opened.outcome == "no_repo":
            return fail(info["message"] + " To make one, choose “New repository”.")
        return fail(info["message"])
    else:
        twin = repo_service.repo_id_owner(repo_id_from(opened))
        if twin is not None:
            return fail(
                f"This is the same repository as '{twin.name}', which is already in the app."
            )

    repo = Repository(
        name=name,
        kind=kind,
        location=location,
        append_only=append_only,
        status="ok",
        restic_repo_id=repo_id_from(init_result or opened),
        # restic 0.14 and later create format version 2 (the app needs 0.20).
        format_version=2 if init_result is not None else repo_service.format_version_from(opened),
    )
    try:
        repo.set_password(password)
        repo.set_env(env)
    except SecretsError as exc:
        return fail(str(exc))
    db.session.add(repo)
    db.session.flush()
    if init_result is not None:
        repo_service.record_task(repo, "init", init_result, started)
        flash(f"Repository '{name}' created.", "success")
    else:
        repo_service.record_task(repo, "test", opened, started)
        flash(f"Repository '{name}' added and connected.", "success")
    db.session.commit()
    return redirect(url_for("repositories.detail", repo_id=repo.id))


@repositories_bp.route("/test", methods=["POST"])
def test_connection():
    """Open a repository from the add or edit form, without saving anything."""
    form = request.form
    existing = None
    if form.get("repository_id"):
        try:
            existing = db.session.get(Repository, int(form["repository_id"]))
        except ValueError:
            return jsonify(error="Unknown repository."), 400
        if existing is None:
            return jsonify(error="Unknown repository."), 404
    try:
        kind, location, env, _ = repo_service.parse_location(
            form, existing=existing, known_remotes=_known_remotes()
        )
        password = form.get("password") or ""
        if not password and existing is not None:
            password = existing.get_password()
    except repo_service.RepoFormError as exc:
        return jsonify(error=str(exc)), 400
    except SecretsError as exc:
        return jsonify(error=str(exc)), 500
    if not password:
        return jsonify(error="Enter the repository password first."), 400
    try:
        restic = _restic()
    except ResticNotAvailable as exc:
        return jsonify(error=f"restic isn't available: {exc}"), 503

    result = restic.cat_config(
        repo_service.target_for(kind, location, env, password),
        timeout=repo_service.TEST_TIMEOUT,
    )
    mode = form.get("mode") if form.get("mode") in ("new", "existing") else None
    info = repo_service.describe(
        result,
        location,
        mode=mode,
        kind=kind,
        known=bool(existing is not None and existing.restic_repo_id and location == existing.location),
    )
    found = repo_id_from(result)
    if (
        result.ok
        and existing is not None
        and existing.restic_repo_id
        and found
        and found != existing.restic_repo_id
    ):
        info["level"] = "warning"
        info["message"] = (
            "Connected, but this is a different repository from the one saved. "
            "Its snapshots won't be the same."
        )
    return jsonify(info)


def _repo_or_404(repo_id):
    repo = db.session.get(Repository, repo_id)
    if repo is None:
        abort(404)
    return repo


def _maintenance():
    return current_app.config["MAINTENANCE"]


def _task_rows(repo):
    tasks = repo.tasks.limit(20).all()
    job_ids = {task.job_id for task in tasks if task.job_id}
    job_names = (
        dict(db.session.query(Job.id, Job.name).filter(Job.id.in_(job_ids)).all())
        if job_ids
        else {}
    )
    waiting = _maintenance().waiting_reason(repo.id)
    return [
        {
            "task": task,
            "label": maintenance.task_label(task, job_names),
            "summary": maintenance.describe_task(task),
            "duration": (
                task.finished_at - task.started_at
                if task.finished_at and task.started_at and task.status != "skipped"
                else None
            ),
            "waiting": waiting if task.status == "waiting" else None,
        }
        for task in tasks
    ]


def _render_detail(repo, status=200, values=None, mismatch=None, upkeep=None):
    fields = values or repo_service.form_fields(repo)
    fields.setdefault("name", repo.name)
    from app.routes.snapshots import _restore_rows
    from app.services.restores import recent

    queued = _maintenance().queued(repo.id)
    last_backup = repo_service.last_backups([repo.id]).get(repo.id)
    return _render_form(
        "repositories/detail.html",
        status=status,
        repo=repo,
        values=fields,
        tasks=_task_rows(repo),
        schedule=maintenance.schedule(repo, backed_up_at=last_backup),
        check_errors=maintenance.last_check_errors(repo) if repo.status == "check_failed" else [],
        troubleshooting_url=maintenance.TROUBLESHOOTING_URL,
        upkeep=upkeep or {
            "prune_every_days": repo.prune_every_days or 0,
            "prune_max_unused": repo.prune_max_unused or "10%",
            "check_every_days": repo.check_every_days or 0,
            "check_read_data_every_days": repo.check_read_data_every_days or 0,
        },
        queued=queued,
        paused=bool(
            current_app.config.get("SCHEDULER_SERVICE")
            and current_app.config["SCHEDULER_SERVICE"].paused
        ),
        env_names=repo_service.env_names(repo),
        jobs=repo_service.jobs_using(repo),
        last_backup=last_backup,
        mismatch=mismatch,
        restores=_restore_rows(recent(repo_id=repo.id, limit=5)),
    )


@repositories_bp.route("/<int:repo_id>")
def detail(repo_id):
    return _render_detail(_repo_or_404(repo_id))[0]


@repositories_bp.route("/<int:repo_id>", methods=["POST"])
def update(repo_id):
    repo = _repo_or_404(repo_id)
    form = request.form
    values = _new_form_values(form)
    values["append_only"] = form.get("append_only") in ("1", "on")
    values["pack_size_mib"] = form.get("pack_size_mib", "")

    def fail(message, mismatch=None):
        flash(message, "danger" if mismatch is None else "warning")
        return _render_detail(repo, status=400, values=values, mismatch=mismatch)

    name = values["name"].strip()
    if not name:
        return fail("Give the repository a name.")
    if len(name) > 100:
        return fail("Keep the name under 100 characters.")
    if repo_service.name_taken(name, exclude_id=repo.id):
        return fail(f"A repository called '{name}' already exists.")
    try:
        kind, location, env, append_only = repo_service.parse_location(
            form, existing=repo, known_remotes=_known_remotes()
        )
        pack_size = repo_service.parse_pack_size(form.get("pack_size_mib"))
        old_env = repo.get_env()
    except repo_service.RepoFormError as exc:
        return fail(str(exc))
    except SecretsError as exc:
        return fail(str(exc))
    owner = repo_service.location_owner(kind, location, exclude_id=repo.id)
    if owner is not None:
        return fail(f"Not saved. Repository '{owner.name}' already uses this location.")

    moved = (kind, location, env) != (repo.kind, repo.location, old_env)
    new_repo_id = None
    started = datetime.utcnow()
    if moved:
        # Only save a new address that really opens this repository.
        try:
            restic = _restic()
            result = restic.cat_config(
                repo_service.target_for(kind, location, env, repo.get_password()),
                timeout=repo_service.TEST_TIMEOUT,
            )
        except ResticNotAvailable as exc:
            return fail(f"restic isn't available: {exc}")
        except SecretsError as exc:
            return fail(str(exc))
        if not result.ok:
            info = repo_service.describe(result, location, mode="existing", kind=kind)
            return fail(f"Not saved. The new location didn't open: {info['message']}")
        new_repo_id = repo_id_from(result)
        twin = repo_service.repo_id_owner(new_repo_id, exclude_id=repo.id)
        if twin is not None:
            return fail(
                f"Not saved. This is the same repository as '{twin.name}', "
                "which is already in the app."
            )
        if (
            repo.restic_repo_id
            and new_repo_id
            and new_repo_id != repo.restic_repo_id
            and form.get("confirm_other_repo") not in ("1", "on")
        ):
            return fail(
                "This location holds a different repository from the one saved, "
                "so earlier snapshots won't be there. Tick “Use this repository” "
                "and save again if that's what you want.",
                mismatch={"saved": repo.restic_repo_id, "found": new_repo_id},
            )

    repo.name = name
    repo.kind = kind
    repo.location = location
    repo.append_only = append_only
    repo.pack_size_mib = pack_size
    if moved:
        try:
            repo.set_env(env)
        except SecretsError as exc:
            return fail(str(exc))
        repo.restic_repo_id = new_repo_id or repo.restic_repo_id
        repo_service.note_format_version(repo, result)
        repo.status, repo.status_detail = "ok", None
        repo_service.record_task(repo, "test", result, started)
    db.session.commit()
    flash(f"Repository '{name}' saved.", "success")
    return redirect(url_for("repositories.detail", repo_id=repo.id))


@repositories_bp.route("/<int:repo_id>/test", methods=["POST"])
def test_saved(repo_id):
    repo = _repo_or_404(repo_id)
    try:
        restic = _restic()
        target = repo.target()
    except (ResticNotAvailable, SecretsError) as exc:
        flash(str(exc), "danger")
        return redirect(url_for("repositories.detail", repo_id=repo.id))
    started = datetime.utcnow()
    result = restic.cat_config(target, timeout=repo_service.TEST_TIMEOUT)
    info = repo_service.describe(
        result, repo.location, kind=repo.kind, known=bool(repo.restic_repo_id)
    )
    found = repo_id_from(result)
    if result.ok and repo.restic_repo_id and found and found != repo.restic_repo_id:
        info["level"] = "warning"
        info["message"] = (
            "Connected, but this is a different repository from the one saved. "
            "Its snapshots won't be the same."
        )
        repo.status = "unknown"
        repo.status_detail = "A different repository is at this location"
    else:
        repo_service.apply_test_result(repo, result)
    repo_service.record_task(repo, "test", result, started)
    db.session.commit()
    flash(info["message"] + (f" ({info['detail']})" if info["detail"] else ""), info["level"])
    return redirect(url_for("repositories.detail", repo_id=repo.id))


@repositories_bp.route("/<int:repo_id>/password", methods=["POST"])
def show_password(repo_id):
    """The password as JSON for the page's script: never in a URL, the
    session, or a page that a refresh would send again."""
    repo = _repo_or_404(repo_id)
    try:
        response = jsonify(password=repo.get_password())
    except SecretsError as exc:
        response = jsonify(error=str(exc))
        response.status_code = 500
    response.headers["Cache-Control"] = "no-store"
    return response


@repositories_bp.route("/<int:repo_id>/password/change", methods=["POST"])
def change_password(repo_id):
    """Replace the password the app keeps for this repository.

    For when the repository's key was changed outside the app. It must open
    the repository before it is saved; restic's own key is never changed.
    """
    repo = _repo_or_404(repo_id)
    back = redirect(url_for("repositories.detail", repo_id=repo.id) + "#change-password")
    password = request.form.get("new_password") or ""
    if not password:
        flash("Enter the repository's current password.", "danger")
        return back
    try:
        restic = _restic()
        target = repo.target()
    except (ResticNotAvailable, SecretsError) as exc:
        flash(str(exc), "danger")
        return back
    target.password = password
    started = datetime.utcnow()
    result = restic.cat_config(target, timeout=repo_service.TEST_TIMEOUT)
    found = repo_id_from(result)
    if result.outcome == "bad_password":
        repo_service.record_task(repo, "test", result, started, extra={"reason": "password change"})
        db.session.commit()
        flash("That password doesn't open this repository. Nothing was changed.", "danger")
        return back
    if not result.ok:
        info = repo_service.describe(result, repo.location, kind=repo.kind, known=True)
        flash(f"The password couldn't be checked, so it wasn't saved: {info['message']}", "danger")
        return back
    if repo.restic_repo_id and found and found != repo.restic_repo_id:
        flash(
            "That password opens a different repository from the one saved here. "
            "Nothing was changed.",
            "danger",
        )
        return back
    try:
        repo.set_password(password)
    except SecretsError as exc:
        flash(str(exc), "danger")
        return back
    repo_service.apply_test_result(repo, result)
    repo_service.record_task(repo, "test", result, started, extra={"reason": "password change"})
    db.session.commit()
    flash("Saved the new password. It opens the repository.", "success")
    return redirect(url_for("repositories.detail", repo_id=repo.id))


@repositories_bp.route("/remotes")
def list_remotes():
    """rclone's remotes, for refreshing the form's list after adding one."""
    remotes = _known_remotes()
    if remotes is None:
        return jsonify(error="Could not reach rclone."), 502
    return jsonify(remotes=remotes)


@repositories_bp.route("/<int:repo_id>/delete", methods=["POST"])
def delete(repo_id):
    repo = _repo_or_404(repo_id)
    jobs = repo_service.jobs_using(repo)
    if jobs:
        flash(
            f"Repository '{repo.name}' is used by "
            + ", ".join(job.name for job in jobs)
            + ". Move or delete those jobs first.",
            "danger",
        )
        return redirect(url_for("repositories.detail", repo_id=repo.id))
    name = repo.name
    db.session.delete(repo)
    db.session.commit()
    flash(
        f"Repository '{name}' removed from the app. Its data at the location is untouched.",
        "success",
    )
    return redirect(url_for("settings.index") + "#repositories")


@repositories_bp.route("/<int:repo_id>/maintenance", methods=["POST"])
def save_maintenance(repo_id):
    repo = _repo_or_404(repo_id)
    try:
        values = maintenance.parse_settings(request.form)
    except maintenance.MaintenanceFormError as exc:
        flash(str(exc), "danger")
        upkeep = {key: request.form.get(key, "") for key in (
            "prune_every_days", "prune_max_unused", "check_every_days",
            "check_read_data_every_days",
        )}
        return _render_detail(repo, status=400, upkeep=upkeep)
    for key, value in values.items():
        setattr(repo, key, value)
    db.session.commit()
    # With both checks off, the page itself shows the warning.
    flash("Maintenance settings saved.", "success")
    return redirect(url_for("repositories.detail", repo_id=repo.id) + "#maintenance")


@repositories_bp.route("/<int:repo_id>/run/<kind>", methods=["POST"])
def run_now(repo_id, kind):
    """Run check or prune now. It queues behind running backups."""
    repo = _repo_or_404(repo_id)
    back = redirect(url_for("repositories.detail", repo_id=repo.id) + "#maintenance")
    if kind not in ("check", "prune", "read_data"):
        abort(404)
    if kind == "prune" and repo.append_only:
        flash("This repository is append-only: prune runs on the server.", "warning")
        return back
    try:
        _restic()
    except ResticNotAvailable as exc:
        flash(f"restic isn't available: {exc}", "danger")
        return back
    label = maintenance.LABELS[kind]
    if kind in _maintenance().queued(repo.id):
        flash(f"{label} is already queued or running.", "info")
        return back
    task = _maintenance().start(repo.id, kind, manual=True)
    if task is None:
        flash(f"{label} couldn't be started.", "danger")
        return back
    flash(f"{label} started. Its result appears under Maintenance history.", "success")
    return back
