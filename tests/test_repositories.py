import json
import os

import pytest
from sqlalchemy import text

from app.extensions import db
from app.models import RepoTask, Repository
from app.services import repositories as repo_service

# Never a real folder, so "doesn't exist" messages are predictable.
LOCAL = r"D:\Backups\rcgui-test-repo" if os.name == "nt" else "/repos/rcgui-test-repo"
REPO_ID = "81b0e46243608db7956e2a29c3343498c159b6c450be24b4020d061a12fb59d2"
OTHER_ID = "f2655ccf756524c469e7824b473d2d923201629ccedb70eb9d49412a1c945a45"


def config_doc(repo_id=REPO_ID):
    return json.dumps({"version": 2, "id": repo_id, "chunker_polynomial": "21d336dd0200e5"}, indent=2)


@pytest.fixture()
def restic(fake_rclone, fake_restic):
    return fake_restic


def new_form(**overrides):
    form = {
        "name": "ZFS",
        "kind": "local",
        "local_path": LOCAL,
        "mode": "new",
        "password": "a-long-generated-password",
        "saved_password": "1",
    }
    form.update(overrides)
    return form


def add_repo(app, **fields):
    with app.app_context():
        repo = Repository(
            name=fields.pop("name", "ZFS"),
            kind=fields.pop("kind", "local"),
            location=fields.pop("location", LOCAL),
            restic_repo_id=fields.pop("restic_repo_id", REPO_ID),
            status="ok",
            **fields,
        )
        repo.set_password("stored-password")
        db.session.add(repo)
        db.session.commit()
        return repo.id


# --- Settings list and the add page ---


def test_settings_lists_repositories(app, client, restic):
    add_repo(app)
    page = client.get("/settings/").get_data(as_text=True)
    assert 'id="repositories"' in page
    assert "Add repository" in page
    assert LOCAL in page
    assert "restic not found" not in page


def test_settings_says_when_restic_is_missing(app, client, fake_rclone, tmp_path):
    app.config["RESTIC_CLIENT"].binary = str(tmp_path / "missing-restic")
    page = client.get("/settings/").get_data(as_text=True)
    assert "restic not found." in page


def test_add_page_offers_a_generated_password(client, restic):
    page = client.get("/settings/repositories/new").get_data(as_text=True)
    assert "Folder on this machine" in page and "Restic REST server" in page
    assert "rclone remote" in page and "Custom location" in page
    import re
    password = re.search(r'id="password" name="password"\s+value="([^"]*)"', page).group(1)
    assert len(password) == 32 and password.isalnum()
    assert "I've saved this password somewhere other than this app" in page
    # The nav keeps Settings highlighted.
    assert re.search(r'<a class="nav-link active"[^>]*aria-current="page"[^>]*href="/settings/"', page)


def test_generated_passwords_differ():
    assert repo_service.generate_password() != repo_service.generate_password()


# --- Creating ---


def test_create_new_repository_runs_init_after_finding_nothing(app, client, restic):
    restic.fail("cat config", 10, "repository does not exist: unable to open config file")
    restic.on("init", stdout=[{"message_type": "initialized", "id": REPO_ID, "repository": LOCAL}])
    response = client.post("/settings/repositories/new", data=new_form())
    assert response.status_code == 302
    assert restic.commands() == ["cat config", "init"]
    assert all("a-long-generated-password" not in " ".join(c["argv"]) for c in restic.calls())
    with app.app_context():
        repo = Repository.query.one()
        assert (repo.kind, repo.location, repo.status, repo.restic_repo_id) == ("local", LOCAL, "ok", REPO_ID)
        assert repo.get_password() == "a-long-generated-password"
        assert [(t.kind, t.status) for t in repo.tasks] == [("init", "completed")]
        # Encrypted at rest: the raw column doesn't hold the password.
        raw = db.session.execute(text("SELECT password_enc FROM repository")).scalar()
        assert "a-long-generated-password" not in raw


def test_create_requires_the_saved_password_checkbox(app, client, restic):
    response = client.post("/settings/repositories/new", data=new_form(saved_password=""))
    assert response.status_code == 400
    assert "saved the password" in response.get_data(as_text=True)
    assert restic.calls() == []
    with app.app_context():
        assert Repository.query.count() == 0


