"""Snapshots, browsing, restores, downloads and deleting a job's snapshots.

Uses FakeRestic; test_restic_integration.py runs the real binary.
"""

import json
import os

import gevent
from gevent import socket
import pytest

from app.extensions import db
from app.models import Job, RepoTask, Repository, Restore, RunHistory
from app.services import maintenance
from app.services import restores as restore_service
from app.services import snapshots as snap
from app.services.notifier import Notifier
from tests.test_restic_jobs import add_job, add_repo, wait_for

WINDOWS = os.name == "nt"
SNAP_A = "a" * 64
SNAP_B = "b" * 64
SNAP_C = "c" * 64
# The folder the fake backups were made of, as this machine writes it.
NATIVE = "C:\\data\\src" if WINDOWS else "/data/src"
TREE = "/C/data/src" if WINDOWS else "/data/src"


@pytest.fixture()
def restic(fake_rclone, fake_restic):
    return fake_restic


@pytest.fixture()
def events(app):
    seen = []
    app.config["EVENTS"].subscribe(lambda name, data: seen.append((name, data)))
    return seen


def snapshot_json(snapshot_id, tags, time="2026-12-01T10:00:00.1234567-05:00", paths=(NATIVE,)):
    return {
        "time": time, "tree": "f" * 64, "paths": list(paths), "hostname": "laptop",
        "username": "me", "tags": tags, "id": snapshot_id, "short_id": snapshot_id[:8],
        "summary": {"files_new": 3, "files_changed": 1, "data_added": 2048,
                    "total_files_processed": 10, "total_bytes_processed": 9999},
    }


def node(path, kind="file", size=4):
    return {
        "name": path.rsplit("/", 1)[-1], "type": kind, "path": path, "size": size,
        "mtime": "2026-11-30T08:00:00-05:00", "message_type": "node", "struct_type": "node",
    }


def ls_output(folder=TREE):
    return [
        {"message_type": "snapshot", "id": SNAP_A},
        node(folder, "dir"),
        node(folder + "/zeta.txt"),
        node(folder + "/photos", "dir"),
        node(folder + "/Alpha.txt"),
        node(folder + "/photos/deep.jpg"),  # not directly inside: ignored
    ]


@pytest.fixture()
def setup(app, restic, tmp_path):
    """A repository with three snapshots: the job's, a deleted job's, and
    one made outside the app."""
    repo_id = add_repo(app, tmp_path / "repo")
    job_id = add_job(app, repo_id, [NATIVE], snapshot_tag="rcgui-0000aaaa")
    restic.on("snapshots", stdout_raw=json.dumps([
        snapshot_json(SNAP_A, ["rcgui", "rcgui-0000aaaa"]),
        snapshot_json(SNAP_B, ["rcgui", "rcgui-0000dead"], time="2026-12-02T10:00:00Z"),
        snapshot_json(SNAP_C, ["manual"], time="2026-11-01T10:00:00Z"),
    ]))
    restic.on("ls", stdout=ls_output())
    return {"repo_id": repo_id, "job_id": job_id}


def restic_calls(restic, command):
    return [c["argv"] for c in restic.calls() if c["argv"][0] == command]


# --- paths ---


def test_windows_paths_display_and_convert():
    assert snap.display_path("/C/Users/me", True) == "C:\\Users\\me"
    assert snap.display_path("/C", True) == "C:\\"
    assert snap.display_path("/mnt/data", False) == "/mnt/data"
    assert snap.snapshot_path("C:\\Users\\me\\", True) == "/C/Users/me"
    assert snap.snapshot_path("c:\\", True) == "/C"
    assert snap.is_windows_snapshot(["C:\\Users"]) and not snap.is_windows_snapshot(["/mnt"])
    assert snap.breadcrumbs("/C/Users", True) == [("Snapshot", "/"), ("C:", "/C"), ("Users", "/C/Users")]


def test_native_path_only_on_a_matching_system():
    assert snap.native_path("/C/Users/me", True) == ("C:\\Users\\me" if WINDOWS else None)
    assert snap.native_path("/mnt/data", False) == (None if WINDOWS else "/mnt/data")


def test_paths_and_ids_are_checked_before_reaching_restic():
    assert snap.clean_path("/C/Users") == "/C/Users"
    assert snap.clean_path("/") == "/"
    for bad in ("C/Users", "-x", "/a/../b", "//server", "/a/./b", "/a\nb", "/a/", "", None):
        assert snap.clean_path(bad) is None, bad
    assert snap.valid_snapshot_id("deadbeef") and snap.valid_snapshot_id(SNAP_A)
    for bad in ("latest", "--tag", "abc", "DEADBEEF", "deadbeef:/x"):
        assert not snap.valid_snapshot_id(bad), bad
    assert not snap.valid_name("a/b") and not snap.valid_name("..") and snap.valid_name("-x")


def test_include_patterns_match_names_literally():
    assert snap.include_pattern("photos") == "/photos"
    assert snap.include_pattern("a[1]*?.txt") == "/a[[]1][*][?].txt"
    assert snap.include_pattern("-dash") == "/-dash"


def test_restic_times_become_utc():
    value = snap.parse_time("2026-12-07T02:57:21.8418618-05:00")
    assert value.isoformat() == "2026-12-07T07:57:21.841861"
    assert snap.parse_time("2026-12-07T02:57:21Z").hour == 2
    assert snap.parse_time("nonsense") is None


