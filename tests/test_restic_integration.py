"""The real pinned restic against a temporary local repository.

Skipped when no restic binary is found (packaging/bin/restic.exe on Windows,
or restic on PATH).
"""

import os
import shutil
from pathlib import Path

import pytest

from app.services.restic_client import RepoTarget, ResticClient, repo_id_from

pytestmark = pytest.mark.restic_integration

_BUNDLED = Path(__file__).resolve().parent.parent / "packaging" / "bin" / "restic.exe"
BINARY = str(_BUNDLED) if _BUNDLED.is_file() else shutil.which("restic")

if BINARY is None:
    pytest.skip("restic binary not found", allow_module_level=True)


@pytest.fixture()
def client(tmp_path):
    return ResticClient(binary=BINARY, cache_dir=str(tmp_path / "cache"), host="test-host")


def target(path, password="integration-pw"):
    return RepoTarget(kind="local", location=str(path), password=password)


def test_version_is_supported(client):
    status = client.status()
    assert status["ok"], status


def test_init_then_open(client, tmp_path):
    repo = tmp_path / "repo"
    created = client.init(target(repo), timeout=60)
    assert created.ok, created
    new_id = repo_id_from(created)
    assert new_id and len(new_id) == 64

    opened = client.cat_config(target(repo), timeout=60)
    assert opened.outcome == "ok", opened
    assert repo_id_from(opened) == new_id


def test_wrong_password_maps_to_bad_password(client, tmp_path):
    repo = tmp_path / "repo"
    assert client.init(target(repo), timeout=60).ok
    result = client.cat_config(target(repo, password="not-it"), timeout=60)
    assert (result.code, result.outcome) == (12, "bad_password")
    assert "wrong password" in result.error


