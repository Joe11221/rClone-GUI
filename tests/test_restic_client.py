import os
import time

import pytest

from app.services.restic_client import (
    RepoTarget,
    ResticClient,
    _option_value,
    classify_error,
    clean_error,
    outcome_for,
    parse_line,
    parse_version,
    repo_id_from,
    tidy_text,
)

TARGET = RepoTarget(kind="local", location="/repos/one", password="s3cret-pw", env={})
REPO_CONFIG = """{
  "version": 2,
  "id": "81b0e46243608db7956e2a29c3343498c159b6c450be24b4020d061a12fb59d2",
  "chunker_polynomial": "21d336dd0200e5"
}
"""


@pytest.fixture()
def client(app, fake_restic):
    return app.config["RESTIC_CLIENT"]


# --- environment and arguments ---


def test_secrets_go_in_the_environment_and_inherited_restic_settings_are_dropped(monkeypatch):
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", "/elsewhere/pw")
    monkeypatch.setenv("RESTIC_REPOSITORY", "/some/other/repo")
    monkeypatch.setenv("RESTIC_PASSWORD_COMMAND", "cat /pw")
    client = ResticClient(binary="restic", cache_dir="/cache", host="box")
    env = client.build_env(TARGET)
    assert env["RESTIC_REPOSITORY"] == "/repos/one"
    assert env["RESTIC_PASSWORD"] == "s3cret-pw"
    assert env["RESTIC_PASSWORD_FILE"] == ""
    assert env["RESTIC_PASSWORD_COMMAND"] == ""
    assert env["RESTIC_REPOSITORY_FILE"] == ""
    assert env["RESTIC_CACHE_DIR"] == "/cache"
    assert env["RESTIC_PROGRESS_FPS"] == "0.5"


def test_extra_variables_cannot_replace_the_repository_or_password():
    target = RepoTarget(
        kind="custom",
        location="s3:host/bucket",
        password="pw",
        env={"RESTIC_PASSWORD": "evil", "AWS_ACCESS_KEY_ID": "key"},
    )
    env = ResticClient().build_env(target)
    assert env["RESTIC_PASSWORD"] == "pw"
    assert env["AWS_ACCESS_KEY_ID"] == "key"


def test_argv_never_holds_the_location_or_password():
    argv = ResticClient(binary="restic").build_argv(TARGET, ["cat", "config"])
    assert argv == ["restic", "cat", "config", "--json"]
    assert "s3cret-pw" not in " ".join(argv)


def test_lock_retries_are_added_on_request():
    argv = ResticClient(binary="restic").build_argv(TARGET, ["backup"], ["--", "/data"], retry_lock=True)
    assert argv == ["restic", "backup", "--json", "--retry-lock", "5m", "--", "/data"]


def test_rclone_repos_use_the_apps_rclone():
    target = RepoTarget(kind="rclone", location="rclone:b2:bucket/restic", password="pw")
    client = ResticClient(binary="restic", rclone_binary=r"C:\Program Files\rClone GUI\bin\rclone.exe")
    argv = client.build_argv(target, ["cat", "config"])
    assert argv[-2:] == ["-o", r'"rclone.program=""C:\Program Files\rClone GUI\bin\rclone.exe"""']
    # Other kinds don't get it.
    assert "-o" not in client.build_argv(TARGET, ["cat", "config"])


def test_option_value_is_csv_quoted_around_a_shell_quoted_path():
    assert _option_value("rclone.program", "/usr/bin/rclone") == '"rclone.program=""/usr/bin/rclone"""'


def test_target_repr_hides_the_password():
    assert "s3cret-pw" not in repr(TARGET)
    assert "s3cret-pw" not in str(TARGET)


# --- parsing ---