@pytest.mark.parametrize("cat_exit", [0, 12])
def test_create_never_inits_over_an_existing_repository(app, client, restic, cat_exit):
    if cat_exit:
        restic.fail("cat config", 12, "wrong password or no key found")
    else:
        restic.on("cat config", stdout_raw=config_doc())
    response = client.post("/settings/repositories/new", data=new_form())
    assert response.status_code == 400
    assert "There is already a repository here" in response.get_data(as_text=True)
    assert "init" not in restic.commands()


def test_create_does_not_init_when_the_location_cant_be_reached(app, client, restic):
    restic.on("cat config", exit=1, stderr=["Stat(<config/>) returned error: connection refused"])
    response = client.post("/settings/repositories/new", data=new_form())
    assert response.status_code == 400
    assert "connection refused" in response.get_data(as_text=True)
    assert restic.commands() == ["cat config"]


def test_a_failed_init_is_reported(app, client, restic):
    restic.fail("cat config", 10, "repository does not exist")
    restic.fail("init", 1, "Fatal: create repository at x failed: permission denied")
    response = client.post("/settings/repositories/new", data=new_form())
    assert response.status_code == 400
    assert "could not be created: create repository at x failed: permission denied" in response.get_data(as_text=True)
    with app.app_context():
        assert Repository.query.count() == 0


def test_add_existing_repository_checks_it_opens(app, client, restic):
    restic.on("cat config", stdout_raw=config_doc())
    response = client.post("/settings/repositories/new", data=new_form(mode="existing", saved_password=""))
    assert response.status_code == 302
    assert restic.commands() == ["cat config"]
    with app.app_context():
        repo = Repository.query.one()
        assert repo.restic_repo_id == REPO_ID
        assert [(t.kind, t.status) for t in repo.tasks] == [("test", "completed")]


@pytest.mark.parametrize("code, message", [
    (12, "Wrong password"),
    # LOCAL isn't a real folder on the test machine.
    (10, "This folder doesn&#39;t exist. To make one, choose"),
])
def test_add_existing_repository_refuses_what_doesnt_open(app, client, restic, code, message):
    restic.fail("cat config", code, "whatever")
    response = client.post("/settings/repositories/new", data=new_form(mode="existing"))
    assert response.status_code == 400
    assert message in response.get_data(as_text=True)
    with app.app_context():
        assert Repository.query.count() == 0


def test_names_are_unique(app, client, restic):
    add_repo(app, name="ZFS")
    response = client.post("/settings/repositories/new", data=new_form(name="zfs"))
    assert response.status_code == 400
    assert "already exists" in response.get_data(as_text=True)


def test_rest_repository_keeps_its_login_in_encrypted_env(app, client, restic):
    restic.fail("cat config", 10, "repository does not exist")
    restic.on("init", stdout=[{"message_type": "initialized", "id": REPO_ID}])
    client.post("/settings/repositories/new", data=new_form(
        kind="rest", rest_url="http://pi:8000/home/", rest_username="joe",
        rest_password="server-pw", append_only="1",
    ))
    call = restic.calls()[-1]
    assert call["env"]["RESTIC_REPOSITORY"] == "rest:http://pi:8000/home/"
    assert call["env"]["RESTIC_REST_USERNAME"] == "joe"
    assert call["env"]["RESTIC_REST_PASSWORD"] == "server-pw"
    with app.app_context():
        repo = Repository.query.one()
        assert repo.location == "rest:http://pi:8000/home/"
        assert repo.append_only is True
        assert "server-pw" not in (repo.env_enc or "")
        assert repo.get_env() == {"RESTIC_REST_USERNAME": "joe", "RESTIC_REST_PASSWORD": "server-pw"}


def test_rclone_repository_uses_a_known_remote(app, client, restic):
    restic.fail("cat config", 10, "repository does not exist")
    restic.on("init", stdout=[{"message_type": "initialized", "id": REPO_ID}])
    client.post("/settings/repositories/new", data=new_form(kind="rclone", rclone_remote="gdrive", rclone_path="restic"))
    call = restic.calls()[-1]
    assert call["env"]["RESTIC_REPOSITORY"] == "rclone:gdrive:restic"
    assert "-o" in call["argv"]


# --- Form parsing ---


