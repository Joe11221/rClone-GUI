"""Retention and maintenance: forget after backups, prune and check on a
tick, the repository gate's exclusive side, health and notifications.

Uses FakeRestic; test_restic_integration.py runs the real binary.
"""

import json
from datetime import datetime, timedelta

import gevent
import pytest

from app.extensions import db
from app.models import Job, RepoTask, Repository
from app.services import health, maintenance
from app.services.notifier import Notifier
from app.services.repo_gate import RepoGate
from tests.test_restic_jobs import add_job, add_repo, get_run, start, summary, wait_for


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
    a = tmp_path / "photos"
    a.mkdir()
    (a / "x.jpg").write_text("data", encoding="utf-8")
    return [str(a)]


def upkeep(app):
    return app.config["MAINTENANCE"]


def tasks(app, **filters):
    with app.app_context():
        rows = RepoTask.query.filter_by(**filters).order_by(RepoTask.id).all()
        for row in rows:
            db.session.expunge(row)
        return rows


def repo_row(app, repo_id):
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        db.session.expunge(repo)
        return repo


def job_health(app, job_id):
    with app.app_context():
        report, _ = health.current_report(app.config["TIMEZONE"], 60)
        return next(e for e in report["jobs"] if e.job_id == job_id)


def backdate(app, repo_id, days=400):
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        repo.created_at = datetime.utcnow() - timedelta(days=days)
        db.session.commit()


def repo_with(app, tmp_path, **fields):
    """add_repo, then any field it fixes itself (status, location)."""
    repo_id = add_repo(app, tmp_path / "repo")
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        for key, value in fields.items():
            setattr(repo, key, value)
        db.session.commit()
    return repo_id


def keep_all(app, job_id):
    with app.app_context():
        job = db.session.get(Job, job_id)
        job.keep_daily = job.keep_weekly = job.keep_monthly = None
        db.session.commit()


def forget_doc(kept=2, removed=1):
    snap = lambda i: {"id": f"{i:064x}", "short_id": f"{i:08x}", "tags": ["rcgui"]}  # noqa: E731
    return json.dumps([{
        "tags": None, "host": "", "paths": None,
        "keep": [snap(i) for i in range(kept)],
        "remove": [snap(100 + i) for i in range(removed)],
        "reasons": [],
    }])


PRUNE_SUMMARY = {
    "message_type": "summary",
    "blobs": {"remove": 4, "remove_total": 4, "remaining": 12},
    "bytes": {"remove": 2435, "repack_remove": 0, "remove_total": 2435,
              "remaining": 803403, "remaining_unused": 0},
    "packfiles": {"remove": 2, "remove_total": 2},
}

# What restic 0.20.0 prints for a damaged tree pack.
CHECK_DAMAGED = dict(
    stdout=[{"message_type": "summary", "num_errors": 1, "broken_packs": None,
             "suggest_repair_index": False, "suggest_prune": False}],
    stderr=[
        {"message_type": "error", "message": "error for tree 44b10722:\n"},
        {"message_type": "error", "message": "  decrypting blob <tree/44b10722> from pack 49ac341d failed: ciphertext verification failed\n"},
        {"message_type": "error", "message": "\nThe repository is damaged and must be repaired. Please follow the troubleshooting guide.\n\n"},
        {"message_type": "exit_error", "code": 1, "message": "Fatal: repository contains errors"},
    ],
    exit=1,
)
CHECK_OK = dict(stdout=[{"message_type": "summary", "num_errors": 0, "broken_packs": None,
                         "suggest_repair_index": False, "suggest_prune": False}])


# --- the gate's exclusive side ---


def test_exclusive_waits_for_shared_and_blocks_new_shared():
    gate = RepoGate()
    assert gate.acquire_shared(1, "backup-a")
    order = []

    def exclusive():
        gate.acquire_exclusive(1, "prune", "Prune")
        order.append("prune")
        gevent.sleep(0.05)
        gate.release_exclusive(1, "prune")

    def late_backup():
        gate.acquire_shared(1, "backup-b")
        order.append("backup-b")
        gate.release_shared(1, "backup-b")

    task = gevent.spawn(exclusive)
    gevent.sleep(0.01)
    assert gate.holders(1)["waiting"] == ["Prune"]
    assert gate.shared_blocked(1)
    late = gevent.spawn(late_backup)
    gevent.sleep(0.01)
    assert order == []  # the prune waits for backup-a; backup-b waits for the prune
    gate.release_shared(1, "backup-a")
    gevent.joinall([task, late], timeout=5)
    assert order == ["prune", "backup-b"]
    assert gate.holders(1) == {"shared": [], "exclusive": None, "waiting": []}
    assert 1 not in gate._repos


def test_exclusive_tasks_run_one_at_a_time_in_order():
    gate = RepoGate()
    order = []

    def task(name, hold):
        with gate.exclusive(1, name, name) as acquired:
            assert acquired
            order.append(f"{name} start")
            gevent.sleep(hold)
            order.append(f"{name} end")

    greenlets = [gevent.spawn(task, name, 0.03) for name in ("forget", "prune", "check")]
    gevent.joinall(greenlets, timeout=5)
    assert order == [
        "forget start", "forget end", "prune start", "prune end", "check start", "check end",
    ]


