<p align="center"><img src="Aoede/assets/icon.png" width="88" alt="Aoede"></p>

# Aoede · Self-hosted music streaming with Navidrome

Run a multi-user music server on Linux with Docker Compose. Stream your collection to the web, Android, iPhone or desktop. Aoede stores songs in one shared library and gives each listener their own favorites, playlists, listening history and Navidrome instance.

[Install with Docker Compose](#install-with-docker-compose) · [Download an app](#listen-on-your-devices) · [Screenshot gallery](docs/SCREENSHOTS.md) · [Documentation](docs/README.md)

[![Latest release](https://img.shields.io/github/v/release/sPROFFEs/Aoede?label=Release)](https://github.com/sPROFFEs/Aoede/releases/latest)
[![Quality checks](https://github.com/sPROFFEs/Aoede/actions/workflows/quality.yml/badge.svg)](https://github.com/sPROFFEs/Aoede/actions/workflows/quality.yml)
[![Personal use only](https://img.shields.io/badge/license-Personal%20Use%20Only-555555)](LICENSE)

[![Aoede web player in Vice with an active playlist, shared library sidebar and compact vinyl player](docs/images/screenshots/desktop-vice-active-playlist.webp)](docs/SCREENSHOTS.md)

## One library, different ways to listen

- **Bring your music.** [Import local files](docs/IMPORTING-MUSIC.md) or preview supported Spotify and YouTube collections. Organize tracks into albums, collaborative playlists and smart playlists.
- **Find your next song.** Explore personal mixes, artist pages, recommendations and live radio. Follow synchronized lyrics while you listen.
- **Switch devices.** Use [Aoede Connect](docs/USER-GUIDE.md#aoede-connect) to control another player on your account or pick up the current library track. Save playlists for [offline listening](docs/USER-GUIDE.md#offline-listening).
- **Listen together.** Host a [Party Room](docs/PARTY-ROOMS.md) with a synchronized queue. Optional [federation](docs/ADMINISTRATION.md#federation-beta) extends public profiles, collections and rooms to other Aoede servers.
- **Revisit your year.** [Aoede Wrapped](docs/WRAPPED-CAMPAIGN.md) turns listening history into an animated story, a Top Songs playlist and shareable artwork.

| Discover | Follow the lyrics | Listen together | Wrapped |
|:---:|:---:|:---:|:---:|
| ![Cyberpunk discovery on mobile web](docs/images/screenshots/mobile-cyberpunk-discovery.webp) | ![Synchronized lyrics in the native Android player](docs/images/screenshots/android-classic-lyrics.webp) | ![Shared Party Room queue on Android](docs/images/screenshots/android-vice-party-room.png) | ![Aoede Wrapped annual top artists and tracks](docs/images/screenshots/wrapped-10.webp) |

Choose **Classic**, **Glass**, **Vitrine**, **Vice** or **Cyberpunk** in Appearance. Your theme follows your account. [Compare all five themes](docs/THEMES.md) or [browse the full gallery](docs/SCREENSHOTS.md). Screenshots use demonstration data.

## Listen on your devices

Already have an account? Open your Aoede server in a browser or enter its root address in an app, for example `https://music.example.com`.

| Platform | Get started |
|---|---|
| Web and installed PWA | [Browser guide](docs/USER-GUIDE.md#mobile-listening) · Responsive interface for desktop and mobile |
| Android | [Download the native APK](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-android.apk) · [Widgets, Dynamic Island and offline music](docs/ANDROID.md) |
| iPhone and iPad | [Web app or iOS wrapper](docs/IOS.md) · [IPA for signing and sideloading](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-ios.ipa) |
| Windows, macOS and Linux | [Desktop downloads and installers](docs/DESKTOP.md) · The server interface in its own window |
| Subsonic apps | [Connect to Navidrome](docs/SUBSONIC.md) with your personal server path |

[All release files](https://github.com/sPROFFEs/Aoede/releases/latest) include [Android source](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-android-source.zip) and Android compatibility builds. Server and client versions are independent.

## Install with Docker Compose

Start with Linux, Docker Engine and the Compose plugin. Plan for at least 2 CPU cores, 4 GB of RAM and space for your music. The default setup uses **Cloudflare Tunnel**. For a private LAN, VPN or direct HTTPS deployment, [choose a deployment mode first](docs/DEPLOYMENT.md).

```bash
git clone https://github.com/sPROFFEs/Aoede.git
cd Aoede/Aoede
bash setup.sh
```

On a fresh install, setup pauses to let you edit `/opt/saas-data/config/aoede.env` in another terminal. Check the generated `SECRET_KEY`, set `DOMAIN` and `TUNNEL_TOKEN`, and update the [allowed hosts and origins](docs/CONFIGURATION.md) for your address. Return to setup, press Enter and create your first administrator when prompted.

Open your configured address and sign in. **Back up your music before importing.** The bulk importer moves files out of the source directory.

[Installation walkthrough](docs/INSTALLATION.md) · [Import music](docs/IMPORTING-MUSIC.md) · [Troubleshooting](docs/TROUBLESHOOTING.md)

## Manage your server

Use **User Admin** to manage listeners and review duplicates, **Download Manager** to inspect jobs and provider sessions, and **System Monitor** to diagnose slow requests, schedule backups and apply updates.

| Library maintenance | Server diagnostics |
|---|---|
| [![Review possible duplicates before deleting files](docs/images/screenshots/desktop-glass-duplicates.webp)](docs/ADMINISTRATION.md#library-management) | [![Aoede System Monitor with CPU, memory, HTTP latency and incident history](docs/images/screenshots/desktop-classic-diagnostics.png)](docs/ADMINISTRATION.md#system-monitor) |

[Administration](docs/ADMINISTRATION.md) · [Backup and restore](docs/BACKUP-RESTORE.md) · [Security](docs/SECURITY.md) · [All guides](docs/README.md)

## License and support

Aoede is source-available for private, personal, non-commercial use under the [Personal Use Only license](LICENSE). Only import music you have permission to use.

[Report an issue or suggest a feature](https://github.com/sPROFFEs/Aoede/issues). Include your server and client versions and remove private information from logs or screenshots.