@pytest.mark.parametrize("form, message", [
    ({"kind": "local", "local_path": "relative/path"}, "full folder path"),
    ({"kind": "local", "local_path": "sftp:host:/srv"}, "full folder path"),
    ({"kind": "rest", "rest_url": "pi:8000"}, "http://"),
    ({"kind": "rest", "rest_url": "http://joe:pw@pi:8000/"}, "their own fields"),
    ({"kind": "rest", "rest_url": "http://pi:8000/", "rest_password": "x"}, "username"),
    ({"kind": "rclone", "rclone_remote": "nope", "rclone_path": "restic"}, "no rclone remote"),
    ({"kind": "rclone", "rclone_remote": "gdrive", "rclone_path": ""}, "folder on the remote"),
    ({"kind": "custom", "custom_location": ""}, "location"),
    ({"kind": "custom", "custom_location": "s3:h/b", "custom_env": "RESTIC_PASSWORD=x"}, "set by the app"),
    ({"kind": "custom", "custom_location": "s3:h/b", "custom_env": "not a pair"}, "NAME=value"),
    ({"kind": "other"}, "Choose where"),
])
def test_bad_locations_are_explained(form, message):
    with pytest.raises(repo_service.RepoFormError, match=message):
        repo_service.parse_location(form, known_remotes=["gdrive"], windows=False)


def test_locations_are_built_per_kind():
    parse = lambda **f: repo_service.parse_location(f, known_remotes=["b2"], windows=False)  # noqa: E731
    assert parse(kind="local", local_path=" /repos/a ")[:2] == ("local", "/repos/a")
    assert parse(kind="rest", rest_url="rest:http://pi:8000/")[1] == "rest:http://pi:8000/"
    assert parse(kind="rclone", rclone_remote="b2:", rclone_path="/bucket/restic")[1] == "rclone:b2:bucket/restic"
    kind, location, env, _ = parse(kind="custom", custom_location="s3:h/b", custom_env="AWS_ACCESS_KEY_ID=k\n# note\n")
    assert (location, env) == ("s3:h/b", {"AWS_ACCESS_KEY_ID": "k"})


@pytest.mark.parametrize("typed, stored", [
    (r"D:\Backups\restic", r"D:\Backups\restic"),
    ("D:/Backups/restic/", r"D:\Backups\restic"),  # as the folder picker gives it
    (r"\\nas\share\restic", r"\\nas\share\restic"),
    ("//nas/share/restic", r"\\nas\share\restic"),
])
def test_windows_folders_are_stored_one_way(typed, stored):
    assert repo_service.parse_location({"kind": "local", "local_path": typed}, windows=True)[1] == stored


def test_posix_folders_are_normalized():
    assert repo_service.parse_location({"kind": "local", "local_path": "/repos//a/"}, windows=False)[1] == "/repos/a"


# --- Test connection ---


AUTH_MESSAGE = (
    "The REST server refused the username or server password "
    "(this is the server login, not the repository password)."
)


@pytest.mark.parametrize("mode, setup, level, message", [
    ("existing", lambda r: r.on("cat config", stdout_raw=config_doc()), "success", "Connected"),
    ("existing", lambda r: r.fail("cat config", 12, "wrong password or no key found"), "danger", "Wrong password"),
    ("existing", lambda r: r.fail("cat config", 10, "repository does not exist"), "warning",
     "This folder doesn't exist."),
    ("new", lambda r: r.fail("cat config", 10, "repository does not exist"), "info",
     "This folder doesn't exist yet. Create repository will make it."),
    # In New mode, finding any repository means "use Existing instead".
    ("new", lambda r: r.on("cat config", stdout_raw=config_doc()), "warning", repo_service.ALREADY_THERE),
    ("new", lambda r: r.fail("cat config", 12, "wrong password or no key found"), "warning",
     repo_service.ALREADY_THERE),
    ("existing", lambda r: r.on("cat config", exit=1, stderr=[
        "Stat(<config/>) failed: unexpected HTTP response (401): 401 Unauthorized",
        {"message_type": "exit_error", "code": 1,
         "message": "Fatal: unable to open config file: unexpected HTTP response (401): 401 Unauthorized"},
    ]), "danger", AUTH_MESSAGE),
    ("existing", lambda r: r.fail("cat config", 1, "something else broke"), "danger", "something else broke"),
])
def test_test_connection_reports_what_it_found(client, restic, mode, setup, level, message):
    setup(restic)
    response = client.post("/settings/repositories/test", data=new_form(mode=mode))
    data = response.get_json()
    assert (data["level"], data["message"]) == (level, message)


def test_a_local_folder_without_a_repository_says_so(client, restic, tmp_path):
    restic.fail("cat config", 10, "repository does not exist")
    data = client.post("/settings/repositories/test", data=new_form(
        mode="existing", local_path=str(tmp_path))).get_json()
    assert data["message"] == "No repository in this folder."
    data = client.post("/settings/repositories/test", data=new_form(local_path=str(tmp_path))).get_json()
    assert data["message"] == "No repository in this folder yet. Click Create repository to make one."


