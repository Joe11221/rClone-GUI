import os
import shutil
from pathlib import Path

import pytest

from app.extensions import db
from app.models import Job, RunHistory
from app.routes.jobs import _split_browse_path

JOB_FORM = {
    "name": "Photos",
    "source": "/mnt/photos",
    "destination": "remote:photos",
    "sync_type": "copy",
    "excludes": "*.tmp\n\n.DS_Store",
}


def create_job(client, **overrides):
    return client.post("/jobs/create", data={**JOB_FORM, **overrides})


def test_pages_render_without_rclone(client):
    urls = ["/", "/jobs/", "/jobs/create", "/ops/", "/schedules/", "/history/", "/settings/"]
    for url in urls:
        assert client.get(url).status_code == 200, url


def test_create_job_parses_excludes(app, client):
    assert create_job(client).status_code == 302
    with app.app_context():
        job = Job.query.one()
        assert job.name == "Photos"
        assert job.get_excludes() == ["*.tmp", ".DS_Store"]


def test_unknown_compare_method_falls_back_to_default(app, client):
    create_job(client, compare_method="rm -rf")
    with app.app_context():
        assert Job.query.one().compare_method == "default"


def test_edit_and_delete_job(app, client):
    create_job(client)
    with app.app_context():
        job_id = Job.query.one().id
    client.post(
        f"/jobs/{job_id}/edit",
        data={**JOB_FORM, "name": "Renamed", "compare_method": "checksum"},
    )
    with app.app_context():
        job = db.session.get(Job, job_id)
        assert (job.name, job.compare_method) == ("Renamed", "checksum")
    client.post(f"/jobs/{job_id}/delete")
    with app.app_context():
        assert Job.query.count() == 0


def test_browse_requires_path(client, fake_rclone):
    assert client.get("/jobs/api/browse").status_code == 400


def test_browse_returns_sorted_dirs(client, fake_rclone):
    resp = client.get("/jobs/api/browse?path=gdrive:Backups")
    assert resp.get_json() == {"dirs": ["a", "b"], "path": "gdrive:Backups"}


def test_start_job_uses_per_run_stats_group(app, client, fake_rclone):
    create_job(client)
    with app.app_context():
        job_id = Job.query.one().id
    client.post(f"/ops/start/{job_id}")

    kind, kwargs = fake_rclone.calls[0]
    with app.app_context():
        run = RunHistory.query.one()
        assert kind == "copy"
        assert kwargs["group"] == f"job_{run.id}"
        assert run.rclone_jobid == 42
        assert run.status == "running"
        assert app.config["JOB_RUNNER"]._active_runs == {run.id: 42}


def test_flash_messages_work_with_secret_key(client):
    resp = create_job(client)
    page = client.get(resp.headers["Location"])
    assert b"created" in page.data


@pytest.mark.parametrize(
    "path, expected",
    [
        ("C:", ("C:/", "")),
        ("C:/", ("C:/", "")),
        ("C:\\Users\\joe", ("C:/Users/joe/", "")),
        ("d:/data/", ("d:/data/", "")),
        ("\\\\nas\\share\\x", ("//nas/share/x/", "")),
        ("gdrive:", ("gdrive:", "")),
        ("gdrive:Backups/photos", ("gdrive:", "Backups/photos")),
    ],
)
def test_browse_path_on_windows(path, expected):
    assert _split_browse_path(path, windows=True) == expected


@pytest.mark.parametrize(
    "path, expected",
    [
        ("/", ("/", "")),
        ("/mnt/storage", ("/mnt/storage/", "")),
        # Linux allows single-letter remotes.
        ("c:", ("c:", "")),
        ("c:Backups", ("c:", "Backups")),
    ],
)
def test_browse_path_elsewhere(path, expected):
    assert _split_browse_path(path, windows=False) == expected


def test_browse_passes_split_path_to_rclone(client, fake_rclone, monkeypatch):
    seen = []
    monkeypatch.setattr(
        fake_rclone, "list_dirs", lambda fs, remote: seen.append((fs, remote)) or {"list": []}
    )
    client.get("/jobs/api/browse?path=gdrive:Backups")
    assert seen == [("gdrive:", "Backups")]


def test_templates_load_nothing_from_the_internet(client):
    page = client.get("/").data.decode()
    assert "cdn." not in page
    assert client.get("/static/vendor/bootstrap/bootstrap.min.css").status_code == 200
    assert client.get("/static/vendor/bootstrap/bootstrap.bundle.min.js").status_code == 200
    css = client.get("/static/vendor/bootstrap-icons/bootstrap-icons.min.css")
    assert b"fonts/bootstrap-icons.woff2" in css.data
    assert client.get("/static/vendor/bootstrap-icons/fonts/bootstrap-icons.woff2").status_code == 200