def test_exclusive_wait_times_out_and_leaves_the_queue():
    gate = RepoGate()
    gate.acquire_shared(1, "backup")
    waited = []
    assert gate.acquire_exclusive(1, "check", "Check", timeout=0.05, on_wait=lambda: waited.append(1)) is False
    assert waited == [1]
    assert gate.holders(1)["waiting"] == []
    assert not gate.shared_blocked(1)
    # A killed waiter leaves the queue too.
    waiter = gevent.spawn(gate.acquire_exclusive, 1, "prune", "Prune")
    gevent.sleep(0.01)
    assert gate.shared_blocked(1)
    waiter.kill()
    assert not gate.shared_blocked(1)


# --- forget after a backup ---


def test_forget_args_are_scoped_to_the_job_tag():
    job = Job(snapshot_tag="rcgui-abc123", keep_daily=7, keep_weekly=4, keep_last=None)
    assert maintenance.forget_args(job) == [
        "--tag", "rcgui-abc123", "--group-by", "", "--keep-daily", "7", "--keep-weekly", "4",
    ]
    assert maintenance.forget_args(Job(snapshot_tag="rcgui-abc123")) is None  # keeps all
    assert maintenance.forget_args(Job(snapshot_tag="", keep_daily=7)) is None  # never untagged


def test_forget_args_keep_within_works_alone_and_with_counts():
    alone = Job(snapshot_tag="rcgui-abc123", keep_within_days=30)
    assert maintenance.forget_args(alone) == [
        "--tag", "rcgui-abc123", "--group-by", "", "--keep-within", "30d",
    ]
    both = Job(snapshot_tag="rcgui-abc123", keep_daily=7, keep_within_days=3)
    assert maintenance.forget_args(both)[-4:] == ["--keep-daily", "7", "--keep-within", "3d"]


def test_prune_uses_the_repository_pack_size(app, restic, tmp_path):
    restic.on("prune", stdout=[PRUNE_SUMMARY])
    repo_id = add_repo(app, tmp_path / "repo", pack_size_mib=64)
    with app.app_context():
        assert upkeep(app).start(repo_id, "prune", manual=True) is not None
    assert upkeep(app).wait_idle(timeout=30)
    argv = [c["argv"] for c in restic.calls() if c["argv"][0] == "prune"][-1]
    assert argv[argv.index("--pack-size") + 1] == "64"


def test_successful_backup_runs_a_scoped_forget(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    restic.on("forget", stdout_raw=forget_doc(kept=3, removed=2) + "\n")
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run_id = start(app, job_id)
    assert upkeep(app).wait_idle(timeout=30)

    forget = [c for c in restic.calls() if c["argv"][0] == "forget"]
    assert len(forget) == 1
    argv = forget[0]["argv"]
    assert argv[argv.index("--tag") + 1] == "rcgui-test0001"
    assert argv[argv.index("--group-by") + 1] == ""
    assert "--host" not in argv
    assert ["--keep-daily", "7"] == argv[argv.index("--keep-daily"):argv.index("--keep-daily") + 2]
    assert "repo-secret-pw" not in " ".join(argv)

    (task,) = tasks(app, kind="forget")
    assert (task.status, task.job_id, task.run_id) == ("completed", job_id, run_id)
    assert task.get_summary()["kept"] == 3 and task.get_summary()["removed"] == 2
    assert maintenance.describe_task(task) == "Kept 3 snapshots, removed 2"
    assert job_health(app, job_id).state == "healthy"


@pytest.mark.parametrize("case", ["dry_run", "keep_all", "failed"])
def test_no_forget_when_it_must_not_run(app, restic, folders, tmp_path, case):
    restic.on("backup", stdout=[summary()] if case != "failed" else [], exit=1 if case == "failed" else 0)
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    if case == "keep_all":
        keep_all(app, job_id)
    start(app, job_id, dry_run=case == "dry_run")
    upkeep(app).wait_idle(timeout=30)
    assert "forget" not in restic.commands()
    assert tasks(app, kind="forget") == []


def test_completed_backup_with_unreadable_files_still_forgets(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()], exit=3)
    restic.on("forget", stdout_raw=forget_doc() + "\n")
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    start(app, job_id)
    upkeep(app).wait_idle(timeout=30)
    assert [t.status for t in tasks(app, kind="forget")] == ["completed"]


def test_failed_forget_warns_notifies_once_and_clears(app, restic, folders, tmp_path, events):
    restic.on("backup", stdout=[summary()])
    restic.fail("forget", 1, "unable to remove snapshot: permission denied")
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run_id = start(app, job_id)
    upkeep(app).wait_idle(timeout=30)

    assert get_run(app, run_id).status == "completed"  # the backup stands
    (task,) = tasks(app, kind="forget")
    assert task.status == "failed"
    assert "permission denied" in task.error_message
    entry = job_health(app, job_id)
    assert entry.state == "warning"
    assert entry.detail.startswith("Couldn't remove old snapshots: ")
    sent = [d for name, d in events if name == "repo_maintenance_failed"]
    assert len(sent) == 1 and sent[0]["task"] == "forget" and sent[0]["job_name"] == "Laptop"

    # The same failure again isn't announced twice.
    start(app, job_id)
    upkeep(app).wait_idle(timeout=30)
    assert len([1 for name, _ in events if name == "repo_maintenance_failed"]) == 1

    # A partial forget (exit 3) is a failure too: a warning, not failing.
    restic.on("forget", stdout_raw=forget_doc() + "\n", exit=3)
    start(app, job_id)
    upkeep(app).wait_idle(timeout=30)
    assert tasks(app, kind="forget")[-1].error_message.startswith("Some old snapshots couldn't be removed")
    assert job_health(app, job_id).state == "warning"

    restic.on("forget", stdout_raw=forget_doc() + "\n")
    start(app, job_id)
    upkeep(app).wait_idle(timeout=30)
    assert job_health(app, job_id).state == "healthy"