def test_an_unreachable_server_is_reported_at_once(client, restic):
    restic.on("cat config", sleep=60, stderr=[
        'Stat(<config/>) returned error, retrying after 734ms: Head "http://:***@pi.lan:8000/home/config": '
        "dial tcp 192.168.1.5:8000: connect: connection refused",
    ])
    import time
    started = time.monotonic()
    data = client.post("/settings/repositories/test", data=new_form(
        mode="existing", kind="rest", rest_url="http://pi.lan:8000/home/")).get_json()
    assert time.monotonic() - started < 15
    assert data["outcome"] == "unreachable"
    assert data["message"] == (
        "Couldn't reach pi.lan:8000: connection refused. "
        "Is the server running and reachable (for example over Tailscale)?"
    )
    assert ":***@" not in data["detail"] and "http://pi.lan:8000/home/config" in data["detail"]


def test_bad_repository_ids_are_refused(client, restic):
    response = client.post("/settings/repositories/test", data={"repository_id": "abc", "kind": "local"})
    assert response.status_code == 400


def test_test_connection_never_saves_or_inits(app, client, restic):
    restic.fail("cat config", 10, "repository does not exist")
    client.post("/settings/repositories/test", data=new_form())
    assert restic.commands() == ["cat config"]
    with app.app_context():
        assert Repository.query.count() == 0


def test_test_connection_from_the_edit_form_uses_the_saved_password(app, client, restic):
    repo_id = add_repo(app)
    restic.on("cat config", stdout_raw=config_doc(OTHER_ID))
    data = client.post("/settings/repositories/test", data={
        "repository_id": repo_id, "kind": "local", "local_path": LOCAL,
    }).get_json()
    assert restic.calls()[-1]["env"]["RESTIC_PASSWORD"] == "stored-password"
    assert data["level"] == "warning" and "different repository" in data["message"]


def test_test_connection_needs_restic(client, fake_rclone, app, tmp_path):
    app.config["RESTIC_CLIENT"].binary = str(tmp_path / "missing-restic")
    response = client.post("/settings/repositories/test", data=new_form())
    assert response.status_code == 503
    assert "restic isn't available" in response.get_json()["error"]


def test_saved_repository_test_updates_status_and_records_it(app, client, restic):
    repo_id = add_repo(app)
    restic.fail("cat config", 10, "repository does not exist")
    response = client.post(f"/settings/repositories/{repo_id}/test", follow_redirects=True)
    assert "it may have been disconnected" in response.get_data(as_text=True)
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        assert repo.status == "unreachable"
        assert [(t.kind, t.status) for t in repo.tasks] == [("test", "failed")]
    restic.on("cat config", stdout_raw=config_doc())
    client.post(f"/settings/repositories/{repo_id}/test")
    with app.app_context():
        assert db.session.get(Repository, repo_id).status == "ok"


# --- Detail, password, edit, delete ---


def test_detail_page_never_shows_the_password_until_asked(app, client, restic):
    repo_id = add_repo(app)
    page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
    assert "stored-password" not in page
    assert 'id="show-password"' in page
    revealed = client.post(f"/settings/repositories/{repo_id}/password")
    assert revealed.get_json() == {"password": "stored-password"}
    assert revealed.headers["Cache-Control"] == "no-store"
    # Only by POST, so it can't be loaded from a link or the address bar.
    assert client.get(f"/settings/repositories/{repo_id}/password").status_code == 405


def test_rename_does_not_need_the_repository(app, client, restic):
    repo_id = add_repo(app)
    response = client.post(f"/settings/repositories/{repo_id}", data={
        "name": "Pi", "kind": "local", "local_path": LOCAL,
    })
    assert response.status_code == 302
    assert restic.calls() == []
    with app.app_context():
        assert db.session.get(Repository, repo_id).name == "Pi"


def test_moving_to_the_same_repository_saves(app, client, restic):
    repo_id = add_repo(app)
    restic.on("cat config", stdout_raw=config_doc())
    response = client.post(f"/settings/repositories/{repo_id}", data={
        "name": "ZFS", "kind": "rest", "rest_url": "http://pi:8000/home/",
    })
    assert response.status_code == 302
    assert restic.calls()[-1]["env"]["RESTIC_PASSWORD"] == "stored-password"
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        assert repo.location == "rest:http://pi:8000/home/"
        assert repo.tasks.first().kind == "test"