# --- restore specs ---


def windows_snapshot():
    return {"id": SNAP_A, "short_id": SNAP_A[:8], "windows": WINDOWS, "time": None, "paths": [NATIVE]}


def test_spec_for_a_new_folder(tmp_path):
    spec = restore_service.build_spec(
        windows_snapshot(), TREE, [{"name": "photos", "type": "dir"}, {"name": "a*b", "type": "file"}],
        "new", target=str(tmp_path / "out"),
    )
    assert spec["target"] == str(tmp_path / "out") and spec["overwrite"] == "if-changed"
    args = restore_service.restore_args(spec, SNAP_A)
    assert args == [
        "--target", str(tmp_path / "out"), "--overwrite", "if-changed",
        "--include", "/photos", "--include", "/a[*]b", "--", f"{SNAP_A}:{TREE}",
    ]
    dry = restore_service.restore_args(spec, SNAP_A, dry_run=True)
    assert dry[:2] == ["--dry-run", "-vv"]
    root = restore_service.build_spec(windows_snapshot(), "/", [{"name": "x"}], "new", target=str(tmp_path))
    assert restore_service.restore_args(root, SNAP_A)[-2:] == ["--", SNAP_A]


@pytest.mark.parametrize("target", ["", "relative\\folder", "relative/folder", "-flag"])
def test_new_folder_target_must_be_absolute(target):
    with pytest.raises(restore_service.RestoreError):
        restore_service.build_spec(windows_snapshot(), TREE, [{"name": "a"}], "new", target=target)


def test_spec_for_the_original_location():
    spec = restore_service.build_spec(
        windows_snapshot(), TREE, [{"name": "photos", "type": "dir"}], "original", overwrite="if-newer"
    )
    assert spec["target"] == NATIVE and spec["overwrite"] == "if-newer"
    with pytest.raises(restore_service.RestoreError):
        restore_service.build_spec(windows_snapshot(), TREE, [{"name": "a"}], "original", overwrite="sometimes")
    with pytest.raises(restore_service.RestoreError):
        restore_service.build_spec(windows_snapshot(), "/", [{"name": "C"}], "original", overwrite="always")
    other = dict(windows_snapshot(), windows=not WINDOWS)
    with pytest.raises(restore_service.RestoreError, match="different kind of system"):
        restore_service.build_spec(other, "/C/x" if not WINDOWS else "/x", [{"name": "a"}], "original",
                                   overwrite="always")


def test_never_restores_into_a_local_repository(tmp_path):
    repo = Repository(kind="local", location=str(tmp_path / "repo"))
    for target, name in ((tmp_path / "repo" / "inside", "a"), (tmp_path, "repo")):
        with pytest.raises(restore_service.RestoreError, match="repository's own folder"):
            restore_service.build_spec(windows_snapshot(), TREE, [{"name": name}], "new",
                                       target=str(target), repo=repo)
    restore_service.build_spec(windows_snapshot(), TREE, [{"name": "a"}], "new",
                               target=str(tmp_path / "elsewhere"), repo=repo)


# --- snapshot lists ---


def test_job_snapshots_lists_only_its_own(app, client, setup, restic):
    with app.app_context():
        db.session.add(RunHistory(job_id=setup["job_id"], status="completed", engine="restic",
                                  snapshot_id=SNAP_A))
        db.session.commit()
    page = client.get(f"/jobs/{setup['job_id']}/snapshots").get_data(as_text=True)
    assert SNAP_A[:8] in page and SNAP_B[:8] not in page and SNAP_C[:8] not in page
    assert "Run #1" in page and "2.0 KB" in page and "3 / 1" in page
    # 10:00 -05:00 is 10:00 in New York (the test timezone).
    assert "2026-12-01 10:00" in page
    args = restic_calls(restic, "snapshots")[0]
    assert "--no-lock" in args


def test_all_snapshots_tells_them_apart_and_caches(app, client, setup, restic):
    page = client.get(f"/settings/repositories/{setup['repo_id']}/snapshots").get_data(as_text=True)
    assert all(s[:8] in page for s in (SNAP_A, SNAP_B, SNAP_C))
    assert "Laptop" in page and "A deleted job" in page and "Not made by this app" in page
    assert "manual" in page  # other tags are shown
    # Newest first.
    assert page.index(SNAP_B[:8]) < page.index(SNAP_A[:8]) < page.index(SNAP_C[:8])
    client.get(f"/jobs/{setup['job_id']}/snapshots")
    assert len(restic_calls(restic, "snapshots")) == 1
    client.post(f"/settings/repositories/{setup['repo_id']}/snapshots/refresh")
    client.get(f"/settings/repositories/{setup['repo_id']}/snapshots")
    assert len(restic_calls(restic, "snapshots")) == 2


def test_cache_is_cleared_after_forget_and_backup(app, setup, restic):
    service = app.config["SNAPSHOTS"]
    with app.app_context():
        repo = db.session.get(Repository, setup["repo_id"])
        service.snapshots(repo)
        assert service.cached_at(repo.id) is not None
        service.listing(repo, service.find(repo, SNAP_A), TREE)
        restic.on("forget", stdout_raw="[]")
        upkeep = app.config["MAINTENANCE"]
        upkeep._queue(repo, "forget", job_id=setup["job_id"])
    upkeep.wait_idle(timeout=10)
    assert service.cached_at(setup["repo_id"]) is None
    assert not service._listings


