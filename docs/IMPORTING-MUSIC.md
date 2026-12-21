# Importing Music

Aoede can import online albums/playlists through the web app, or move an existing host music collection into the shared pool with the command-line importer.

## Import an online album or playlist

1. Open **Search** and enable **Albums / Playlists** to search Spotify and YouTube collections. This mode is off by default and replaces ordinary song searches while enabled. Alternatively, in **Downloads**, enable **Album / playlist URL**, paste a Spotify album/playlist, YouTube playlist, or YouTube Music album URL, and select **Preview collection**. Recognized collection URLs also open the preview when the toggle is off.
2. Select a result to preview its ordered songs, unavailable entries, name, and collection type.
3. Choose **Album** or **Playlist**, optionally change the name, and select **Import**.

Aoede creates a private collection under your account, preserving track order and intentional repeats. Matching audio is reused from the shared pool. The collection's name and type do not change the original tags.

- Import up to **500 entries**, subject to the per-user limit of **500 active downloads**. Unavailable entries are skipped. Monitor each collection separately in **Downloads**.
- Retry failed songs before reordering to keep their original positions. Songs retried after a manual reorder may be appended.
- A public link can still return only the title, cover or a partial track list. Check the preview and make sure the complete collection is available to the server. YouTube collections must be visible without signing in. Check provider settings for credential or rate-limit errors.

![Preview an album or playlist before importing tracks](images/screenshots/desktop-glass-import.webp)

## Import local files

> [!WARNING]
> The shell importer **moves audio files** to `import_stage` and removes empty directories before it calls the database importer. Even `--dry-run` performs this staging step. Back up the originals and test with a separate copy of a small folder.

Start the server and run this from the **repository root**, one level above the Compose directory.

```bash
bash import_music.sh /path/to/copy-of-music
```

The script uses `sudo` for staging and runs the importer in Concierge. It defaults to `/opt/saas-data`. If you customized the mount, export the matching `HOST_DATA_ROOT` in the shell first. Check disk space and inspect any previous staging files before retrying an interrupted run.

| Option | Effect |
|---|---|
| `--enrich` | Look up missing covers and metadata using [configured providers](CONFIGURATION.md#provider-settings). |
| `--workers N` | Set the number of concurrent enrichment workers. |
| `--verbose` | Show per-track details. |
| `--dry-run` | Preview database import **after** the files have moved. |

Local imports populate the shared pool. They do not create a personal playlist. Search for a few tracks in the library before importing the next folder.

[Backup and restore](BACKUP-RESTORE.md) · [Troubleshooting](TROUBLESHOOTING.md)