def test_moving_to_a_different_repository_needs_confirmation(app, client, restic):
    repo_id = add_repo(app)
    restic.on("cat config", stdout_raw=config_doc(OTHER_ID))
    form = {"name": "ZFS", "kind": "rest", "rest_url": "http://pi:8000/home/"}
    response = client.post(f"/settings/repositories/{repo_id}", data=form)
    assert response.status_code == 400
    page = response.get_data(as_text=True)
    assert "different repository" in page and 'name="confirm_other_repo"' in page
    with app.app_context():
        assert db.session.get(Repository, repo_id).location == LOCAL

    response = client.post(f"/settings/repositories/{repo_id}", data={**form, "confirm_other_repo": "1"})
    assert response.status_code == 302
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        assert (repo.location, repo.restic_repo_id) == ("rest:http://pi:8000/home/", OTHER_ID)


def test_moving_to_a_location_that_doesnt_open_is_refused(app, client, restic):
    repo_id = add_repo(app)
    restic.fail("cat config", 10, "repository does not exist")
    response = client.post(f"/settings/repositories/{repo_id}", data={
        "name": "ZFS", "kind": "local", "local_path": LOCAL + "2",
    })
    assert response.status_code == 400
    assert "Not saved. The new location didn" in response.get_data(as_text=True)


def test_rest_password_left_blank_keeps_the_saved_one(app, client, restic):
    repo_id = add_repo(app, kind="rest", location="rest:http://pi:8000/")
    with app.app_context():
        repo = db.session.get(Repository, repo_id)
        repo.set_env({"RESTIC_REST_USERNAME": "joe", "RESTIC_REST_PASSWORD": "server-pw"})
        db.session.commit()
    client.post(f"/settings/repositories/{repo_id}", data={
        "name": "Renamed", "kind": "rest", "rest_url": "http://pi:8000/", "rest_username": "joe",
    })
    assert restic.calls() == []  # nothing about the location changed
    with app.app_context():
        assert db.session.get(Repository, repo_id).get_env()["RESTIC_REST_PASSWORD"] == "server-pw"


def test_delete_removes_it_from_the_app_only(app, client, restic):
    repo_id = add_repo(app)
    with app.app_context():
        db.session.add(RepoTask(repository_id=repo_id, kind="test", status="completed"))
        db.session.commit()
    response = client.post(f"/settings/repositories/{repo_id}/delete", follow_redirects=True)
    assert "Its data at the location is untouched" in response.get_data(as_text=True)
    assert restic.calls() == []
    with app.app_context():
        assert Repository.query.count() == 0
        assert RepoTask.query.count() == 0


def test_unknown_repository_is_404(client, restic):
    assert client.get("/settings/repositories/99").status_code == 404
    assert client.post("/settings/repositories/99/delete").status_code == 404


# --- Dashboard ---


def test_dashboard_shows_the_restic_version(client, fake_rclone, fake_restic):
    page = client.get("/").get_data(as_text=True)
    assert 'id="restic-version">restic <span class="text-nowrap">0.20.0</span>' in page


def test_dashboard_says_when_restic_is_missing(app, client, fake_rclone, tmp_path):
    app.config["RESTIC_CLIENT"].binary = str(tmp_path / "missing-restic")
    page = client.get("/").get_data(as_text=True)
    assert "restic not found" in page


# --- Duplicates, display, helpers ---


def test_a_location_can_only_be_added_once(app, client, restic):
    add_repo(app, name="First")
    response = client.post("/settings/repositories/new", data=new_form(name="Second"))
    assert response.status_code == 400
    assert "Repository &#39;First&#39; already uses this location" in response.get_data(as_text=True)
    assert restic.calls() == []


def test_the_same_restic_repository_can_only_be_added_once(app, client, restic):
    add_repo(app, name="First", kind="rest", location="rest:http://zfs:8000/")
    restic.on("cat config", stdout_raw=config_doc())  # same id as First
    response = client.post("/settings/repositories/new", data=new_form(
        name="Second", mode="existing", kind="rest", rest_url="http://pi:8000/"))
    assert response.status_code == 400
    assert "same repository as &#39;First&#39;" in response.get_data(as_text=True)
    with app.app_context():
        assert Repository.query.count() == 1


