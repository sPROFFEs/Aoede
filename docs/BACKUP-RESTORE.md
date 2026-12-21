# Backup & Restore

A reliable Aoede backup should protect both persistent application data and the deployment secrets/configuration needed to interpret that data.

## In-app rotating backups

Use **System Monitor → Backups** to schedule or create a backup. The two slots are **current** and **previous**. The archive includes the Concierge database and, when available, the runtime environment, per-user listening databases, mix caches and Wrapped summary database.

> [!IMPORTANT]
> In-app archives **exclude the music pool**, full Navidrome data and Docker volumes. Keep a separate host backup. Treat the archives as secrets.

To recover a slot, open **System Monitor → Backups**, check the slot date and select **Restore**. This overwrites the live database and configuration. Preserve a separate copy first. After the job completes, restart the affected services and verify sign-in and library access.

## Host-level backup

1. Choose a maintenance window and ensure no downloads, imports or updates are in progress. Stop writes, including those from individual user instances, or use a consistent storage snapshot.
2. Copy the full data root (default `/opt/saas-data`), including `pool/`, `users/` and `config/aoede.env`. Keep the original `SECRET_KEY` for saved provider credentials. Back up any separate local `.env`, Compose and nginx files.
3. Include external databases and Docker volumes separately where applicable. For example, the downloader state and direct HTTPS certificates live outside the default data root.
4. Preserve file ownership and permissions. Store an encrypted copy off the server and test recovery.

## Why `.env` matters

The installer normally links `.env` to the runtime file. Copying a symlink alone does not preserve the underlying configuration.

## Restore procedure

A conservative host-level restore flow is:

1. Stop the stack.
2. Move the current data/configuration out of the way rather than deleting it immediately.
3. Extract the backup to the original paths.
4. Confirm ownership and permissions.
5. Start the stack.
6. Verify login, library visibility, provider configuration and user instances.

Example:

```bash
cd /path/to/repo/Aoede
docker compose down

# Restore the data root, runtime configuration and any external volumes here

docker compose up -d
```

## Permissions

Verify restored owners and modes against the original backup. Different services use different accounts. Check that the library, user data and staging paths are accessible to their respective services.

## Recommended policy

- Keep more than one host-level backup generation.
- Store at least one copy away from the Aoede host.
- Test a restore before you need it.
- Back up before upgrades, deployment-mode changes or large imports.
- Do not store unencrypted backups in public cloud buckets or shared folders.

## Related guides

- [Administration](ADMINISTRATION.md)
- [Security](SECURITY.md)
- [Importing Music](IMPORTING-MUSIC.md)
