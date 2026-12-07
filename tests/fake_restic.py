"""Stand-in for the restic binary, driven by a JSON scenario file.

FAKE_RESTIC_SCENARIO names a JSON object keyed by command ("cat config",
"init", "backup", ...; "*" matches anything else). Each entry may have:

    stdout / stderr: lines to print; objects are printed as one JSON line
    stdout_raw: text printed to stdout as is (for multi-line documents)
    stderr_after: seconds to wait between stdout and stderr
    sleep: seconds to wait before exiting
    exit: the exit code (default 0)

Every call is appended to FAKE_RESTIC_LOG as JSON: its argv and the RESTIC_*
part of its environment.
"""

import json
import os
import sys
import time


def _emit(stream, item):
    stream.write((json.dumps(item) if not isinstance(item, str) else item) + "\n")
    stream.flush()


def main():
    args = sys.argv[1:]
    log = os.environ.get("FAKE_RESTIC_LOG")
    if log:
        env = {k: v for k, v in os.environ.items() if k.startswith(("RESTIC_", "RCLONE_"))}
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"argv": args, "env": env}) + "\n")

    with open(os.environ["FAKE_RESTIC_SCENARIO"], encoding="utf-8") as handle:
        scenarios = json.load(handle)
    step = (
        scenarios.get(" ".join(args[:2]))
        or scenarios.get(args[0] if args else "")
        or scenarios.get("*")
        or {}
    )
    for item in step.get("stdout", []):
        _emit(sys.stdout, item)
    if step.get("stdout_raw"):
        sys.stdout.write(step["stdout_raw"])
        sys.stdout.flush()
    if step.get("stderr_after"):
        time.sleep(step["stderr_after"])
    for item in step.get("stderr", []):
        _emit(sys.stderr, item)
    if step.get("sleep"):
        time.sleep(step["sleep"])
    sys.exit(step.get("exit", 0))


if __name__ == "__main__":
    main()
