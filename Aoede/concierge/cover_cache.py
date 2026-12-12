"""
Cover Art Caching Service.
Caches extracted ID3 cover art to disk to avoid repeated extraction.
"""

from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Optional

# Cache directory
COVER_CACHE_DIR = Path("/saas-data/cover_cache")


def get_cached_cover(track_id: int) -> Optional[Path]:
    """
    Check if cover is cached for track.
    Returns path if found, None otherwise.
    """
    path = COVER_CACHE_DIR / f"{track_id}.jpg"
    return path if path.exists() else None


def cache_cover(track_id: int, data: bytes) -> Path:
    """
    Save cover art to cache.
    Returns the path where it was saved.
    """
    return write_cover(COVER_CACHE_DIR / f"{track_id}.jpg", data)


def write_cover(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def delete_cached_cover(track_id: int):
    """Remove cached cover if exists."""
    path = COVER_CACHE_DIR / f"{track_id}.jpg"
    path.unlink(missing_ok=True)


def clear_cover_cache():
    """Clear all cached covers."""
    if COVER_CACHE_DIR.exists():
        for f in COVER_CACHE_DIR.glob("*.jpg"):
            f.unlink()