def test_listing_failure_during_maintenance_says_busy(app, client, setup, restic):
    restic.fail("ls", 1, "load tree: pack not found")
    gate = app.config["REPO_GATE"]
    assert gate.acquire_exclusive(setup["repo_id"], ("test", 1), label="Prune")
    try:
        page = client.get(
            f"/settings/repositories/{setup['repo_id']}/snapshots/{SNAP_A}/browse?path={TREE}"
        ).get_data(as_text=True)
    finally:
        gate.release_exclusive(setup["repo_id"], ("test", 1))
    assert "Repository busy" in page


# --- browsing ---


def test_browse_lists_one_level_folders_first(app, client, setup, restic):
    page = client.get(
        f"/settings/repositories/{setup['repo_id']}/snapshots/{SNAP_A}/browse"
    ).get_data(as_text=True)
    # It starts at the backed-up folder.
    args = restic_calls(restic, "ls")[0]
    assert args[-3:] == ["--", SNAP_A, TREE] and "--no-lock" in args
    assert page.index(">photos") < page.index("Alpha.txt") < page.index("zeta.txt")
    assert "deep.jpg" not in page
    assert "Select Alpha.txt" in page and "Select photos" in page
    assert ("C:" if WINDOWS else "data") in page  # breadcrumbs
    # Going back to a folder uses the cache.
    client.get(f"/settings/repositories/{setup['repo_id']}/snapshots/{SNAP_A}/browse?path={TREE}")
    assert len(restic_calls(restic, "ls")) == 1


@pytest.mark.parametrize("path", ["relative", "/a/../b", "-x"])
def test_browse_refuses_bad_paths(client, setup, path):
    response = client.get(
        f"/settings/repositories/{setup['repo_id']}/snapshots/{SNAP_A}/browse", query_string={"path": path}
    )
    assert response.status_code == 404


def test_browse_refuses_bad_snapshot_ids(client, setup):
    assert client.get(f"/settings/repositories/{setup['repo_id']}/snapshots/latest/browse").status_code == 404


def test_big_folders_are_capped(app, setup, restic, monkeypatch):
    monkeypatch.setattr(snap, "MAX_ENTRIES", 2)
    service = app.config["SNAPSHOTS"]
    with app.app_context():
        repo = db.session.get(Repository, setup["repo_id"])
        listing = service.listing(repo, service.find(repo, SNAP_A), TREE)
    assert listing.total == 3 and len(listing.entries) == 2 and listing.truncated
    assert listing.entries[0]["name"] == "photos"


# --- restoring ---


def restore_rows(app):
    with app.app_context():
        rows = Restore.query.order_by(Restore.id).all()
        for row in rows:
            db.session.expunge(row)
        return rows


def browse_url(setup, suffix=""):
    return f"/settings/repositories/{setup['repo_id']}/snapshots/{SNAP_A}{suffix}"


def test_restore_to_a_new_folder(app, client, setup, restic, tmp_path, events):
    restic.on("restore", stdout=[
        {"message_type": "status", "percent_done": 0.5, "files_restored": 1, "total_files": 2,
         "bytes_restored": 4, "total_bytes": 8},
        {"message_type": "summary", "total_files": 2, "files_restored": 2, "total_bytes": 8,
         "bytes_restored": 8},
    ])
    target = str(tmp_path / "restored")
    response = client.post(browse_url(setup, "/restore"), data={
        "parent": TREE, "item": ["photos", "Alpha.txt"], "mode": "new", "target": target,
    })
    assert response.status_code == 302 and "/ops/" in response.headers["Location"]
    row = restore_rows(app)[0]
    app.config["RESTORES"].wait(row.id, timeout=10)
    row = restore_rows(app)[0]
    assert row.status == "completed" and not row.dry_run
    assert (row.files_restored, row.bytes_restored, row.job_id) == (2, 8, setup["job_id"])
    argv = restic_calls(restic, "restore")[0]
    assert argv[argv.index("--target") + 1] == target
    assert argv[-2:] == ["--", f"{SNAP_A}:{TREE}"]
    assert ["--include", "/photos"] == argv[argv.index("--include"):argv.index("--include") + 2]
    assert "--dry-run" not in argv
    assert any(name == "restore_finished" for name, _ in events)
    # Listed on the job's snapshots page and the repository page.
    assert "restored" in client.get(f"/jobs/{setup['job_id']}/snapshots").get_data(as_text=True).lower()
    assert "Alpha.txt" in client.get(f"/settings/repositories/{setup['repo_id']}").get_data(as_text=True)


def test_restore_refuses_names_not_in_the_folder(app, client, setup, tmp_path):
    client.post(browse_url(setup, "/restore"), data={
        "parent": TREE, "item": ["../../etc"], "mode": "new", "target": str(tmp_path),
    })
    assert restore_rows(app) == []