def test_empty_folder_maps_to_no_repo(client, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    result = client.cat_config(target(empty), timeout=60)
    assert (result.code, result.outcome) == (10, "no_repo")
    assert result.error.startswith("repository does not exist")
    # Opening never creates anything.
    assert list(empty.iterdir()) == []


def test_init_refuses_an_existing_repository(client, tmp_path):
    repo = tmp_path / "repo"
    assert client.init(target(repo), timeout=60).ok
    again = client.init(target(repo), timeout=60)
    assert again.outcome == "failed"
    assert "already exists" in again.error


# --- Backup jobs through the app's runner ---


@pytest.fixture()
def real_app(app, fake_rclone, tmp_path):
    client = app.config["RESTIC_CLIENT"]
    client.binary = BINARY
    client.cache_dir = str(tmp_path / "cache")
    client.host = "test-host"
    client._status = {"until": 0.0, "value": None}
    return app


def _job_on_new_repo(app, tmp_path, password="integration-pw", **job_fields):
    import json

    from app.extensions import db
    from app.models import Job, Repository

    repo_dir = tmp_path / "repo"
    assert ResticClient(binary=BINARY, cache_dir=str(tmp_path / "cache")).init(
        target(repo_dir), timeout=60
    ).ok
    folders = []
    for name, files in (("photos", {"a.jpg": "aaa", "b.jpg": "bbb"}), ("docs", {"c.txt": "ccc"})):
        folder = tmp_path / name
        folder.mkdir()
        for filename, text in files.items():
            (folder / filename).write_text(text, encoding="utf-8")
        folders.append(str(folder))
    with app.app_context():
        repo = Repository(name="Local", kind="local", location=str(repo_dir), status="ok")
        repo.set_password(password)
        db.session.add(repo)
        db.session.flush()
        job = Job(
            name="Integration", source=folders[0], destination="", engine="restic",
            repository_id=repo.id, source_paths=json.dumps(folders),
            snapshot_tag="rcgui-int00001", **job_fields,
        )
        db.session.add(job)
        db.session.commit()
        return job.id, repo_dir, folders


def _start(app, job_id, **kwargs):
    from app.extensions import db
    from app.models import Job, RunHistory

    runner = app.config["JOB_RUNNER"]
    with app.app_context():
        run_id = runner.start_job(db.session.get(Job, job_id), **kwargs).id
    runner.restic.wait(run_id, timeout=180)
    with app.app_context():
        run = db.session.get(RunHistory, run_id)
        db.session.expunge(run)
        return run


def test_backup_job_end_to_end(real_app, tmp_path):
    import json

    job_id, repo_dir, folders = _job_on_new_repo(real_app, tmp_path)

    first = _start(real_app, job_id)
    assert first.status == "completed", first.error_message
    assert first.snapshot_id and len(first.snapshot_id) == 64
    assert first.files_transferred == 3 and first.bytes_transferred > 0

    # Nothing changed: restic finds the parent (same host and paths) and
    # reads nothing new.
    second = _start(real_app, job_id)
    assert second.status == "completed", second.error_message
    assert second.snapshot_id and second.snapshot_id != first.snapshot_id
    assert second.files_transferred == 0 and second.checks == 3

    # A source that went missing between preflight and restic (here: Run
    # anyway past the hold) is exit 3: a snapshot, with a warning.
    missing = str(tmp_path / "gone")
    with real_app.app_context():
        from app.extensions import db
        from app.models import Job, RunError

        job = db.session.get(Job, job_id)
        job.source_paths = json.dumps(folders + [missing])
        db.session.commit()
    held = _start(real_app, job_id)
    assert held.status == "held" and held.guard == "source_unreachable"
    partial = _start(real_app, job_id, triggered_by="manual_override", allow_deletes=True)
    assert partial.status == "completed" and partial.snapshot_id
    assert partial.errors == 1
    assert partial.error_message == "Backed up, but 1 file couldn't be read."
    with real_app.app_context():
        assert [e.path for e in RunError.query.filter_by(run_id=partial.id)] == [missing]

    dry = _start(real_app, job_id, dry_run=True)
    assert dry.status == "completed" and dry.snapshot_id is None

    listed = ResticClient(binary=BINARY, cache_dir=str(tmp_path / "cache")).run(
        target(repo_dir), ["snapshots"], ["--tag", "rcgui-int00001"], timeout=60
    )
    snapshots = listed.data
    assert sorted(s["id"] for s in snapshots) == sorted(
        [first.snapshot_id, second.snapshot_id, partial.snapshot_id]
    )
    assert all(s["hostname"] == "test-host" for s in snapshots)
    assert all(set(s["tags"]) == {"rcgui", "rcgui-int00001"} for s in snapshots)


def test_wrong_password_fails_the_backup(real_app, tmp_path):
    job_id, _, _ = _job_on_new_repo(real_app, tmp_path)
    from app.extensions import db
    from app.models import Repository

    with real_app.app_context():
        repo = Repository.query.one()
        repo.set_password("not-the-password")
        db.session.commit()
    run = _start(real_app, job_id)
    assert run.status == "failed"
    assert run.error_message == "Wrong repository password"


def test_stop_mid_backup_then_the_next_backup_runs(real_app, tmp_path):
    """A slowed-down backup is stopped; its lock is cleared and the next works."""
    import os

    import gevent

    from app.extensions import db
    from app.models import BandwidthRule, Job, RepoTask, RunHistory

    job_id, repo_dir, folders = _job_on_new_repo(real_app, tmp_path)
    (tmp_path / "photos" / "big.bin").write_bytes(os.urandom(6 * 1024 * 1024))
    with real_app.app_context():
        rule = BandwidthRule(job_id=job_id, limit_value=64, limit_unit="KiB")
        db.session.add(rule)
        db.session.commit()
        rule_id = rule.id

    runner = real_app.config["JOB_RUNNER"]
    with real_app.app_context():
        run = runner.start_job(db.session.get(Job, job_id))
        run_id = run.id
        for _ in range(400):
            entry = runner.restic.active.get(run_id)
            if entry is not None and entry.last_status is not None:
                break
            gevent.sleep(0.05)
        assert runner.restic.active[run_id].process is not None
        runner.stop_job(run)
    with real_app.app_context():
        assert db.session.get(RunHistory, run_id).status == "stopped"
        assert "--limit-upload" in db.session.get(RunHistory, run_id).config_snapshot

    for _ in range(600):
        with real_app.app_context():
            task = RepoTask.query.filter_by(kind="unlock").first()
            if task is not None:
                break
        gevent.sleep(0.05)
    assert task is not None and task.status == "completed", task and task.error_message

    with real_app.app_context():
        db.session.delete(db.session.get(BandwidthRule, rule_id))
        db.session.commit()
    after = _start(real_app, job_id)
    assert after.status == "completed", after.error_message


def test_offline_rest_repository_fails_within_seconds(real_app, tmp_path):
    """Nothing listens on port 9: the backup fails fast while opening the
    repository, instead of waiting out restic's retries."""
    import json
    import time

    from app.extensions import db
    from app.models import Job, Repository

    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "a.txt").write_text("a", encoding="utf-8")
    with real_app.app_context():
        repo = Repository(name="Offline", kind="rest", location="rest:http://127.0.0.1:9/", status="ok")
        repo.set_password("pw")
        db.session.add(repo)
        db.session.flush()
        job = Job(name="Offline", source=str(folder), destination="", engine="restic",
                  repository_id=repo.id, source_paths=json.dumps([str(folder)]),
                  snapshot_tag="rcgui-off00001")
        db.session.add(job)
        db.session.commit()
        job_id, repo_id = job.id, repo.id
    began = time.monotonic()
    run = _start(real_app, job_id)
    assert time.monotonic() - began < 60
    assert run.status == "failed"
    assert "Couldn't reach 127.0.0.1:9" in run.error_message
    with real_app.app_context():
        assert db.session.get(Repository, repo_id).status == "unreachable"


# --- Retention and maintenance (phase 3) ---


def _snapshots(tmp_path, repo_dir, *args):
    listed = ResticClient(binary=BINARY, cache_dir=str(tmp_path / "cache")).run(
        target(repo_dir), ["snapshots"], list(args), timeout=60
    )
    assert listed.ok, listed
    return listed.data or []


def _maintain(app, repo_id, key):
    from app.extensions import db  # noqa: F401

    upkeep = app.config["MAINTENANCE"]
    with app.app_context():
        assert upkeep.start(repo_id, key, manual=True) is not None
    assert upkeep.wait_idle(timeout=300)
    from app.models import RepoTask

    with app.app_context():
        task = RepoTask.query.order_by(RepoTask.id.desc()).first()
        db_task = {"status": task.status, "error": task.error_message, "summary": task.get_summary()}
    return db_task


def _repo_id(app):
    from app.models import Repository

    with app.app_context():
        return Repository.query.one().id


