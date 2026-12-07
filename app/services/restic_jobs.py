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
MAX_KEEP_WITHIN_DAYS = 36_500
MAX_READ_CONCURRENCY = 64
MAX_IF_PRESENT = 20

# restic's compression modes, with what each one trades.
COMPRESSION_MODES = {
    "auto": "Automatic",
    "off": "Off",
    "fastest": "Fastest",
    "better": "Better",
    "max": "Max",
}
COMPRESSION_HELP = {
    "auto": "Fast, and skips data that doesn't shrink.",
    "off": "No compression: the least CPU, the most space.",
    "fastest": "Less CPU than Automatic, a little more space.",
    "better": "Smaller than Automatic, more CPU.",
    "max": "Smallest and slowest. Suits slow uploads and fast CPUs.",
}
CHANGE_DETECTION = {
    "normal": "Normal",
    "ignore_ctime": "Ignore change times",
    "ignore_inode": "Ignore inode numbers",
}
CHANGE_DETECTION_HELP = {
    "normal": "Compares size, modification time, change time and inode number.",
    "ignore_ctime": "Doesn't count a changed change time as a change (--ignore-ctime).",
    "ignore_inode": (
        "Ignores inode numbers and change times (--ignore-inode). Use it for network or "
        "FUSE mounts where restic re-reads every file each time."
    ),
}
# restic's size syntax for --exclude-larger-than: a whole number with an
# optional k, m, g or t (any case).
_SIZE = re.compile(r"^[1-9]\d{0,14}[kKmMgGtT]?$")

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
    # Fields of their own under Advanced restic options.
    "--compression": "Use “Compression” under Advanced restic options.",
    "--read-concurrency": "Use “Files read at once” under Advanced restic options.",
    "--exclude-larger-than": "Use “Skip files larger than” under Advanced restic options.",
    "--exclude-if-present": "Use “Skip folders containing” under Advanced restic options.",
    "--iexclude": "Tick “Ignore case in Leave out patterns” under Advanced restic options.",
    "--exclude-cloud-files": "Tick “Skip online-only cloud files” under Advanced restic options.",
    "--ignore-ctime": "Use “How changes are detected” under Advanced restic options.",
    "--ignore-inode": "Use “How changes are detected” under Advanced restic options.",
    "--no-scan": "Tick “Skip the size scan” under Advanced restic options.",
    "--pack-size": "Set the pack size on the repository's page.",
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
    values = {name: None for name in (*RETENTION_LABELS, "keep_within_days")}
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
    text = (form.get("keep_within_days") or "").strip()
    if text:
        try:
            days = int(text)
        except ValueError:
            days = -1
        if days < 0 or days > MAX_KEEP_WITHIN_DAYS:
            raise ResticFormError(
                f"Enter a whole number of days, up to {MAX_KEEP_WITHIN_DAYS:,}, "
                "for how long to keep everything."
            )
        values["keep_within_days"] = days or None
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


def _join(parts):
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def describe_retention(retention):
    """Plain words, e.g. "Keep the last 7 daily, 4 weekly and 12 monthly snapshots"."""
    clauses = []
    last = retention.get("keep_last")
    if last:
        # "the last 2 snapshots", not "the last 2 most recent snapshots".
        clauses.append(f"the last {last} snapshot{'' if last == 1 else 's'}")
    parts = [
        f"{count} {RETENTION_LABELS[name]}"
        for name, count in retention.items()
        if count and name in RETENTION_LABELS and name != "keep_last"
    ]
    if parts:
        clauses.append(f"the last {_join(parts)} snapshots")
    days = retention.get("keep_within_days")
    if days:
        clauses.append(f"every snapshot from the last {days} day{'' if days == 1 else 's'}")
    if not clauses:
        return "Keep every snapshot"
    return "Keep " + ", plus ".join(clauses)