@pytest.mark.parametrize("code, outcome", [
    (0, "ok"), (1, "failed"), (3, "partial"), (10, "no_repo"), (11, "locked"),
    (12, "bad_password"), (130, "interrupted"), (2, "failed"), (None, "failed"),
])
def test_exit_codes_map_to_outcomes(code, outcome):
    assert outcome_for(code) == outcome


def test_a_stopped_process_killed_by_a_signal_was_interrupted():
    assert outcome_for(-15, stopped=True) == "interrupted"
    assert outcome_for(-15) == "failed"
    assert outcome_for(0, stopped=True) == "ok"


def test_lines_parse_loosely():
    assert parse_line('{"message_type":"status","percent_done":0.5}\n')["percent_done"] == 0.5
    assert parse_line("rclone: NOTICE: something\n") == {"message_type": "text", "text": "rclone: NOTICE: something"}
    assert parse_line("{not json")["message_type"] == "text"
    assert parse_line("[1, 2]")["message_type"] == "text"


def test_fatal_prefixes_are_removed():
    assert clean_error("Fatal: Fatal: create repository failed") == "create repository failed"


def test_versions_parse():
    assert parse_version("0.20.0") == (0, 20, 0)
    assert parse_version("v0.19.1-dev") == (0, 19, 1)
    assert parse_version("unknown") is None


# --- running (FakeRestic) ---


def test_cat_config_reads_a_multi_line_document(client, fake_restic):
    fake_restic.on("cat config", stdout_raw=REPO_CONFIG)
    result = client.cat_config(TARGET)
    assert result.ok and result.code == 0
    assert repo_id_from(result).startswith("81b0e462")
    call = fake_restic.calls()[-1]
    assert call["argv"] == ["cat", "config", "--json"]
    assert call["env"]["RESTIC_PASSWORD"] == "s3cret-pw"
    assert call["env"]["RESTIC_REPOSITORY"] == "/repos/one"
    assert not any("s3cret-pw" in arg for arg in call["argv"])


def test_init_returns_the_new_id(client, fake_restic):
    fake_restic.on("init", stdout=[{"message_type": "initialized", "id": "abc123", "repository": "/repos/one"}])
    result = client.init(TARGET)
    assert result.ok
    assert repo_id_from(result) == "abc123"


@pytest.mark.parametrize("code, outcome", [(10, "no_repo"), (12, "bad_password"), (11, "locked"), (1, "failed")])
def test_exit_error_becomes_the_result(client, fake_restic, code, outcome):
    fake_restic.fail("cat config", code, "Fatal: wrong password or no key found")
    result = client.cat_config(TARGET)
    assert result.outcome == outcome
    assert result.error == "wrong password or no key found"


def test_without_exit_error_the_last_stderr_line_explains(client, fake_restic):
    fake_restic.on("cat config", exit=1, stderr=["rclone: starting", "unable to open config file: 401 Unauthorized"])
    result = client.cat_config(TARGET)
    assert result.outcome == "failed"
    assert result.error == "unable to open config file: 401 Unauthorized"
    assert result.stderr_tail == ["rclone: starting", "unable to open config file: 401 Unauthorized"]


def test_stream_yields_messages_from_both_streams(client, fake_restic):
    fake_restic.on("backup", exit=3, stdout=[
        {"message_type": "status", "percent_done": 0.5, "bytes_done": 10},
        "a text line",
        {"message_type": "summary", "snapshot_id": "deadbeef", "data_added": 123},
    ], stderr=[
        {"message_type": "error", "error": {"message": "permission denied"}, "during": "archival", "item": "/data/x"},
    ])
    process = client.spawn(TARGET, ["backup"], ["--", "/data"])
    messages = list(process.messages)
    types = sorted(m["message_type"] for m in messages)
    assert types == ["error", "status", "summary", "text"]
    error = next(m for m in messages if m["message_type"] == "error")
    assert error["stream"] == "stderr" and error["item"] == "/data/x"
    result = process.wait()
    assert result.outcome == "partial"
    # Parsed stdout messages, without the text lines.
    assert [m["message_type"] for m in result.messages] == ["status", "summary"]