def test_editing_into_another_entrys_location_is_refused(app, client, restic):
    add_repo(app, name="First", kind="rest", location="rest:http://zfs:8000/")
    second = add_repo(app, name="Second", restic_repo_id=OTHER_ID)
    response = client.post(f"/settings/repositories/{second}", data={
        "name": "Second", "kind": "rest", "rest_url": "http://zfs:8000/",
    })
    assert response.status_code == 400
    assert "already uses this location" in response.get_data(as_text=True)


def test_rest_locations_show_as_typed(app, client, restic):
    repo_id = add_repo(app, kind="rest", location="rest:http://pi:8000/home/")
    for url in ("/settings/", f"/settings/repositories/{repo_id}"):
        page = client.get(url).get_data(as_text=True)
        assert "http://pi:8000/home/" in page
        assert "rest:http://pi:8000/home/" not in page


def test_remote_list_can_be_refreshed(client, restic):
    assert client.get("/settings/repositories/remotes").get_json() == {"remotes": ["gdrive", "pcloud"]}


def test_add_remote_link_keeps_the_form(client, restic):
    page = client.get("/settings/repositories/new").get_data(as_text=True)
    assert 'href="/settings/remotes/new" target="_blank" rel="noopener"' in page
    assert 'id="rclone-remotes-refresh"' in page


def test_detail_page_has_one_test_button_with_a_busy_state(app, client, restic):
    repo_id = add_repo(app)
    page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
    assert page.count('<i class="bi bi-plug" aria-hidden="true"></i> Test connection') == 1
    assert 'data-busy="Testing' in page


# --- Format version and pack size ---


def config_doc_v(version, repo_id=REPO_ID):
    return json.dumps({"version": version, "id": repo_id, "chunker_polynomial": "21d336dd0200e5"}, indent=2)


def test_created_repositories_record_format_version_2(app, client, restic):
    restic.fail("cat config", 10, "repository does not exist")
    restic.on("init", stdout=[{"message_type": "initialized", "id": REPO_ID, "repository": LOCAL}])
    assert client.post("/settings/repositories/new", data=new_form()).status_code == 302
    with app.app_context():
        assert Repository.query.one().format_version == 2


@pytest.mark.parametrize("version", [1, 2])
def test_added_repositories_record_their_format_version(app, client, restic, version):
    restic.on("cat config", stdout_raw=config_doc_v(version))
    response = client.post("/settings/repositories/new", data=new_form(mode="existing", saved_password=""))
    assert response.status_code == 302
    with app.app_context():
        assert Repository.query.one().format_version == version
    page = client.get(response.headers["Location"]).get_data(as_text=True)
    assert "Format version" in page
    assert ("can't compress" in page.replace("&#39;", "'")) == (version == 1)


def test_test_connection_learns_the_format_version(app, client, restic):
    repo_id = add_repo(app)
    page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
    assert "Not known yet" in page
    restic.on("cat config", stdout_raw=config_doc_v(1))
    client.post(f"/settings/repositories/{repo_id}/test")
    with app.app_context():
        assert db.session.get(Repository, repo_id).format_version == 1
    # Upgraded outside the app (restic migrate upgrade_repo_v2).
    restic.on("cat config", stdout_raw=config_doc_v(2))
    client.post(f"/settings/repositories/{repo_id}/test")
    with app.app_context():
        assert db.session.get(Repository, repo_id).format_version == 2


def test_pack_size_is_saved_and_validated(app, client, restic):
    repo_id = add_repo(app)
    form = {"name": "ZFS", "kind": "local", "local_path": LOCAL}
    assert client.post(f"/settings/repositories/{repo_id}", data={**form, "pack_size_mib": "64"}).status_code == 302
    assert restic.calls() == []  # no need to open the repository
    with app.app_context():
        assert db.session.get(Repository, repo_id).pack_size_mib == 64
    page = client.get(f"/settings/repositories/{repo_id}").get_data(as_text=True)
    assert 'name="pack_size_mib"\n                           value="64"' in page or 'value="64"' in page
    for bad in ("2", "129", "big"):
        response = client.post(f"/settings/repositories/{repo_id}", data={**form, "pack_size_mib": bad})
        assert response.status_code == 400
        assert "Pack size: enter a whole number of MiB from 4 to 128" in response.get_data(as_text=True)
    assert client.post(f"/settings/repositories/{repo_id}", data={**form, "pack_size_mib": ""}).status_code == 302
    with app.app_context():
        assert db.session.get(Repository, repo_id).pack_size_mib is None