def test_forget_after_backups_keeps_what_the_policy_says(real_app, tmp_path):
    """keep_daily 3: older days lose all but their newest snapshot, the oldest
    days go entirely, and snapshots outside the job's tag are never touched."""
    from app.extensions import db
    from app.models import Job, RepoTask

    job_id, repo_dir, folders = _job_on_new_repo(real_app, tmp_path, keep_daily=3)
    client = ResticClient(binary=BINARY, cache_dir=str(tmp_path / "cache"), host="test-host")
    from datetime import datetime, timedelta

    made = {}
    # Backdated snapshots of this job, in local time like restic's --time:
    # two 6 days ago, then one each 5, 4 and 3 days ago.
    today = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)

    def stamp_of(days, hour=10):
        return (today - timedelta(days=days)).replace(hour=hour).strftime("%Y-%m-%d %H:%M:%S")

    for stamp in (stamp_of(6, 9), stamp_of(6, 18), stamp_of(5), stamp_of(4), stamp_of(3)):
        (tmp_path / "photos" / "a.jpg").write_text(stamp, encoding="utf-8")
        result = client.run(target(repo_dir), ["backup"], [
            "--host", "other-pc", "--tag", "rcgui", "--tag", "rcgui-int00001",
            "--time", stamp, "--", *folders,
        ], timeout=120)
        assert result.ok, result
        made[stamp] = result.messages[-1]["snapshot_id"]
    # Another job's snapshot, older than everything.
    other = client.run(target(repo_dir), ["backup"], [
        "--tag", "rcgui", "--tag", "rcgui-other001", "--time", stamp_of(40),
        "--", folders[1],
    ], timeout=120)
    assert other.ok

    (tmp_path / "photos" / "a.jpg").write_text("today", encoding="utf-8")
    run = _start(real_app, job_id)
    assert run.status == "completed", run.error_message
    assert real_app.config["MAINTENANCE"].wait_idle(timeout=300)

    with real_app.app_context():
        task = RepoTask.query.filter_by(kind="forget").one()
        assert task.status == "completed", task.error_message
        assert task.get_summary()["removed"] == 3
        assert task.get_summary()["kept"] == 3
        assert db.session.get(Job, job_id).snapshot_tag == "rcgui-int00001"

    kept = {s["id"] for s in _snapshots(tmp_path, repo_dir, "--tag", "rcgui-int00001")}
    # Today (the backup just made), 3 and 4 days ago. The renamed PC's
    # snapshots ("other-pc") were in the same group: forget has no host filter.
    assert kept == {run.snapshot_id, made[stamp_of(3)], made[stamp_of(4)]}
    assert len(_snapshots(tmp_path, repo_dir, "--tag", "rcgui-other001")) == 1


def test_forget_keep_last_over_several_real_backups(real_app, tmp_path):
    job_id, repo_dir, _ = _job_on_new_repo(real_app, tmp_path, keep_last=2)
    ids = []
    for i in range(4):
        (tmp_path / "photos" / f"new{i}.txt").write_text(f"change {i}", encoding="utf-8")
        run = _start(real_app, job_id)
        assert run.status == "completed", run.error_message
        assert real_app.config["MAINTENANCE"].wait_idle(timeout=300)
        ids.append(run.snapshot_id)
    kept = sorted(s["id"] for s in _snapshots(tmp_path, repo_dir, "--tag", "rcgui-int00001"))
    assert kept == sorted(ids[-2:])


def test_check_prune_and_read_data_on_a_clean_repo(real_app, tmp_path):
    from app.extensions import db
    from app.models import Repository

    job_id, repo_dir, _ = _job_on_new_repo(real_app, tmp_path, keep_last=1)
    for i in range(2):
        (tmp_path / "photos" / f"n{i}.bin").write_bytes(bytes([i]) * 300_000)
        assert _start(real_app, job_id).status == "completed"
        assert real_app.config["MAINTENANCE"].wait_idle(timeout=300)
    repo_id = _repo_id(real_app)

    check = _maintain(real_app, repo_id, "check")
    assert check["status"] == "completed", check
    assert check["summary"]["num_errors"] == 0

    read = _maintain(real_app, repo_id, "read_data")
    assert read["status"] == "completed", read
    assert read["summary"]["subset"] == "1/12"

    prune = _maintain(real_app, repo_id, "prune")
    assert prune["status"] == "completed", prune
    assert prune["summary"]["freed_bytes"] > 0  # the forgotten snapshot's file

    with real_app.app_context():
        repo = db.session.get(Repository, repo_id)
        assert repo.status == "ok"
        assert repo.last_check_at and repo.last_read_data_at and repo.last_prune_at
        assert repo.read_data_cursor == 2


