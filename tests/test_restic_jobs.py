"""restic backup jobs: the job form, the runner, recovery, health and pages.

The runner tests use FakeRestic (tests/fake_restic.py); the real binary is
exercised in test_restic_integration.py.
"""

import json
import os
from datetime import datetime, timedelta

import gevent
import pytest

from app.extensions import db
from app.models import BandwidthRule, Job, RepoTask, Repository, RunError, RunHistory
from app.services import health, restic_jobs
from app.services.restic_client import ResticProcess
from app.services.restic_runner import check_sources, progress_from

SNAPSHOT = "0123456789abcdef" * 4


@pytest.fixture()
def restic(fake_rclone, fake_restic):
    return fake_restic


@pytest.fixture()
def events(app):
    seen = []
    app.config["EVENTS"].subscribe(lambda name, data: seen.append((name, data)))
    return seen


@pytest.fixture()
def folders(tmp_path):
    a, b = tmp_path / "photos", tmp_path / "docs"
    for folder, name in ((a, "x.jpg"), (b, "y.txt")):
        folder.mkdir()
        (folder / name).write_text("data", encoding="utf-8")
    return [str(a), str(b)]


def add_repo(app, location, **fields):
    with app.app_context():
        repo = Repository(
            name=fields.pop("name", "Home"),
            kind=fields.pop("kind", "local"),
            location=str(location),
            status="ok",
            **fields,
        )
        repo.set_password("repo-secret-pw")
        db.session.add(repo)
        db.session.commit()
        return repo.id


def add_job(app, repo_id, paths, **fields):
    with app.app_context():
        job = Job(
            name=fields.pop("name", "Laptop"),
            source=paths[0],
            destination="",
            engine="restic",
            repository_id=repo_id,
            source_paths=json.dumps(paths),
            snapshot_tag=fields.pop("snapshot_tag", "rcgui-test0001"),
            keep_daily=7, keep_weekly=4, keep_monthly=12,
            **fields,
        )
        db.session.add(job)
        db.session.commit()
        return job.id


def summary(**overrides):
    data = {
        "message_type": "summary", "files_new": 2, "files_changed": 1,
        "files_unmodified": 5, "data_added": 4096, "total_files_processed": 8,
        "total_bytes_processed": 9000, "snapshot_id": SNAPSHOT,
    }
    data.update(overrides)
    return data


STATUS = {
    "message_type": "status", "percent_done": 0.5, "total_files": 8,
    "files_done": 4, "total_bytes": 9000, "bytes_done": 4500,
    "seconds_remaining": 3, "current_files": ["/a/x.jpg"],
}


def runner_of(app):
    return app.config["JOB_RUNNER"]


def start(app, job_id, **kwargs):
    """Start the job, wait for the backup to end, return the run's id."""
    with app.app_context():
        job = db.session.get(Job, job_id)
        run = runner_of(app).start_job(job, **kwargs)
        run_id = run.id
    runner_of(app).restic.wait(run_id, timeout=60)
    return run_id


def get_run(app, run_id):
    with app.app_context():
        run = db.session.get(RunHistory, run_id)
        db.session.expunge(run)
        return run


def backup_call(restic):
    calls = [c for c in restic.calls() if c["argv"][0] == "backup"]
    assert calls, restic.calls()
    return calls[-1]


def wait_for(predicate, timeout=15):
    for _ in range(int(timeout / 0.05)):
        if predicate():
            return True
        gevent.sleep(0.05)
    return predicate()


# --- A backup from start to finish ---


def test_backup_completes_with_snapshot_and_stats(app, restic, folders, tmp_path, events):
    restic.on("backup", stdout=[STATUS, summary()])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders, exclude_patterns='["*.tmp"]')

    run = get_run(app, start(app, job_id))
    assert run.status == "completed"
    assert run.engine == "restic"
    assert run.snapshot_id == SNAPSHOT
    assert (run.bytes_transferred, run.files_transferred, run.checks) == (4096, 3, 8)
    assert run.errors == 0 and run.error_message is None

    call = backup_call(restic)
    argv = call["argv"]
    assert argv[:2] == ["backup", "--json"]
    assert argv[argv.index("--host") + 1] == app.config["RESTIC_CLIENT"].host
    tags = [argv[i + 1] for i, a in enumerate(argv) if a == "--tag"]
    assert tags == ["rcgui", "rcgui-test0001"]
    assert "--exclude-caches" in argv
    assert argv[argv.index("--exclude") + 1] == "*.tmp"
    assert argv[argv.index("--retry-lock") + 1] == "5m"
    assert argv[argv.index("--") + 1:] == folders
    # Secrets only through the environment.
    assert call["env"]["RESTIC_PASSWORD"] == "repo-secret-pw"
    assert "repo-secret-pw" not in " ".join(argv)
    assert "repo-secret-pw" not in run.config_snapshot
    snapshot = json.loads(run.config_snapshot)
    assert snapshot["engine"] == "restic"
    assert snapshot["paths"] == folders
    assert snapshot["retention"] == {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 12}

    finished = [d for n, d in events if n == "run_finished"]
    assert finished[-1]["status"] == "completed"
    assert finished[-1]["engine"] == "restic"
    # Never in the rclone tracking the desktop watchdog clears.
    assert runner_of(app)._active_runs == {}
    assert not runner_of(app).restic.has_active()