def parse_backup_settings(form, windows=os.name == "nt"):
    """(settings, errors): the Advanced restic options that aren't flags.

    ``settings`` holds every key of Job.RESTIC_SETTING_DEFAULTS; ``errors``
    maps a form field to its message.
    """
    settings, errors = {}, {}

    compression = (form.get("compression") or "auto").strip()
    if compression not in COMPRESSION_MODES:
        errors["compression"] = "Choose a compression mode from the list."
        compression = "auto"
    settings["compression"] = compression

    text = (form.get("read_concurrency") or "").strip()
    settings["read_concurrency"] = None
    if text:
        try:
            number = int(text)
        except ValueError:
            number = 0
        if not 1 <= number <= MAX_READ_CONCURRENCY:
            errors["read_concurrency"] = (
                f"Enter a whole number from 1 to {MAX_READ_CONCURRENCY}, or leave it empty for restic's 2."
            )
        else:
            settings["read_concurrency"] = number

    size = (form.get("exclude_larger_than") or "").strip().replace(" ", "")
    if size and re.match(r"^0+[kKmMgGtT]?$", size):
        errors["exclude_larger_than"] = "Enter a size more than 0, such as 500M, or leave it empty."
        size = ""
    elif size and not _SIZE.match(size):
        errors["exclude_larger_than"] = (
            "Enter a whole number with an optional k, m, g or t, such as 500M or 2G."
        )
        size = ""
    settings["exclude_larger_than"] = size

    names = []
    for line in (form.get("exclude_if_present") or "").splitlines():
        name = line.strip()
        if not name:
            continue
        if "/" in name or "\\" in name or name in (".", ".."):
            errors["exclude_if_present"] = (
                f"{name} isn't a file name. Enter names only, such as .nobackup, not paths."
            )
            break
        if any(ord(ch) < 32 for ch in name):
            errors["exclude_if_present"] = "File names can't contain control characters."
            break
        if name not in names:
            names.append(name)
    if len(names) > MAX_IF_PRESENT:
        errors["exclude_if_present"] = f"Enter at most {MAX_IF_PRESENT} file names."
    settings["exclude_if_present"] = names

    detection = (form.get("change_detection") or "normal").strip()
    if detection not in CHANGE_DETECTION:
        errors["change_detection"] = "Choose how changes are detected from the list."
        detection = "normal"
    settings["change_detection"] = detection
    return settings, errors


def compression_refusal(compression, repo):
    """Why ``compression`` can't be used with ``repo``, or None.

    restic quietly stores data uncompressed when a version 1 repository is
    asked to compress, so the app refuses instead.
    """
    if compression in (None, "", "auto") or repo is None:
        return None
    if repo.format_version == 1:
        return (
            f"Repository '{repo.name}' uses format version 1, which can't compress. "
            "Choose Automatic, or upgrade the repository with "
            "restic migrate upgrade_repo_v2."
        )
    return None


def describe_settings(options, repo=None):
    """[(label, value)] for the History page: compression always, the
    other backup settings when they differ from restic's defaults."""
    rows = [("Compression", COMPRESSION_MODES.get(options.get("compression"), "Automatic"))]
    if repo is not None and repo.pack_size_mib:
        rows.append(("Pack size", f"{repo.pack_size_mib} MiB"))
    if options.get("read_concurrency"):
        rows.append(("Files read at once", str(options["read_concurrency"])))
    if options.get("exclude_larger_than"):
        rows.append(("Skip files larger than", options["exclude_larger_than"]))
    if options.get("exclude_if_present"):
        rows.append(("Skip folders containing", ", ".join(options["exclude_if_present"])))
    if options.get("iexclude"):
        rows.append(("Leave out patterns", "Ignore case"))
    if options.get("exclude_cloud_files"):
        rows.append(("Online-only cloud files", "Skipped"))
    detection = options.get("change_detection") or "normal"
    if detection != "normal":
        rows.append(("How changes are detected", CHANGE_DETECTION[detection]))
    if options.get("no_scan"):
        rows.append(("Size scan", "Skipped"))
    if options.get("low_priority"):
        rows.append(("Priority", "Low"))
    return rows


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
            errors.append(f"Line {number}: start each line with a flag, such as --exclude-file excludes.txt.")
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
