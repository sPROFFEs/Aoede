"""Bounded cleanup for Aoede-owned download residue."""

from __future__ import annotations

import os
import re
import shutil
import stat
import threading
import time
from pathlib import Path

MIN_FREE_BYTES = 1024**3


def pool_reserve(total):
    """Keep 10% for updates and other writes, bounded on small and large volumes."""
    return max(MIN_FREE_BYTES, min(total // 10, 16 * 1024**3))


def require_free_space(path, reserve=MIN_FREE_BYTES):
    free = shutil.disk_usage(path).free
    if free < reserve:
        raise OSError(
            f"Low disk space ({free / 1024**3:.2f} GiB free). Free at least {reserve / 1024**3:.1f} GiB before retrying."
        )


TRASH_EXTENSIONS = {".part", ".ytdl", ".tmp", ".cache"}
DEFAULT_MINIMUM_AGE_SECONDS = 24 * 60 * 60


_cleanup_lock = threading.Lock()
COVER_CACHE_LIMIT = 512 * 1024**2


def _regular(path):
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            return info
    except OSError:
        pass
    return None


def _cover_candidates(roots, cutoff):
    # Only reproducible image derivatives. Uploaded artwork lives elsewhere.
    entries = []
    total = 0
    for root, pattern in roots:
        if not root.is_dir() or root.resolve() != root.absolute():
            continue
        for path in root.iterdir():
            if not (info := _regular(path)):
                continue
            if path.name.startswith("tmp") and path.suffix == ".tmp" and info.st_mtime <= cutoff:
                yield path, info
            elif re.fullmatch(pattern, path.name):
                total += info.st_size
                if info.st_mtime <= cutoff:
                    entries.append((max(info.st_atime, info.st_mtime), path, info))
    if total > COVER_CACHE_LIMIT:
        for _, path, info in sorted(entries):
            yield path, info
            total -= info.st_size
            if total <= COVER_CACHE_LIMIT:
                break


def purge_stale_storage(
    *,
    staging_roots: tuple[Path, ...],
    users_root: Path,
    protected_usernames: set[str] | None = None,
    protected_staging_names: set[str] | None = None,
    minimum_age_seconds: int = DEFAULT_MINIMUM_AGE_SECONDS,
    now_timestamp: float | None = None,
    dry_run: bool = False,
    cover_roots=(),
) -> dict[str, int]:
    """Preview and cleanup share eligibility checks. Never follow links or remove a live job directory."""
    cutoff = (now_timestamp if now_timestamp is not None else time.time()) - max(60, minimum_age_seconds)
    protected = protected_staging_names or set()
    result = dict(bytes_freed=0, files_removed=0, directories_removed=0, eligible_bytes=0, errors=0)

    def remove(path, info):
        result["eligible_bytes"] += info.st_size
        if dry_run:
            return
        try:
            if path.lstat() != info:
                return
            path.unlink()
            result["bytes_freed"] += info.st_size
            result["files_removed"] += 1
        except OSError:
            result["errors"] += 1

    def scan(root, *, staging):
        if not root.is_dir() or root.resolve() != root.absolute():
            return
        for current, dirs, files in os.walk(root, topdown=False, followlinks=False):
            folder = Path(current)
            in_cache = ".spotdl-cache" in folder.relative_to(root).parts
            for name in files:
                path = folder / name
                if not staging and not in_cache and path.suffix.lower() not in TRASH_EXTENSIONS:
                    continue
                info = _regular(path)
                if info and info.st_mtime <= cutoff:
                    remove(path, info)
            if dry_run or not (staging or in_cache):
                continue
            try:
                if folder.stat().st_mtime <= cutoff or files or dirs:
                    folder.rmdir()
                    result["directories_removed"] += 1
            except OSError:
                pass  # Still contains fresh or protected entries.

    for staging_root in staging_roots:
        if not staging_root.is_dir() or staging_root.resolve() != staging_root.absolute():
            continue
        for job in staging_root.iterdir():
            match = re.fullmatch(r"aoede-(\d+)-[a-zA-Z0-9_-]+", job.name)
            if job.name in protected or (match and match[1] in protected):
                continue
            scan(job, staging=True)

    if not users_root.is_symlink() and users_root.is_dir():
        for user in users_root.iterdir():
            if user.is_symlink() or not user.is_dir() or user.name in (protected_usernames or ()):
                continue
            scan(user / "music", staging=False)

    for path, info in _cover_candidates(cover_roots, cutoff):
        remove(path, info)
    return result


def maintain_storage(*, dry_run=False):
    import database
    from aoede_config import settings
    from cover_cache import COVER_CACHE_DIR

    with _cleanup_lock:
        with database.SessionLocal() as db:
            active = (
                db.query(database.DownloadJob.id, database.User.username)
                .outerjoin(database.User, database.User.id == database.DownloadJob.user_id)
                .filter(database.DownloadJob.status.in_(("pending", "processing", "downloading")))
                .all()
            )
        users = {name for _, name in active if name}
        jobs = {str(job_id) for job_id, _ in active}
        result = purge_stale_storage(
            staging_roots=(Path(settings.DOWNLOADER_STAGING_ROOT) / "jobs", Path("/saas-data/download-work")),
            users_root=Path(settings.MUSIC_ROOT),
            protected_usernames=users,
            protected_staging_names=jobs,
            dry_run=dry_run,
            cover_roots=((COVER_CACHE_DIR, r"[0-9]+\.jpg"), (Path("/saas-data/cache/covers"), r"[a-f0-9]{32}\.jpg")),
        )
        result.update(protected_active_users=len(users), protected_active_jobs=len(jobs))
        return result