def test_partial_backup_is_completed_with_errors_and_warning(app, restic, folders, tmp_path):
    error = {
        "message_type": "error",
        "error": {"message": r"open \\?\C:\a\locked.txt: The process cannot access the file"},
        "during": "archival",
        "item": r"C:\a\locked.txt",
    }
    restic.on(
        "backup",
        stdout=[summary()],
        stderr=[
            error,
            "/gone does not exist, skipping",
            {"message_type": "exit_error", "code": 3,
             "message": "Warning: at least one source file could not be read"},
        ],
        exit=3,
    )
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run = get_run(app, start(app, job_id))

    assert run.status == "completed"
    assert run.snapshot_id == SNAPSHOT
    assert run.errors == 2
    assert run.error_message == "Backed up, but 2 files couldn't be read."
    with app.app_context():
        rows = RunError.query.filter_by(run_id=run.id).order_by(RunError.id).all()
        assert [r.path for r in rows] == [r"C:\a\locked.txt", "/gone"]
        assert "\\\\?\\" not in rows[0].message
        job = db.session.get(Job, job_id)
        report, _ = health.current_report("UTC", 60)
        entry = next(e for e in report["jobs"] if e.job_id == job.id)
    assert entry.state == "warning"
    assert entry.detail == "Last backup skipped 2 unreadable files."


@pytest.mark.parametrize(
    "code, message, expected",
    [
        (12, "wrong password or no key found", "Wrong repository password"),
        (10, "repository does not exist", "Repository not found at"),
        (11, "unable to create lock", "Repository is locked by another operation"),
        (1, "something broke", "something broke"),
    ],
)
def test_failures_map_to_plain_messages(app, restic, folders, tmp_path, code, message, expected):
    restic.fail("backup", code, message)
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run = get_run(app, start(app, job_id))
    assert run.status == "failed"
    assert run.error_message.startswith(expected)
    assert run.snapshot_id is None


def test_retry_on_exit_1_but_never_on_wrong_password(app, restic, folders, tmp_path, monkeypatch):
    scheduled = []
    monkeypatch.setattr(
        runner_of(app), "_schedule_retry", lambda run, delay: scheduled.append(run.id)
    )
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders, auto_resume=True, max_retries=3)

    restic.fail("backup", 12, "wrong password or no key found")
    start(app, job_id)
    assert scheduled == []

    restic.fail("backup", 1, "network went away")
    run_id = start(app, job_id)
    assert scheduled == [run_id]


def test_dry_run_records_no_snapshot(app, restic, folders, tmp_path, events):
    # restic reports the id the snapshot would have had.
    restic.on("backup", stdout=[summary(dry_run=True)])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, [folders[0], str(tmp_path / "missing")])
    run = get_run(app, start(app, job_id, dry_run=True))
    assert run.status == "completed" and run.is_dry_run
    assert run.snapshot_id is None
    assert "--dry-run" in backup_call(restic)["argv"]
    # Dry runs skip the source checks, and nobody is notified.
    assert not [d for n, d in events if n == "run_finished"]


def test_restic_missing_fails_the_run(app, fake_rclone, folders, tmp_path):
    app.config["RESTIC_CLIENT"].binary = str(tmp_path / "no-restic")
    app.config["RESTIC_CLIENT"]._status = {"until": 0.0, "value": None}
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run = get_run(app, start(app, job_id))
    assert run.status == "failed"
    assert run.error_message.startswith("restic isn't available")


# --- Preflight ---


def test_empty_folder_holds_the_backup(app, restic, folders, tmp_path, events):
    empty = tmp_path / "share"
    empty.mkdir()
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, [folders[0], str(empty)])
    run = get_run(app, start(app, job_id))
    assert run.status == "held" and run.guard == "source_empty"
    assert str(empty) in run.error_message
    assert not [c for c in restic.calls() if c["argv"][0] == "backup"]
    assert [d["guard"] for n, d in events if n == "run_held"] == ["source_empty"]


def test_missing_folder_holds_and_run_anyway_overrides(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, [folders[0], str(tmp_path / "gone")])
    held = get_run(app, start(app, job_id))
    assert held.status == "held" and held.guard == "source_unreachable"

    run = get_run(app, start(app, job_id, triggered_by="manual_override", allow_deletes=True))
    assert run.status == "completed"


def test_repository_inside_a_source_is_held(tmp_path):
    source = tmp_path / "data"
    (source / "restic-repo").mkdir(parents=True)
    repo = Repository(kind="local", location=str(source / "restic-repo"))
    guard, reason = check_sources([str(source)], repo)
    assert guard == "source_contains_repo"
    assert "inside" in reason
    # A source inside the repository folder too.
    assert check_sources([str(source / "restic-repo")], Repository(kind="local", location=str(source)))[0] == "source_contains_repo"
    # Remote repositories can't overlap a folder here.
    assert check_sources([str(source)], Repository(kind="rest", location="rest:http://pi:8000/")) is None


# --- Stop, the repo gate, progress ---


def test_stop_records_stopped_and_clears_the_lock(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[STATUS], sleep=30)
    restic.on("unlock")
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    with app.app_context():
        run = runner_of(app).start_job(db.session.get(Job, job_id))
        run_id = run.id
        restic_runner = runner_of(app).restic
        assert wait_for(lambda: restic_runner.active[run_id].process is not None)
        runner_of(app).stop_job(run)
    assert get_run(app, run_id).status == "stopped"

    def unlocked():
        with app.app_context():
            return RepoTask.query.filter_by(repository_id=repo_id, kind="unlock").count() == 1

    assert wait_for(unlocked)
    assert "unlock" in restic.commands()