def test_stop_ends_a_running_command(client, fake_restic):
    fake_restic.on("backup", sleep=60, stdout=[{"message_type": "status", "percent_done": 0}])
    process = client.spawn(TARGET, ["backup"])
    first = next(iter(process.messages))
    assert first["message_type"] == "status"
    started = time.monotonic()
    process.stop()
    result = process.wait(timeout=20)
    assert result is not None, "process did not stop"
    assert time.monotonic() - started < 20
    assert result.stopped
    assert result.outcome == "interrupted"


def test_a_command_that_takes_too_long_times_out(client, fake_restic):
    fake_restic.on("cat config", sleep=60)
    result = client.cat_config(TARGET, timeout=1)
    assert result.outcome == "timeout"
    assert not result.stopped


def test_version_status(client, fake_restic):
    assert client.status() == {"version": "0.20.0", "ok": True, "problem": None, "detail": ""}


def test_older_versions_are_refused(client, fake_restic):
    fake_restic.on("version", stdout=[{"message_type": "version", "version": "0.19.1"}])
    status = client.status()
    assert status["ok"] is False and status["problem"] == "too_old"
    assert "0.20.0 or newer" in status["detail"]


def test_a_missing_binary_is_reported(tmp_path):
    client = ResticClient(binary=str(tmp_path / "no-restic-here"))
    status = client.status()
    assert status["ok"] is False and status["problem"] == "not_found"


def test_status_is_cached(client, fake_restic):
    client.status()
    client.status()
    assert [c["argv"][0] for c in fake_restic.calls(include_version=True)] == ["version"]


# --- reaching the repository ---


@pytest.mark.parametrize("line, kind", [
    ("dial tcp 127.0.0.1:1: connectex: No connection could be made because the target machine actively refused it.", "refused"),
    ("dial tcp 10.0.0.2:8000: connect: connection refused", "refused"),
    ("dial tcp: lookup pi.tailnet on 127.0.0.11:53: no such host", "no_host"),
    ("dial tcp 100.64.0.9:8000: i/o timeout", "no_answer"),
    ("tls: failed to verify certificate: x509: certificate signed by unknown authority", "tls"),
    ("unable to open config file: unexpected HTTP response (401): 401 Unauthorized", "auth"),
    ("unexpected HTTP response (403): 403 Forbidden", "auth"),
    ("wrong password or no key found", None),
])
def test_network_errors_are_classified(line, kind):
    problem = classify_error([line])
    assert (problem or {}).get("kind") == kind


def test_classified_messages_name_the_host_without_a_login():
    problem = classify_error(
        ['Head "http://joe:***@pi:8000/config": dial tcp: connect: connection refused'],
        location="rest:http://pi:8000/home/",
    )
    assert problem["host"] == "pi:8000"
    assert problem["message"].startswith("Couldn't reach pi:8000: connection refused.")


def test_an_empty_rest_login_is_not_shown():
    assert tidy_text('Head "http://:***@127.0.0.1:1/config"') == 'Head "http://127.0.0.1:1/config"'
    assert tidy_text("http://joe:***@pi/") == "http://joe:***@pi/"


def test_connection_tests_stop_as_soon_as_the_server_is_unreachable(client, fake_restic):
    fake_restic.on("cat config", sleep=60, stderr=[
        "Stat(<config/>) returned error, retrying after 20s: dial tcp 10.0.0.2:8000: connect: connection refused",
    ])
    target = RepoTarget(kind="rest", location="rest:http://10.0.0.2:8000/", password="pw")
    started = time.monotonic()
    result = client.cat_config(target, timeout=30)
    assert time.monotonic() - started < 15
    assert result.outcome == "unreachable"
    assert result.problem["kind"] == "refused" and result.problem["host"] == "10.0.0.2:8000"
    assert not result.stopped