def test_original_location_needs_a_preview_and_confirmation(app, client, setup, restic):
    restic.on("restore", stdout=[
        {"message_type": "verbose_status", "action": "updated", "item": "\\photos\\x.jpg", "size": 4},
        {"message_type": "verbose_status", "action": "unchanged", "item": "\\Alpha.txt", "size": 4},
        {"message_type": "verbose_status", "action": "restored", "item": "\\photos", "size": 0},
        {"message_type": "summary", "total_files": 2, "files_restored": 2, "files_skipped": 1},
    ])
    form = {"parent": TREE, "item": ["photos", "Alpha.txt"], "mode": "original", "overwrite": "if-newer"}
    # Not without a preview.
    client.post(browse_url(setup, "/restore"), data=form)
    assert restore_rows(app) == []

    preview = client.post(browse_url(setup, "/restore/preview"), data=form).get_json()
    app.config["RESTORES"].wait(preview["id"], timeout=10)
    status = client.get(preview["status_url"]).get_json()
    assert status["status"] == "completed" and status["dry_run"]
    assert status["actions"] == {"updated": 1, "unchanged": 1, "restored": 1}
    assert status["overwritten"][0].endswith("x.jpg") and status["target"] == NATIVE
    argv = restic_calls(restic, "restore")[0]
    assert "--dry-run" in argv and "-vv" in argv
    assert argv[argv.index("--overwrite") + 1] == "if-newer"
    assert argv[argv.index("--target") + 1] == NATIVE

    # Not without confirming.
    client.post(browse_url(setup, "/restore"), data={**form, "preview_id": preview["id"]})
    assert len(restore_rows(app)) == 1
    # The real restore is the previewed one, even if the form changed since.
    client.post(browse_url(setup, "/restore"), data={
        **form, "overwrite": "always", "preview_id": preview["id"], "confirm": "1",
    })
    rows = restore_rows(app)
    assert len(rows) == 2 and not rows[1].dry_run
    app.config["RESTORES"].wait(rows[1].id, timeout=10)
    real = restic_calls(restic, "restore")[1]
    assert "--dry-run" not in real and real[real.index("--overwrite") + 1] == "if-newer"
    assert real[real.index("--target") + 1] == NATIVE
    # A preview is good for one restore only.
    client.post(browse_url(setup, "/restore"), data={**form, "preview_id": preview["id"], "confirm": "1"})
    assert len(restore_rows(app)) == 2


def test_preview_is_not_a_restore_on_pages(app, client, setup, restic):
    restic.on("restore", stdout=[{"message_type": "summary"}])
    preview = client.post(browse_url(setup, "/restore/preview"), data={
        "parent": TREE, "item": ["photos"], "mode": "original", "overwrite": "if-newer",
    }).get_json()
    app.config["RESTORES"].wait(preview["id"], timeout=10)
    page = client.get(f"/jobs/{setup['job_id']}/snapshots").get_data(as_text=True)
    assert "No restores yet" in page


def test_failed_restore_records_errors(app, client, setup, restic, tmp_path):
    restic.on("restore", exit=1, stdout=[
        {"message_type": "summary", "total_files": 2, "files_restored": 1},
    ], stderr=[
        {"message_type": "error", "error": {"message": "permission denied"}, "during": "restore",
         "item": "/photos/x.jpg"},
        {"message_type": "exit_error", "code": 1, "message": "Fatal: There were 1 errors"},
    ])
    client.post(browse_url(setup, "/restore"), data={
        "parent": TREE, "item": ["photos"], "mode": "new", "target": str(tmp_path / "o"),
    })
    row = restore_rows(app)[0]
    app.config["RESTORES"].wait(row.id, timeout=10)
    row = restore_rows(app)[0]
    assert row.status == "failed" and row.errors == 1
    assert row.error_message == "1 file couldn't be restored."
    assert row.get_summary()["errors"][0] == {"item": "/photos/x.jpg", "message": "permission denied"}
    page = client.get(f"/settings/repositories/{setup['repo_id']}/snapshots").get_data(as_text=True)
    assert "permission denied" in page


def test_stopping_a_restore_clears_its_lock(app, client, setup, restic, tmp_path):
    restic.on("restore", stdout=[{"message_type": "status", "percent_done": 0.1}], sleep=30)
    client.post(browse_url(setup, "/restore"), data={
        "parent": TREE, "item": ["photos"], "mode": "new", "target": str(tmp_path / "o"),
    })
    row = restore_rows(app)[0]
    restores = app.config["RESTORES"]
    assert wait_for(lambda: restores.active.get(row.id) and restores.active[row.id].last_status)
    assert app.config["JOB_RUNNER"].busy()
    assert restores.progress(row.id)["percent"] == 10.0
    running = client.get("/ops/").get_data(as_text=True)
    assert f'data-restore-id="{row.id}"' in running and "Restores" in running
    client.post(f"/restores/{row.id}/stop")
    assert restore_rows(app)[0].status == "stopped"
    assert wait_for(lambda: "unlock" in [c["argv"][0] for c in restic.calls()])
    assert not app.config["JOB_RUNNER"].busy() or wait_for(lambda: not app.config["JOB_RUNNER"].busy())