def test_backup_waits_while_maintenance_holds_the_repo(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    gate = app.config["REPO_GATE"]
    # Stand in for an exclusive task (phase 3 adds them).
    state = gate._state(repo_id)
    state.exclusive = (("prune", 1), "Prune")

    with app.app_context():
        run = runner_of(app).start_job(db.session.get(Job, job_id))
        run_id = run.id
        assert run.phase == "waiting"
    gevent.sleep(0.2)
    assert runner_of(app).restic.phase(run_id) == "waiting"
    assert not [c for c in restic.calls() if c["argv"][0] == "backup"]

    state.exclusive = None
    gate._notify(repo_id, state)
    runner_of(app).restic.wait(run_id, timeout=60)
    run = get_run(app, run_id)
    assert run.status == "completed" and run.phase is None


def test_progress_uses_the_running_page_fields():
    stats = progress_from(STATUS, 1500.0)
    assert stats == {
        "engine": "restic", "stage": "running", "notice": None, "bytes": 4500, "totalBytes": 9000, "eta": 3,
        "transfers": 4, "totalTransfers": 8, "transferring": [{"name": "/a/x.jpg"}],
        "speed": 1500.0, "errors": 0, "percent": 50.0, "noScan": False,
    }


def test_stream_keeps_only_the_summary_when_asked(app, restic):
    lines = [dict(STATUS, files_done=i) for i in range(50)] + [summary()]
    restic.on("backup", stdout=lines)
    client = app.config["RESTIC_CLIENT"]
    process = client.spawn(None, ["backup"], keep_output=False)
    seen = sum(1 for m in process.messages if m["message_type"] == "status")
    result = process.wait()
    assert seen == 50
    assert isinstance(process, ResticProcess)
    assert process._stdout_messages == [] and process._stdout_text == []
    assert process.summary["snapshot_id"] == SNAPSHOT
    assert process.last_status["files_done"] == 49
    assert result.messages == [process.summary]


# --- Restart recovery ---


def make_lost_run(app, job_id, **fields):
    with app.app_context():
        run = RunHistory(job_id=job_id, status="running", engine="restic", **fields)
        db.session.add(run)
        db.session.commit()
        return run.id


def test_lost_backup_resumes_after_restart(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    restic.on("unlock")
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders, auto_resume=True, max_retries=2)
    lost_id = make_lost_run(app, job_id)

    with app.app_context():
        runner_of(app).restore_active_runs()
        resumed = RunHistory.query.filter_by(retry_of_run_id=lost_id).one()
        resumed_id = resumed.id
    runner_of(app).restic.wait(resumed_id, timeout=60)

    lost, resumed = get_run(app, lost_id), get_run(app, resumed_id)
    assert lost.status == "interrupted"
    assert "app stopped" in lost.error_message
    assert resumed.status == "completed" and resumed.triggered_by == "startup_resume"
    assert resumed.engine == "restic" and resumed.retry_count == 1

    def unlocked():
        with app.app_context():
            return RepoTask.query.filter_by(kind="unlock").count() == 1

    assert wait_for(unlocked)


def test_lost_backup_without_auto_resume_fails(app, restic, folders, tmp_path):
    restic.on("unlock")
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    lost_id = make_lost_run(app, job_id)
    with app.app_context():
        runner_of(app).restore_active_runs()
    assert get_run(app, lost_id).status == "failed"


def test_rclone_restart_leaves_restic_runs_alone(app, restic, folders, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders, auto_resume=True)
    lost_id = make_lost_run(app, job_id)
    with app.app_context():
        runner_of(app).restore_active_runs(engine="rclone")
    assert get_run(app, lost_id).status == "running"
    assert restic.calls() == []


def test_orphaned_restic_run_is_reaped(app, fake_rclone, restic, folders, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    lost_id = make_lost_run(app, job_id)
    with app.app_context():
        runner_of(app).check_and_update_runs()
    run = get_run(app, lost_id)
    assert run.status == "failed" and run.error_message == "Lost track of this backup."


# --- Bandwidth ---


def test_bandwidth_limit_applied_at_start_and_restic_ignored_by_rclone_limiter(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, "rclone:b2:bucket/restic", kind="rclone")
    job_id = add_job(app, repo_id, folders)
    with app.app_context():
        db.session.add_all([
            # Global, scoped to the b2 remote: 2 MiB/s
            BandwidthRule(limit_value=2, limit_unit="MiB", scope="remotes", remotes='["b2"]'),
            # This job's own rule: 512 KiB/s, the lowest
            BandwidthRule(job_id=job_id, limit_value=512, limit_unit="KiB"),
            # Another remote: ignored
            BandwidthRule(limit_value=10, limit_unit="KiB", scope="remotes", remotes='["gdrive"]'),
        ])
        db.session.commit()
    start(app, job_id)
    argv = backup_call(restic)["argv"]
    assert argv[argv.index("--limit-upload") + 1] == "512"

    # A running restic backup doesn't feed rclone's shared limiter.
    make_lost_run(app, job_id)
    with app.app_context():
        assert app.config["BANDWIDTH"]._running_jobs() == []


# --- Health (restic-only rules) ---

NOW = datetime(2026, 3, 10, 12, 0)


def _run(status="completed", errors=0, **kw):
    return RunHistory(
        id=kw.pop("id", 1), status=status, errors=errors,
        started_at=NOW - timedelta(hours=1), finished_at=NOW - timedelta(minutes=50), **kw
    )


def test_completed_with_errors_warns_only_for_restic():
    restic_job = Job(id=1, name="R", source="/a", destination="", engine="restic", created_at=NOW)
    rclone_job = Job(id=2, name="C", source="/a", destination="b2:x", created_at=NOW)
    warn = health.evaluate_job(restic_job, [_run(errors=3)], NOW, None, timedelta(0))
    assert warn.state == "warning"
    assert warn.detail == "Last backup skipped 3 unreadable files."
    same = health.evaluate_job(rclone_job, [_run(errors=3)], NOW, None, timedelta(0))
    assert same.state == "healthy"


def test_failed_repository_check_makes_its_jobs_failing():
    job = Job(id=1, name="R", source="/a", destination="", engine="restic", created_at=NOW)
    repo = Repository(status="check_failed", status_detail="pack 1234 is damaged")
    entry = health.evaluate_job(job, [_run()], NOW, None, timedelta(0), repo=repo)
    assert entry.state == "failing"
    assert entry.detail == "pack 1234 is damaged. See the repository page."
    assert entry.cause == "repo_check"
    # Not for rclone jobs, whatever is passed.
    rclone_job = Job(id=2, name="C", source="/a", destination="b2:x", created_at=NOW)
    assert health.evaluate_job(rclone_job, [_run()], NOW, None, timedelta(0), repo=repo).state == "healthy"


# --- Job form ---


def restic_form(repo_id, paths, **overrides):
    form = {
        "engine": "restic",
        "name": "Laptop",
        "source_paths": paths,
        "repository_id": str(repo_id),
        "keep_preset": "recommended",
        "exclude_caches": "on",
        "restic_excludes": "*.tmp\nnode_modules\n",
        "restic_flags": "--exclude-file excludes.txt\n--verbose=2",
        "max_retries": "3",
        "retry_delay_seconds": "60",
    }
    form.update(overrides)
    return form


def test_create_page_offers_both_engines(client, restic):
    page = client.get("/jobs/create").get_data(as_text=True)
    assert "What kind of job is this?" in page
    assert "restic backup" in page and "Folders to back up" in page
    assert "Advanced restic options" in page


def test_create_restic_job(app, client, restic, folders, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo")
    response = client.post("/jobs/create", data=restic_form(repo_id, folders))
    assert response.status_code == 302, response.get_data(as_text=True)
    with app.app_context():
        job = Job.query.one()
        assert job.engine == "restic" and job.is_restic
        assert job.get_source_paths() == [os.path.normpath(p) for p in folders]
        assert job.source == os.path.normpath(folders[0]) and job.destination == ""
        assert job.repository_id == repo_id
        assert job.get_retention() == {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 12}
        assert job.snapshot_tag.startswith("rcgui-") and len(job.snapshot_tag) == 14
        assert job.get_excludes() == ["*.tmp", "node_modules"]
        assert job.get_restic_flags() == ["--exclude-file", "excludes.txt", "--verbose=2"]
        assert job.get_restic_options()["exclude_caches"] is True
        tag = job.snapshot_tag
        job_id = job.id

    # Editing keeps the engine and the tag, whatever the form says.
    form = restic_form(repo_id, folders[:1], engine="rclone", keep_preset="all")
    assert client.post(f"/jobs/{job_id}/edit", data=form).status_code == 302
    with app.app_context():
        job = db.session.get(Job, job_id)
        assert job.engine == "restic" and job.snapshot_tag == tag
        assert job.get_retention() == {}
        assert len(job.get_source_paths()) == 1

    page = client.get(f"/jobs/{job_id}/edit").get_data(as_text=True)
    assert "restic backup" in page and "can't be changed" in page
    assert "Existing snapshots stay in" in page
    listing = client.get("/jobs/").get_data(as_text=True)
    # The delete dialog keeps snapshots unless asked (filled in by jobdelete.js).
    assert ">backup<" in listing and "Also delete this job's snapshots" in listing


@pytest.mark.parametrize(
    "overrides, field, message",
    [
        ({"source_paths": [""]}, "source_paths", "Add at least one folder"),
        ({"source_paths": ["relative/folder"]}, "source_paths", "full folder paths"),
        ({"source_paths": ["gdrive:Photos"]}, "source_paths", "rclone remote"),
        ({"repository_id": ""}, "repository_id", "Choose the repository"),
        ({"keep_preset": "custom"}, "retention", "how many snapshots to keep"),
        ({"restic_flags": "--password-file /x"}, "restic_flags", "--password-file can't be used here"),
        ({"restic_flags": "--tag mine"}, "restic_flags", "--tag can't be used here"),
    ],
)
def test_restic_form_errors(app, client, restic, folders, tmp_path, overrides, field, message):
    repo_id = add_repo(app, tmp_path / "repo")
    response = client.post("/jobs/create", data=restic_form(repo_id, folders, **overrides))
    assert response.status_code == 400
    page = response.get_data(as_text=True)
    assert f'id="{field}-error"' in page
    assert message in page.replace("&#39;", "'")
    with app.app_context():
        assert Job.query.count() == 0


def test_custom_retention_and_flag_parsing():
    class Form(dict):
        pass

    values = restic_jobs.parse_retention(Form(keep_preset="custom", keep_last="3", keep_daily="0"))
    assert values["keep_last"] == 3 and values["keep_daily"] is None
    assert restic_jobs.describe_retention({"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 12}) == (
        "Keep the last 7 daily, 4 weekly and 12 monthly snapshots"
    )
    flags, errors = restic_jobs.parse_flags("--host x\n-r /repo\n--stdin\n--use-fs-snapshot\n--verbose", windows=True)
    assert flags == ["--verbose"]
    assert len(errors) == 4
    assert restic_jobs.format_flags(["--exclude-larger-than", "2G", "--x=1", "--y"]) == (
        "--exclude-larger-than 2G\n--x=1\n--y"
    )


# --- Pages ---


def test_pages_show_restic_runs(app, client, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo", name="Home NAS")
    job_id = add_job(app, repo_id, folders)
    run_id = start(app, job_id)

    detail = client.get(f"/history/{run_id}").get_data(as_text=True)
    assert "Added to repository" in detail and SNAPSHOT[:8] in detail
    assert "Home NAS" in detail
    dashboard = client.get("/").get_data(as_text=True)
    assert "Home NAS" in dashboard
    settings = client.get("/settings/").get_data(as_text=True)
    assert "Last backup" in settings and "Laptop" in settings
    repo_page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
    assert "just now" in repo_page and "Laptop" in repo_page

    # Deleting the repository is refused while the job uses it.
    client.post(f"/settings/repositories/{repo_id}/delete")
    with app.app_context():
        assert db.session.get(Repository, repo_id) is not None


def test_running_page_shows_waiting_backup(app, client, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    gate = app.config["REPO_GATE"]
    state = gate._state(repo_id)
    state.exclusive = (("check", 1), "Check")
    with app.app_context():
        run_id = runner_of(app).start_job(db.session.get(Job, job_id)).id
    page = client.get("/ops/").get_data(as_text=True)
    assert "Waiting for maintenance" in page
    assert 'data-phase="waiting"' in page
    status = client.get(f"/ops/status/{run_id}").get_json()
    assert status["phase"] == "waiting"
    state.exclusive = None
    gate._notify(repo_id, state)
    runner_of(app).restic.wait(run_id, timeout=60)


def test_exclude_endpoint_writes_an_absolute_path_for_restic(app, client, restic, folders, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run_id = make_lost_run(app, job_id)
    folder = os.path.join(folders[0], "cache")
    reply = client.post(f"/ops/exclude/{run_id}", json={"path": folder + os.sep}).get_json()
    assert reply == {"pattern": folder, "added": True}
    with app.app_context():
        assert db.session.get(Job, job_id).get_excludes() == [folder]


def test_busy_counts_restic_backups(app):
    """The desktop watchdog keeps the PC awake while runner.busy()."""
    from types import SimpleNamespace

    runner = runner_of(app)
    assert not runner.busy()
    runner.restic.active[99] = SimpleNamespace()
    try:
        assert runner.busy()
    finally:
        runner.restic.active.clear()
    runner._active_runs[1] = 42
    assert runner.busy()


def test_notification_for_a_partial_backup(app, restic, folders, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo", name="NAS")
    job_id = add_job(app, repo_id, folders)
    notifier = app.config["NOTIFIER"]
    with app.app_context():
        category, title, body = notifier.build("run_finished", {
            "job_id": job_id, "job_name": "Laptop", "status": "completed", "engine": "restic",
            "errors": 2, "error_message": "Backed up, but 2 files couldn't be read.",
        })
    assert category == "succeeded"
    assert "→ repository NAS" in body
    assert "Backed up, but 2 files couldn't be read." in body


# --- Functional review fixes ---

REFUSED = (
    "Stat(config) returned error, retrying after 1.2s: Head "
    '"http://127.0.0.1:9/config": dial tcp 127.0.0.1:9: connectex: '
    "No connection could be made because the target machine actively refused it."
)


def test_progress_stages():
    assert progress_from({}, 0)["stage"] == "opening"
    done = progress_from(dict(STATUS, percent_done=1.0), 900.0)
    assert done["stage"] == "finishing" and done["speed"] == 0


def test_unreachable_repository_fails_fast_and_stays_failed(app, restic, folders, tmp_path, monkeypatch):
    import time

    scheduled = []
    monkeypatch.setattr(
        runner_of(app), "_schedule_retry", lambda run, delay: scheduled.append(run.id)
    )
    restic.on("backup", stderr=[REFUSED], sleep=60)
    repo_id = add_repo(app, "rest:http://127.0.0.1:9/", kind="rest")
    job_id = add_job(app, repo_id, folders, auto_resume=True, max_retries=2)
    began = time.monotonic()
    run = get_run(app, start(app, job_id))
    assert time.monotonic() - began < 20
    assert run.status == "failed"
    assert run.error_message.startswith("Couldn't reach 127.0.0.1:9: connection refused")
    assert scheduled == [run.id]  # outages pass, so it may retry
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        assert repo.status == "unreachable"
        # The retry starts a new run; this one keeps saying it failed.
        restic.on("backup", stdout=[summary()])
        new_run = runner_of(app)._resume_run(db.session.get(RunHistory, run.id), reason="auto_retry")
        new_id = new_run.id
    runner_of(app).restic.wait(new_id, timeout=60)
    assert get_run(app, run.id).status == "failed"
    assert get_run(app, new_id).status == "completed"
    with app.app_context():
        assert db.session.get(Repository, repo_id).status == "ok"
        assert not db.session.get(RunHistory, run.id).can_resume  # already retried


def test_network_trouble_mid_backup_shows_a_notice(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[STATUS], stderr=[REFUSED], stderr_after=0.5, sleep=3)
    restic.on("unlock")
    repo_id = add_repo(app, "rest:http://127.0.0.1:9/", kind="rest")
    job_id = add_job(app, repo_id, folders)
    with app.app_context():
        run_id = runner_of(app).start_job(db.session.get(Job, job_id)).id
    restic_runner = runner_of(app).restic
    assert wait_for(lambda: (restic_runner.progress(run_id) or {}).get("notice"))
    notice = restic_runner.progress(run_id)["notice"]
    assert notice.startswith("Couldn't reach 127.0.0.1:9") and notice.endswith("restic is retrying…")
    restic_runner.wait(run_id, timeout=30)


def test_wrong_password_marks_the_repo_and_hides_resume(app, client, restic, folders, tmp_path):
    restic.fail("backup", 12, "wrong password or no key found")
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run_id = start(app, job_id)
    with app.app_context():
        assert db.session.get(Repository, repo_id).status == "bad_password"
        assert not db.session.get(RunHistory, run_id).can_resume
    assert "Resume" not in client.get(f"/history/{run_id}").get_data(as_text=True)
    assert "Wrong password" in client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)

    # Fixing the saved password: a wrong one is refused, the right one saved.
    restic.fail("cat config", 12, "wrong password or no key found")
    client.post(f"/settings/repositories/{repo_id}/password/change", data={"new_password": "nope"})
    with app.app_context():
        assert db.session.get(Repository, repo_id).get_password() == "repo-secret-pw"
    restic.on("cat config", stdout_raw=json.dumps({"version": 2, "id": "a" * 64}))
    response = client.post(f"/settings/repositories/{repo_id}/password/change", data={"new_password": "new-pw"})
    assert response.status_code == 302
    assert restic.calls()[-1]["env"]["RESTIC_PASSWORD"] == "new-pw"
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        assert repo.get_password() == "new-pw" and repo.status == "ok"
        assert db.session.get(RunHistory, run_id).can_resume  # the repo opens again


def test_history_labels_and_failed_dry_run(app, client, restic, folders, tmp_path):
    restic.fail("backup", 1, "boom")
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run_id = start(app, job_id, dry_run=True)
    page = client.get(f"/history/{run_id}").get_data(as_text=True)
    assert "Dry run. Nothing was saved." in page and "It would add" not in page
    assert "Would add" in page and "Snapshot</dt>" not in page

    restic.on("backup", stdout=[summary()])
    run_id = start(app, job_id, triggered_by="manual_override", allow_deletes=True)
    listing = client.get("/history/").get_data(as_text=True)
    assert "Run anyway" in listing and "manual_override" not in listing


def test_form_error_summary_and_overlap_check(app, client, restic, folders, tmp_path):
    repo_id = add_repo(app, os.path.join(folders[0], "repo"))
    form = restic_form(repo_id, folders, restic_flags="--tag mine")
    page = client.post("/jobs/create", data=form).get_data(as_text=True)
    assert 'id="form-errors"' in page
    assert 'href="#restic_flags"' in page and 'href="#source_path_1"' in page
    assert "inside" in page  # the repository sits inside the first folder
    assert '<details class="card mb-3 jf-advanced" id="restic-advanced" open>' in page


# --- Backup settings (compression, read concurrency, ...) ---


def test_settings_are_passed_to_restic_backup(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[STATUS, summary()])
    repo_id = add_repo(app, tmp_path / "repo", format_version=2, pack_size_mib=32)
    options = {
        "exclude_caches": False, "iexclude": True, "no_scan": True, "low_priority": True,
        "exclude_cloud_files": True, "compression": "max", "read_concurrency": 8,
        "exclude_larger_than": "2G", "exclude_if_present": [".nobackup", "CACHEDIR.TAG"],
        "change_detection": "ignore_inode",
    }
    job_id = add_job(app, repo_id, folders, exclude_patterns='["*.TMP"]',
                     restic_options=json.dumps(options))
    run_id = start(app, job_id)
    run = get_run(app, run_id)
    assert run.status == "completed", run.error_message
    argv = backup_call(restic)["argv"]

    def value(flag):
        return argv[argv.index(flag) + 1]

    assert value("--compression") == "max"
    assert value("--pack-size") == "32"
    assert value("--read-concurrency") == "8"
    assert value("--exclude-larger-than") == "2G"
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--exclude-if-present"] == [
        ".nobackup", "CACHEDIR.TAG",
    ]
    assert value("--iexclude") == "*.TMP" and "--exclude" not in argv
    assert "--ignore-inode" in argv and "--ignore-ctime" not in argv
    assert "--no-scan" in argv and "--exclude-caches" not in argv
    assert ("--exclude-cloud-files" in argv) == (os.name == "nt")
    assert argv.index("--no-scan") < argv.index("--")

    snapshot = run.get_config_snapshot()
    assert snapshot["options"]["compression"] == "max"
    assert snapshot["pack_size_mib"] == 32
    settings = dict(snapshot["settings"])
    assert settings["Compression"] == "Max"
    assert settings["Size scan"] == "Skipped" and settings["Priority"] == "Low"

    with app.test_client() as client:
        page = client.get(f"/history/{run_id}").get_data(as_text=True)
    assert "Compression" in page and "Max" in page and "--compression max" in page


def test_default_settings_add_no_flags(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run = get_run(app, start(app, job_id))
    argv = backup_call(restic)["argv"]
    for flag in ("--compression", "--pack-size", "--read-concurrency", "--exclude-larger-than",
                 "--exclude-if-present", "--iexclude", "--exclude-cloud-files",
                 "--ignore-ctime", "--ignore-inode", "--no-scan"):
        assert flag not in argv
    assert dict(run.get_config_snapshot()["settings"]) == {"Compression": "Automatic"}


def test_low_priority_reaches_the_child_process(app, restic, folders, tmp_path, monkeypatch):
    from app.services import restic_client

    seen = []
    real = restic_client.ChildProcess

    def spy(argv, env, low_priority=False):
        seen.append((argv[2] if len(argv) > 2 else argv[-1], low_priority))
        return real(argv, env, low_priority=low_priority)

    monkeypatch.setattr(restic_client, "ChildProcess", spy)
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders, restic_options=json.dumps({"low_priority": True}))
    start(app, job_id)
    assert ("backup", True) in seen
    # Retention afterwards runs at normal priority.
    assert all(not low for name, low in seen if name != "backup")


def test_no_scan_progress_has_no_percent_or_eta():
    status = {"message_type": "status", "percent_done": 0, "bytes_done": 5000, "files_done": 3,
              "current_files": ["/a"]}
    stats = progress_from(status, 100.0, no_scan=True)
    assert stats["noScan"] is True and stats["stage"] == "running"
    assert stats["percent"] == 0 and stats["eta"] is None
    assert stats["totalBytes"] == 0 and stats["bytes"] == 5000 and stats["transfers"] == 3


def test_running_page_draws_a_no_scan_backup_without_a_percent(app, client, restic, folders, tmp_path):
    restic.on("backup", stdout=[STATUS], sleep=5)
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders, restic_options=json.dumps({"no_scan": True}))
    with app.app_context():
        run = runner_of(app).start_job(db.session.get(Job, job_id))
        run_id = run.id
    try:
        page = client.get("/ops/").get_data(as_text=True)
        assert 'aria-valuetext="Size not measured"' in page
        assert wait_for(lambda: runner_of(app).restic.progress(run_id)["noScan"])
    finally:
        with app.app_context():
            runner_of(app).stop_job(db.session.get(RunHistory, run_id))


def test_v1_repository_refuses_compression_at_run_time(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo", format_version=1)
    job_id = add_job(app, repo_id, folders, restic_options=json.dumps({"compression": "max"}))
    run = get_run(app, start(app, job_id))
    assert run.status == "failed"
    assert "format version 1, which can't compress" in run.error_message
    assert not [c for c in restic.calls() if c["argv"][0] == "backup"]


def test_unknown_format_version_is_read_before_compressing(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    restic.on("cat config", stdout_raw=json.dumps({"version": 1, "id": "ab" * 32}, indent=2))
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders, restic_options=json.dumps({"compression": "off"}))
    run = get_run(app, start(app, job_id))
    assert run.status == "failed" and "can't compress" in run.error_message
    assert restic.commands() == ["cat config"]
    with app.app_context():
        assert db.session.get(Repository, repo_id).format_version == 1

    # Once known to be version 2, it isn't asked again.
    restic.on("cat config", stdout_raw=json.dumps({"version": 2, "id": "ab" * 32}, indent=2))
    with app.app_context():
        db.session.get(Repository, repo_id).format_version = None
        db.session.commit()
    assert get_run(app, start(app, job_id)).status == "completed"
    assert get_run(app, start(app, job_id)).status == "completed"
    assert restic.commands().count("cat config") == 2


def test_parse_backup_settings_validates_each_field():
    good, errors = restic_jobs.parse_backup_settings({
        "compression": "better", "read_concurrency": "16", "exclude_larger_than": "500M",
        "exclude_if_present": ".nobackup\n\nCACHEDIR.TAG:Signature: 8a477f597d28d172789f06886806bc55\n.nobackup",
        "change_detection": "ignore_ctime",
    })
    assert errors == {}
    assert good == {
        "compression": "better", "read_concurrency": 16, "exclude_larger_than": "500M",
        "exclude_if_present": [".nobackup", "CACHEDIR.TAG:Signature: 8a477f597d28d172789f06886806bc55"],
        "change_detection": "ignore_ctime",
    }
    empty, errors = restic_jobs.parse_backup_settings({})
    assert errors == {} and empty == {
        "compression": "auto", "read_concurrency": None, "exclude_larger_than": "",
        "exclude_if_present": [], "change_detection": "normal",
    }
    for size in ("1.5G", "10kb", "0", "G", "-5M"):
        assert "exclude_larger_than" in restic_jobs.parse_backup_settings({"exclude_larger_than": size})[1]
    for size in ("100", "2g", "1T", "10K"):
        assert restic_jobs.parse_backup_settings({"exclude_larger_than": size})[1] == {}
    for count in ("0", "65", "two"):
        assert "read_concurrency" in restic_jobs.parse_backup_settings({"read_concurrency": count})[1]
    for name in ("sub/.nobackup", r"C:\x", ".."):
        assert "exclude_if_present" in restic_jobs.parse_backup_settings({"exclude_if_present": name})[1]
    assert "compression" in restic_jobs.parse_backup_settings({"compression": "zstd"})[1]
    assert "change_detection" in restic_jobs.parse_backup_settings({"change_detection": "x"})[1]


@pytest.mark.parametrize("flag, field", [
    ("--compression max", "Compression"),
    ("--read-concurrency=4", "Files read at once"),
    ("--exclude-larger-than 2G", "Skip files larger than"),
    ("--exclude-if-present .nobackup", "Skip folders containing"),
    ("--iexclude *.tmp", "Ignore case"),
    ("--exclude-cloud-files", "Skip online-only cloud files"),
    ("--ignore-ctime", "How changes are detected"),
    ("--ignore-inode", "How changes are detected"),
    ("--no-scan", "Skip the size scan"),
    ("--pack-size 64", "repository's page"),
])
def test_flags_with_their_own_fields_point_at_them(flag, field):
    flags, errors = restic_jobs.parse_flags(flag)
    assert flags == [] and len(errors) == 1
    assert field in errors[0] and "can't be used here" in errors[0]


def test_keep_within_in_the_form_and_its_summary():
    values = restic_jobs.parse_retention({"keep_preset": "custom", "keep_within_days": "30"})
    assert values["keep_within_days"] == 30 and values["keep_daily"] is None
    both = restic_jobs.parse_retention({"keep_preset": "custom", "keep_daily": "7", "keep_within_days": "3"})
    assert both["keep_daily"] == 7 and both["keep_within_days"] == 3
    assert restic_jobs.parse_retention({"keep_preset": "all", "keep_within_days": "3"})["keep_within_days"] is None
    with pytest.raises(restic_jobs.ResticFormError):
        restic_jobs.parse_retention({"keep_preset": "custom", "keep_within_days": "-1"})
    assert restic_jobs.describe_retention({"keep_within_days": 30}) == (
        "Keep every snapshot from the last 30 days"
    )
    assert restic_jobs.describe_retention({"keep_daily": 7, "keep_within_days": 1}) == (
        "Keep the last 7 daily snapshots, plus every snapshot from the last 1 day"
    )
    assert restic_jobs.retention_preset({"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 12,
                                         "keep_within_days": 2}) == "custom"


def test_form_saves_and_shows_the_new_settings(app, client, restic, folders, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo", format_version=2)
    form = restic_form(
        repo_id, folders, compression="max", read_concurrency="6", exclude_larger_than="1g",
        exclude_if_present=".nobackup\n", change_detection="ignore_inode", no_scan="on",
        low_priority="on", iexclude="on", exclude_cloud_files="on",
        keep_preset="custom", keep_daily="7", keep_within_days="14",
    )
    response = client.post("/jobs/create", data=form)
    assert response.status_code == 302, response.get_data(as_text=True)
    with app.app_context():
        job = Job.query.one()
        options = job.get_restic_options()
        assert options["compression"] == "max" and options["read_concurrency"] == 6
        assert options["exclude_larger_than"] == "1g"
        assert options["exclude_if_present"] == [".nobackup"]
        assert options["change_detection"] == "ignore_inode"
        assert options["no_scan"] and options["low_priority"] and options["iexclude"]
        assert options["exclude_cloud_files"] == (os.name == "nt")
        assert job.keep_within_days == 14 and job.keep_daily == 7
        job_id = job.id
    page = client.get(f"/jobs/{job_id}/edit").get_data(as_text=True)
    assert 'value="max" data-help="Smallest and slowest. Suits slow uploads and fast CPUs." selected>Max</option>' in page
    assert 'selected>Ignore inode numbers</option>' in page
    assert 'id="read_concurrency" name="read_concurrency" value="6"' in page
    assert 'id="keep_within_days" name="keep_within_days"\n                       value="14"' in page or 'value="14"' in page
    assert ".nobackup</textarea>" in page
    assert 'id="no_scan" name="no_scan"\n                   data-default-checked="0" checked' in page


def test_form_refuses_compression_on_a_version_1_repository(app, client, restic, folders, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo", format_version=1)
    response = client.post("/jobs/create", data=restic_form(repo_id, folders, compression="max"))
    assert response.status_code == 400
    page = response.get_data(as_text=True).replace("&#39;", "'")
    assert 'id="compression-error"' in page and "format version 1, which can't compress" in page
    assert "<details class=\"card mb-3 jf-advanced\" id=\"restic-advanced\" open>" in page
    # Automatic is fine on any repository; an unknown version isn't refused.
    assert client.post("/jobs/create", data=restic_form(repo_id, folders)).status_code == 302
    other = add_repo(app, tmp_path / "repo2", name="Other")
    assert client.post("/jobs/create", data=restic_form(other, folders, name="B", compression="max")).status_code == 302


def test_form_rejects_bad_setting_values(app, client, restic, folders, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo")
    response = client.post("/jobs/create", data=restic_form(
        repo_id, folders, exclude_larger_than="1.5G", read_concurrency="100",
        exclude_if_present="a/b",
    ))
    assert response.status_code == 400
    page = response.get_data(as_text=True)
    for field in ("exclude_larger_than", "read_concurrency", "exclude_if_present"):
        assert f'id="{field}-error"' in page
    with app.app_context():
        assert Job.query.count() == 0


# --- Review fixes ---


def test_added_to_repository_is_the_compressed_size(app, client, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary(data_added=19_000_000, data_added_packed=2_350_000)])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run_id = start(app, job_id)
    run = get_run(app, run_id)
    assert run.bytes_transferred == 2_350_000
    snapshot = run.get_config_snapshot()
    assert (snapshot["data_added"], snapshot["data_added_packed"]) == (19_000_000, 2_350_000)
    page = client.get(f"/history/{run_id}").get_data(as_text=True)
    assert "Added to repository" in page and "before compression" in page


def test_added_falls_back_to_data_added_without_a_packed_size(app, client, restic, folders, tmp_path):
    from app.services.restic_runner import added_bytes

    assert added_bytes({"data_added": 500}) == 500
    assert added_bytes({"data_added": 500, "data_added_packed": 0}) == 0
    restic.on("backup", stdout=[summary(data_added=4096, dry_run=True)])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run_id = start(app, job_id, dry_run=True)
    assert get_run(app, run_id).bytes_transferred == 4096
    assert "before compression" not in client.get(f"/history/{run_id}").get_data(as_text=True)


def test_snapshot_list_shows_the_stored_size():
    from app.services.snapshots import parse_snapshot

    raw = {"id": SNAPSHOT, "time": "2026-12-07T10:00:00Z", "paths": ["/a"],
           "summary": {"data_added": 19_000_000, "data_added_packed": 2_350_000}}
    parsed = parse_snapshot(raw)
    assert parsed["data_added"] == 2_350_000 and parsed["data_added_raw"] == 19_000_000
    del raw["summary"]["data_added_packed"]
    assert parse_snapshot(raw)["data_added"] == 19_000_000


def test_history_lists_current_settings_like_the_run_settings(app, client, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo", pack_size_mib=64)
    job_id = add_job(app, repo_id, folders, restic_options=json.dumps({"compression": "max"}))
    run_id = start(app, job_id)
    with app.app_context():
        job = db.session.get(Job, job_id)
        job.restic_options = json.dumps({"compression": "off", "no_scan": True})
        db.session.commit()
    page = client.get(f"/history/{run_id}").get_data(as_text=True)
    current = page[page.index("Current job settings"):]
    used = page[page.index("Settings used for this run"):page.index("Current job settings")]
    assert "Max" in used and "Off" in current
    assert "Pack size" in current and "64 MiB" in current and "Size scan" in current


def test_review_wording_fixes():
    assert restic_jobs.describe_retention({"keep_last": 2}) == "Keep the last 2 snapshots"
    assert restic_jobs.describe_retention({"keep_last": 2, "keep_daily": 7, "keep_weekly": 4}) == (
        "Keep the last 2 snapshots, plus the last 7 daily and 4 weekly snapshots"
    )
    errors = restic_jobs.parse_backup_settings({"exclude_larger_than": "0"})[1]
    assert errors["exclude_larger_than"].startswith("Enter a size more than 0")
    assert "more than 0" in restic_jobs.parse_backup_settings({"exclude_larger_than": "0M"})[1]["exclude_larger_than"]


def test_select_labels_are_short_with_help_for_the_choice(client, restic):
    page = client.get("/jobs/create").get_data(as_text=True).replace("&#39;", "'")
    assert '<option value="max" data-help="Smallest and slowest. Suits slow uploads and fast CPUs." >Max</option>' in page
    assert 'data-option-help="compression">Fast, and skips data that doesn\'t shrink.' in page
    assert 'data-option-help="change_detection"' in page
