import os
import stat

import pytest

from app.services import secrets_store


def test_round_trip_creates_the_key_file(app):
    with app.app_context():
        key = secrets_store.key_path()
        assert not key.exists()
        token = secrets_store.encrypt("correct horse battery staple")
        assert "horse" not in token
        assert key.is_file()
        assert secrets_store.decrypt(token) == "correct horse battery staple"


@pytest.mark.skipif(os.name == "nt", reason="Windows ignores POSIX file modes")
def test_key_file_is_private(app):
    with app.app_context():
        secrets_store.encrypt("x")
        mode = stat.S_IMODE(secrets_store.key_path().stat().st_mode)
    assert mode == 0o600


def test_key_file_defaults_to_the_instance_folder(app):
    app.config["RESTIC_KEY_FILE"] = ""
    with app.app_context():
        assert secrets_store.key_path() == secrets_store.Path(app.instance_path) / "restic.key"


def test_json_round_trip(app):
    with app.app_context():
        token = secrets_store.encrypt_json({"RESTIC_REST_PASSWORD": "pw"})
        assert secrets_store.decrypt_json(token) == {"RESTIC_REST_PASSWORD": "pw"}
        assert secrets_store.decrypt_json(None, default={}) == {}


def test_a_missing_key_is_explained(app, tmp_path):
    with app.app_context():
        token = secrets_store.encrypt("pw")
    app.config["RESTIC_KEY_FILE"] = str(tmp_path / "gone" / "restic.key")
    with app.app_context():
        with pytest.raises(secrets_store.SecretsError, match="missing"):
            secrets_store.decrypt(token)


def test_a_different_key_is_explained(app, tmp_path):
    with app.app_context():
        token = secrets_store.encrypt("pw")
    app.config["RESTIC_KEY_FILE"] = str(tmp_path / "other.key")
    with app.app_context():
        secrets_store.encrypt("make the other key")
        with pytest.raises(secrets_store.SecretsError, match="can't be read"):
            secrets_store.decrypt(token)