def test_restore_waits_for_maintenance(app, setup, restic, tmp_path):
    restic.on("restore", stdout=[{"message_type": "summary"}])
    gate = app.config["REPO_GATE"]
    gate.acquire_exclusive(setup["repo_id"], ("test", 2), label="Prune")
    with app.app_context():
        repo = db.session.get(Repository, setup["repo_id"])
        snapshot = app.config["SNAPSHOTS"].find(repo, SNAP_A)
        spec = restore_service.build_spec(snapshot, TREE, [{"name": "photos"}], "new",
                                          target=str(tmp_path / "o"))
        row = app.config["RESTORES"].start(repo, snapshot, spec)
        row_id = row.id
    gevent.sleep(0.2)
    assert app.config["RESTORES"].progress(row_id)["stage"] == "waiting"
    assert restic_calls(restic, "restore") == []
    gate.release_exclusive(setup["repo_id"], ("test", 2))
    app.config["RESTORES"].wait(row_id, timeout=10)
    assert restore_rows(app)[0].status == "completed"


def test_running_restore_fails_on_restart(app):
    with app.app_context():
        repo = Repository(name="R", kind="local", location="/x", password_enc="x")
        db.session.add(repo)
        db.session.flush()
        db.session.add(Restore(repository_id=repo.id, snapshot_id=SNAP_A, status="running"))
        db.session.commit()
        repos = app.config["RESTORES"].recover()
        row = Restore.query.one()
        assert row.status == "failed" and row.error_message == "Interrupted by restart"
        assert [r.id for r in repos] == [repo.id]


def test_restore_notification_is_off_by_default(app):
    notifier = Notifier(app, sender=lambda *a: True, spawner=lambda *a: None)
    with app.app_context():
        message = notifier.build("restore_finished", {
            "status": "failed", "repo_name": "Home", "target": "D:\\x", "error_message": "boom",
        })
        assert message[0] == "restore_finished" and message[3] == "failure"
        assert "boom" in message[2]
        from app.services.notifier import get_notify_on

        assert get_notify_on()["restore_finished"] is False
    page = app.test_client().get("/settings/").get_data(as_text=True)
    assert "A restore finishes or fails" in page


def test_deleting_a_repository_removes_its_restores(app, client, setup):
    with app.app_context():
        db.session.add(Restore(repository_id=setup["repo_id"], snapshot_id=SNAP_A, status="completed"))
        db.session.delete(db.session.get(Job, setup["job_id"]))
        db.session.commit()
    client.post(f"/settings/repositories/{setup['repo_id']}/delete")
    assert restore_rows(app) == []


# --- downloads ---


def download_url(setup, path):
    return browse_url(setup, "/download") + "?path=" + path


def test_download_a_file(app, client, setup, restic):
    restic.on("dump", stdout_raw="file-content")
    response = client.get(download_url(setup, TREE + "/Alpha.txt"))
    assert response.status_code == 200
    assert response.get_data() == b"file-content"
    assert 'filename="Alpha.txt"' in response.headers["Content-Disposition"]
    assert "Content-Length" not in response.headers
    argv = restic_calls(restic, "dump")[0]
    assert argv[1:] == ["--", f"{SNAP_A}:{TREE}", "/Alpha.txt"]
    assert not app.config["SNAPSHOTS"].downloads
    assert app.config["REPO_GATE"].holders(setup["repo_id"])["shared"] == []


def test_download_a_folder_as_zip(app, client, setup, restic):
    restic.on("dump", stdout_raw="PK-zip-bytes")
    response = client.get(download_url(setup, TREE + "/photos"))
    assert response.get_data() == b"PK-zip-bytes" and response.mimetype == "application/zip"
    assert "photos.zip" in response.headers["Content-Disposition"]
    argv = restic_calls(restic, "dump")[0]
    assert argv[1:] == ["--archive", "zip", "--", f"{SNAP_A}:{TREE}", "/photos"]


def test_failed_download_goes_back_with_the_reason(app, client, setup, restic):
    restic.on("dump", exit=1, stderr=["Fatal: cannot dump file: path not found in snapshot"])
    response = client.get(download_url(setup, TREE + "/photos"), follow_redirects=True)
    assert "cannot dump file" in response.get_data(as_text=True)
    assert not app.config["SNAPSHOTS"].downloads


def test_download_waits_for_no_maintenance(app, client, setup, restic, monkeypatch):
    monkeypatch.setattr(snap, "DOWNLOAD_GATE_WAIT", 0.1)
    gate = app.config["REPO_GATE"]
    gate.acquire_exclusive(setup["repo_id"], ("test", 3), label="Prune")
    try:
        response = client.get(download_url(setup, TREE + "/photos"), follow_redirects=True)
    finally:
        gate.release_exclusive(setup["repo_id"], ("test", 3))
    assert "Repository busy" in response.get_data(as_text=True)
    assert restic_calls(restic, "dump") == []


def test_downloads_per_repository_are_capped(app, client, setup, restic, monkeypatch):
    monkeypatch.setattr(snap, "MAX_DOWNLOADS_PER_REPO", 0)
    response = client.get(download_url(setup, TREE + "/photos"), follow_redirects=True)
    assert "downloads from this repository are already running" in response.get_data(as_text=True)


