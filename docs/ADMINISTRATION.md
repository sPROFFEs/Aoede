# Administration

Administrative tools are exposed from the Aoede settings/monitoring areas for admin accounts.

## Admin areas

The admin navigation is divided into three main areas:

- **User Admin** — users, library maintenance, deletion requests and federation;
- **System Monitor** — runtime health, user statistics, backups, Wrapped and updates;
- **Download Manager** — downloader policy, jobs and lossless-provider sessions.

The web admin pages use your [account theme](THEMES.md). On small screens, swipe the tab row to reach more tools.

| Library maintenance | Lossless provider sessions |
|---|---|
| ![Review duplicate tracks](images/screenshots/desktop-classic-duplicates.webp) | ![Download Manager provider status](images/screenshots/desktop-vitrine-providers.webp) |

## User management

Use **User Admin** to create standard or administrator accounts, reset a user's password, or delete an account. Account deletion is destructive; create a backup first if the user's data may be needed later.

## Library management

The **Library**, **Duplicates** and **Maintenance** tabs provide separate operations:

- **Search tracks** — find an indexed track and remove it deliberately;
- **Find duplicates** — scan for likely duplicate groups for manual review; the scan does not automatically delete files;
- **Audit Library** — compare indexed records with files, report missing files, incomplete metadata, source totals and loudness-analysis coverage;
- **Remove broken entries** — delete database records whose audio file no longer exists;
- **Rescan metadata** — rebuild metadata from the current files;
- **Scan loudness** — measure tracks used by volume normalization. Large libraries can take hours.

Long-running operations appear as background jobs. Do not repeatedly start the same scan because a page refresh makes it look idle; check the current/recent jobs first.

### Review duplicates

**Exact** groups share a source ID or file hash. **Possible** groups use tags. **Similar tracks** compares pairs by title, artist and duration, including small spelling variations. Treat the score as a listening suggestion. It does not measure audio quality or identify recordings by sound.

Compare versions, file availability, format and collection usage before deleting anything. Aoede suggests keeping an available copy with more references, then the oldest entry. Deleting a pool song affects every collection and favorite that uses it. Repeated entries in a playlist are a separate case.

For a host-side bulk migration of an existing collection, use [Importing Music](IMPORTING-MUSIC.md) instead.

## Song deletion requests

Users can request removal of a shared track without receiving direct delete permission. Review these in the **Song Delete Inbox**:

- **Approve** removes the requested track;
- **Reject** leaves it in place;
- an optional admin response is shown to the requesting user.

Review the track and reason carefully: approval affects the shared pool, not just the requesting user's view.

## Download Manager

Open `Admin → Download Manager` to inspect the isolated downloader, switch between automatic, worker-only and legacy modes, and inspect SpotiFLAC lossless-provider sessions.

SpotiFLAC binds verification to the network and browser context that starts the challenge. The Download Manager can open a short-lived noVNC browser running inside the downloader worker, so verification and grant exchange use the worker's network. The session is single-admin, expires automatically, and is stopped when the administrator closes it. Aoede never asks for TIDAL, Qobuz, Deezer or Amazon credentials.

The default **Automatic** policy tries the isolated worker first and retains the Concierge downloader as a compatibility fallback. **Isolated worker only** disables that fallback; **Legacy Concierge only** bypasses the isolated worker.

