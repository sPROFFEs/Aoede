# Deploy Aoede on a home server

| Mode | Address | Requirements |
|---|---|---|
| [Cloudflare Tunnel](#cloudflare-tunnel) | Public HTTPS | Cloudflare hostname and tunnel token |
| [Internal HTTP](#internal-http) | Private network | Trusted LAN or VPN |
| [Direct HTTPS](#direct-https) | Public HTTPS | DNS, ports 80 and 443, Let's Encrypt |

## Cloudflare Tunnel

The repository defaults to this mode. Follow [Installation](INSTALLATION.md) and route the tunnel hostname to `http://nginx:80`. No inbound port forwarding is required.

## Prepare a fresh alternative deployment

For internal or direct HTTPS, use the [deployment templates](../Aoede/deployment-templates/README.md). Start from a **new checkout**. Run the commands for only one mode. The examples use the default data root. For a running installation, see [Changing modes](#changing-modes).

```bash
git clone https://github.com/sPROFFEs/Aoede.git
cd Aoede/Aoede
sudo mkdir -p /opt/saas-data/config
```

Choose the template with `mode=internal` or `mode=domain` in the same shell.

```bash
mode=internal  # change to domain for direct HTTPS
cp "deployment-templates/$mode/docker-compose.yaml" docker-compose.yaml
if [ "$mode" = domain ]; then cp deployment-templates/domain/nginx.conf nginx.conf; fi
config=/opt/saas-data/config/aoede.env
sudo test -e "$config" || sudo install -m 600 -o "$(id -u)" -g "$(id -g)" "deployment-templates/$mode/.env.example" "$config"
ln -s "$config" .env
nano "$config"
```

Set a unique [secret key](CONFIGURATION.md#generating-a-strong-secret_key) on first install. Set `DOMAIN`, `ALLOWED_HOSTS` and `CORS_ORIGINS` to match the server address. The setup script uses the prepared runtime file. Check your settings before running it.

## Internal HTTP

Complete the preparation above with `mode=internal`. Set `COOKIE_SECURE=false` for plain HTTP. Use a private hostname or IP address and include the actual HTTP origin. Run `bash setup.sh`, create an admin and open `http://<host-ip>/`. Keep this endpoint private. HTTP sends traffic unencrypted, and some browser features require a secure origin.

## Direct HTTPS

Prepare with `mode=domain`. Point the DNS record to your public IP, forward TCP ports 80 and 443, set `COOKIE_SECURE=true` and use the exact DNS hostname for `DOMAIN`. Keep port 80 free for the first certificate. Replace the sample email and domain below before running the commands.

```bash
docker run --rm -p 80:80 \
  -v aoede_certbot_etc:/etc/letsencrypt \
  -v aoede_certbot_www:/var/www/certbot \
  certbot/certbot certonly --standalone --non-interactive --agree-tos \
  --email you@example.com -d music.example.com
bash setup.sh
```

Create your administrator and open the HTTPS address. The Certbot container checks for renewal every 12 hours. Reload nginx after renewal. For example, schedule this daily on the host using the absolute directory containing `docker-compose.yaml`.

```cron
0 4 * * * cd /path/to/repo/Aoede && /usr/bin/docker compose exec -T nginx nginx -s reload
```

## Changing modes

1. [Back up the server](BACKUP-RESTORE.md), including the working Compose, nginx and runtime environment files. Keep the existing `SECRET_KEY`.
2. Stop the old stack with `docker compose down`. Select the new template and adjust your existing environment. When leaving direct HTTPS, restore the default nginx configuration from your matching checkout. For Tunnel, also restore the default Compose file.
3. Check DNS, TLS and cookie settings, then run `docker compose config --quiet` and `docker compose up -d --build`. Verify sign-in, library access and playback.

**Updates can overwrite tracked Compose and nginx files.** Keep customizations outside the checkout and review the [manual update procedure](ADMINISTRATION.md#cli-update) before upgrading a non-default deployment.