def test_a_client_that_goes_away_ends_the_download(app, setup, restic):
    """Through gevent's own server: closing the connection mid-stream must
    stop restic and give the repository back."""
    from gevent.pywsgi import WSGIServer

    restic.on("dump", stdout_raw="x" * (8 * 1024 * 1024), sleep=30)
    server = WSGIServer(("127.0.0.1", 0), app, log=None)
    server.start()
    try:
        sock = socket.create_connection(("127.0.0.1", server.server_port))
        sock.sendall(
            f"GET {download_url(setup, TREE + '/photos')} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
        )
        received = b""
        while len(received) < 200_000:
            chunk = sock.recv(65536)
            assert chunk
            received += chunk
        assert b"200 OK" in received.split(b"\r\n", 1)[0]
        assert app.config["SNAPSHOTS"].downloads
        sock.close()
        assert wait_for(lambda: not app.config["SNAPSHOTS"].downloads, timeout=20)
        assert app.config["REPO_GATE"].holders(setup["repo_id"])["shared"] == []
    finally:
        server.stop(timeout=1)


# --- deleting a job ---


def job_exists(app, job_id):
    with app.app_context():
        return db.session.get(Job, job_id) is not None


def test_deleting_a_job_keeps_its_snapshots_by_default(app, client, setup, restic):
    response = client.post(f"/jobs/{setup['job_id']}/delete", follow_redirects=True)
    assert "Its snapshots are kept" in response.get_data(as_text=True)
    assert not job_exists(app, setup["job_id"])
    with app.app_context():
        assert RepoTask.query.filter_by(kind="forget").count() == 0
    # Still listed under the deleted job's name (it survives a restart: a table).
    page = client.get(f"/settings/repositories/{setup['repo_id']}/snapshots").get_data(as_text=True)
    assert "Deleted job: Laptop" in page and page.count("A deleted job") == 1
    with app.app_context():
        from app.models import DeletedJob

        assert DeletedJob.query.one().snapshot_tag == "rcgui-0000aaaa"


def test_deleting_snapshots_needs_a_second_confirmation(app, client, setup, restic):
    client.post(f"/jobs/{setup['job_id']}/delete", data={"delete_snapshots": "1"})
    assert job_exists(app, setup["job_id"])


def test_deleting_a_job_with_its_snapshots(app, client, setup, restic):
    restic.on("forget", stdout_raw=json.dumps([{"keep": None, "remove": [{"id": SNAP_A, "short_id": SNAP_A[:8]}]}]))
    service = app.config["SNAPSHOTS"]
    with app.app_context():
        service.snapshots(db.session.get(Repository, setup["repo_id"]))
    client.post(f"/jobs/{setup['job_id']}/delete",
                data={"delete_snapshots": "1", "confirm_delete_snapshots": "1"})
    assert not job_exists(app, setup["job_id"])
    app.config["MAINTENANCE"].wait_idle(timeout=10)
    argv = restic_calls(restic, "forget")[0]
    assert argv[argv.index("--tag"):] == ["--tag", "rcgui-0000aaaa", "--unsafe-allow-remove-all"]
    with app.app_context():
        task = RepoTask.query.filter_by(kind="forget").one()
        assert task.status == "completed"
        assert maintenance.task_key(task) == "forget_job"
        assert maintenance.describe_task(task) == "Deleted 1 snapshot"
        assert maintenance.task_label(task) == "Delete snapshots of Laptop"
    assert service.cached_at(setup["repo_id"]) is None


@pytest.mark.parametrize("fields, reason", [
    ({"append_only": True}, "append-only"),
    ({"status": "check_failed"}, "check found errors"),
])
def test_snapshots_are_not_deleted_from_a_protected_repository(app, client, setup, restic, fields, reason):
    with app.app_context():
        repo = db.session.get(Repository, setup["repo_id"])
        for key, value in fields.items():
            setattr(repo, key, value)
        db.session.commit()
    response = client.post(f"/jobs/{setup['job_id']}/delete", follow_redirects=True,
                           data={"delete_snapshots": "1", "confirm_delete_snapshots": "1"})
    assert reason in response.get_data(as_text=True)
    assert job_exists(app, setup["job_id"])
    assert restic_calls(restic, "forget") == []


def test_forget_of_everything_needs_a_job_tag():
    assert maintenance.forget_job_args("") is None
    assert maintenance.forget_job_args("rcgui") is None
    assert maintenance.forget_job_args("--host=x") is None
    assert maintenance.forget_job_args("rcgui-7f3a9c1e") == [
        "--tag", "rcgui-7f3a9c1e", "--unsafe-allow-remove-all",
    ]


# --- review fixes ---


def preview(client, setup, form):
    return client.post(browse_url(setup, "/restore/preview"), data=form)


def test_new_folder_with_files_is_previewed_first(app, client, setup, restic, tmp_path):
    target = tmp_path / "busy"
    target.mkdir()
    (target / "Alpha.txt").write_text("mine", encoding="utf-8")
    form = {"parent": TREE, "item": ["Alpha.txt"], "mode": "new", "target": str(target)}
    # Not straight away.
    page = client.post(browse_url(setup, "/restore"), data=form).get_data(as_text=True)
    assert "previewed first" in page and restore_rows(app) == []

    restic.on("restore", stdout=[
        {"message_type": "verbose_status", "action": "updated", "item": "/Alpha.txt", "size": 4},
        {"message_type": "summary", "total_files": 1, "files_restored": 1},
    ])
    data = preview(client, setup, form).get_json()
    assert data["needed"]
    app.config["RESTORES"].wait(data["id"], timeout=10)
    status = client.get(data["status_url"]).get_json()
    assert status["actions"] == {"updated": 1} and status["mode"] == "new"
    assert status["overwritten"] == [str(target / "Alpha.txt")]
    # Replacing needs the confirmation.
    client.post(browse_url(setup, "/restore"), data={**form, "preview_id": data["id"]})
    assert len(restore_rows(app)) == 1
    client.post(browse_url(setup, "/restore"), data={**form, "preview_id": data["id"], "confirm": "1"})
    assert len(restore_rows(app)) == 2


