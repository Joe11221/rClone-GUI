"""Encryption at rest for repository passwords and credentials.

Values are encrypted with Fernet under a key kept in its own file, apart from
the database, so a copy of the SQLite file alone doesn't reveal them. Anyone
with the whole data folder (database and key file) can still read them.
"""

import json
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app

KEY_FILENAME = "restic.key"

_fernets = {}  # key file path -> Fernet


class SecretsError(Exception):
    pass


def key_path(app=None):
    app = app or current_app
    configured = app.config.get("RESTIC_KEY_FILE")
    return Path(configured) if configured else Path(app.instance_path) / KEY_FILENAME


def _create_key(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    # O_EXCL: never replace a key that appeared meanwhile; 0600 where the OS
    # honours it (Windows ignores the mode; the folder is per-user there).
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key)
    return key


def _fernet(create):
    path = key_path()
    cached = _fernets.get(str(path))
    if cached is not None:
        return cached
    if path.is_file():
        key = path.read_bytes().strip()
    elif create:
        try:
            key = _create_key(path)
        except FileExistsError:
            key = path.read_bytes().strip()
    else:
        raise SecretsError(
            f"The key file {path} is missing, so saved repository passwords "
            "can't be read. Restore it from a backup of the data folder, or "
            "enter the passwords again."
        )
    try:
        fernet = Fernet(key)
    except ValueError as exc:
        raise SecretsError(f"The key file {path} is damaged.") from exc
    _fernets[str(path)] = fernet
    return fernet


def encrypt(text):
    """Encrypt a string; the key file is created on first use."""
    return _fernet(create=True).encrypt(text.encode("utf-8")).decode("ascii")


def decrypt(token):
    if not token:
        return ""
    try:
        return _fernet(create=False).decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise SecretsError(
            f"Saved repository passwords can't be read with the key in "
            f"{key_path()}. The key file was replaced or belongs to another "
            "install."
        ) from exc


def encrypt_json(value):
    return encrypt(json.dumps(value))


def decrypt_json(token, default=None):
    if not token:
        return default
    return json.loads(decrypt(token))


def forget_cached_keys():
    """Tests point the key file somewhere new; drop keys read before."""
    _fernets.clear()