def test_delete_confirmation_escapes_job_name(client):
    create_job(client, name="Joe's <b>photos</b>")
    page = client.get("/jobs/").data.decode()
    assert "data-confirm=\"Delete job 'Joe&#39;s &lt;b&gt;photos&lt;/b&gt;'? Its schedule" in page


def test_browse_reports_a_missing_folder_as_404(client, fake_rclone, monkeypatch):
    import requests

    def missing(fs, remote="", timeout=None):
        raise requests.HTTPError("error in ListJSON: directory not found")

    monkeypatch.setattr(fake_rclone, "list_dirs", missing)
    resp = client.get("/jobs/api/browse?path=/mnt/not-yet")
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "This folder doesn't exist.", "missing": True}


def test_browse_keeps_other_errors(client, fake_rclone, monkeypatch):
    def broken(fs, remote="", timeout=None):
        raise RuntimeError("didn't find section in config file")

    monkeypatch.setattr(fake_rclone, "list_dirs", broken)
    resp = client.get("/jobs/api/browse?path=nope:")
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "There's no rclone remote with that name."


@pytest.mark.parametrize("raised, status, words", [
    ("didn't find section in config file (\"nope\")", 400, "There's no rclone remote called “nope”."),
    ("config name needs a trailing `:`", 400, "rclone can't open this path"),
    ("Access is denied.", 502, "rclone couldn't open this folder: Access is denied."),
])
def test_browse_and_new_folder_explain_rclone_errors(client, fake_rclone, monkeypatch, raised, status, words):
    def broken(*args, **kwargs):
        raise RuntimeError(raised)

    monkeypatch.setattr(fake_rclone, "list_dirs", broken)
    resp = client.get("/jobs/api/browse?path=:memory:bucket")
    assert resp.status_code == status and words in resp.get_json()["error"]
    resp = client.post("/jobs/api/mkdir", json={"path": ":memory:bucket", "name": "x"})
    assert resp.status_code == status and words in resp.get_json()["error"]


def test_rclone_not_running_is_503(client, fake_rclone, monkeypatch):
    import requests

    def down(*args, **kwargs):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(fake_rclone, "list_dirs", down)
    resp = client.get("/jobs/api/browse?path=gdrive:")
    assert resp.status_code == 503 and "isn't reachable" in resp.get_json()["error"]


# --- New folder in the picker ---


class _Mkdir:
    def __init__(self, existing=(), bucket=False, missing=False):
        self.existing = list(existing)
        self.bucket = bucket
        self.missing = missing
        self.made = []

    def list_dirs(self, fs, remote="", timeout=None):
        if self.missing:
            raise Exception("directory not found")
        return {"list": [{"Name": n} for n in self.existing]}

    def mkdir(self, fs, remote, timeout=60):
        self.made.append((fs, remote))
        return {}

    def fsinfo(self, fs, timeout=30):
        return {"Features": {"BucketBased": self.bucket}}


@pytest.fixture()
def mkdir_rclone(app):
    fake = _Mkdir(existing=["Photos"])
    app.config["RCLONE_CLIENT"] = fake
    return fake


def test_new_folder_is_made_inside_the_folder_shown(client, mkdir_rclone):
    resp = client.post("/jobs/api/mkdir", json={"path": "gdrive:Backups", "name": "2026"})
    assert resp.status_code == 201
    assert resp.get_json() == {"created": True, "name": "2026", "bucket_based": False}
    assert mkdir_rclone.made == [("gdrive:", "Backups/2026")]

    client.post("/jobs/api/mkdir", json={"path": "gdrive:", "name": "Top"})
    assert mkdir_rclone.made[-1] == ("gdrive:", "Top")


def test_new_folder_on_a_local_path(client, mkdir_rclone):
    path = "C:/Users/me" if os.name == "nt" else "/mnt/data"
    resp = client.post("/jobs/api/mkdir", json={"path": path, "name": "Backups"})
    assert resp.status_code == 201 and resp.get_json()["bucket_based"] is False
    assert mkdir_rclone.made == [(path + "/", "Backups")]


def test_an_existing_folder_is_reported_not_an_error(client, mkdir_rclone):
    resp = client.post("/jobs/api/mkdir", json={"path": "gdrive:", "name": "Photos"})
    assert resp.status_code == 200 and resp.get_json() == {"exists": True, "name": "Photos"}
    assert mkdir_rclone.made == []


def test_bucket_based_remotes_say_so(client, mkdir_rclone):
    mkdir_rclone.bucket = True
    resp = client.post("/jobs/api/mkdir", json={"path": "s3:bucket", "name": "new"})
    assert resp.get_json()["bucket_based"] is True