def test_corrupted_pack_fails_the_check_and_the_job(real_app, tmp_path):
    import os

    from app.extensions import db
    from app.models import Repository
    from app.services import health

    events = []
    real_app.config["EVENTS"].subscribe(lambda name, data: events.append((name, data)))
    job_id, repo_dir, _ = _job_on_new_repo(real_app, tmp_path)
    assert _start(real_app, job_id).status == "completed"
    repo_id = _repo_id(real_app)

    # Flip bytes in the middle of every pack file.
    for pack in (repo_dir / "data").rglob("*"):
        if pack.is_file():
            os.chmod(pack, 0o644)
            data = bytearray(pack.read_bytes())
            for i in range(len(data) // 3, len(data) // 3 + 64):
                data[i] ^= 0xFF
            pack.write_bytes(bytes(data))

    check = _maintain(real_app, repo_id, "check")
    assert check["status"] == "failed"
    assert check["summary"]["num_errors"] >= 1
    with real_app.app_context():
        repo = db.session.get(Repository, repo_id)
        assert repo.status == "check_failed"
        assert "error" in repo.status_detail
        report, _ = health.current_report(real_app.config["TIMEZONE"], 60)
        entry = next(e for e in report["jobs"] if e.job_id == job_id)
        assert entry.state == "failing"
        assert entry.detail.startswith("The last check found ")
        assert entry.detail.endswith(" See the repository page.")
    assert [name for name, _ in events if name == "repo_check_failed"] == ["repo_check_failed"]


def test_check_with_a_wrong_password_is_not_damage(real_app, tmp_path):
    """restic prints a summary with num_errors 1 before exiting 12."""
    from app.extensions import db
    from app.models import Repository

    _job_on_new_repo(real_app, tmp_path)
    repo_id = _repo_id(real_app)
    with real_app.app_context():
        db.session.get(Repository, repo_id).set_password("not-the-password")
        db.session.commit()
    check = _maintain(real_app, repo_id, "check")
    assert check["status"] == "failed"
    assert check["error"] == "Wrong repository password"
    with real_app.app_context():
        repo = db.session.get(Repository, repo_id)
        assert repo.status == "bad_password"
        assert repo.last_check_at is None


_RCLONE = Path(__file__).resolve().parent.parent / "packaging" / "bin" / "rclone.exe"
RCLONE = str(_RCLONE) if _RCLONE.is_file() else shutil.which("rclone")


@pytest.mark.skipif(RCLONE is None, reason="rclone binary not found")
def test_forget_on_an_append_only_rest_server_says_why(real_app, tmp_path):
    """rclone serve restic --append-only stands in for rest-server: deletes get 403."""
    import json
    import socket
    import subprocess
    import time

    from app.extensions import db
    from app.models import Job, Repository, RepoTask

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = subprocess.Popen(
        [RCLONE, "serve", "restic", "--addr", f"127.0.0.1:{port}", "--append-only", str(tmp_path / "rest")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        location = f"rest:http://127.0.0.1:{port}/"
        client = ResticClient(binary=BINARY, cache_dir=str(tmp_path / "cache"))
        rest = RepoTarget(kind="rest", location=location, password="integration-pw")
        for _ in range(50):
            if client.init(rest, timeout=30).ok:
                break
            time.sleep(0.2)
        folder = tmp_path / "data"
        folder.mkdir()
        with real_app.app_context():
            repo = Repository(name="Append", kind="rest", location=location, status="ok")
            repo.set_password("integration-pw")
            db.session.add(repo)
            db.session.flush()
            job = Job(name="Append", source=str(folder), destination="", engine="restic",
                      repository_id=repo.id, source_paths=json.dumps([str(folder)]),
                      snapshot_tag="rcgui-app00001", keep_last=1)
            db.session.add(job)
            db.session.commit()
            job_id, repo_id = job.id, repo.id
        for i in range(2):
            (folder / "a.txt").write_text(f"version {i}", encoding="utf-8")
            assert _start(real_app, job_id).status == "completed"
            assert real_app.config["MAINTENANCE"].wait_idle(timeout=300)
        with real_app.app_context():
            task = RepoTask.query.filter_by(kind="forget").order_by(RepoTask.id.desc()).first()
            assert task.status == "failed"
            assert "refused to delete data" in task.error_message
            assert "Append-only server" in task.error_message
            assert db.session.get(Repository, repo_id).status == "ok"
    finally:
        server.terminate()
        server.wait(timeout=10)


# --- Snapshots and restore (phase 4) ---


def _snapshot_for(app, run):
    from app.extensions import db
    from app.models import Repository

    service = app.config["SNAPSHOTS"]
    with app.app_context():
        repo = Repository.query.one()
        found = service.find(repo, run.snapshot_id)
        assert found is not None
        db.session.expunge(repo)
        return repo, found


def _restore(app, client, repo_id, snapshot_id, form):
    from app.extensions import db
    from app.models import Restore

    response = client.post(
        f"/settings/repositories/{repo_id}/snapshots/{snapshot_id}/restore", data=form
    )
    assert response.status_code == 302, response.get_data(as_text=True)
    with app.app_context():
        row_id = Restore.query.order_by(Restore.id.desc()).first().id
    app.config["RESTORES"].wait(row_id, timeout=180)
    with app.app_context():
        row = db.session.get(Restore, row_id)
        db.session.expunge(row)
        return row


def test_browse_a_real_snapshot(real_app, tmp_path):
    from app.services import snapshots as snap

    job_id, _, folders = _job_on_new_repo(real_app, tmp_path)
    run = _start(real_app, job_id)
    repo, snapshot = _snapshot_for(real_app, run)
    service = real_app.config["SNAPSHOTS"]
    photos = snap.snapshot_path(folders[0], snapshot["windows"])
    with real_app.app_context():
        listing = service.listing(repo, snapshot, photos)
        parent = service.listing(repo, snapshot, snap.snapshot_path(str(tmp_path), snapshot["windows"]))
    assert [(e["name"], e["type"], e["size"]) for e in listing.entries] == [
        ("a.jpg", "file", 3), ("b.jpg", "file", 3),
    ]
    # One level only, folders first.
    assert [e["name"] for e in parent.entries] == ["docs", "photos"]
    assert all(e["type"] == "dir" for e in parent.entries)
    # The page shows Windows paths the Windows way.
    page = real_app.test_client().get(
        f"/settings/repositories/{repo.id}/snapshots/{snapshot['id']}/browse",
        query_string={"path": photos},
    ).get_data(as_text=True)
    assert "Select a.jpg" in page
    assert snap.display_path(photos, snapshot["windows"]) in page.replace("&#39;", "'")


def test_restore_a_folder_to_a_new_folder(real_app, tmp_path):
    import filecmp

    from app.services import snapshots as snap

    job_id, _, folders = _job_on_new_repo(real_app, tmp_path)
    (tmp_path / "photos" / "sub").mkdir()
    (tmp_path / "photos" / "sub" / "d[1].jpg").write_text("ddd", encoding="utf-8")
    run = _start(real_app, job_id)
    repo, snapshot = _snapshot_for(real_app, run)
    out = tmp_path / "restored"
    row = _restore(real_app, real_app.test_client(), repo.id, snapshot["id"], {
        "parent": snap.snapshot_path(str(tmp_path), snapshot["windows"]),
        "item": ["photos"], "mode": "new", "target": str(out),
    })
    assert row.status == "completed", row.error_message
    # Just the folder, without the path above it.
    assert sorted(p.name for p in out.iterdir()) == ["photos"]
    compare = filecmp.dircmp(tmp_path / "photos", out / "photos")
    assert not compare.diff_files and not compare.left_only and not compare.right_only
    assert (out / "photos" / "sub" / "d[1].jpg").read_text(encoding="utf-8") == "ddd"
    assert row.files_restored >= 3


def test_restore_to_the_original_location_if_newer(real_app, tmp_path):
    import os
    import time

    from app.services import snapshots as snap

    job_id, _, folders = _job_on_new_repo(real_app, tmp_path)
    run = _start(real_app, job_id)
    repo, snapshot = _snapshot_for(real_app, run)
    photos = tmp_path / "photos"
    old = time.time() - 86400
    # a.jpg: changed and older than the backup's copy -> replaced.
    (photos / "a.jpg").write_text("changed-older", encoding="utf-8")
    os.utime(photos / "a.jpg", (old, old))
    # b.jpg: changed and newer -> kept.
    (photos / "b.jpg").write_text("changed-newer", encoding="utf-8")
    future = time.time() + 86400
    os.utime(photos / "b.jpg", (future, future))
    (photos / "local-only.txt").write_text("mine", encoding="utf-8")

    client = real_app.test_client()
    base = f"/settings/repositories/{repo.id}/snapshots/{snapshot['id']}"
    form = {
        "parent": snap.snapshot_path(str(photos), snapshot["windows"]),
        "item": ["a.jpg", "b.jpg"], "mode": "original", "overwrite": "if-newer",
    }
    preview = client.post(base + "/restore/preview", data=form).get_json()
    real_app.config["RESTORES"].wait(preview["id"], timeout=180)
    status = client.get(preview["status_url"]).get_json()
    assert status["status"] == "completed", status
    assert status["actions"].get("updated") == 1 and status["actions"].get("unchanged") == 1
    assert status["overwritten"] == [str(photos / "a.jpg")]
    # restic calls b.jpg "unchanged"; the app works out it was kept as newer.
    assert status["newer_on_disk"] == 1
    # Nothing was written by the preview.
    assert (photos / "a.jpg").read_text(encoding="utf-8") == "changed-older"

    row = _restore(real_app, client, repo.id, snapshot["id"],
                   {**form, "preview_id": preview["id"], "confirm": "1"})
    assert row.status == "completed", row.error_message
    assert (photos / "a.jpg").read_text(encoding="utf-8") == "aaa"
    assert (photos / "b.jpg").read_text(encoding="utf-8") == "changed-newer"
    assert (photos / "local-only.txt").exists()  # no --delete
    # The preview's counts are the real ones.
    real = row.get_summary()
    for key in ("files_restored", "files_skipped", "bytes_restored", "bytes_skipped"):
        assert real[key] == status["counts"][key], key

    # Existing folders aren't "missing": restic's dry run calls them restored.
    folders_form = {
        "parent": snap.snapshot_path(str(tmp_path), snapshot["windows"]),
        "item": ["photos", "docs"], "mode": "original", "overwrite": "if-newer",
    }
    whole = client.post(base + "/restore/preview", data=folders_form).get_json()
    real_app.config["RESTORES"].wait(whole["id"], timeout=180)
    status = client.get(whole["status_url"]).get_json()
    assert status["actions"].get("restored", 0) >= 2
    assert status["existing_dirs"] == status["actions"]["restored"]

    # The default, "files that differ", brings back the backed-up b.jpg too.
    again = client.post(base + "/restore/preview", data={**form, "overwrite": "if-changed"}).get_json()
    real_app.config["RESTORES"].wait(again["id"], timeout=180)
    status = client.get(again["status_url"]).get_json()
    assert status["actions"].get("updated") == 1 and status["overwritten"] == [str(photos / "b.jpg")]
    row = _restore(real_app, client, repo.id, snapshot["id"],
                   {**form, "preview_id": again["id"], "confirm": "1"})
    assert (photos / "b.jpg").read_text(encoding="utf-8") == "bbb"


def test_download_a_folder_as_a_zip(real_app, tmp_path):
    import io
    import zipfile

    from app.services import snapshots as snap

    job_id, _, folders = _job_on_new_repo(real_app, tmp_path)
    run = _start(real_app, job_id)
    repo, snapshot = _snapshot_for(real_app, run)
    path = snap.snapshot_path(folders[0], snapshot["windows"])
    response = real_app.test_client().get(
        f"/settings/repositories/{repo.id}/snapshots/{snapshot['id']}/download",
        query_string={"path": path},
    )
    assert response.status_code == 200
    assert 'filename="photos.zip"' in response.headers["Content-Disposition"]
    archive = zipfile.ZipFile(io.BytesIO(response.get_data()))
    assert sorted(archive.namelist()) == ["photos/a.jpg", "photos/b.jpg"]
    assert archive.read("photos/a.jpg") == b"aaa"
    assert not real_app.config["SNAPSHOTS"].downloads

    single = real_app.test_client().get(
        f"/settings/repositories/{repo.id}/snapshots/{snapshot['id']}/download",
        query_string={"path": path + "/b.jpg"},
    )
    assert single.get_data() == b"bbb"


def test_delete_a_job_with_its_snapshots(real_app, tmp_path):
    job_id, repo_dir, _ = _job_on_new_repo(real_app, tmp_path)
    assert _start(real_app, job_id).status == "completed"
    assert real_app.config["MAINTENANCE"].wait_idle(timeout=300)
    # Another job's snapshot in the same repository must survive.
    other = tmp_path / "other"
    other.mkdir()
    (other / "o.txt").write_text("o", encoding="utf-8")
    keep = ResticClient(binary=BINARY, cache_dir=str(tmp_path / "cache")).run(
        target(repo_dir), ["backup"], ["--tag", "rcgui", "--tag", "rcgui-other001", str(other)], timeout=120
    )
    assert keep.ok, keep
    assert len(_snapshots(tmp_path, repo_dir, "--tag", "rcgui-int00001")) == 1

    response = real_app.test_client().post(
        f"/jobs/{job_id}/delete", data={"delete_snapshots": "1", "confirm_delete_snapshots": "1"}
    )
    assert response.status_code == 302
    assert real_app.config["MAINTENANCE"].wait_idle(timeout=300)
    assert _snapshots(tmp_path, repo_dir, "--tag", "rcgui-int00001") == []
    assert len(_snapshots(tmp_path, repo_dir, "--tag", "rcgui-other001")) == 1


def test_delete_a_job_keeping_snapshots_then_restore_from_all_snapshots(real_app, tmp_path):
    from app.services import snapshots as snap

    job_id, repo_dir, folders = _job_on_new_repo(real_app, tmp_path)
    run = _start(real_app, job_id)
    assert real_app.config["MAINTENANCE"].wait_idle(timeout=300)
    client = real_app.test_client()
    assert client.post(f"/jobs/{job_id}/delete").status_code == 302
    repo_id = _repo_id(real_app)
    page = client.get(f"/settings/repositories/{repo_id}/snapshots").get_data(as_text=True)
    assert run.snapshot_id[:8] in page and "Deleted job: Integration" in page

    repo, snapshot = _snapshot_for(real_app, run)
    out = tmp_path / "from-deleted"
    row = _restore(real_app, client, repo_id, snapshot["id"], {
        "parent": snap.snapshot_path(folders[1], snapshot["windows"]),
        "item": ["c.txt"], "mode": "new", "target": str(out),
    })
    assert row.status == "completed", row.error_message
    assert row.job_id is None and row.job_name == "Integration"
    assert (out / "c.txt").read_text(encoding="utf-8") == "ccc"

    # Into the same, now non-empty folder: previewed first; nothing differs,
    # so it goes ahead without asking to confirm.
    form = {
        "parent": snap.snapshot_path(folders[1], snapshot["windows"]),
        "item": ["c.txt"], "mode": "new", "target": str(out),
    }
    base = f"/settings/repositories/{repo_id}/snapshots/{snapshot['id']}"
    preview = client.post(base + "/restore/preview", data=form).get_json()
    assert preview["needed"]
    real_app.config["RESTORES"].wait(preview["id"], timeout=180)
    status = client.get(preview["status_url"]).get_json()
    assert status["status"] == "completed" and not status["actions"].get("updated")
    assert status["actions"].get("unchanged") == 1


def test_a_killed_reader_leaves_a_lock_that_unlock_clears(client, tmp_path):
    """dump and restore take a read lock. Killed, restic leaves it behind;
    a plain unlock clears it, because the PID is dead on this host (on
    Windows only once the app has closed its handle to the process)."""
    import os

    from app.services.restic_process import ChildProcess

    repo = tmp_path / "repo"
    assert client.init(target(repo), timeout=60).ok
    data = tmp_path / "big"
    data.mkdir()
    (data / "f.bin").write_bytes(os.urandom(64 * 1024 * 1024))
    backup = client.run(target(repo), ["backup"], [str(data)], timeout=300)
    assert backup.ok, backup
    snapshot_id = backup.messages[-1]["snapshot_id"]
    path = "/" + str(data / "f.bin").replace(":", "").replace("\\", "/").lstrip("/")
    child = ChildProcess(
        client.build_argv(target(repo), ["dump"], ["--", snapshot_id, path], json_output=False),
        client.build_env(target(repo)),
    )
    child.popen.stdout.read(1024)  # restic is under way (and holds its lock)
    child.kill()
    child.popen.wait(timeout=30)
    child.release()

    def lock_ids():
        process = client.spawn(
            target(repo), ["list", "locks"], ["--no-lock"], json_output=False, timeout=60
        )
        ids = [
            m["text"].strip() for m in process.messages
            if m.get("stream") == "stdout" and m.get("text", "").strip()
        ]
        assert process.wait().ok
        return ids

    assert len(lock_ids()) == 1
    assert client.unlock(target(repo), timeout=60).ok
    assert lock_ids() == []


# --- More backup settings ---


def _set_options(app, job_id, **options):
    import json

    from app.extensions import db
    from app.models import Job

    with app.app_context():
        job = db.session.get(Job, job_id)
        saved = json.loads(job.restic_options or "{}")
        saved.update(options)
        job.restic_options = json.dumps(saved)
        db.session.commit()


def test_compression_max_on_a_version_2_repository(real_app, tmp_path):
    job_id, repo_dir, folders = _job_on_new_repo(real_app, tmp_path)
    # Very compressible: 8 MiB of one repeated line.
    (Path(folders[0]) / "log.txt").write_text("the same line again\n" * 420_000, encoding="utf-8")
    _set_options(real_app, job_id, compression="max")
    run = _start(real_app, job_id)
    assert run.status == "completed", run.error_message
    snapshot = run.get_config_snapshot()
    argv = snapshot["argv"]
    assert argv[argv.index("--compression") + 1] == "max"
    assert dict(snapshot["settings"])["Compression"] == "Max"

    import json
    import subprocess

    stats = subprocess.run(
        [BINARY, "stats", "--json", "--mode", "raw-data", "--no-cache"],
        # Drop inherited RESTIC_* (the Docker image sets RESTIC_HOST, which
        # would make stats count only that host's snapshots).
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("RESTIC_")},
            "RESTIC_REPOSITORY": str(repo_dir),
            "RESTIC_PASSWORD": "integration-pw",
        },
        capture_output=True, text=True, timeout=60,
    )
    assert stats.returncode == 0, stats.stderr
    assert json.loads(stats.stdout)["compression_ratio"] > 20, stats.stdout


def test_version_1_repository_is_refused_at_save_and_at_run_time(real_app, tmp_path):
    from app.extensions import db
    from app.models import Job, Repository, RunHistory

    repo_dir = tmp_path / "v1"
    made = ResticClient(binary=BINARY, cache_dir=str(tmp_path / "cache")).run(
        target(repo_dir), ["init"], ["--repository-version", "1"], timeout=60
    )
    assert made.ok, made
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "a.txt").write_text("a" * 10_000, encoding="utf-8")
    client = real_app.test_client()

    # Added through the app: the format version is read from the repository.
    response = client.post("/settings/repositories/new", data={
        "name": "Old", "kind": "local", "local_path": str(repo_dir), "mode": "existing",
        "password": "integration-pw",
    })
    assert response.status_code == 302, response.get_data(as_text=True)
    with real_app.app_context():
        repo = Repository.query.one()
        assert repo.format_version == 1
        repo_id = repo.id

    form = {
        "engine": "restic", "name": "Old repo", "source_paths": [str(folder)],
        "repository_id": str(repo_id), "keep_preset": "all", "compression": "max",
        "max_retries": "3", "retry_delay_seconds": "60",
    }
    refused = client.post("/jobs/create", data=form)
    assert refused.status_code == 400
    assert "can&#39;t compress" in refused.get_data(as_text=True)
    assert client.post("/jobs/create", data={**form, "compression": "auto"}).status_code == 302

    # A job saved before the version was known, then run: refused, nothing stored.
    with real_app.app_context():
        repo = db.session.get(Repository, repo_id)
        repo.format_version = None
        job = Job.query.one()
        job_id = job.id
        db.session.commit()
    _set_options(real_app, job_id, compression="max")
    run = _start(real_app, job_id)
    assert run.status == "failed"
    assert "format version 1, which can't compress" in run.error_message
    with real_app.app_context():
        assert db.session.get(Repository, repo_id).format_version == 1
        assert RunHistory.query.filter_by(snapshot_id=None).count() == 1
    assert _snapshots(tmp_path, repo_dir) == []

    _set_options(real_app, job_id, compression="auto")
    assert _start(real_app, job_id).status == "completed"