def test_without_fail_fast_retries_are_left_to_restic(client, fake_restic):
    fake_restic.on("backup", exit=1, stderr=["dial tcp 10.0.0.2:8000: connect: connection refused"])
    result = client.run(TARGET, ["backup"])
    # Ran to its own end, but the cause is still classified.
    assert result.outcome == "failed"
    assert result.problem["kind"] == "refused"


# --- Run at low priority ---


def test_low_priority_on_windows_uses_below_normal():
    from app.services import restic_process

    normal = restic_process.popen_kwargs(False, windows=True)
    low = restic_process.popen_kwargs(True, windows=True)
    assert not normal["creationflags"] & restic_process.BELOW_NORMAL_PRIORITY_CLASS
    assert low["creationflags"] & restic_process.BELOW_NORMAL_PRIORITY_CLASS
    assert low["creationflags"] & ~restic_process.BELOW_NORMAL_PRIORITY_CLASS == normal["creationflags"]
    assert "preexec_fn" not in low


def test_low_priority_on_linux_lowers_cpu_and_io_priority(monkeypatch):
    from app.services import restic_process

    assert "preexec_fn" not in restic_process.popen_kwargs(False, windows=False, linux=True)
    kwargs = restic_process.popen_kwargs(True, windows=False, linux=True)
    assert kwargs["start_new_session"] is True and callable(kwargs["preexec_fn"])

    monkeypatch.setattr(os, "PRIO_PROCESS", 0, raising=False)
    calls = []
    lower = restic_process.low_priority_preexec(
        setpriority=lambda which, who, value: calls.append(("nice", which, who, value)),
        ioprio=lambda: calls.append(("ioprio",)),
    )
    lower()
    assert calls == [("nice", os.PRIO_PROCESS, 0, 10), ("ioprio",)]
    # Best-effort class, lowest level.
    assert restic_process.LOW_IOPRIO == (2 << 13) | 7


def test_low_priority_never_stops_a_backup_from_starting(monkeypatch):
    from app.services import restic_process

    monkeypatch.setattr(os, "PRIO_PROCESS", 0, raising=False)

    def refuse(*args):
        raise PermissionError("not allowed")

    def broken():
        raise OSError("no ioprio here")

    restic_process.low_priority_preexec(setpriority=refuse, ioprio=broken)()  # no exception


def test_ioprio_syscall_is_known_per_architecture():
    from app.services import restic_process

    assert restic_process._IOPRIO_SET_SYSCALL["x86_64"] == 251
    assert restic_process._IOPRIO_SET_SYSCALL["aarch64"] == 30
    assert restic_process._linux_ioprio_setter("sparc-unknown") is None


@pytest.mark.skipif(os.name != "nt", reason="Windows priority classes")
def test_low_priority_process_runs_below_normal_on_windows(tmp_path):
    import ctypes
    import sys

    from app.services.restic_process import ChildProcess

    child = ChildProcess([sys.executable, "-c", "import time; time.sleep(5)"], dict(os.environ),
                         low_priority=True)
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(0x1000, False, child.pid)  # QUERY_LIMITED_INFORMATION
        assert handle
        kernel32.GetPriorityClass.argtypes = [ctypes.c_void_p]
        try:
            assert kernel32.GetPriorityClass(ctypes.c_void_p(handle)) == 0x4000
        finally:
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    finally:
        child.kill()
        child.popen.wait(timeout=10)
        child.release()


def test_a_single_line_json_document_is_read_not_crashed_on(app, fake_restic):
    """restic prints some documents (stats, cat config elsewhere) on one line,
    with no message_type."""
    fake_restic.on("stats", stdout=[{"total_size": 10, "compression_ratio": 3.5}])
    result = app.config["RESTIC_CLIENT"].run(None, ["stats"], timeout=30)
    assert result.ok
    assert result.data == {"total_size": 10, "compression_ratio": 3.5}
