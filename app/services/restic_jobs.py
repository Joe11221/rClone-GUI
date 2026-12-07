"""The restic side of the job form: folders, repository, retention and flags."""

import ntpath
import os
import posixpath
import re
import secrets

# Default retention: the last 7 daily, 4 weekly and 12 monthly snapshots.
DEFAULT_RETENTION = {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 12}
RETENTION_LABELS = {
    "keep_last": "most recent",
    "keep_hourly": "hourly",
    "keep_daily": "daily",
    "keep_weekly": "weekly",
    "keep_monthly": "monthly",
    "keep_yearly": "yearly",
}
MAX_KEEP = 100_000
MAX_SOURCES = 50

_WINDOWS_ABSOLUTE = re.compile(r"^([A-Za-z]:[\\/]|\\\\|//)")
# "remote:path" (two or more letters before the colon, so not a drive).
_REMOTE_PATH = re.compile(r"^[A-Za-z][\w.+@ -]+:")

# Flags the app sets itself, or that would break unattended backups.
_DENIED_FLAGS = {
    "--repo": "The repository is chosen above.",
    "-r": "The repository is chosen above.",
    "--repository-file": "The repository is chosen above.",
    "--insecure-no-password": "The repository password is stored with the repository.",
    "-p": "The repository password is stored with the repository.",
    "--json": "The app sets this itself.",
    "--host": "The app sets the host itself, so each backup finds its parent snapshot.",
    "-H": "The app sets the host itself, so each backup finds its parent snapshot.",
    "--tag": "The app tags snapshots itself; retention depends on it.",
    "--quiet": "The app reads restic's progress, so it can't be silenced.",
    "-q": "The app reads restic's progress, so it can't be silenced.",
    "--dry-run": "Use the Dry run button instead.",
    "-n": "Use the Dry run button instead.",
    "--limit-upload": "Set speed limits under Bandwidth limits.",
}
_DENIED_PREFIXES = {
    "--password": "The repository password is stored with the repository.",
    "--stdin": "Backups read folders, not standard input.",
}
_WINDOWS_ONLY_DENIED = {
    "--use-fs-snapshot": "Windows shadow copies need administrator rights, which the app doesn't have.",
}
_FLAG = re.compile(r"^--?[A-Za-z][\w-]*$")


class ResticFormError(ValueError):
    pass


def new_snapshot_tag():
    """A random tag for a new job's snapshots, e.g. "rcgui-7f3a9c1e".

    Never derived from the job's id: a reset database would reuse ids and
    claim another job's old snapshots.
    """
    return "rcgui-" + secrets.token_hex(4)


def parse_sources(values, windows=os.name == "nt"):
    """The folders to back up, normalised, without blanks or repeats."""
    paths = []
    seen = set()
    for raw in values:
        path = (raw or "").strip()
        if not path:
            continue
        if "\n" in path or "\r" in path:
            raise ResticFormError("Each folder must be on one line.")
        if windows:
            absolute = bool(_WINDOWS_ABSOLUTE.match(path))
        else:
            absolute = path.startswith("/")
        if _REMOTE_PATH.match(path) and not (windows and absolute):
            raise ResticFormError(
                f"{path} is on an rclone remote. restic backs up folders on this "
                "machine; the repository can be on a remote."
            )
        if not absolute:
            example = r"D:\Photos" if windows else "/mnt/photos"
            raise ResticFormError(f"Enter full folder paths, such as {example}.")
        path = ntpath.normpath(path) if windows else posixpath.normpath(path)
        key = path.lower() if windows else path
        if key not in seen:
            seen.add(key)
            paths.append(path)
    if not paths:
        raise ResticFormError("Add at least one folder to back up.")
    if len(paths) > MAX_SOURCES:
        raise ResticFormError(f"Back up at most {MAX_SOURCES} folders in one job.")
    return paths


def parse_retention(form):
    """{"keep_daily": 7, ...} from the form; every field None keeps all."""
    preset = form.get("keep_preset") or "recommended"
    values = {name: None for name in RETENTION_LABELS}
    if preset == "all":
        return values
    if preset != "custom":
        values.update(DEFAULT_RETENTION)
        return values
    for name in RETENTION_LABELS:
        text = (form.get(name) or "").strip()
        if not text:
            continue
        try:
            number = int(text)
        except ValueError:
            raise ResticFormError("Enter whole numbers for how many snapshots to keep.") from None
        if number < 0 or number > MAX_KEEP:
            raise ResticFormError("Enter whole numbers for how many snapshots to keep.")
        values[name] = number or None
    if not any(values.values()):
        raise ResticFormError(
            "Enter how many snapshots to keep, or choose “Keep every snapshot”."
        )
    return values


def retention_preset(retention):
    if not any(v is not None for v in retention.values()):
        return "all"
    if {k: v for k, v in retention.items() if v is not None} == DEFAULT_RETENTION:
        return "recommended"
    return "custom"


def describe_retention(retention):
    """Plain words, e.g. "Keep the last 7 daily, 4 weekly and 12 monthly snapshots"."""
    parts = [
        f"{count} {RETENTION_LABELS[name]}"
        for name, count in retention.items()
        if count
    ]
    if not parts:
        return "Keep every snapshot"
    text = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"Keep the last {text} snapshots"


def parse_flags(text, windows=os.name == "nt"):
    """(flags, errors): extra ``restic backup`` arguments, one flag per line.

    A line is ``--flag``, ``--flag=value`` or ``--flag value``. Anything not
    refused is passed through; restic reports flags it doesn't know.
    """
    flags, errors = [], []
    for number, line in enumerate((text or "").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep:
            name, _, value = line.partition(" ")
            value = value.strip()
        name = name.strip()
        if not _FLAG.match(name):
            errors.append(f"Line {number}: start each line with a flag, such as --exclude-larger-than 1G.")
            continue
        reason = _DENIED_FLAGS.get(name)
        if reason is None:
            reason = next(
                (why for prefix, why in _DENIED_PREFIXES.items() if name.startswith(prefix)),
                None,
            )
        if reason is None and windows:
            reason = _WINDOWS_ONLY_DENIED.get(name)
        if reason is not None:
            errors.append(f"{name} can't be used here. {reason}")
            continue
        if sep:
            flags.append(f"{name}={value}")
        elif value:
            flags += [name, value]
        else:
            flags.append(name)
    return flags, errors


def format_flags(flags):
    """Saved flags back as one flag per line."""
    lines = []
    for item in flags:
        if lines and not item.startswith("-") and "=" not in lines[-1] and " " not in lines[-1]:
            lines[-1] = f"{lines[-1]} {item}"
        else:
            lines.append(item)
    return "\n".join(lines)