# --- the tick ---


def test_first_check_follows_the_first_backup(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    keep_all(app, job_id)
    assert upkeep(app).tick() == []  # nothing to check yet
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        rows = {r["key"]: r for r in maintenance.schedule(repo)}
        assert rows["check"]["waiting_for_backup"] and rows["check"]["next_at"] is None
        # Prune and the read-data check count from creation.
        assert rows["prune"]["next_at"] > datetime.utcnow() + timedelta(days=29)
    start(app, job_id)
    assert upkeep(app).tick() == [(repo_id, "check")]
    upkeep(app).wait_idle(timeout=30)
    assert upkeep(app).tick() == []  # checked: next one in a week


def test_tick_runs_due_prune_and_read_data_check(app, restic, tmp_path):
    restic.on("prune", stdout=[PRUNE_SUMMARY])
    restic.on("check", **CHECK_OK)
    repo_id = add_repo(app, tmp_path / "repo")
    backdate(app, repo_id)
    # A due read-data check stands in for the structural one.
    assert upkeep(app).tick() == [(repo_id, "prune"), (repo_id, "read_data")]
    assert upkeep(app).tick() == []  # already queued
    assert upkeep(app).wait_idle(timeout=30)

    calls = {c["argv"][0]: c["argv"] for c in restic.calls()}
    assert calls["prune"][calls["prune"].index("--max-unused") + 1] == "10%"
    assert calls["check"][calls["check"].index("--read-data-subset") + 1] == "1/12"
    repo = repo_row(app, repo_id)
    assert repo.last_prune_at and repo.last_check_at and repo.last_read_data_at
    assert repo.read_data_cursor == 2
    prune = tasks(app, kind="prune")[0]
    assert prune.status == "completed"
    assert maintenance.describe_task(prune) == "Freed 2.4 KB"
    check = tasks(app, kind="check")[0]
    assert maintenance.describe_task(check) == "Part 1/12: No errors"
    # Nothing is due again until the intervals pass.
    assert upkeep(app).tick() == []


def test_read_data_cursor_wraps_around(app, restic, tmp_path):
    restic.on("check", **CHECK_OK)
    repo_id = add_repo(app, tmp_path / "repo", read_data_cursor=12)
    with app.app_context():
        upkeep(app).start(repo_id, "read_data")
    upkeep(app).wait_idle(timeout=30)
    assert repo_row(app, repo_id).read_data_cursor == 1


def test_append_only_repository_is_never_pruned(app, restic, tmp_path):
    restic.on("check", **CHECK_OK)
    repo_id = add_repo(app, tmp_path / "repo", append_only=True)
    backdate(app, repo_id)
    assert upkeep(app).tick() == [(repo_id, "read_data")]
    upkeep(app).wait_idle(timeout=30)
    with app.app_context():
        assert upkeep(app).start(repo_id, "prune") is None
    assert "prune" not in restic.commands()


def test_tick_does_nothing_while_schedules_are_paused(app, restic, tmp_path, monkeypatch):
    repo_id = add_repo(app, tmp_path / "repo")
    backdate(app, repo_id)
    monkeypatch.setattr(type(app.config["SCHEDULER_SERVICE"]), "paused", property(lambda self: True))
    assert upkeep(app).tick() == []
    assert tasks(app) == []


def test_unusable_repository_is_skipped_once_with_a_reason(app, restic, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo")
    backdate(app, repo_id)
    with app.app_context():
        db.session.get(Repository, repo_id).status = "bad_password"
        db.session.commit()
    assert upkeep(app).tick() == []
    upkeep(app).tick()
    skipped = tasks(app, status="skipped")
    assert sorted(maintenance.task_key(t) for t in skipped) == ["prune", "read_data"]
    assert all("password" in t.error_message for t in skipped)
    assert restic.commands() == []


def test_failed_prune_waits_before_retrying_and_warns_jobs(app, restic, folders, tmp_path, events):
    restic.fail("prune", 1, "pack 1234 not found")
    restic.on("check", **CHECK_OK)
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    backdate(app, repo_id)
    upkeep(app).tick()
    upkeep(app).wait_idle(timeout=30)
    assert tasks(app, kind="prune")[0].status == "failed"
    # Not tried again on the next tick.
    assert upkeep(app).tick() == []
    entry = job_health(app, job_id)
    assert entry.state == "warning" and entry.detail.startswith("Couldn't prune the repository")
    assert [d["task"] for name, d in events if name == "repo_maintenance_failed"] == ["prune"]
    # Six hours later it is.
    later = datetime.utcnow() + timedelta(hours=7)
    assert upkeep(app).tick(now=later) == [(repo_id, "prune")]
    upkeep(app).wait_idle(timeout=30)


# --- check ---


def test_check_errors_fail_the_repository_and_its_jobs(app, restic, folders, tmp_path, events):
    restic.on("check", **CHECK_DAMAGED)
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    with app.app_context():
        upkeep(app).start(repo_id, "check", manual=True)
    upkeep(app).wait_idle(timeout=30)

    repo = repo_row(app, repo_id)
    assert repo.status == "check_failed"
    assert repo.status_detail == "The last check found 1 error."
    assert repo.last_check_at is not None
    (task,) = tasks(app, kind="check")
    assert task.status == "failed" and task.get_summary()["num_errors"] == 1
    assert task.get_summary()["errors"] == [
        "error for tree 44b10722: decrypting blob <tree/44b10722> from pack 49ac341d failed: ciphertext verification failed"
    ]
    entry = job_health(app, job_id)
    assert entry.state == "failing" and entry.cause == "repo_check"
    assert entry.detail == "The last check found 1 error. See the repository page."
    assert [d["repo_name"] for name, d in events if name == "repo_check_failed"] == ["Home"]

    # A passing check puts the repository back to ok.
    restic.on("check", **CHECK_OK)
    with app.app_context():
        upkeep(app).start(repo_id, "check")
    upkeep(app).wait_idle(timeout=30)
    assert repo_row(app, repo_id).status == "ok"
    assert job_health(app, job_id).state != "failing"


def test_structural_check_cannot_clear_a_read_data_failure(app, restic, tmp_path):
    restic.on("check", **CHECK_DAMAGED)
    repo_id = add_repo(app, tmp_path / "repo", read_data_cursor=5)
    with app.app_context():
        upkeep(app).start(repo_id, "read_data")
    upkeep(app).wait_idle(timeout=30)
    repo = repo_row(app, repo_id)
    assert repo.status == "check_failed" and repo.read_data_cursor == 5  # re-read next time

    restic.on("check", **CHECK_OK)
    with app.app_context():
        upkeep(app).start(repo_id, "check")
    upkeep(app).wait_idle(timeout=30)
    assert repo_row(app, repo_id).status == "check_failed"
    with app.app_context():
        upkeep(app).start(repo_id, "read_data")
    upkeep(app).wait_idle(timeout=30)
    assert repo_row(app, repo_id).status == "ok"


def test_check_that_cannot_open_the_repo_is_not_damage(app, restic, tmp_path, events):
    restic.fail("check", 12, "wrong password or no key found")
    repo_id = add_repo(app, tmp_path / "repo")
    with app.app_context():
        upkeep(app).start(repo_id, "check")
    upkeep(app).wait_idle(timeout=30)
    repo = repo_row(app, repo_id)
    assert repo.status == "bad_password"
    assert tasks(app, kind="check")[0].error_message == "Wrong repository password"
    assert not [1 for name, _ in events if name == "repo_check_failed"]


def test_check_errors_keep_the_useful_lines():
    lines = maintenance.check_errors([
        "error for tree 44b10722:\n",
        "  decrypting blob <tree/44b10722> failed\n",
        "\nThe repository is damaged and must be repaired.\n\n",
        "restic repair packs 49ac\nrestic repair snapshots --forget\n\n",
    ])
    assert lines == ["error for tree 44b10722: decrypting blob <tree/44b10722> failed"]


# --- a backup during maintenance ---


def test_backup_started_during_a_prune_waits_then_runs(app, restic, folders, tmp_path):
    restic.on("prune", stdout=[PRUNE_SUMMARY], sleep=1.5)
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    keep_all(app, job_id)
    with app.app_context():
        upkeep(app).start(repo_id, "prune", manual=True)
    assert wait_for(lambda: upkeep(app).busy())
    runner = app.config["JOB_RUNNER"]
    assert runner.busy()
    with app.app_context():
        run = runner.start_job(db.session.get(Job, job_id))
        run_id = run.id
        assert run.phase == "waiting"
    assert runner.restic.phase(run_id) == "waiting"
    assert "backup" not in restic.commands()
    runner.restic.wait(run_id, timeout=30)
    assert get_run(app, run_id).status == "completed"
    commands = restic.commands()
    assert commands.index("prune") < commands.index("backup")


def test_maintenance_waits_for_running_backups(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()], sleep=1.5)
    restic.on("forget", stdout_raw=forget_doc() + "\n")
    restic.on("check", **CHECK_OK)
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    runner = app.config["JOB_RUNNER"]
    with app.app_context():
        run_id = runner.start_job(db.session.get(Job, job_id)).id
    assert wait_for(lambda: runner.restic.active.get(run_id) and runner.restic.active[run_id].process)
    with app.app_context():
        task = upkeep(app).start(repo_id, "check", manual=True)
        assert task.status == "waiting"
        assert upkeep(app).waiting_reason(repo_id) == "Waiting for running backups to finish"
    gevent.sleep(0.3)
    assert "check" not in restic.commands()
    runner.restic.wait(run_id, timeout=30)
    upkeep(app).wait_idle(timeout=30)
    commands = restic.commands()
    # First come, first served: the check was queued before the forget.
    assert commands == ["backup", "check", "forget"]


def test_scheduled_task_gives_up_after_waiting(app, restic, tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "MAX_WAIT_SECONDS", 0.1)
    repo_id = add_repo(app, tmp_path / "repo")
    gate = app.config["REPO_GATE"]
    gate.acquire_shared(repo_id, "a long backup")
    with app.app_context():
        upkeep(app).start(repo_id, "check")
    upkeep(app).wait_idle(timeout=10)
    gate.release_shared(repo_id, "a long backup")
    (task,) = tasks(app, kind="check")
    assert task.status == "skipped"
    assert "Will try again later" in task.error_message
    assert "check" not in restic.commands()


def test_unlock_after_a_stop_takes_the_exclusive_gate(app, restic, tmp_path):
    restic.on("unlock")
    repo_id = add_repo(app, tmp_path / "repo")
    gate = app.config["REPO_GATE"]
    gate.acquire_shared(repo_id, "another backup")
    with app.app_context():
        greenlet = app.config["JOB_RUNNER"].restic.unlock(db.session.get(Repository, repo_id), reason="stopped")
    gevent.sleep(0.3)
    assert "unlock" not in restic.commands()
    assert gate.holders(repo_id)["waiting"] == ["Clearing stale locks"]
    gate.release_shared(repo_id, "another backup")
    greenlet.join(timeout=10)
    assert "unlock" in restic.commands()


def test_startup_fails_tasks_cut_off_by_a_stop(app):
    with app.app_context():
        repo = Repository(name="R", kind="local", location="/r", status="ok")
        repo.set_password("pw")
        db.session.add(repo)
        db.session.flush()
        for status in ("waiting", "running", "completed"):
            db.session.add(RepoTask(repository_id=repo.id, kind="prune", status=status))
        db.session.commit()
        recovered = upkeep(app).recover()
        assert [r.id for r in recovered] == [repo.id]
        statuses = [t.status for t in RepoTask.query.order_by(RepoTask.id)]
        assert statuses == ["failed", "failed", "completed"]


# --- the repository page ---


def test_repository_page_shows_maintenance(app, client, restic, tmp_path):
    restic.on("prune", stdout=[PRUNE_SUMMARY])
    repo_id = add_repo(app, tmp_path / "repo")
    page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
    assert "Run check now" in page and "Run prune now" in page
    assert "Maintenance history" in page

    response = client.post(f"/settings/repositories/{repo_id}/run/prune")
    assert response.status_code == 302
    upkeep(app).wait_idle(timeout=30)
    page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
    assert "Freed 2.4 KB" in page


def test_repository_page_says_maintenance_is_on_the_server_for_append_only(app, client, restic, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo", append_only=True)
    page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
    assert "append-only" in page and "Do both on the server" in page
    assert "Run prune now" not in page
    response = client.post(f"/settings/repositories/{repo_id}/run/prune", follow_redirects=True)
    assert "prune runs on the server" in response.get_data(as_text=True)
    assert upkeep(app).tasks == {}


def test_waiting_task_says_why_on_the_page(app, client, restic, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo")
    gate = app.config["REPO_GATE"]
    gate.acquire_shared(repo_id, "backup")
    try:
        client.post(f"/settings/repositories/{repo_id}/run/check")
        page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
        assert "Waiting for running backups to finish" in page
        assert "Queued or running" in page
    finally:
        gate.release_shared(repo_id, "backup")
        upkeep(app).wait_idle(timeout=30)


def test_save_maintenance_settings(app, client, restic, tmp_path):
    repo_id = add_repo(app, tmp_path / "repo")
    form = {
        "prune_every_days": "60", "prune_max_unused": "5G",
        "check_every_days": "14", "check_read_data_every_days": "0",
    }
    response = client.post(f"/settings/repositories/{repo_id}/maintenance", data=form, follow_redirects=True)
    assert "Maintenance settings saved." in response.get_data(as_text=True)
    repo = repo_row(app, repo_id)
    assert (repo.prune_every_days, repo.prune_max_unused, repo.check_every_days,
            repo.check_read_data_every_days) == (60, "5G", 14, 0)

    form.update(check_every_days="0")
    page = client.post(f"/settings/repositories/{repo_id}/maintenance", data=form, follow_redirects=True).get_data(as_text=True)
    # Said once, on the page, not again in the flash message.
    assert page.count("Damage to this repository won") == 1

    form.update(prune_max_unused="lots")
    response = client.post(f"/settings/repositories/{repo_id}/maintenance", data=form)
    assert response.status_code == 400
    assert "Unused space to allow" in response.get_data(as_text=True)
    assert repo_row(app, repo_id).prune_max_unused == "5G"


@pytest.mark.parametrize("value,ok", [
    ("10%", True), ("0%", True), ("100%", True), ("unlimited", True), ("5G", True),
    ("500M", True), ("1.5GiB", True), ("101%", False), ("lots", False), ("-5%", False),
])
def test_max_unused_values(value, ok):
    form = {"prune_every_days": "30", "check_every_days": "7",
            "check_read_data_every_days": "30", "prune_max_unused": value}
    if ok:
        assert maintenance.parse_settings(form)["prune_max_unused"] == value
    else:
        with pytest.raises(maintenance.MaintenanceFormError):
            maintenance.parse_settings(form)


# --- notifications ---


def test_notifier_messages_for_repository_events(app):
    notifier = Notifier(app, sender=lambda *a: True, spawner=lambda *a: None)
    with app.app_context():
        repo = Repository(name="Pi", kind="rest", location="rest:http://pi:8000/home/", status="ok")
        repo.set_password("pw")
        db.session.add(repo)
        db.session.commit()
        category, title, body = notifier.build(
            "repo_check_failed", {"repo_id": repo.id, "repo_name": "Pi", "detail": "1 error: bad pack"}
        )
        assert (category, title) == ("repo_check_failed", "Repository check found errors: Pi")
        assert "http://pi:8000/home/" in body and "1 error: bad pack" in body
        assert "Restoring from this repository may not work." in body

        category, title, body = notifier.build("repo_maintenance_failed", {
            "repo_id": repo.id, "repo_name": "Pi", "task": "forget",
            "job_name": "Laptop", "detail": "permission denied",
        })
        assert (category, title) == ("repo_maintenance_failed", "Repository maintenance failed: Pi")
        assert "Couldn't remove old snapshots of Laptop: permission denied" in body


def test_settings_page_has_repository_notification_checkboxes(app, client, fake_rclone, restic):
    page = client.get("/settings/").get_data(as_text=True)
    assert 'id="notify_on_repo_check_failed" checked' in page
    assert 'id="notify_on_repo_maintenance_failed" checked' in page


# --- review fixes ---

# What restic 0.20.0 prints when check can't open the repository: a summary
# that claims one error, then the fatal error.
def check_cannot_open(code, message):
    return dict(
        stdout=[{"message_type": "summary", "num_errors": 1, "broken_packs": None,
                 "suggest_repair_index": False, "suggest_prune": False}],
        stderr=[{"message_type": "exit_error", "code": code, "message": f"Fatal: {message}"}],
        exit=code,
    )


@pytest.mark.parametrize("code,message,status", [
    (12, "wrong password or no key found", "bad_password"),
    (10, "repository does not exist: unable to open config file", "unreachable"),
    (11, "unable to create lock in backend: repository is already locked exclusively", "ok"),
])
def test_check_that_could_not_run_is_not_damage(app, restic, folders, tmp_path, events, code, message, status):
    restic.on("check", **check_cannot_open(code, message))
    repo_id = add_repo(app, tmp_path / "repo", read_data_cursor=4)
    job_id = add_job(app, repo_id, folders)
    with app.app_context():
        upkeep(app).start(repo_id, "read_data")
    upkeep(app).wait_idle(timeout=30)
    repo = repo_row(app, repo_id)
    assert repo.status == status
    # Nothing was checked: the schedule and the cursor stand.
    assert repo.last_check_at is None and repo.last_read_data_at is None
    assert repo.read_data_cursor == 4
    (task,) = tasks(app, kind="check")
    assert task.status == "failed" and not task.get_summary().get("errors_found")
    assert not [1 for name, _ in events if name in ("repo_check_failed", "repo_maintenance_failed")]
    assert job_health(app, job_id).cause != "repo_check"
    # Tried again after the failure backoff, not on the next tick.
    backdate(app, repo_id)
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        repo.status = "ok"
        db.session.commit()
    assert (repo_id, "read_data") not in upkeep(app).tick()
    later = datetime.utcnow() + timedelta(hours=7)
    assert (repo_id, "read_data") in upkeep(app).tick(now=later)
    upkeep(app).wait_idle(timeout=30)


def test_check_failed_page_explains_and_lists_every_error(app, client, restic, tmp_path):
    damaged = dict(CHECK_DAMAGED)
    damaged["stderr"] = [
        {"message_type": "error", "message": f"pack {i:04d} is damaged and needs repair\n"} for i in range(6)
    ] + CHECK_DAMAGED["stderr"][2:]
    damaged["stdout"] = [dict(CHECK_DAMAGED["stdout"][0], num_errors=6)]
    restic.on("check", **damaged)
    repo_id = add_repo(app, tmp_path / "repo")
    with app.app_context():
        upkeep(app).start(repo_id, "check")
    upkeep(app).wait_idle(timeout=30)
    page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
    assert "The check found damaged or missing data in this repository." in page
    assert "restoring some files may fail" in page
    for i in range(6):
        assert f"pack {i:04d} is damaged and needs repair" in page
    assert "Show all 6 errors" in page
    assert "restic repair index" in page and "restic repair packs" in page
    assert maintenance.TROUBLESHOOTING_URL in page
    assert "Run the check again" in page
    # Prune is paused while the check stands.
    assert maintenance.PAUSED_FOR_CHECK in page


def test_forget_refused_by_an_append_only_server(app, restic, folders, tmp_path, events):
    restic.on("backup", stdout=[summary()])
    restic.on(
        "forget",
        stdout_raw=forget_doc() + "\n",
        stderr=[
            "Remove(<snapshot/1c74e13f65>) failed: unexpected HTTP response (403): 403 Forbidden",
            "unable to remove snapshot/1c74e13f65b9 from the repository",
            {"message_type": "exit_error", "code": 3, "message":
             "failed to remove one or more snapshots\nmain.init\n\t/restic/cmd/restic/cmd_forget.go:69"},
        ],
        exit=3,
    )
    repo_id = repo_with(app, tmp_path, kind="rest", location="rest:http://pi:8000/")
    job_id = add_job(app, repo_id, folders)
    start(app, job_id)
    upkeep(app).wait_idle(timeout=30)
    (task,) = tasks(app, kind="forget")
    assert task.error_message == maintenance.REFUSED_DELETE
    assert repo_row(app, repo_id).status == "ok"  # not a login problem
    entry = job_health(app, job_id)
    assert entry.state == "warning" and entry.cause == "maintenance"
    assert entry.detail == (
        "Couldn't remove old snapshots: " + maintenance.REFUSED_DELETE + " See the repository page."
    )
    (sent,) = [d for name, d in events if name == "repo_maintenance_failed"]
    assert sent["detail"] == maintenance.REFUSED_DELETE


def test_login_refused_while_opening_keeps_the_login_message(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    restic.on("forget", stderr=[
        "Fatal: unable to open config file: unexpected HTTP response (401): 401 Unauthorized",
    ], exit=1)
    repo_id = repo_with(app, tmp_path, kind="rest", location="rest:http://pi:8000/")
    job_id = add_job(app, repo_id, folders)
    start(app, job_id)
    upkeep(app).wait_idle(timeout=30)
    assert "server login" in tasks(app, kind="forget")[0].error_message


def notifier_for(app, sent):
    return Notifier(app, sender=lambda *a: True, spawner=lambda *a: None)


def test_maintenance_problems_notify_once_and_check_recovery_is_announced(app, restic, folders, tmp_path):
    notifier = Notifier(app, sender=lambda *a: True, spawner=lambda *a: None)
    with app.app_context():
        # A job warned because its forget failed: the repo notification covers it.
        assert notifier.build("health_changed", {
            "job_id": None, "job_name": "Laptop", "old_state": "healthy", "new_state": "warning",
            "detail": "Couldn't remove old snapshots.", "cause": "maintenance", "old_cause": None,
        }) is None
        # Other warnings still notify (rclone and restic alike).
        assert notifier.build("health_changed", {
            "job_id": None, "job_name": "Laptop", "old_state": "healthy", "new_state": "warning",
            "detail": "Last backup skipped 2 unreadable files.", "cause": None,
        })[0] == "warning"
        # Back to healthy after the repository's check passed: the repository
        # sends one recovery, not one per job.
        assert notifier.build("health_changed", {
            "job_id": None, "job_name": "Laptop", "old_state": "failing", "new_state": "healthy",
            "detail": "", "cause": None, "old_cause": "repo_check",
        }) is None
        category, title, _ = notifier.build("repo_check_passed", {"repo_id": None, "repo_name": "Pi"})
        assert (category, title) == ("recovered", "Repository check passed: Pi")


def test_health_records_the_cause_and_check_recovery_event(app, restic, folders, tmp_path, events):
    restic.on("check", **CHECK_DAMAGED)
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    restic.on("backup", stdout=[summary()])
    keep_all(app, job_id)
    start(app, job_id)
    health.evaluate_and_record(app)
    with app.app_context():
        upkeep(app).start(repo_id, "check")
    upkeep(app).wait_idle(timeout=30)
    health.evaluate_and_record(app)
    with app.app_context():
        assert db.session.get(Job, job_id).health_cause == "repo_check"
    restic.on("check", **CHECK_OK)
    with app.app_context():
        upkeep(app).start(repo_id, "check")
    upkeep(app).wait_idle(timeout=30)
    health.evaluate_and_record(app)
    changes = [d for name, d in events if name == "health_changed"]
    assert changes[-1]["new_state"] == "healthy" and changes[-1]["old_cause"] == "repo_check"
    assert [name for name, _ in events if name.startswith("repo_check")] == [
        "repo_check_failed", "repo_check_passed",
    ]


def test_backup_into_a_damaged_repository_says_so(app, restic, folders, tmp_path):
    repo_id = repo_with(app, tmp_path, status="check_failed")
    job_id = add_job(app, repo_id, folders)
    notifier = Notifier(app, sender=lambda *a: True, spawner=lambda *a: None)
    with app.app_context():
        category, title, body = notifier.build("run_finished", {
            "job_id": job_id, "job_name": "Laptop", "status": "completed", "engine": "restic",
            "run_id": 5, "errors": 0,
        })
    assert category == "succeeded"
    assert "Backup completed, but repository Home had errors at its last check." in body


def test_text_is_never_cut_mid_word():
    from app.services.notifier import _truncate

    text = "The REST server refused the username or server password (this is the server login, not the repository password)."
    for limit in range(20, len(text)):
        for cut in (maintenance.shorten(text, limit), _truncate(text, limit)):
            assert len(cut) <= limit
            assert text.startswith(cut[:-1].rstrip())
            word_end = len(cut[:-1].rstrip())
            assert text[word_end] in " ,;:()"


def test_forget_and_prune_pause_while_the_check_failed(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    restic.on("forget", stdout_raw=forget_doc() + "\n")
    restic.on("prune", stdout=[PRUNE_SUMMARY])
    restic.on("check", **CHECK_OK)
    repo_id = repo_with(app, tmp_path, status="check_failed",
                       last_check_at=datetime.utcnow(), last_read_data_at=datetime.utcnow())
    job_id = add_job(app, repo_id, folders)
    backdate(app, repo_id)
    run_ids = [start(app, job_id), start(app, job_id)]
    upkeep(app).wait_idle(timeout=30)
    assert upkeep(app).tick() == []
    upkeep(app).tick()
    assert "forget" not in restic.commands() and "prune" not in restic.commands()
    skipped = tasks(app, status="skipped")
    # Once per job, and once for prune.
    assert sorted(t.kind for t in skipped) == ["forget", "prune"]
    assert all(t.error_message == maintenance.PAUSED_FOR_CHECK for t in skipped)
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        rows = {r["key"]: r for r in maintenance.schedule(repo)}
        assert rows["prune"]["blocked"] == maintenance.PAUSED_FOR_CHECK
        assert rows["check"]["blocked"] is None
        # The run page shows why nothing was removed.
        run = db.session.get(maintenance.RunHistory, run_ids[1])
        assert maintenance.forget_result(maintenance.forget_for_run(run))["text"] == maintenance.PAUSED_FOR_CHECK

    # A passing check resumes both.
    with app.app_context():
        upkeep(app).start(repo_id, "check")
    upkeep(app).wait_idle(timeout=30)
    assert upkeep(app).tick() == [(repo_id, "prune")]
    start(app, job_id)
    upkeep(app).wait_idle(timeout=30)
    assert "forget" in restic.commands() and "prune" in restic.commands()


def test_append_only_forget_is_explained_once_per_job(app, client, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    repo_id = add_repo(app, tmp_path / "repo", append_only=True)
    job_id = add_job(app, repo_id, folders)
    first = start(app, job_id)
    start(app, job_id)
    upkeep(app).wait_idle(timeout=30)
    assert "forget" not in restic.commands()
    (task,) = tasks(app, kind="forget")
    assert (task.status, task.error_message, task.run_id) == ("skipped", maintenance.APPEND_ONLY_FORGET, first)
    page = client.get(f"/history/{first}").get_data(as_text=True)
    assert maintenance.APPEND_ONLY_FORGET in page
    form = client.get(f"/jobs/{job_id}/edit").get_data(as_text=True)
    assert 'data-append-only="1"' in form and "refuses deletes" in form
    note_tag = form[form.index('id="append-only-note"'):]
    assert "hidden" not in note_tag[:note_tag.index(">")]  # shown for this repository


def test_run_page_and_jobs_list_show_the_forget_result(app, client, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()])
    restic.on("forget", stdout_raw=forget_doc(kept=3, removed=1) + "\n")
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    run_id = start(app, job_id)
    upkeep(app).wait_idle(timeout=30)
    page = client.get(f"/history/{run_id}").get_data(as_text=True)
    assert "Old snapshots" in page and "Kept 3 snapshots, removed 1" in page
    listing = client.get("/jobs/").get_data(as_text=True)
    assert "Old snapshots: Kept 3 snapshots, removed 1" in listing


def test_forget_goes_ahead_of_a_waiting_prune(app, restic, folders, tmp_path):
    restic.on("backup", stdout=[summary()], sleep=1.0)
    restic.on("forget", stdout_raw=forget_doc() + "\n")
    restic.on("prune", stdout=[PRUNE_SUMMARY])
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, folders)
    runner = app.config["JOB_RUNNER"]
    with app.app_context():
        run_id = runner.start_job(db.session.get(Job, job_id)).id
    assert wait_for(lambda: runner.restic.active.get(run_id) and runner.restic.active[run_id].process)
    with app.app_context():
        upkeep(app).start(repo_id, "prune")  # queued while the backup runs
    runner.restic.wait(run_id, timeout=30)
    upkeep(app).wait_idle(timeout=30)
    assert restic.commands() == ["backup", "forget", "prune"]


def test_gate_priority_keeps_order_within_a_priority():
    gate = RepoGate()
    gate.acquire_shared(1, "backup")
    order = []

    def task(name, priority):
        with gate.exclusive(1, name, name, priority=priority):
            order.append(name)

    greenlets = [gevent.spawn(task, "prune", -1)]
    gevent.sleep(0)
    greenlets += [gevent.spawn(task, "check", 0)]
    gevent.sleep(0)
    greenlets += [gevent.spawn(task, "forget", 0)]
    gevent.sleep(0)
    assert gate.holders(1)["waiting"] == ["check", "forget", "prune"]
    gate.release_shared(1, "backup")
    gevent.joinall(greenlets, timeout=5)
    assert order == ["check", "forget", "prune"]


def test_next_column_says_why_maintenance_is_skipped(app, client, restic, tmp_path):
    repo_id = repo_with(app, tmp_path, status="bad_password")
    page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
    assert "Skipped: the saved password doesn&#39;t open this repository." in page
    assert "Due now" not in page


def test_go_stack_traces_are_dropped_from_errors():
    from app.services.restic_client import clean_error

    assert clean_error(
        "failed to remove one or more snapshots\nmain.init\n\t/restic/cmd/restic/cmd_forget.go:69\n"
        "runtime.main\n\t/usr/local/go/src/runtime/proc.go:269"
    ) == "failed to remove one or more snapshots"
    assert clean_error("Fatal: repository does not exist\nIs there a repository?") == (
        "repository does not exist\nIs there a repository?"
    )
