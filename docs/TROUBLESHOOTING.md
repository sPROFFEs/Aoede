# Troubleshooting

Start in **System Monitor → Overview → Check connectivity**. Open **Diagnostics** for [request timing, incidents and peer health](ADMINISTRATION.md#system-monitor). Note the time and failing action. For host checks, run the following from the parent of the cloned repository.

```bash
cd Aoede/Aoede
docker compose ps
docker compose logs -f concierge
```

## Server takes minutes to return after a VM restart

Measure the local origin and tunnel separately. In the active deployment directory, use these read-only checks after the restart:

```bash
systemd-analyze time
systemd-analyze critical-chain docker.service
docker compose ps
docker compose logs --timestamps --since=20m concierge nginx tunnel
curl --max-time 5 -sS -o /dev/null -w 'Local HTTP %{http_code}, %{time_total}s\n' http://127.0.0.1/login
```

The local URL above assumes the default Cloudflare deployment's port 80. For a custom mapping use its local port and public Host header if required by `ALLOWED_HOSTS`. The `internal` and `domain` templates do not have a `tunnel` service; omit it from the logs command. An HTTP 200/302 on `/login` means the origin is responding; a 502 points to Nginx reaching an unavailable Concierge, and a 400 may indicate a Host restriction rather than slow startup. Never disable Host or certificate validation to diagnose startup.

Compare the `Startup schema ready`, `Startup recovery complete` and `Startup ready` timestamps in Concierge logs. If startup has not reached `Startup ready`, inspect the preceding errors before restarting services. Large libraries, interrupted operations and a first permission migration can take longer. Background scans may continue after the sign-in page is available.

If local login responds well before the public domain, inspect the tunnel's timestamped connection/retry errors and the VM's network/DNS readiness. Cloudflared normally selects QUIC automatically and can fall back to HTTP/2; change its protocol only after the logs establish a transport problem. See [Cloudflare Tunnel troubleshooting](https://developers.cloudflare.com/tunnel/troubleshooting/). Compose `depends_on` with `service_started` controls creation order, not application readiness, so service timestamps and local probes are more useful than assuming the tunnel waits for the downloader. See [Docker startup order](https://docs.docker.com/compose/how-tos/startup-order/). Logs may contain private hostnames; redact credentials and personal data before sharing them.

## Intermittent slow responses

During a slowdown, compare the local origin and the public hostname. Replace `music.example.com` with your own hostname.

```bash
format='HTTP %{http_code}, first byte %{time_starttransfer}s, total %{time_total}s, %header{server-timing}\n'
curl --max-time 10 -sS -o /dev/null -w "$format" -H 'Host: music.example.com' http://127.0.0.1/login
curl --max-time 10 -sS -o /dev/null -w "$format" https://music.example.com/login
```

Look for `Server-Timing: aoede;dur=…`, measured in milliseconds up to the application's response headers. For playback, check the affected `/api/stream/` request in the browser's Network tab. A seek should return HTTP 206 with a `Content-Range` header. The timing header covers response preparation. The browser's transfer time also includes delivery of the audio bytes. If local and public requests are both slow, compare the application timing and Concierge logs. If only public requests slow down, correlate the timestamp with the tunnel logs. Share only statuses, timing and the relevant error, without cookies or authorization headers.

## Android connection problems

Check the same server URL in a browser on the phone and verify the configured server root. For a native sign-in version warning, [check the running API](ANDROID.md#install-and-update). For an older installed web client showing **Open directly**, install the [latest APK](ANDROID.md) after updating the server. Keep the existing app data if you need to migrate offline music.

## Another player is missing

Enable [Connect](USER-GUIDE.md#aoede-connect) on both devices, sign in with the same account and keep both apps open. Leave any Party Room or Wrapped story and start a local library track. Wait a few seconds and open **Playback devices** again.

## Downloads fail

Check:

- the host has outbound internet access;
- YouTube cookies are current if the content/session requires them;
- Spotify credentials are valid when Spotify-dependent discovery/enrichment is involved;
- the Download Manager shows the expected **Automatic**, **Isolated worker only** or **Legacy Concierge only** policy;
- any required lossless-provider session is connected;
- the concierge and downloader logs contain no provider, disk or permission error.

Inspect both services while retrying one job:

```bash
docker compose logs -f concierge downloader
```

The global Downloads panel includes the selected engine, fallback and error details for a failed job. Use those details before changing provider policy.

## Downloader update fails

Check the last failed step in **System Monitor → Updates**. From the directory containing `docker-compose.yaml`, check the files in the build context.

```bash
ls -l downloader-worker/requirements.txt downloader-worker/requirements-spotdl.txt
docker compose config --quiet
docker compose ps
```

- **COPY** or **file not found** during build — verify that the checkout includes both files and that the downloader build context is `./downloader-worker`.
- **pip install** — look for the first package, network or disk error above the final exit code.
- **Health check** — check the updater’s mounted source directory and compare the reported yt-dlp version in Download Manager with the version pinned in `downloader-worker/requirements.txt`.

A successful Git pull alone cannot confirm that a new container started. Fix the failed step, apply the update again and verify the running version.

## Downloader worker is unavailable

Check its state and startup error:

```bash
docker compose ps downloader
docker compose logs --tail=200 downloader
```

After pulling a release that changes the worker image, rebuild both sides of the integration:

```bash
docker compose up -d --build downloader concierge
```

Permission errors for `/downloads`, `.worker-token` or `.auth-browser` mean the mounted data directory is not writable by the worker's configured user. Fix the host-directory ownership for your deployment and recreate the downloader container; do not make the directory world-writable.

## Provider verification fails

Open **Admin → Download Manager** and start the provider's embedded verification browser. Complete the challenge there, then select **Check verification** in the Aoede modal. The embedded browser may close or show a black screen after the challenge succeeds; this is expected while the grant returns to the worker.

If the challenge reports a network change, verification failure or Cloudflare Turnstile error:

- keep the downloader worker on one stable outbound connection for the entire flow;
- temporarily avoid a VPN or proxy that rotates or filters the worker's public IP;
- do not complete the challenge in a separate local browser;
- stop a stale verification browser before starting another one;
- check downloader logs for Chromium profile-lock or startup errors.

Verification is bound to the worker's browser and network context. A challenge completed from another machine or public IP cannot be safely transferred into the worker session.

If startup reports `pthread_create: Resource temporarily unavailable`, Chromium could not create a thread. Current Compose files use `DOWNLOADER_PIDS_LIMIT=1024` and `init: true` to reap orphaned children. The [Linux PID controller](https://docs.kernel.org/admin-guide/cgroup-v2.html#pid) counts threads against this budget; [Docker's init option](https://docs.docker.com/reference/compose-file/services/#init) reaps child processes.

After updating the source and your active Compose file, apply the worker changes with:

```bash
docker compose up -d --build --force-recreate downloader
```

A plain container restart does not apply a changed process limit or init setting. Custom deployment files must include the same downloader settings. Inspect the downloader logs for resource-exhaustion errors. Check actual PID and memory pressure before increasing the limit further:

```bash
docker stats --no-stream aoede_downloader
docker compose exec downloader sh -c 'cat /sys/fs/cgroup/pids.current /sys/fs/cgroup/pids.max /sys/fs/cgroup/pids.events'
```

The cgroup paths above apply to cgroup v2. A nonzero `max` counter in `pids.events` records attempts that hit the PID limit. If the task budget has room, inspect available memory and any host-level process limits as well. Missing D-Bus or CPU-frequency files can accompany Chromium's logs and do not alone establish the cause of a startup failure.

If the verification browser repeatedly fails to start, update both downloader and Concierge and check the worker logs. A slow host can set `AUTH_BROWSER_STARTUP_TIMEOUT=60` in its Compose environment. Recreate both services after changing it:

```bash
docker compose up -d --build downloader concierge
```

Wait for the browser to become ready before verifying. Close a failed session before trying again.

## Provider says Connected but downloads fail

Provider session lifetimes are controlled by the provider. The worker checks stored sessions every 15 minutes and attempts normal signed renewal before expiry, including while idle.

The **Connected** label refreshes when the Download Manager loads, when you select Refresh, and after a verification check. It is not continuously polled, and a provider may revoke a session before its recorded expiry. Refresh the page/status, inspect downloader logs, and reconnect the provider if the next download reports an authentication failure.

## Age-restricted YouTube content fails

Export a fresh Netscape-format `cookies.txt` from a logged-in browser session and upload it again in **Settings → YouTube authentication**.

Treat this file as a credential and never commit it.

## YouTube downloads report HTTP 403

- If the request fails before a job appears, check the response from Aoede. A full music pool or a browser/proxy access error can also return HTTP 403. The storage limit is shown in System Monitor.
- If there is a failed job, open its details in Downloads and check the error and fallback messages. Test a public video without sign-in requirements, then compare the same video from a second Aoede account on the same server. If both fail, check the installed yt-dlp version in Download Manager and the server's outbound connection to YouTube. Both accounts use the server's connection for downloads.
- If only one account or restricted videos fail, check that the YouTube account can play the video and that the uploaded file is a current Netscape-format `cookies.txt`. A successful metadata lookup or search does not guarantee that YouTube will serve the audio.

YouTube can reject media requests even with valid cookies. See the [yt-dlp YouTube extractor notes](https://github.com/yt-dlp/yt-dlp/wiki/Extractors) and the [yt-dlp list of known YouTube issues](https://github.com/yt-dlp/yt-dlp/issues/3766). Share the job details without cookies or signed media URLs when reporting a failure.

## Covers are missing

Configure Spotify and/or Last.fm in **Settings → Integrations** and check provider connectivity. Metadata priority can also affect which provider is used first.

## Permission errors under the data root

Identify the exact path in the service logs and check its owner, group and mode against the affected container. The worker, user instances and Concierge can require different permissions. Restore the affected path from a known-good configuration. Avoid applying one owner or mode recursively to the whole data root.

## Backend cannot control Docker

Verify that the Docker socket is mounted into the concierge container as expected by the active Compose file:

```text
/var/run/docker.sock
```

Also verify Docker itself is healthy on the host.

## Internal deployment login loops

Plain HTTP requires:

```dotenv
COOKIE_SECURE=false
```

A browser will reject a `Secure` session cookie over HTTP, producing an apparent login loop.

## Update notification does not appear

Check that:

- you are logged in as an admin;
- the backend can reach the configured update repository;
- `UPDATE_SOURCE_REPO_URL` / `UPDATE_SOURCE_BRANCH` are correct for your deployment;
- concierge logs do not show outbound network errors.

## TLS certificate renewed but old certificate is served

Reload nginx:

```bash
docker compose exec nginx nginx -s reload
```

For direct-domain deployments, set up the daily reload described in [Deployment](DEPLOYMENT.md).

## Certbot rate limit during setup testing

Use the Let's Encrypt staging endpoint while debugging repeated issuance attempts, then switch back to production once the flow is correct.

## Large import behaves unexpectedly

Before retrying:

```bash
bash import_music.sh --help
```

Test with a copy. [The importer moves source files even with `--dry-run`](IMPORTING-MUSIC.md#import-local-files).

## Still stuck?

Collect these before opening an issue:

```bash
docker compose ps
docker compose logs --tail=200 concierge
docker compose config --quiet
```

Remove secrets, private domain information, tokens, cookies and personal library data before sharing logs publicly.
