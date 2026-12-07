# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Self-hosters who run rclone and restic backups of their own data: homelab owners deploying with Docker on a home server, and desktop users running the Windows tray app on a PC (the same web UI shown in the app's own window). They check in occasionally and mostly want to know whether each backup ran on time and succeeded. The project is also published as open source for other self-hosters.

## Product Purpose

A standalone Flask GUI for creating, scheduling, running and monitoring rclone sync/copy/move jobs and restic backup jobs without editing command lines or cron files. Success: anything rclone can do for a sync, copy or move is controllable from the job form; restic backups (versioned, encrypted snapshots in a repository, often on another machine) are safe by default for someone new to restic; and the user is told when any backup is late or failed, in one place.

## Positioning

- Full rclone control in the job form (excludes, extra flags, per-job bandwidth rules, comparison method, `--order-by` composition including size + mixed), with sensible defaults so simple jobs stay simple.
- Backup health: checks that each backup runs on time and succeeds, with notifications and a heartbeat when one doesn't.
- Dashboard and failure list stay readable with thousands of files in a run.
- restic backups sit inside the same "did my backups run?" answer as rclone jobs, not next to it, with restic's sharp edges guarded: the unrecoverable repository password, empty-source snapshots, retention scoped to each job's own tag, no automatic repository creation, and deletions paused after a failed check.

## Operating Context

Jobs have source/destination (local paths or remotes), cron schedules interpreted in the configured `TIMEZONE`, live SSE-driven progress, per-file failures, and run history. All rclone operations go through the rclone RC HTTP API; the app never shells out to rclone. restic has no API, so it runs as a child process per command (the one documented exception), with secrets passed only through its environment. Restic repositories may be a local folder, a rest-server on another machine (often over Tailscale), an rclone remote, or any restic location; the app itself has no Tailscale code. Docker deployment binds to `127.0.0.1` by default; login is on by default (first visit sets a password). Runs on a single gunicorn worker.

## Capabilities and Constraints

Dashboard, Jobs, Running, Schedules, History, Settings (including Backup Repositories); directory browser modal over local paths and remotes; auto-resume of interrupted runs; run statuses running/completed/failed/stopped/interrupted/held/skipped. Restic: repositories (add, test connection, create, show and change saved password, maintenance status), backup jobs, retention (forget after each backup) and scheduled prune/check, snapshot browsing, restore to a new folder or the original location (previewed before any file is replaced; original location defaults to replacing files that differ from the backup), a restores list with a page per restore, and file or folder (zip) download. restic 0.20.0 or newer is required; Docker and the Windows app bundle it. The Windows app has no VSS, so locked files become warnings rather than failures. Bootstrap 5 and Bootstrap Icons are vendored; no external CDN. The app already offers six user-selectable themes (Graphite, Liquid Glass, Keycaps, Terminal, Synthwave, Brutalist), each in light, dark and system modes. Screenshots in `docs/screenshots` use demo data.

## Brand Commitments

Name: "rClone GUI". Icon: `app/static/favicon.svg`. Not the upstream rclone web GUI.

## Evidence on Hand

Demo screenshots (dashboard, running, job form, schedules, history) in `docs/screenshots`. No testimonials, user counts or benchmarks exist; do not fabricate them.

## Product Principles

1. Functionality first: expose rclone's real options rather than hiding them.
2. Answer "did my backup run?" before anything else.
3. Stay legible at scale: thousands of files, many jobs.
4. Safe by default: login on, localhost binding, explicit opt-outs.

## Accessibility & Inclusion

No product-specific standard established.