On `main` since [f515c24](https://github.com/sPROFFEs/Aoede/commit/f515c24), the worker can start sessions on demand. Update the server and rebuild the downloader if you installed the original 1.4.1 release.

For Spotify downloads from any user, the isolated worker checks existing lossless sessions before launching SpotiFLAC. If none are usable, it tries the providers’ non-interactive connection flow until one succeeds. A challenge pauses automatic attempts for that provider for five minutes. Downloads continue through the existing alternatives when verification is required. No browser opens automatically. **Disconnect** also disables automatic connection for that provider until an administrator reconnects it.

To connect manually:

1. Select **Connect** for the provider.
2. Open its verification browser.
3. Complete the challenge in the embedded browser. The browser may turn black or close after successful verification.
4. Select **Check verification** in Aoede to exchange and store the signed grant.
5. Confirm that the provider status changes to **Connected**.

The worker also checks connected sessions every 15 minutes. A provider can revoke a session between checks. If a download fails, [review provider status](TROUBLESHOOTING.md#provider-says-connected-but-downloads-fail).

## Create an admin manually

If setup did not create the first admin, run this from the directory containing `docker-compose.yaml`:

```bash
read -r -p "Admin username: " AOEDE_ADMIN_USERNAME
read -r -s -p "Admin password: " AOEDE_ADMIN_PASSWORD; printf '\n'
export AOEDE_ADMIN_USERNAME AOEDE_ADMIN_PASSWORD

docker compose exec -T \
  -e AOEDE_ADMIN_USERNAME \
  -e AOEDE_ADMIN_PASSWORD \
  concierge python create_admin.py

unset AOEDE_ADMIN_USERNAME AOEDE_ADMIN_PASSWORD
```

The password is read without terminal echo and passed through the environment rather than as a visible command-line argument.

### Sign-in restrictions

The info button beside each username checks current brute-force restrictions and displays their reason and remaining minutes/seconds in a translated toast. Its Refresh action rechecks the countdown; active restrictions highlight the button. Only administrators can query this status. The existing protection is IP-based: usernames are associated with attempted sign-ins from a blocked IP, including another user attempting access from that same IP. Other IPs remain unaffected. Client IPs are not returned by the status endpoint. Restrictions expire after the existing 15-minute period and the failure counter then starts again. As before, this state is in memory in the serving process and resets on restart.

## System Monitor

**Overview → Check connectivity** tests DNS, GitHub HTTPS, the tunnel, the updater and Navidrome container counts. A successful check alone cannot confirm that a public hostname is reachable. A stopped user instance can be idle.

**Diagnostics** shows CPU, RAM, mean time to response headers, HTTP errors and request volume. One sample is added per minute for up to 24 hours. Reload to refresh. Restarting the process clears this history. Incidents group HTTP errors and requests taking at least two seconds by route and status. Client counts measure requests, not unique listeners. Federation shows the last probe latency and peer status.

![System Monitor diagnostics with example request history and a federation peer](images/screenshots/desktop-classic-diagnostics.png)

**Statistics** shows listening totals over different periods. **Jobs** shows recent operations. Use **Backups** to schedule [rotating backups](BACKUP-RESTORE.md).

### Storage and installation checks

Use **Diagnostics → Check files and measure storage** to compare running services with the installed checkout and estimate cleanup space. Library capacity is automatic. Aoede adds the space available for music to the existing library size, keeping 10% of the library filesystem free (minimum 1 GiB, maximum 16 GiB). Backups, caches and other data on this volume reduce the space available for downloads. Existing manual limits are ignored after upgrading. Aoede checks again before importing files and never deletes music to meet the reserve. This is a download safeguard, not a filesystem reservation. Temporary files and other applications can still use the margin. Separate mounts can have different amounts of free space.

Aoede checks for leftovers a minute after startup and then every six hours. **Overview → Operations** runs the same cleanup manually. It skips active jobs, removes abandoned download files after 24 hours and trims generated cover images toward 512 MiB, keeping recent files. Metadata cache maintenance reuses free SQLite pages and defers compaction on low disk. Music, user databases and backups are outside the cleanup targets.

Compose rotates each service’s Docker logs at 10 MiB and retains up to three files. Existing containers adopt this setting when recreated. An update leaves a running tunnel alone. The Docker disk figures describe the whole host and the storage cleanup button leaves Docker objects alone.

If the backend or downloader is stale, use **Updates → Repair installation** after downloads finish. It rebuilds both services from installed files and interrupts playback. It does not fetch another revision or migrate the database. Use **Apply Update** for new revisions. The updater builds affected images one at a time before restarting services. Each build and the restart get separate time limits of `COMPOSE_UPDATE_TIMEOUT_SECONDS` (default 2400, range 300–7200). Retrying a failed build reuses Docker’s cached layers.

### Expanding a VM disk

In **System Monitor → Diagnostics**, compare the library partition with its parent disk. After assigning more capacity to the virtual disk in your hypervisor, use **Expand library volume** to grow the guest partition and filesystem. Aoede adjusts library capacity automatically after the operation. **Jobs** shows the result.

The web action requires one-time enrollment on a Linux VM with systemd. Enroll a writable ext4 library volume on the last partition of a GPT disk and verify a current backup. Debian and Ubuntu need `cloud-guest-utils`, `e2fsprogs` and Python 3. Run this from the repository root in the VM.

```bash
library_uuid=$(findmnt -rn -o UUID --target /opt/saas-data/pool)
: "${library_uuid:?Library filesystem UUID could not be determined}"
sudo install -D -m 0644 Aoede/concierge/volume_growth.py /usr/local/libexec/aoede-volume-growth.py
sudo install -d -m 0755 /etc/aoede
printf 'AOEDE_VOLUME_UUID=%s\n' "$library_uuid" | sudo tee /etc/aoede/volume-growth.conf >/dev/null
sudo chown root:root /etc/aoede/volume-growth.conf
sudo chmod 0600 /etc/aoede/volume-growth.conf
sudo install -m 0644 Aoede/deployment-templates/aoede-volume-request.socket 'Aoede/deployment-templates/aoede-volume-request@.service' /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now aoede-volume-request.socket
```

The Compose deployment mounts `/run/aoede-volume-growth` read-only into Concierge. The socket accepts connections from the downloader group (GID 2000). Its service reads the enrolled UUID from the root-owned VM configuration and checks that this UUID matches the mounted filesystem before growing it. For custom library paths, set `AOEDE_VOLUME_PATH` in the same file and enroll that path's UUID. LVM and encrypted volumes require their own expansion procedure. See the guest-side results with `journalctl -u 'aoede-volume-request@*'`. The optional `aoede-volume-growth@.timer` can still be used for scheduled growth.

### Wrapped generation and stories

In **Wrapped**, enable the feature, set its visibility dates and check the selected year. Regenerate summaries if needed. Completed listening events feed the annual rankings. Finalized snapshots stay fixed. Back up before a user reset or tracking purge. [Listener guide and example story](WRAPPED-CAMPAIGN.md)

## Updates from the UI

1. [Back up the server](BACKUP-RESTORE.md). The updater follows the configured Git branch (default `main`) and can overwrite changes to tracked files. Use the CLI for customized Compose or nginx files.
2. Open **System Monitor → Updates → Check for Updates**. Review the commits, then choose **Apply Update**. The notice itself only opens the panel.
3. Wait for the build and service checks to finish. If an update fails, record the phase and the last error. [Troubleshoot a downloader rebuild](TROUBLESHOOTING.md#downloader-update-fails).
4. Confirm the revision in **Overview** and check connectivity. Client releases are separate. Update the native app through **About & updates** or the [downloads page](https://github.com/sPROFFEs/Aoede/releases/latest).

## CLI update

From the repository root, save custom files outside the checkout first. Review changes before pulling. If Git reports a conflict, stop and reconcile your deployment files.

```bash
git status --short
git pull --ff-only
cd Aoede
```

Reapply any [deployment template](DEPLOYMENT.md) changes, check the runtime environment, then recreate the stack. This interrupts active sessions.

```bash
docker compose config --quiet
docker compose up -d --build --force-recreate
docker compose ps
```

## Federation (beta)

![Manage subscriptions to other Aoede servers](images/screenshots/desktop-glass-federation.webp)

Federation lets Aoede servers discover and stream each other's music pools. Catalogue metadata is mirrored locally; audio remains on its source server. It is off until an administrator configures it. Federation also publishes active community profiles, their public collections and favorites/statistics to authorized peers, and supports invited collaborators across nodes.

To allow another server to access this one, issue a named federation token and give it securely to the remote administrator. To consume a remote catalog, add its Aoede URL and the token it issued to you, then run a sync. Connections can be disabled, resynchronized or removed, and issued tokens can be revoked.

Only federate with administrators you trust. Use HTTPS, transmit tokens through a private channel, and revoke a token when the relationship ends.

For cross-node collaboration:

1. Upgrade both nodes to **1.2.8 or newer**.
2. On node A, issue a token for B and set that peer's URL to B's public Aoede base URL. B subscribes to A using the token.
3. On B, issue a token for A with A's public URL. A subscribes to B using that token. Peer URLs must match the subscription URLs; a different hostname, protocol or base path does not identify the same node.
4. Check that both subscriptions are enabled and healthy/degraded, then invite a remote listener from the collection's **Collaborators** picker.

A one-way subscription is sufficient to browse profiles and public collections and stream their songs. Collaboration needs both directions so the collection owner can verify the invited account's node and access its music. Tokens identify nodes; remote users have identities scoped to the issuing peer and user ID. Peer administrators assert their own users' identities, so this is a trust relationship rather than shared passwords or shared admin access.

Private collections stay off public discovery. The owning node validates access to collection details, media and every edit. Revoking a peer token blocks its requests and invitations; disabling a subscription blocks its local proxies. Copies are read-only references and do not preserve access after a source becomes private or unavailable. Remote audio is played through authenticated Aoede proxies, including artwork and seek ranges; bearer tokens are never sent to clients. Navidrome exports contain local files only.

## Backups

Aoede provides rotating application backup slots and also benefits from a host-level backup of the complete data root and runtime configuration.

See [Backup & Restore](BACKUP-RESTORE.md).

## Logs

A useful first diagnostic command is:

```bash
docker compose logs -f concierge
```

For downloader/provider diagnostics:

```bash
docker compose logs -f downloader
```

For a broader service view:

```bash
docker compose ps
```

## Security note

The concierge service controls Docker to orchestrate user containers. Treat the host as privileged infrastructure and restrict administrative access accordingly.

See [Security](SECURITY.md).