def test_new_folder_that_would_replace_nothing_needs_no_confirmation(app, client, setup, restic, tmp_path):
    target = tmp_path / "other"
    target.mkdir()
    (target / "unrelated.txt").write_text("x", encoding="utf-8")
    restic.on("restore", stdout=[
        {"message_type": "verbose_status", "action": "restored", "item": "/Alpha.txt", "size": 4},
        {"message_type": "summary", "total_files": 1, "files_restored": 1},
    ])
    form = {"parent": TREE, "item": ["Alpha.txt"], "mode": "new", "target": str(target)}
    data = preview(client, setup, form).get_json()
    app.config["RESTORES"].wait(data["id"], timeout=10)
    client.post(browse_url(setup, "/restore"), data={**form, "preview_id": data["id"]})
    rows = restore_rows(app)
    assert len(rows) == 2 and not rows[1].dry_run


def test_empty_or_missing_new_folder_needs_no_preview(client, setup, tmp_path):
    (tmp_path / "empty").mkdir()
    for folder in ("empty", "missing"):
        form = {"parent": TREE, "item": ["Alpha.txt"], "mode": "new", "target": str(tmp_path / folder)}
        assert preview(client, setup, form).get_json() == {"needed": False}


def test_new_folder_at_the_original_place_switches_to_original(client, setup):
    response = preview(client, setup, {"parent": TREE, "item": ["Alpha.txt"], "mode": "new", "target": NATIVE})
    assert response.status_code == 400 and response.get_json()["switch_to_original"]


def test_original_location_defaults_to_replacing_files_that_differ(client, setup):
    page = client.get(browse_url(setup, "/browse") + f"?path={TREE}").get_data(as_text=True)
    assert '<option value="if-changed" data-help' in page and "if-changed\" data-help=\"Brings back" in page
    assert 'value="if-changed" data-help="Brings back the backed-up version of every file that changed since. Identical files are skipped." selected' in page


@pytest.mark.parametrize("target, message", [
    ("C:\\" if WINDOWS else "/", "not straight onto"),
    ("Q:\\restore" if WINDOWS else "/no-such-root-xyz/restore", None),
])
def test_bad_restore_targets(target, message, monkeypatch):
    if message is None:
        if not WINDOWS:
            pytest.skip("every POSIX path is on the root")
        monkeypatch.setattr(restore_service.os.path, "isdir", lambda p: False)
        message = "isn't available"
    with pytest.raises(restore_service.RestoreError, match=message):
        restore_service.check_target(target)


@pytest.mark.skipif(not WINDOWS, reason="UNC paths are Windows paths")
def test_unc_targets_are_absolute(monkeypatch):
    monkeypatch.setattr(restore_service.os.path, "isdir", lambda p: True)
    assert restore_service.check_target("\\\\nas\\share\\restored") == "\\\\nas\\share\\restored"
    assert restore_service.check_target("//nas/share/restored") == "\\\\nas\\share\\restored"
    with pytest.raises(restore_service.RestoreError, match="not straight onto"):
        restore_service.check_target("\\\\nas\\share")


def test_default_target_avoids_backed_up_folders(app):
    from app.routes.snapshots import default_target

    snapshot = {"id": SNAP_A, "short_id": SNAP_A[:8], "windows": WINDOWS, "paths": [NATIVE]}
    parent = os.path.dirname(NATIVE)
    with app.test_request_context():
        plain = default_target(snapshot, "Laptop", [])
        assert os.path.dirname(plain) == parent and "restore-Laptop-" in plain
        moved = default_target(snapshot, "Laptop", [("Everything", parent)])
        assert os.path.dirname(moved) == os.path.dirname(parent)


def test_restore_pages_and_running_card(app, client, setup, restic, tmp_path):
    restic.on("restore", stdout=[{"message_type": "summary", "total_files": 3, "files_restored": 1,
                                  "bytes_restored": 4}])
    client.post(browse_url(setup, "/restore"), data={
        "parent": TREE, "item": ["Alpha.txt"], "mode": "new", "target": str(tmp_path / "o"),
    })
    row = restore_rows(app)[0]
    app.config["RESTORES"].wait(row.id, timeout=10)
    with app.app_context():
        assert db.session.get(Restore, row.id).job_name == "Laptop"
    running = client.get("/ops/").get_data(as_text=True)
    assert f'id="restore-{row.id}"' in running and "data-running" not in running
    assert "1 item restored of 3" in running and f"/restores/{row.id}" in running
    detail = client.get(f"/restores/{row.id}").get_data(as_text=True)
    assert "Laptop" in detail and str(tmp_path / "o") in detail and "Items restored" in detail
    assert f"/restores/{row.id}" in client.get("/restores/").get_data(as_text=True)
    assert "/restores/" in client.get("/history/").get_data(as_text=True)
    client.post(f"/restores/{row.id}/dismiss")
    assert f'id="restore-{row.id}"' not in client.get("/ops/").get_data(as_text=True)