def test_forget_keep_within_keeps_recent_snapshots(real_app, tmp_path):
    """--keep-within 3d plus keep_last 1: everything from the last 3 days stays,
    older snapshots go, except the newest (kept by keep_last anyway)."""
    from datetime import datetime, timedelta

    from app.models import RepoTask

    job_id, repo_dir, folders = _job_on_new_repo(
        real_app, tmp_path, keep_last=1, keep_within_days=3
    )
    client = ResticClient(binary=BINARY, cache_dir=str(tmp_path / "cache"), host="test-host")
    now = datetime.now().replace(microsecond=0)
    made = {}
    for days in (10, 5, 2.5, 1):
        stamp = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        (tmp_path / "photos" / "a.jpg").write_text(stamp, encoding="utf-8")
        result = client.run(target(repo_dir), ["backup"], [
            "--host", "test-host", "--tag", "rcgui", "--tag", "rcgui-int00001",
            "--time", stamp, "--", *folders,
        ], timeout=120)
        assert result.ok, result
        made[days] = result.messages[-1]["snapshot_id"]

    (tmp_path / "photos" / "a.jpg").write_text("today", encoding="utf-8")
    run = _start(real_app, job_id)
    assert run.status == "completed", run.error_message
    assert real_app.config["MAINTENANCE"].wait_idle(timeout=300)
    with real_app.app_context():
        task = RepoTask.query.filter_by(kind="forget").one()
        assert task.status == "completed", task.error_message
    kept = {s["id"] for s in _snapshots(tmp_path, repo_dir, "--tag", "rcgui-int00001")}
    assert kept == {run.snapshot_id, made[2.5], made[1]}


