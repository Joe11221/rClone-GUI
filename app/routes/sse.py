import json
import time

from flask import Blueprint, Response, current_app, stream_with_context

sse_bp = Blueprint("sse", __name__)


@sse_bp.route("/api/events")
def stream():
    """SSE endpoint that polls rclone directly — no background threads.

    restic backups aren't in rclone: their progress comes from what the
    backup's own greenlet last read, in the same fields.
    """
    rclone = current_app.config["RCLONE_CLIENT"]
    job_runner = current_app.config["JOB_RUNNER"]
    restic = job_runner.restic
    restores = current_app.config.get("RESTORES")

    def restore_progress():
        """Restores have their own section on the Running page; they are
        never counted as runs."""
        if restores is None:
            return {}
        progress = {}
        for restore_id in restores.running_ids():
            stats = restores.progress(restore_id)
            if stats is not None:
                progress[str(restore_id)] = stats
        return progress

    def generate():
        while True:
            try:
                active_runs = dict(job_runner._active_runs)
                restic_runs = list(restic.active) if restic is not None else []

                restoring = restore_progress()
                if not active_runs and not restic_runs and not restoring:
                    # Nothing running — send minimal keepalive, sleep longer
                    payload = json.dumps(
                        {"runs": {}, "active_count": 0, "total_speed": 0, "total_bytes": 0,
                         "restores": {}, "restore_count": 0}
                    )
                    yield f"data: {payload}\n\n"
                    time.sleep(5)
                    continue

                # Poll stats only for our app's runs
                run_stats = {}
                total_speed = 0
                total_bytes = 0

                for run_id, rclone_jobid in active_runs.items():
                    if job_runner.is_previewing(run_id):
                        # A dry run counting deletions: its counters aren't
                        # progress, so send only the phase.
                        run_stats[str(run_id)] = {
                            "phase": "preview",
                            "stats": None,
                            "rclone_jobid": rclone_jobid,
                            "suspects": [],
                        }
                        continue
                    stats_group = f"job_{run_id}"
                    try:
                        stats = rclone.get_stats(group=stats_group)
                        run_stats[str(run_id)] = {
                            "phase": None,
                            "stats": stats,
                            "rclone_jobid": rclone_jobid,
                            "suspects": job_runner.suspects.top(run_id),
                        }
                        total_speed += stats.get("speed", 0) or 0
                        total_bytes += stats.get("bytes", 0) or 0
                    except Exception:
                        pass

                restic_count = 0
                for run_id in restic_runs:
                    phase = restic.phase(run_id)
                    stats = None if phase else restic.progress(run_id)
                    if phase is None and stats is None:
                        continue  # finished since the list was taken
                    run_stats[str(run_id)] = {
                        "phase": phase,
                        "stats": stats,
                        "rclone_jobid": None,
                        "suspects": [],
                    }
                    restic_count += 1
                    if stats:
                        # Bytes restic has read aren't bytes sent, so they stay
                        # out of the "transferred" total.
                        total_speed += stats.get("speed", 0) or 0

                payload = json.dumps(
                    {
                        "runs": run_stats,
                        # Waiting backups count: the dashboard lists them.
                        "active_count": len(active_runs) + restic_count,
                        "total_speed": total_speed,
                        "total_bytes": total_bytes,
                        "restores": restoring,
                        "restore_count": len(restoring),
                        "timestamp": time.time(),
                    }
                )
                yield f"data: {payload}\n\n"
                time.sleep(2)

            except GeneratorExit:
                return
            except Exception:
                yield "data: {}\n\n"
                time.sleep(5)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