def test_stopped_restore_keeps_its_progress(app, client, setup, restic, tmp_path):
    restic.on("restore", stdout=[{"message_type": "status", "percent_done": 0.5, "files_restored": 7,
                                  "total_files": 14, "bytes_restored": 700}], sleep=30)
    client.post(browse_url(setup, "/restore"), data={
        "parent": TREE, "item": ["photos"], "mode": "new", "target": str(tmp_path / "o"),
    })
    row = restore_rows(app)[0]
    restores = app.config["RESTORES"]
    assert wait_for(lambda: restores.active.get(row.id) and restores.active[row.id].last_status)
    client.post(f"/restores/{row.id}/stop")
    row = restore_rows(app)[0]
    assert row.status == "stopped" and (row.files_restored, row.bytes_restored) == (7, 700)


def test_waiting_restore_names_the_task(app, setup, restic, tmp_path):
    restic.on("restore", stdout=[{"message_type": "summary"}])
    gate = app.config["REPO_GATE"]
    gate.acquire_exclusive(setup["repo_id"], ("test", 9), label="Check")
    try:
        with app.app_context():
            repo = db.session.get(Repository, setup["repo_id"])
            snapshot = app.config["SNAPSHOTS"].find(repo, SNAP_A)
            spec = restore_service.build_spec(snapshot, TREE, [{"name": "photos"}], "new",
                                              target=str(tmp_path / "o"))
            row_id = app.config["RESTORES"].start(repo, snapshot, spec).id
        gevent.sleep(0.2)
        assert app.config["RESTORES"].progress(row_id)["waiting_for"] == "Check"
    finally:
        gate.release_exclusive(setup["repo_id"], ("test", 9))
    app.config["RESTORES"].wait(row_id, timeout=10)


def test_kept_files_newer_on_disk_are_counted(tmp_path):
    import time as _time

    (tmp_path / "old.txt").write_text("a", encoding="utf-8")
    (tmp_path / "new.txt").write_text("b", encoding="utf-8")
    past = _time.time() - 7200
    os.utime(tmp_path / "old.txt", (past, past))
    from datetime import datetime, timedelta

    spec = {"target": str(tmp_path),
            "snapshot_time": (datetime.utcnow() - timedelta(hours=1)).isoformat()}
    assert restore_service._count_newer(spec, ["/old.txt", "\\new.txt", "/gone.txt"]) == 1


def test_errors_stay_in_context_and_link_the_password(app, client, setup, restic):
    restic.fail("snapshots", 12, "wrong password or no key found")
    app.config["SNAPSHOTS"].invalidate(setup["repo_id"])
    response = client.get(browse_url(setup, "/browse") + f"?job={setup['job_id']}")
    page = response.get_data(as_text=True)
    assert response.status_code == 502
    assert "Wrong repository password" in page and "#change-password" in page
    assert f"/jobs/{setup['job_id']}/snapshots" in page  # back to where the user came from
    listed = client.get(f"/jobs/{setup['job_id']}/snapshots").get_data(as_text=True)
    assert "0 snapshots" not in listed and "#change-password" in listed


def test_run_page_says_when_retention_removed_the_snapshot(app, client, setup):
    with app.app_context():
        gone = RunHistory(job_id=setup["job_id"], status="completed", engine="restic", snapshot_id="d" * 64)
        kept = RunHistory(job_id=setup["job_id"], status="completed", engine="restic", snapshot_id=SNAP_A)
        db.session.add_all([gone, kept])
        db.session.commit()
        gone_id, kept_id = gone.id, kept.id
    assert "Removed by retention" in client.get(f"/history/{gone_id}").get_data(as_text=True)
    page = client.get(f"/history/{kept_id}").get_data(as_text=True)
    assert "Removed by retention" not in page and f"/snapshots/{SNAP_A}/browse" in page


def test_snapshots_page_states_the_retention_policy(client, setup):
    page = client.get(f"/jobs/{setup['job_id']}/snapshots").get_data(as_text=True)
    assert "Older snapshots are removed automatically after each backup: keep the last 7 daily" in page


def test_existing_folders_are_not_missing_items(tmp_path):
    (tmp_path / "a").mkdir()
    spec = {"target": str(tmp_path)}
    assert restore_service._count_existing_dirs(spec, [r"\a" if WINDOWS else "/a", "/b", "/a/../a"]) == 2


def test_restore_pages_use_readable_overwrite_labels(app, client, setup):
    with app.app_context():
        db.session.add(Restore(
            repository_id=setup["repo_id"], snapshot_id=SNAP_A, status="completed",
            spec_json=json.dumps({"mode": "original", "overwrite": "if-changed", "target": NATIVE,
                                  "parent": TREE, "items": [{"name": "a", "type": "dir"}]}),
        ))
        db.session.commit()
    for url in ("/restores/", "/restores/1"):
        page = client.get(url).get_data(as_text=True)
        assert "files that differ from the backup" in page and "if-changed" not in page
    assert 'class="table mb-0 stack-table"' in client.get("/restores/").get_data(as_text=True)
    response = client.post("/restores/1/dismiss")
    assert response.headers["Location"].endswith("/ops/?dismissed=1")
