"""Snapshots: lists per job and per repository, browsing, restore, download.

Pages reached from a job carry ``?job=<id>``, so links, errors and the
navigation stay with that job.
"""

import json
import os
import posixpath
import re
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from flask import (
    Blueprint,
    Response,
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
from app.models import DeletedJob, Job, Repository, Restore, RunHistory
from app.routes.jobs import _browser_context
from app.services import restic_jobs
from app.services import restores as restore_service
from app.services import snapshots as snap
from app.services.restic_client import get_client
from app.services.restic_runner import APP_TAG

snapshots_bp = Blueprint("snapshots", __name__)

REPO_PREFIX = "/settings/repositories/<int:repo_id>/snapshots"
# A preview of a restore is trusted for this long, and for one restore.
PREVIEW_VALID_SECONDS = 3600
# A finished restore stays on the Running page this long (or until dismissed).
FINISHED_SHOWN_SECONDS = 600


def _service():
    return current_app.config["SNAPSHOTS"]


def _restores():
    return current_app.config["RESTORES"]


def _repo_or_404(repo_id):
    repo = db.session.get(Repository, repo_id)
    if repo is None:
        abort(404)
    return repo


def _context_job():
    """The job a page was reached from (``?job=``), if it still exists."""
    job_id = request.values.get("job", type=int)
    job = db.session.get(Job, job_id) if job_id else None
    return job if job is not None and job.is_restic else None


def _jobs_by_tag():
    return {
        job.snapshot_tag: job
        for job in Job.query.filter(Job.engine == "restic", Job.snapshot_tag.isnot(None))
    }


def _deleted_names():
    return {row.snapshot_tag: row.name for row in DeletedJob.query.all()}


def _runs_by_snapshot(ids):
    if not ids:
        return {}
    rows = RunHistory.query.filter(RunHistory.snapshot_id.in_(list(ids))).all()
    return {run.snapshot_id: run for run in rows}


def _origin(snapshot, jobs_by_tag, deleted=None):
    """(job or None, job name or None, plain words for where it came from)."""
    job = snap.job_for_tags(snapshot["tags"], jobs_by_tag)
    if job is not None:
        return job, job.name, job.name
    deleted = _deleted_names() if deleted is None else deleted
    for tag in snapshot["tags"]:
        if tag in deleted:
            return None, deleted[tag], f"Deleted job: {deleted[tag]}"
    if APP_TAG in snapshot["tags"]:
        return None, None, "A deleted job"
    return None, None, "Not made by this app"


def _safe_next(value, fallback):
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return fallback


def restore_rows(rows):
    """Restores with what pages show about them."""
    jobs = {}
    ids = {row.job_id for row in rows if row.job_id}
    if ids:
        jobs = {job.id: job for job in Job.query.filter(Job.id.in_(ids))}
    return [
        {
            "restore": row,
            "spec": row.get_spec(),
            "summary": row.get_summary(),
            "job": jobs.get(row.job_id),
            "job_name": jobs[row.job_id].name if row.job_id in jobs else row.job_name,
            "what": restore_service.describe_items(row.get_spec()),
            "overwrite_label": restore_service.OVERWRITE_LABELS.get(
                row.get_spec().get("overwrite"), row.get_spec().get("overwrite") or ""
            ),
            "duration": (row.finished_at - row.started_at)
            if row.finished_at and row.started_at else None,
        }
        for row in rows
    ]


_restore_rows = restore_rows  # used by the repository page


def _restic_status():
    return get_client().status()


def _bounce(repo, job):
    """Where to go back to: the job's snapshots, else the repository's."""
    if job is not None:
        return url_for("snapshots.job_snapshots", job_id=job.id), f"Snapshots of {job.name}"
    return url_for("snapshots.repo_snapshots", repo_id=repo.id), f"All snapshots in {repo.name}"


def _unavailable(repo, error, job, status=502):
    back_url, back_label = _bounce(repo, job)
    return render_template(
        "snapshots/unavailable.html",
        repo=repo, error=error, back_url=back_url, back_label=back_label, job=job,
        retry_url=request.full_path if request.method == "GET" else back_url,
        restic=_restic_status(),
    ), status


# --- lists ---


@snapshots_bp.route("/jobs/<int:job_id>/snapshots")
def job_snapshots(job_id):
    job = Job.query.get_or_404(job_id)
    if not job.is_restic:
        abort(404)
    repo = job.repository
    snapshots, error = [], None
    if repo is not None and _restic_status()["ok"]:
        try:
            snapshots = [
                s for s in _service().snapshots(repo, refresh=request.args.get("refresh") == "1")
                if job.snapshot_tag and job.snapshot_tag in s["tags"]
            ]
        except snap.SnapshotError as exc:
            error = exc
    runs = _runs_by_snapshot({s["id"] for s in snapshots})
    retention = job.get_retention()
    return render_template(
        "snapshots/list.html",
        job=job,
        repo=repo,
        snapshots=[{"snapshot": s, "run": runs.get(s["id"]), "job": job, "origin": job.name}
                   for s in snapshots],
        error=error,
        restic=_restic_status(),
        restores=restore_rows(restore_service.recent(job_id=job.id)),
        cached_at=_service().cached_at(repo.id) if repo else None,
        retention_text=restic_jobs.describe_retention(retention) if retention else None,
    )


@snapshots_bp.route(REPO_PREFIX)
def repo_snapshots(repo_id):
    repo = _repo_or_404(repo_id)
    snapshots, error = [], None
    if _restic_status()["ok"]:
        try:
            snapshots = _service().snapshots(repo, refresh=request.args.get("refresh") == "1")
        except snap.SnapshotError as exc:
            error = exc
    jobs_by_tag = _jobs_by_tag()
    deleted = _deleted_names()
    runs = _runs_by_snapshot({s["id"] for s in snapshots})
    rows = []
    for snapshot in snapshots:
        job, _, origin = _origin(snapshot, jobs_by_tag, deleted)
        rows.append({"snapshot": snapshot, "run": runs.get(snapshot["id"]), "job": job, "origin": origin})
    return render_template(
        "snapshots/list.html",
        job=None,
        repo=repo,
        snapshots=rows,
        error=error,
        restic=_restic_status(),
        restores=restore_rows(restore_service.recent(repo_id=repo.id)),
        cached_at=_service().cached_at(repo.id),
        retention_text=None,
    )


@snapshots_bp.route(REPO_PREFIX + "/refresh", methods=["POST"])
def refresh(repo_id):
    repo = _repo_or_404(repo_id)
    _service().invalidate(repo.id)
    return redirect(_safe_next(
        request.form.get("next"), url_for("snapshots.repo_snapshots", repo_id=repo.id)
    ))


# --- browsing ---


def _find_snapshot(repo, snapshot_id):
    """The snapshot, None if it isn't there; raises SnapshotError."""
    if not snap.valid_snapshot_id(snapshot_id):
        abort(404)
    found = _service().find(repo, snapshot_id)
    if found is None:
        # Made since the list was cached?
        _service().invalidate(repo.id)
        found = _service().find(repo, snapshot_id)
    return found


def _start_path(snapshot):
    """Where browsing starts: the folder that was backed up (or the folder
    holding all of them)."""
    paths = [snap.snapshot_path(p, snapshot["windows"]) for p in snapshot["paths"]]
    paths = [p for p in (snap.clean_path(p) for p in paths) if p]
    if not paths:
        return "/"
    if len(paths) == 1:
        return paths[0]
    try:
        return snap.clean_path(posixpath.commonpath(paths)) or "/"
    except ValueError:
        return "/"


def _slug(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text or "").strip("-.")[:40] or "snapshot"


def backed_up_folders():
    """[(job name, folder)] for every restic job, to warn about restoring
    into a folder that is backed up."""
    return [
        (job.name, os.path.normpath(path))
        for job in Job.query.filter(Job.engine == "restic").order_by(Job.name)
        for path in job.get_source_paths()
    ]


def backed_up_by(target, folders):
    """The name of a job whose folders contain ``target``, or None."""
    for name, folder in folders:
        if restore_service._inside(target, folder):
            return name
    return None


def default_target(snapshot, job_name, folders, now=None):
    """A new folder beside the first backed-up folder, e.g.
    ``C:\\Users\\me\\restore-Photos-20261207-1430``, moved further up when
    that would be inside a folder some job backs up."""
    tz = ZoneInfo(current_app.config["TIMEZONE"])
    stamp = (now or datetime.now(tz)).strftime("%Y%m%d-%H%M")
    name = f"restore-{_slug(job_name or 'snapshot-' + snapshot['short_id'])}-{stamp}"
    first = snapshot["paths"][0] if snapshot["paths"] else ""
    native = (
        snap.native_path(snap.snapshot_path(first, snapshot["windows"]), snapshot["windows"])
        if first else None
    )
    candidates = []
    if native:
        folder = os.path.dirname(native.rstrip("\\/")) or native
        while True:
            if os.name == "nt" and re.fullmatch(r"[A-Za-z]:", folder):
                folder += "\\"
            candidates.append(folder)
            up = os.path.dirname(folder.rstrip("\\/"))
            if not up or up == folder.rstrip("\\/") or len(candidates) > 30:
                break
            folder = up
    candidates.append(os.path.expanduser("~") if os.name == "nt" else "/mnt")
    for folder in candidates:
        target = os.path.join(folder, name)
        if backed_up_by(target, folders) is None:
            return target
    return os.path.join(candidates[0], name)


def _original_reason(path, windows):
    if path == "/":
        return "Open a folder first: whole drives can't be restored in place."
    if snap.native_path(path, windows) is None:
        return "This snapshot was made on a different kind of system, so its original location doesn't exist here."
    return None


def _render_browse(repo, snapshot, path, job, notice=None, status=200):
    try:
        page = max(0, int(request.args.get("page", 0)))
    except ValueError:
        page = 0
    listing, error = None, None
    try:
        listing = _service().listing(repo, snapshot, path)
    except snap.SnapshotError as exc:
        error = exc
    owner, owner_name, origin = _origin(snapshot, _jobs_by_tag())
    windows = snapshot["windows"]
    entries = listing.entries[page * snap.PAGE_SIZE:(page + 1) * snap.PAGE_SIZE] if listing else []
    folders = backed_up_folders()
    return render_template(
        "snapshots/browse.html",
        repo=repo,
        snapshot=snapshot,
        job=job,
        owner=owner,
        origin=origin,
        path=path,
        display=snap.display_path(path, windows),
        crumbs=snap.breadcrumbs(path, windows),
        parent_path=posixpath.dirname(path) if path != "/" else None,
        listing=listing,
        entries=entries,
        page=page,
        pages=((len(listing.entries) - 1) // snap.PAGE_SIZE + 1) if listing and listing.entries else 1,
        page_size=snap.PAGE_SIZE,
        error=error,
        notice=notice,
        original_here=snap.native_path(path, windows) if path != "/" else None,
        original_reason=_original_reason(path, windows),
        default_target=default_target(snapshot, owner_name, folders),
        backed_up=[{"job": name, "folder": folder} for name, folder in folders],
        overwrite_labels=restore_service.OVERWRITE_LABELS,
        overwrite_help=restore_service.OVERWRITE_HELP,
        original_overwrite=restore_service.ORIGINAL_OVERWRITE,
        remotes=[],
        restic=_restic_status(),
        **_browser_context(),
    ), status


def _browse_target(repo, snapshot_id, job):
    """(snapshot, None) or (None, an error response in context)."""
    try:
        snapshot = _find_snapshot(repo, snapshot_id)
    except snap.SnapshotError as exc:
        return None, _unavailable(repo, exc, job, status=503 if exc.busy else 502)
    if snapshot is None:
        back_url, _ = _bounce(repo, job)
        flash("That snapshot isn't in the repository any more. It may have been removed by retention.", "warning")
        return None, redirect(back_url)
    return snapshot, None


@snapshots_bp.route(REPO_PREFIX + "/<snapshot_id>/browse")
def browse(repo_id, snapshot_id):
    repo = _repo_or_404(repo_id)
    job = _context_job()
    snapshot, response = _browse_target(repo, snapshot_id, job)
    if response is not None:
        return response
    path = request.args.get("path")
    path = snap.clean_path(path) if path else _start_path(snapshot)
    if path is None:
        abort(404)
    return _render_browse(repo, snapshot, path, job)


# --- restoring ---


def _selected_spec(repo, snapshot, form):
    """The restore spec from the browse page's form. Raises RestoreError."""
    parent = snap.clean_path(form.get("parent") or "")
    if parent is None:
        raise restore_service.RestoreError("That folder isn't a valid path in the snapshot.")
    names = form.getlist("item")
    if not names:
        raise restore_service.RestoreError("Select at least one file or folder to restore.")
    try:
        listing = _service().listing(repo, snapshot, parent)
    except snap.SnapshotError as exc:
        raise restore_service.RestoreError(str(exc)) from exc
    types = {entry["name"]: entry["type"] for entry in listing.entries}
    items = []
    for name in names:
        if name not in types:
            raise restore_service.RestoreError(f"“{name}” isn't in this folder of the snapshot.")
        items.append({"name": name, "type": types[name]})
    mode = form.get("mode")
    overwrite = form.get("overwrite") or restore_service.ORIGINAL_OVERWRITE
    return restore_service.build_spec(
        snapshot, parent, items, mode, target=form.get("target"), overwrite=overwrite, repo=repo,
    )


def _ready():
    status = _restic_status()
    if not status["ok"]:
        return f"restic isn't available: {status['detail']}"
    return None


def _usable_preview(form, repo, snapshot):
    if not (form.get("preview_id") or "").isdigit():
        return None
    preview = db.session.get(Restore, int(form["preview_id"]))
    if (
        preview is None
        or not preview.dry_run
        or preview.status != "completed"
        or preview.repository_id != repo.id
        or preview.snapshot_id != snapshot["id"]
        or preview.get_summary().get("used")
        or (datetime.utcnow() - (preview.finished_at or preview.started_at)).total_seconds()
        > PREVIEW_VALID_SECONDS
    ):
        return None
    return preview


def _replaces(preview):
    return (preview.get_summary().get("actions") or {}).get("updated", 0)


@snapshots_bp.route(REPO_PREFIX + "/<snapshot_id>/restore", methods=["POST"])
def restore(repo_id, snapshot_id):
    repo = _repo_or_404(repo_id)
    job = _context_job()
    snapshot, response = _browse_target(repo, snapshot_id, job)
    if response is not None:
        return response
    form = request.form
    path = snap.clean_path(form.get("parent") or "") or _start_path(snapshot)

    def again(message, level="danger"):
        return _render_browse(repo, snapshot, path, job, notice=(level, message), status=400)

    problem = _ready()
    if problem:
        return again(problem)
    if form.get("preview_id"):
        # Only what was previewed, exactly as previewed.
        preview = _usable_preview(form, repo, snapshot)
        if preview is None:
            return again("Preview the restore again: the earlier preview has expired or was used.", "warning")
        if _replaces(preview) and form.get("confirm") != "1":
            return again("Confirm that existing files may be replaced first.", "warning")
        spec = preview.get_spec()
        preview.summary_json = json.dumps({**preview.get_summary(), "used": True})
        db.session.commit()
    else:
        try:
            spec = _selected_spec(repo, snapshot, form)
        except restore_service.RestoreError as exc:
            return again(str(exc))
        if restore_service.needs_preview(spec):
            return again(
                "That folder already has files, so the restore is previewed first to show "
                "what it would replace. Use Restore again to see the preview.",
                "warning",
            )
    owner, owner_name, _ = _origin(snapshot, _jobs_by_tag())
    row = _restores().start(
        repo, snapshot, spec, job_id=owner.id if owner else None, job_name=owner_name
    )
    message = f"Restoring {restore_service.describe_items(spec)} to {spec['target']}."
    inside = backed_up_by(spec["target"], backed_up_folders())
    if inside and spec["mode"] == restore_service.NEW:
        message += f" That folder is backed up by “{inside}”, so its next backup includes the restored files."
    flash(message, "success")
    return redirect(url_for("ops.running") + f"#restore-{row.id}")


@snapshots_bp.route(REPO_PREFIX + "/<snapshot_id>/restore/preview", methods=["POST"])
def restore_preview(repo_id, snapshot_id):
    """Start a dry run of a restore that may replace files; returns its id.

    ``{"needed": false}`` for a new folder that is missing or empty: it is
    restored without a preview.
    """
    repo = _repo_or_404(repo_id)
    if not snap.valid_snapshot_id(snapshot_id):
        return jsonify(error="Unknown snapshot."), 404
    try:
        snapshot = _service().find(repo, snapshot_id)
    except snap.SnapshotError as exc:
        return jsonify(error=str(exc), bad_password=exc.bad_password), 503 if exc.busy else 502
    if snapshot is None:
        return jsonify(error="That snapshot isn't in the repository any more."), 404
    problem = _ready()
    if problem:
        return jsonify(error=problem), 503
    try:
        spec = _selected_spec(repo, snapshot, request.form)
    except restore_service.SameAsOriginal as exc:
        return jsonify(error=str(exc), switch_to_original=True), 400
    except restore_service.RestoreError as exc:
        return jsonify(error=str(exc)), 400
    if not restore_service.needs_preview(spec):
        return jsonify(needed=False)
    owner, owner_name, _ = _origin(snapshot, _jobs_by_tag())
    row = _restores().start(
        repo, snapshot, spec, job_id=owner.id if owner else None, job_name=owner_name,
        dry_run=True,
    )
    return jsonify(
        needed=True, id=row.id, status_url=url_for("snapshots.restore_status", restore_id=row.id)
    )


def _overwritten_paths(row):
    target = row.get_spec().get("target") or ""
    sep = "\\" if os.name == "nt" else "/"
    return [
        target.rstrip("\\/") + sep + item.lstrip("\\/").replace("\\", sep).replace("/", sep)
        for item in row.get_summary().get("overwritten") or []
    ]


@snapshots_bp.route("/restores/<int:restore_id>.json")
def restore_status(restore_id):
    row = db.session.get(Restore, restore_id)
    if row is None:
        abort(404)
    spec = row.get_spec()
    summary = row.get_summary()
    response = jsonify(
        id=row.id,
        status=row.status,
        dry_run=bool(row.dry_run),
        mode=spec.get("mode"),
        progress=_restores().progress(row.id),
        actions=summary.get("actions") or {},
        newer_on_disk=summary.get("newer_on_disk"),
        existing_dirs=summary.get("existing_dirs") or 0,
        counts={key: summary.get(key) for key in (
            "total_files", "files_restored", "files_skipped", "total_bytes",
            "bytes_restored", "bytes_skipped",
        )},
        overwritten=_overwritten_paths(row),
        paths=restore_service.target_paths(spec) if spec.get("items") else [],
        target=spec.get("target") or "",
        overwrite=spec.get("overwrite"),
        errors=row.errors or 0,
        error_list=summary.get("errors") or [],
        error_message=row.error_message,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@snapshots_bp.route("/restores/<int:restore_id>/stop", methods=["POST"])
def stop_restore(restore_id):
    row = db.session.get(Restore, restore_id)
    if row is None:
        abort(404)
    _restores().stop(row.id)
    db.session.expire(row)
    flash("Restore stopped. Files already written stay where they are.", "info")
    return redirect(_safe_next(request.form.get("next"), url_for("ops.running")))


@snapshots_bp.route("/restores/<int:restore_id>/dismiss", methods=["POST"])
def dismiss_restore(restore_id):
    row = db.session.get(Restore, restore_id)
    if row is None:
        abort(404)
    if row.status != "running":
        row.summary_json = json.dumps({**row.get_summary(), "dismissed": True})
        db.session.commit()
    return redirect(url_for("ops.running", dismissed=1))


@snapshots_bp.route("/restores/")
def list_restores():
    rows = (
        Restore.query.filter(Restore.dry_run.is_(False))
        .order_by(Restore.id.desc()).limit(200).all()
    )
    return render_template("snapshots/restores.html", restores=restore_rows(rows))


@snapshots_bp.route("/restores/<int:restore_id>")
def restore_detail(restore_id):
    row = db.session.get(Restore, restore_id)
    if row is None or row.dry_run:
        abort(404)
    info = restore_rows([row])[0]
    return render_template(
        "snapshots/restore_detail.html",
        row=info,
        r=row,
        paths=restore_service.target_paths(info["spec"]),
        sources=restore_service.original_paths(info["spec"]),
        progress=_restores().progress(row.id),
        snapshot_time=_parse_iso(info["spec"].get("snapshot_time")),
    )


def _parse_iso(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def finished_for_running_page():
    """Restores that ended in the last few minutes and weren't dismissed."""
    from datetime import timedelta

    since = datetime.utcnow() - timedelta(seconds=FINISHED_SHOWN_SECONDS)
    rows = (
        Restore.query.filter(Restore.status != "running", Restore.dry_run.is_(False))
        .filter(Restore.finished_at >= since)
        .order_by(Restore.finished_at.desc()).limit(20).all()
    )
    return [row for row in rows if not row.get_summary().get("dismissed")]


# --- downloads ---


def _content_disposition(name):
    fallback = re.sub(r'[^A-Za-z0-9._ -]+', "_", name).strip() or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


@snapshots_bp.route(REPO_PREFIX + "/<snapshot_id>/download")
def download(repo_id, snapshot_id):
    repo = _repo_or_404(repo_id)
    job = _context_job()
    path = snap.clean_path(request.args.get("path") or "")
    if path is None or path == "/":
        abort(404)
    snapshot, response = _browse_target(repo, snapshot_id, job)
    if response is not None:
        return response
    parent = posixpath.dirname(path)

    def again(error):
        level = "warning" if getattr(error, "busy", False) else "danger"
        return _render_browse(repo, snapshot, parent, job, notice=(level, str(error)), status=502)

    problem = _ready()
    if problem:
        return again(problem)
    service = _service()
    try:
        node = service.node(repo, snapshot, path)
    except snap.SnapshotError as exc:
        return again(exc)
    if node is None:
        abort(404)
    is_dir = node["type"] == "dir"
    name = posixpath.basename(path)
    if snapshot["windows"] and len(name) == 1 and parent == "/":
        name = f"{name}-drive"
    try:
        body = service.open_download(repo, snapshot, path, is_dir)
    except snap.SnapshotError as exc:
        return again(exc)
    filename = f"{name}.zip" if is_dir else name
    response = Response(
        body,
        mimetype="application/zip" if is_dir else "application/octet-stream",
        direct_passthrough=True,
    )
    response.headers["Content-Disposition"] = _content_disposition(filename)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
