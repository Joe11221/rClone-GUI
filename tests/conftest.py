import json
import sys
from pathlib import Path

import pytest

from app import create_app
from app.config import Config
from app.extensions import db


class TestConfig(Config):
    TESTING = True
    SECRET_KEY = "test-only-secret-key"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    TIMEZONE = "America/New_York"
    BACKGROUND_TASKS_ENABLED = False
    AUTH_MODE = "none"


@pytest.fixture()
def app(tmp_path):
    app = create_app(TestConfig)
    # Repository passwords are encrypted under this key; keep it out of the repo.
    app.config["RESTIC_KEY_FILE"] = str(tmp_path / "restic.key")
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app):
    return app.test_client()


class FakeRclone:
    """Stand-in for RcloneClient that records calls instead of doing HTTP."""

    def __init__(self):
        self.calls = []
        self.listed = []  # fs values list_top was asked about
        self.bytes_per_second = -1  # what rclone's limiter is set to

    def get_bwlimit(self):
        return {"bytesPerSecond": self.bytes_per_second}

    def set_bwlimit(self, rate):
        self.calls.append(("bwlimit", rate))
        self.bytes_per_second = -1 if rate == "off" else int(rate.rstrip("b"))
        return {"rate": rate}

    def _start(self, kind, **kwargs):
        self.calls.append((kind, kwargs))
        return {"jobid": 42}

    def start_sync(self, **kwargs):
        return self._start("sync", **kwargs)

    def start_copy(self, **kwargs):
        return self._start("copy", **kwargs)

    def start_move(self, **kwargs):
        return self._start("move", **kwargs)

    # --- run lifecycle (configurable by tests) ---
    top_entries = [{"Name": "a", "IsDir": False}]
    top_error = None  # exception raised by list_top
    status = {"finished": False}  # what job_status returns
    stats = {}  # what get_stats returns

    def list_top(self, fs, timeout=30):
        self.listed.append(fs)
        if self.top_error:
            raise self.top_error
        return self.top_entries

    def job_status(self, jobid):
        return self.status

    def get_stats(self, group=None):
        return self.stats

    def get_transferred(self, group=None):
        return {"transferred": []}

    def job_stop(self, jobid):
        self.calls.append(("job_stop", jobid))
        return {}

    def noop(self):
        return {}

    def list_remotes(self):
        return {"remotes": ["gdrive", "pcloud"]}

    def list_dirs(self, fs, remote="", timeout=None):
        return {"list": [{"Name": "b"}, {"Name": "a"}]}


@pytest.fixture()
def fake_rclone(app):
    fake = FakeRclone()
    app.config["RCLONE_CLIENT"] = fake
    app.config["JOB_RUNNER"].rclone = fake
    app.config["BANDWIDTH"].rclone = fake
    return fake


FAKE_RESTIC = Path(__file__).with_name("fake_restic.py")


class FakeRestic:
    """Scripts what the fake restic binary prints and exits with, per command."""

    def __init__(self, directory):
        self.scenario_path = directory / "fake_restic.json"
        self.log_path = directory / "fake_restic.log"
        self.scenarios = {}
        self.on("version", stdout=[
            {"message_type": "version", "version": "0.20.0", "go_os": "linux"}
        ])

    def on(self, command, stdout=(), stderr=(), exit=0, sleep=0, stdout_raw="", stderr_after=0):
        self.scenarios[command] = {
            "stderr_after": stderr_after,
            "stdout": list(stdout),
            "stderr": list(stderr),
            "stdout_raw": stdout_raw,
            "exit": exit,
            "sleep": sleep,
        }
        self.scenario_path.write_text(json.dumps(self.scenarios), encoding="utf-8")
        return self

    def fail(self, command, code, message):
        """A command that ends with restic's exit_error line."""
        return self.on(command, exit=code, stderr=[
            {"message_type": "exit_error", "code": code, "message": f"Fatal: {message}"}
        ])

    def calls(self, include_version=False):
        """Each run's argv and RESTIC_* environment. The version check that
        pages make is left out unless asked for."""
        if not self.log_path.exists():
            return []
        calls = [
            json.loads(line)
            for line in self.log_path.read_text(encoding="utf-8").splitlines()
        ]
        if include_version:
            return calls
        return [c for c in calls if c["argv"][:1] != ["version"]]

    def commands(self):
        return [" ".join(c["argv"][:2]) if c["argv"][:1] == ["cat"] else c["argv"][0]
                for c in self.calls()]


@pytest.fixture()
def fake_restic(app, tmp_path, monkeypatch):
    fake = FakeRestic(tmp_path)
    monkeypatch.setenv("FAKE_RESTIC_SCENARIO", str(fake.scenario_path))
    monkeypatch.setenv("FAKE_RESTIC_LOG", str(fake.log_path))
    client = app.config["RESTIC_CLIENT"]
    client.binary = [sys.executable, str(FAKE_RESTIC)]
    client._status = {"until": 0.0, "value": None}
    return fake