def _wait_for_status(app, run_id, timeout=60):
    import gevent

    runner = app.config["JOB_RUNNER"]
    for _ in range(int(timeout / 0.02)):
        entry = runner.restic.active.get(run_id)
        if entry is not None and entry.last_status and entry.process is not None:
            return entry
        gevent.sleep(0.02)
    raise AssertionError("no progress from restic")


def test_no_scan_backup_shows_progress_without_percent(real_app, tmp_path, monkeypatch):
    import os

    from app.extensions import db
    from app.models import Job
    from app.services import restic_client

    monkeypatch.setattr(restic_client, "PROGRESS_FPS", "10")
    job_id, _, folders = _job_on_new_repo(real_app, tmp_path)
    for i in range(4):
        (Path(folders[0]) / f"big{i}.bin").write_bytes(os.urandom(48 * 1024 * 1024))
    _set_options(real_app, job_id, no_scan=True)
    runner = real_app.config["JOB_RUNNER"]
    with real_app.app_context():
        run_id = runner.start_job(db.session.get(Job, job_id)).id
    _wait_for_status(real_app, run_id)
    seen = []
    while runner.restic.is_active(run_id):
        progress = runner.restic.progress(run_id)
        if progress and progress["stage"] != "opening":
            seen.append(progress)
        import gevent

        gevent.sleep(0.05)
    runner.restic.wait(run_id, timeout=180)
    assert seen
    assert all(p["noScan"] and p["percent"] == 0 and p["eta"] is None and p["totalBytes"] == 0
               for p in seen)
    assert all(p["stage"] == "running" for p in seen)
    assert max(p["bytes"] for p in seen) > 0
    with real_app.app_context():
        from app.models import RunHistory

        run = db.session.get(RunHistory, run_id)
        assert run.status == "completed", run.error_message
        assert "--no-scan" in run.get_config_snapshot()["argv"]
        assert run.checks == 7  # 3 small files and 4 big ones


