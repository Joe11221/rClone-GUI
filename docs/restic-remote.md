# Backing up to a restic repository at another site

This guide is for keeping restic backups on another machine: a ZFS server
today, maybe a Raspberry Pi later, reached over your LAN or Tailscale. It
assumes you haven't used restic before.

- [What a restic repository is](#what-a-restic-repository-is)
- [rest-server on a ZFS machine](#rest-server-on-a-zfs-machine)
- [rest-server on a Raspberry Pi](#rest-server-on-a-raspberry-pi)
- [Moving the repository to another machine](#moving-the-repository-to-another-machine)
- [Reaching the server over Tailscale](#reaching-the-server-over-tailscale)
- [The simpler option: a folder repository](#the-simpler-option-a-folder-repository)
- [What Test connection results mean](#what-test-connection-results-mean)
- [When the remote is offline](#when-the-remote-is-offline)
- [If a check finds errors](#if-a-check-finds-errors)

## What a restic repository is

A restic repository is a folder of encrypted, deduplicated data. Each backup
adds a **snapshot**: the state of your folders at that moment. Files that
didn't change since the last snapshot aren't stored again, so keeping many
snapshots costs little. You can browse or restore any snapshot the repository
still holds.

The repository can be a folder on the same machine, a folder served by
[rest-server](https://github.com/restic/rest-server) on another machine, or a
cloud remote through rclone. The app calls these **Folder on this machine**,
**Restic REST server**, **rclone remote** and **Custom location** (any other
restic location string, such as S3 or B2, with its environment variables).

> [!WARNING]
> **The repository password can't be reset or recovered.** restic encrypts
> everything with it. If you lose it, nobody can read those backups, including
> you.
>
> - When you create a repository, the app shows the password and asks you to
>   confirm you've saved it somewhere other than the app. Do that: a password
>   manager, or paper in a drawer.
> - The app stores the password encrypted, with the key in a separate file
>   (`restic.key`, next to the database). A copy of the database alone doesn't
>   reveal it. Anyone with the whole data folder can still read it, and losing
>   `restic.key` makes the saved passwords unreadable, so back up both or
>   neither.
> - **Show password** on the repository page reveals it again after you
>   confirm.
> - **Change saved password** only changes what the app stores, for when you
>   changed the repository's password elsewhere (for example with
>   `restic key passwd`). The app checks that the new password opens the
>   repository before it saves it. It never changes the repository's own
>   password.

A REST server also has its own login (a username and a server password). That
is separate from the repository password: the server login lets you in the
door, the repository password decrypts the data.

The app never creates a repository on its own. Only **Create repository** on
the add form runs `restic init`, and only after it checked that nothing is at
that location yet. If a server is offline or a mount drops, the app reports
"No repository here" instead of starting a fresh, empty repository.

## rest-server on a ZFS machine

[rest-server](https://github.com/restic/rest-server) is restic's own small
HTTP server for repositories. It runs well in Docker.

### 1. Make a dataset

```bash
zfs create tank/restic
```

Use your own pool and dataset names. The examples below use `/tank/restic`.

### 2. Start rest-server

Save this as `docker-compose.yml` in a folder of its own on the ZFS machine:

```yaml
services:
  rest-server:
    image: restic/rest-server   # pin a release tag once it works for you
    container_name: rest_server
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - /tank/restic:/data
    environment:
      # Each user can only reach repositories under /<username>/.
      - OPTIONS=--private-repos
```

```bash
docker compose up -d
```

The image keeps repositories and its user list (`/data/.htpasswd`) in the
`/data` volume, so everything lives on the dataset. Login is on by default.

Port 8000 is now open to your whole LAN. If you only reach the server over
Tailscale, publish it on the machine's tailnet address instead
(`"100.x.y.z:8000:8000"`); Docker then can't start the container until
Tailscale is up on that machine.

### 3. Add a user

```bash
docker exec -it rest_server create_user home
```

It asks for a password. This is the **server password**. Use one user per
machine you back up, or one for everything; with `--private-repos` each user
can only reach repositories under its own name. `delete_user` removes one.

### 4. Add the repository in the app

In rClone GUI, open **Settings → Backup Repositories → Add repository**:

1. Choose **Restic REST server**.
2. **Server address:** `http://<server>:8000/home/`. The first part of the
   path must be the username. You can put several repositories under one user,
   for example `http://<server>:8000/home/laptop/` and
   `http://<server>:8000/home/photos/`.
3. **Username** and **Server password:** the rest-server login from step 3.
   Don't put them in the address; the app refuses that.
4. Choose **New repository**, click **Generate** (or type a password), save the
   password somewhere else, and tick the box that says you did.
5. Click **Test connection**. For a new repository it should say "No repository
   here yet". Then click **Create repository**.

Then create a job, choose **restic backup**, and pick this repository.

Plain `http://` is fine on your LAN or tailnet: restic encrypts everything
before it leaves your machine, and Tailscale encrypts the connection again.
Over the open internet, put rest-server behind https.

### Append-only mode (optional)

With `--append-only`, rest-server accepts new backups but refuses to delete or
change existing data. If ransomware or an attacker takes over the machine
running rClone GUI, they can't wipe the backups through the server.

```yaml
    environment:
      - OPTIONS=--private-repos --append-only
```

The trade-off is that the app can no longer remove old snapshots or prune.
Tick **Append-only server** on the repository in the app. It then:

- skips removing old snapshots after each backup, and says so in the
  repository's maintenance history;
- doesn't schedule prune, and refuses **Run prune now**;
- still runs checks.

Without the tick, the app tries anyway and reports "The server refused to
delete data".

Old snapshots then have to be removed on the server, directly against the
folder, not through the append-only rest-server. Install restic on the ZFS
machine (your distribution's package, or the `restic/restic` image) and run
something like this on a schedule, for example a weekly cron job:

```bash
export RESTIC_REPOSITORY=/tank/restic/home
export RESTIC_PASSWORD_FILE=/root/restic-home.pass   # the repository password
restic forget --tag rcgui --group-by tags \
  --keep-daily 7 --keep-weekly 4 --keep-monthly 12 --prune
```

Every snapshot the app makes carries the tag `rcgui` plus a tag of its own job
(`rcgui-` and some letters), so `--tag rcgui --group-by tags` applies the
policy to each job's snapshots separately and leaves snapshots the app didn't
make alone. The app's default retention is the one shown above. Run it as the
same user that owns the repository files.

### ZFS snapshots as a second layer

Snapshot the dataset as well. A ZFS snapshot is a read-only copy of the whole
repository that neither restic nor rest-server can change, so it covers you
against a mistake, a bad prune or a compromised client:

```bash
zfs snapshot tank/restic@2026-12-07
```

A tool such as sanoid can take and expire these on a schedule. Time them
between backups and prunes if you can, so each one holds a repository at rest.

## rest-server on a Raspberry Pi

The same compose file works on a Pi. The `restic/rest-server` image on Docker
Hub is published for arm64 and 32-bit arm as well as amd64, so Docker pulls the
right one.

- Use a 64-bit Raspberry Pi OS and install Docker with its Compose plugin.
- Keep the repository on a USB disk (or SSD), not the SD card. Mount it, for
  example at `/srv/restic`, and point the volume there:
  `- /srv/restic:/data`.
- Create the users with `create_user` as above, or bring the existing
  `.htpasswd` along when you move a repository (next section).

## Moving the repository to another machine

A repository is just a folder, so moving it from the ZFS machine to the Pi is a
copy. The app recognises it by its repository ID, not its address.

1. **Stop backups to it.** In Docker, turn off the schedules of the jobs that
   use this repository on the **Schedules** page. In the Windows app, choose
   **Pause schedules** in the tray menu. Wait until nothing is running on the
   **Running** page and the repository page shows no maintenance in progress.
2. **Stop rest-server** on the ZFS machine (`docker compose stop`), so nothing
   writes to the folder while you copy it.
3. **Copy the folder**, including `.htpasswd`:

   ```bash
   rsync -a --info=progress2 /tank/restic/ pi:/srv/restic/
   ```

   If the Pi also runs ZFS, you can send a snapshot instead:

   ```bash
   zfs snapshot tank/restic@move
   zfs send tank/restic@move | ssh pi zfs recv <pool>/restic
   ```

4. **Start rest-server on the Pi** with the compose file above.
5. **Change the location in the app.** Open the repository's page, change
   **Server address** under **Edit** (keep the same path, such as `/home/`),
   and click **Save changes**. The app opens the new address before it saves,
   and compares the repository ID with the one it saved. If they differ, it
   warns you that this is a different repository and won't save until you tick
   **Use this repository**; for a move, they should match. **Test connection**
   then says "Connected".
6. **Turn the schedules back on** (or untick **Pause schedules**), and run one
   backup by hand to check.

Keep the old copy until a backup and a check on the new machine have
succeeded. restic's local cache is keyed by repository ID, so it stays valid
after the move.

## Reaching the server over Tailscale

The app has no Tailscale settings. It needs only a network path to the
server's address; how you provide that depends on how you run it.

### Windows app

Install the Tailscale client on the PC and sign in. Nothing else: the app uses
the PC's network, including MagicDNS names such as `http://pi:8000/home/`.

### Docker, with the host already on the tailnet

If the machine running Docker runs Tailscale, the container reaches tailnet
addresses through the host. Use the server's `100.x.y.z` address in the
repository's **Server address** and it works.

MagicDNS names (`pi`, `pi.your-tailnet.ts.net`) need one more change. The
project's `docker-compose.yml` sets fixed DNS servers for the container:

```yaml
    dns:
      - 1.1.1.1
      - 192.168.10.1
```

Put Tailscale's resolver first:

```yaml
    dns:
      - 100.100.100.100
      - 1.1.1.1
```

`100.100.100.100` answers tailnet names and forwards everything else, so cloud
remotes keep working. Then `docker compose up -d` to apply it.

### Docker, with a Tailscale sidecar

If the host isn't on the tailnet, or you want the app to be its own tailnet
device, run Tailscale in a second container and let rClone GUI share its
network. A sketch, added to the project's `docker-compose.yml`:

```yaml
services:
  tailscale:
    image: tailscale/tailscale
    hostname: rclone-gui
    environment:
      - TS_AUTHKEY=tskey-auth-...        # from the Tailscale admin console
      - TS_STATE_DIR=/var/lib/tailscale
      - TS_HOSTNAME=rclone-gui
      - TS_USERSPACE=false
      - TS_ACCEPT_DNS=true
    volumes:
      - ./tailscale-state:/var/lib/tailscale
    devices:
      - /dev/net/tun:/dev/net/tun
    cap_add:
      - NET_ADMIN
    ports:
      - "${BIND_ADDRESS:-127.0.0.1}:${PORT:-8080}:8080"
    restart: unless-stopped

  rclone-gui:
    # ...as before, but:
    network_mode: service:tailscale
    depends_on:
      - tailscale
    # and remove its own `ports:` and `dns:` sections
```

Points that matter:

- `TS_STATE_DIR` must be on a volume, or the container joins as a new device
  every time it restarts.
- Kernel networking (`TS_USERSPACE=false`, `/dev/net/tun`, `NET_ADMIN`) lets
  rClone GUI connect to tailnet addresses directly. Tailscale's image defaults
  to userspace networking, where other programs can only reach the tailnet
  through a proxy it offers, so restic wouldn't connect.
- A container in `network_mode: service:...` can't have its own `ports:` or
  `dns:`. Publish the web port on the `tailscale` service instead, as above.
- `TS_ACCEPT_DNS=true` lets the sidecar use MagicDNS. If names still don't
  resolve, use the server's `100.x.y.z` address.

See [Tailscale's Docker docs](https://tailscale.com/kb/1282/docker) and its
[configuration parameters](https://tailscale.com/docs/features/containers/docker/docker-params)
for the details.

## The simpler option: a folder repository

If the ZFS pool is on the same machine as Docker, you don't need rest-server.
Point a repository at a folder on the dataset:

1. In `.env`, set `RESTIC_REPOS_PATH=/tank/restic`.
2. In `docker-compose.yml`, uncomment
   `- ${RESTIC_REPOS_PATH}:/repos:rw`.
3. `docker compose up -d`.
4. Add a repository, choose **Folder on this machine**, and enter
   `/repos/<name>`, for example `/repos/home`.

The separate `/repos` mount keeps repositories out of `/mnt`, where your data
is. That matters: a job that backs up `/mnt` would otherwise back up its own
repository.

The app checks for both problems before every backup and **holds** the run,
the same way it holds a risky rclone sync:

- **A source folder is missing, unreadable or empty.** A dropped NFS or SMB
  mount often leaves an empty folder behind. A backup of it would look like a
  success, and retention would then count that empty snapshot and remove good
  ones. The app holds the whole run, even if only one of several folders is
  affected. A folder that doesn't answer within 30 seconds counts as
  unreachable.
- **The repository folder is inside a source folder, or the other way round.**
  The backup would include its own repository and grow with every run.

A held run says why. **Run anyway** starts it once without these checks. Dry
runs skip them.

## What Test connection results mean

**Test connection** opens the repository (`restic cat config`) with the
details in the form, and gives up after 30 seconds.

| Result | What it means | What to do |
|--------|---------------|------------|
| Connected | The repository opened with this password. | Nothing. |
| Connected, but this is a different repository from the one saved | Something answered at this location, but its repository ID doesn't match the one the app saved. | Check the address. If you meant to switch repositories, save the new location and tick **Use this repository**. |
| No repository here yet / This folder doesn't exist yet | (Adding a new repository.) Nothing is at this location. | Click **Create repository**. |
| There is already a repository here | (Adding a new repository.) This location already holds one. | Choose **Existing repository** and enter its password. |
| No repository at this address / in this folder | The server or folder answered, but holds no repository. For a repository that worked before: "It may be offline, or the mount dropped." | Check the path (with `--private-repos` it starts with the username), that the disk is mounted, and that rest-server points at the right folder. |
| This folder doesn't exist | The folder path isn't there. If it's a drive or network mount, it may be disconnected. | Mount it, or fix the path. |
| Wrong password | The repository is there, but the repository password doesn't open it. | Use the password the repository was created with. |
| The REST server refused the username or server password | rest-server rejected the login. This is the server login, not the repository password. | Check the user with `create_user`, and the **Username** and **Server password** fields. |
| Couldn't reach *host*: connection refused | The machine answered, but nothing listens on that port. | Start rest-server; check the port. |
| Couldn't reach *host*: the name could not be found | DNS didn't resolve the name. | Use the `100.x.y.z` address, or set up MagicDNS (see [Tailscale](#reaching-the-server-over-tailscale)). |
| Couldn't reach *host*: no answer | Nothing answered: the machine is off, asleep or not on the network. | Check the machine and Tailscale on both ends. |
| Couldn't reach *host*: the server's certificate was not accepted | An https problem. | Check the address uses the right `http://` or `https://`. |
| Repository is locked by another operation | Another restic command holds an exclusive lock, such as a prune running on the server. | Wait and try again. |
| No answer after 30 seconds | restic didn't finish opening the repository in time. | Check that the server is online and the address is right. |
| Anything else | restic's own error message. | Read it; [restic's docs](https://restic.readthedocs.io/) cover most of them. |

## When the remote is offline

- **Backups fail fast.** If the repository can't be reached while restic is
  opening it, the app stops restic as soon as the error shows, usually within
  seconds, instead of letting it retry for many minutes. The run fails with
  the reason, for example "Couldn't reach pi:8000: no answer."
- **They retry if you let them.** With **Auto-resume** on, the job retries
  after its retry delay, up to its retry limit, like an rclone job. It never
  retries "Wrong repository password" or "Repository not found", which a retry
  can't fix.
- **A drop mid-backup** doesn't fail the run at once: restic retries the
  connection on its own, and the Running page says it is retrying.
- **The repository shows its status.** Its badge in Settings turns
  **Unreachable** (or **Wrong password**) until a backup or **Test
  connection** succeeds. Maintenance on it is skipped meanwhile and tried
  again later.
- **You're told.** The job's health turns `failing`, and the notifications you
  chose for failed runs go out.
- **Nothing is lost.** An interrupted backup leaves no broken snapshot, and
  the next one reuses most of the data it had already uploaded.

## If a check finds errors

Every 7 days the app runs `restic check` on each repository, and every 30 days
a check that also reads one twelfth of the stored data (a different twelfth
each time). Both intervals are set on the repository page.

If a check finds errors:

- The repository's status becomes **Check failed**, every job that backs up to
  it turns `failing`, and a "repository check failed" notification goes out.
- **Nothing is deleted from it.** Removing old snapshots and prune are paused,
  because older snapshots may be the only intact copies. Backups still run.
- The repository page lists the errors and what to do.

What to do:

1. **Run the check again** from the repository page. A drive or network
   problem during the check can cause errors that go away.
2. If it still fails, **repair the repository** with the restic command line,
   with backups to it stopped. Start with `restic repair index`, then
   `restic repair packs` and `restic repair snapshots`, as restic's
   [troubleshooting guide](https://restic.readthedocs.io/en/stable/077_troubleshooting.html)
   describes. On a REST server, run them against the folder on the server, or
   from any machine with the repository's address and passwords.
3. **Run the check again** in the app. When it passes, the warning clears,
   jobs return to their normal state, and maintenance resumes. A structural
   check doesn't clear errors that a read-data check found; the read-data
   check has to pass.