@pytest.mark.parametrize("name", [
    "", "a/b", "a\b", ".", "..", "CON", "nul.txt", "Com1", "LPT9.log", "trailing.", "trailing ",
    " leading", "tab\there", "bell\x07", "a:b", "what?", "a*", "<x>", 'q"', "a|b", "x" * 256,
])
def test_bad_folder_names_are_refused(client, mkdir_rclone, name):
    resp = client.post("/jobs/api/mkdir", json={"path": "gdrive:", "name": name})
    assert resp.status_code == 400 and resp.get_json()["error"]
    assert mkdir_rclone.made == []


@pytest.mark.parametrize("name", ["2026", "My Photos", "console", "CONx", ".hidden", "naïve"])
def test_ordinary_folder_names_are_allowed(name):
    from app.routes.jobs import folder_name_problem

    assert folder_name_problem(name) is None


def test_new_folder_is_post_only_and_same_site(client, mkdir_rclone):
    assert client.get("/jobs/api/mkdir?path=gdrive:&name=x").status_code == 405
    resp = client.post("/jobs/api/mkdir", json={"path": "gdrive:", "name": "x"},
                       headers={"Sec-Fetch-Site": "cross-site"})
    assert resp.status_code == 403
    resp = client.post("/jobs/api/mkdir", json={"path": "gdrive:", "name": "x"},
                       headers={"Origin": "http://evil.example"})
    assert resp.status_code == 403
    assert mkdir_rclone.made == []


def test_new_folder_in_a_folder_that_went_away(client, mkdir_rclone):
    mkdir_rclone.missing = True
    resp = client.post("/jobs/api/mkdir", json={"path": "gdrive:gone", "name": "x"})
    assert resp.status_code == 404


# --- New folder against a real rclone, with a throwaway config ---

_RCLONE_BIN = Path(__file__).resolve().parent.parent / "packaging" / "bin" / "rclone.exe"
RCLONE_BIN = str(_RCLONE_BIN) if _RCLONE_BIN.is_file() else shutil.which("rclone")


@pytest.fixture()
def real_rcd(app, tmp_path):
    """rclone rcd with its own config: an alias remote to a temp folder and a
    memory remote (bucket-based). The user's own rclone.conf is never read."""
    import socket
    import subprocess
    import time

    from app.rclone_client import RcloneClient

    if RCLONE_BIN is None:
        pytest.skip("rclone binary not found")
    root = tmp_path / "aliasroot"
    root.mkdir()
    config = tmp_path / "rclone.conf"
    config.write_text(
        f"[tmpalias]\ntype = alias\nremote = {root.as_posix()}\n\n[mem]\ntype = memory\n",
        encoding="utf-8",
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {**os.environ, "RCLONE_CONFIG": str(config)}
    server = subprocess.Popen(
        [RCLONE_BIN, "rcd", "--rc-no-auth", "--rc-addr", f"127.0.0.1:{port}", "--config", str(config)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    rclone = RcloneClient(f"http://127.0.0.1:{port}")
    try:
        for _ in range(100):
            try:
                rclone.noop()
                break
            except Exception:
                time.sleep(0.1)
        assert sorted(rclone.list_remotes()["remotes"]) == ["mem", "tmpalias"]
        app.config["RCLONE_CLIENT"] = rclone
        yield root
    finally:
        server.kill()
        server.wait(timeout=10)


def test_new_folder_on_real_rclone_remotes(client, real_rcd):
    resp = client.post("/jobs/api/mkdir", json={"path": "tmpalias:", "name": "restore here"})
    assert resp.status_code == 201
    assert resp.get_json() == {"created": True, "name": "restore here", "bucket_based": False}
    assert (real_rcd / "restore here").is_dir()
    resp = client.post("/jobs/api/mkdir", json={"path": "tmpalias:restore here", "name": "inner"})
    assert resp.status_code == 201 and (real_rcd / "restore here" / "inner").is_dir()
    again = client.post("/jobs/api/mkdir", json={"path": "tmpalias:", "name": "restore here"})
    assert again.get_json() == {"exists": True, "name": "restore here"}
    listed = client.get("/jobs/api/browse?path=tmpalias:restore here").get_json()
    assert listed["dirs"] == ["inner"]

    # Bucket-based: the picker says empty folders only appear once written to.
    made = client.post("/jobs/api/mkdir", json={"path": "mem:", "name": "bucket1"})
    assert made.status_code == 201 and made.get_json()["bucket_based"] is True
    inner = client.post("/jobs/api/mkdir", json={"path": "mem:bucket1", "name": "folder"})
    assert inner.status_code == 201 and inner.get_json()["bucket_based"] is True

    # Malformed and unknown remotes are plain 4xx errors.
    bad = client.get("/jobs/api/browse?path=:memory:bucket")
    assert bad.status_code == 400 and "rclone can't open this path" in bad.get_json()["error"]
    unknown = client.post("/jobs/api/mkdir", json={"path": "nosuch:", "name": "x"})
    assert unknown.status_code == 400 and "no rclone remote called “nosuch”" in unknown.get_json()["error"]