@pytest.mark.skipif(os.name != "nt" or RCLONE is None, reason="Windows priority classes, with rclone")
def test_low_priority_applies_to_restic_and_its_rclone(real_app, tmp_path, monkeypatch):
    """An rclone: repository, so restic starts rclone: both run below normal."""
    import json
    import subprocess

    import gevent

    from app.extensions import db
    from app.models import BandwidthRule, Job, Repository, RunHistory
    from app.services import restic_client

    monkeypatch.setattr(restic_client, "PROGRESS_FPS", "10")
    real_app.config["RESTIC_CLIENT"].rclone_binary = RCLONE
    location = "rclone:" + str(tmp_path / "rrepo").replace("\\", "/")
    rtarget = RepoTarget(kind="rclone", location=location, password="integration-pw")
    setup = ResticClient(binary=BINARY, cache_dir=str(tmp_path / "cache"), rclone_binary=RCLONE)
    assert setup.init(rtarget, timeout=120).ok
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "big.bin").write_bytes(os.urandom(8 * 1024 * 1024))
    with real_app.app_context():
        repo = Repository(name="Via rclone", kind="rclone", location=location, status="ok")
        repo.set_password("integration-pw")
        db.session.add(repo)
        db.session.flush()
        job = Job(name="Low", source=str(folder), destination="", engine="restic",
                  repository_id=repo.id, source_paths=json.dumps([str(folder)]),
                  snapshot_tag="rcgui-low00001", restic_options=json.dumps({"low_priority": True}))
        db.session.add(job)
        db.session.flush()
        # Slowed down, so it is still running while it is looked at.
        db.session.add(BandwidthRule(job_id=job.id, limit_value=256, limit_unit="KiB"))
        db.session.commit()
        job_id = job.id
    runner = real_app.config["JOB_RUNNER"]
    with real_app.app_context():
        run_id = runner.start_job(db.session.get(Job, job_id)).id
    entry = _wait_for_status(real_app, run_id)
    pid = entry.process.pid
    script = (
        f"Get-CimInstance Win32_Process -Filter 'ProcessId={pid} or ParentProcessId={pid}' | "
        "ForEach-Object { \"$($_.Name) $($_.Priority)\" }"
    )
    pool = gevent.get_hub().threadpool
    out = pool.spawn(
        subprocess.run, ["powershell", "-NoProfile", "-Command", script],
        capture_output=True, text=True, timeout=60,
    ).get()
    with real_app.app_context():
        runner.stop_job(db.session.get(RunHistory, run_id))
    rows = dict(line.split() for line in out.stdout.splitlines() if line.strip())
    # Win32_Process.Priority is the base priority: 6 below normal, 8 normal.
    assert rows.get("restic.exe") == "6", out.stdout + out.stderr
    assert rows.get("rclone.exe") == "6", out.stdout + out.stderr
