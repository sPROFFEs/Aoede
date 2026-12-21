# Install Aoede with Docker Compose

This walkthrough uses the default Cloudflare Tunnel configuration on a fresh Linux host. For a LAN, VPN or direct HTTPS server, follow [Deployment](DEPLOYMENT.md) instead. For an existing installation, use [Updates](ADMINISTRATION.md#updates-from-the-ui).

## Requirements

- Linux with Git, Docker Engine, the Docker Compose plugin and access to `sudo`.
- A domain and a Cloudflare Tunnel configured for your hostname. The web service is **nginx** on port **80** inside the Compose network.
- Recommended starting point of 2 CPU cores, 4 GB RAM and SSD storage sized for your music and backups.

## Run setup

```bash
git clone https://github.com/sPROFFEs/Aoede.git
cd Aoede/Aoede
bash setup.sh
```

The outer folder is the repository. The inner folder contains the Compose stack. Setup prepares `/opt/saas-data`, creates a runtime configuration on first use and pauses before starting containers.

## Configure the tunnel

While setup waits, open a second terminal and edit the file it names.

```bash
nano /opt/saas-data/config/aoede.env
```

- Check that `SECRET_KEY` contains a unique generated secret. [Generate one](CONFIGURATION.md#generating-a-strong-secret_key) if it still contains the placeholder.
- Set `DOMAIN` to your hostname without a scheme and `TUNNEL_TOKEN` to your tunnel token.
- Replace example hosts in `ALLOWED_HOSTS`, retain needed local hosts and set `CORS_ORIGINS` to your exact origin, including `https://`.
- Keep `COOKIE_SECURE=true` for HTTPS.

Save, return to setup and press Enter. Setup uses the runtime file directly and links `.env` to it when the local path is absent. If the runtime file already exists, setup skips this pause. Keep the original secret and a private copy of the configuration. The default stack publishes nginx on host port 80. Restrict inbound access at the host or network boundary if you want all traffic to go through the tunnel.

## First sign-in

Choose to create an administrator when prompted. If you skipped it, [create one manually](ADMINISTRATION.md#create-an-admin-manually). Open your configured URL, sign in and visit **System Monitor → Overview**. If the URL does not respond, check the services from the inner folder.

```bash
docker compose ps
docker compose logs --tail=80 concierge tunnel
```

[Import your music](IMPORTING-MUSIC.md) from a backed-up folder. The host importer moves the files. External metadata providers are optional and can be set up under [Integrations](CONFIGURATION.md#provider-settings).

[Client downloads](../README.md#listen-on-your-devices) · [Troubleshooting](TROUBLESHOOTING.md) · [Backups](BACKUP-RESTORE.md)
