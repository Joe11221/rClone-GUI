import json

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
from app.models import Job, RunHistory
from app.services.suspects import exclude_pattern, restic_exclude_pattern

ops_bp = Blueprint("ops", __name__)


@ops_bp.route("/")
def running():
    from app.models import Restore
    from app.services.restores import describe_items

    active_runs = (
        RunHistory.query.filter_by(status="running")
        .order_by(RunHistory.started_at.desc())
        .all()
    )
    from app.routes.snapshots import finished_for_running_page

    # Restores have their own section; previews (dry runs) aren't listed. A
    # finished one stays a few minutes, so its result can be seen.
    restores = (
        Restore.query.filter(Restore.status == "running", Restore.dry_run.is_(False))
        .order_by(Restore.started_at.desc())
        .all()
    ) + finished_for_running_page()
    return render_template(
        "operations/running.html",
        runs=active_runs,
        restores=[
            {"restore": r, "spec": r.get_spec(), "what": describe_items(r.get_spec()),
             "repo": r.repository, "summary": r.get_summary(),
             "waiting_for": (current_app.config["RESTORES"].progress(r.id) or {}).get("waiting_for")}
            for r in restores
        ],
    )


@ops_bp.route("/start/<int:job_id>", methods=["POST"])
def start_job(job_id):
    job = Job.query.get_or_404(job_id)
    runner = current_app.config["JOB_RUNNER"]
    override = request.form.get("override") == "1"
    try:
        run = runner.start_job(
            job,
            triggered_by="manual_override" if override else "manual",
            allow_deletes=override,
        )
        if run.status == "held":
            flash(f"Job '{job.name}' was not started. {run.error_message}", "warning")
        elif run.status == "failed":
            flash(f"Job '{job.name}' could not start. {run.error_message}", "danger")
        elif run.is_restic:
            flash(f"Backup '{job.name}' started.", "success")
        else:
            flash(
                f"Job '{job.name}' started (rclone job #{run.rclone_jobid}).",
                "success",
            )
    except Exception as e:
        flash(f"Failed to start job: {e}", "danger")
    return redirect(url_for("ops.running"))


@ops_bp.route("/stop/<int:run_id>", methods=["POST"])
def stop_job(run_id):
    run = RunHistory.query.get_or_404(run_id)
    runner = current_app.config["JOB_RUNNER"]
    runner.stop_job(run)
    if run.is_restic and run.status == "running":
        flash("Stopping the backup. It will show as stopped in a moment.", "info")
    else:
        flash("Job stopped.", "info")
    return redirect(url_for("ops.running"))


@ops_bp.route("/resume/<int:run_id>", methods=["POST"])
def resume_run(run_id):
    run = RunHistory.query.get_or_404(run_id)
    if run.status not in ("failed", "interrupted") or run.is_dry_run:
        flash("Only failed or interrupted runs can be resumed.", "warning")
        return redirect(url_for("history.detail", run_id=run_id))

    if run.job and RunHistory.query.filter_by(retry_of_run_id=run.id).first():
        flash("This run was already resumed.", "warning")
        return redirect(url_for("history.detail", run_id=run_id))

    if run.guard:
        flash("A safety check stopped this run; use Run anyway instead.", "warning")
        return redirect(url_for("history.detail", run_id=run_id))

    job = run.job
    if not job:
        flash("Cannot resume: job has been deleted.", "danger")
        return redirect(url_for("history.detail", run_id=run_id))

    if run.is_restic and not run.can_resume:
        flash(
            "This backup failed because the repository's password is wrong or the "
            "repository couldn't be found. Fix that on the repository's page first.",
            "warning",
        )
        return redirect(url_for("history.detail", run_id=run_id))

    runner = current_app.config["JOB_RUNNER"]
    new_run = runner._resume_run(run, reason="manual_resume")
    if new_run and new_run.status == "held":
        flash(f"Job '{job.name}' was not resumed. {new_run.error_message}", "warning")
        return redirect(url_for("history.detail", run_id=new_run.id))
    if new_run and new_run.status == "failed":
        flash(f"Job '{job.name}' could not resume. {new_run.error_message}", "danger")
        return redirect(url_for("history.detail", run_id=new_run.id))
    if new_run:
        flash(f"Job '{job.name}' resumed as Run #{new_run.id}.", "success")
        return redirect(url_for("ops.running"))
    else:
        flash("Failed to resume job.", "danger")
        return redirect(url_for("history.detail", run_id=run_id))


@ops_bp.route("/status/<int:run_id>")
def job_status(run_id):
    run = RunHistory.query.get_or_404(run_id)
    rclone = current_app.config["RCLONE_CLIENT"]

    result = {
        "run_id": run.id,
        "job_name": run.job.name if run.job else "Unknown",
        "status": run.status,
        "started_at": run.started_at.isoformat() if run.started_at else None,
    }

    restic = current_app.config["JOB_RUNNER"].restic
    if run.is_restic and run.status == "running" and restic is not None:
        result["phase"] = restic.phase(run.id)
        result["stats"] = restic.progress(run.id)
    elif run.rclone_jobid and run.status == "running":
        try:
            rc_status = rclone.job_status(run.rclone_jobid)
            result["rclone"] = rc_status
        except Exception as e:
            result["error"] = str(e)

        # Get per-job stats
        if run.stats_group:
            try:
                stats = rclone.get_stats(group=run.stats_group)
                result["stats"] = stats
            except Exception:
                pass

    return jsonify(result)


@ops_bp.route("/exclude/<int:run_id>", methods=["POST"])
def exclude_directory(run_id):
    """Add a directory seen during a run to its job's exclude list.

    The running transfer isn't changed; the rule applies from the next run.
    """
    run = RunHistory.query.get_or_404(run_id)
    raw = (request.get_json(silent=True) or {}).get("path") or ""
    if run.job and run.job.is_restic:
        # restic matches patterns against absolute paths.
        pattern = restic_exclude_pattern(raw)
        directory = pattern
    else:
        directory = raw.strip("/")
        pattern = exclude_pattern(directory) if directory else ""
    if not run.job or not directory:
        return jsonify(error="A job and a directory are required."), 400

    excludes = run.job.get_excludes()
    added = pattern not in excludes
    if added:
        run.job.exclude_patterns = json.dumps([*excludes, pattern])
        db.session.commit()
    return jsonify(pattern=pattern, added=added)
