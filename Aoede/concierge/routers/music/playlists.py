"""
Playlist management and Navidrome sync.
"""

import asyncio
import hashlib
import io
import json
import logging
import os
import uuid
from collections import Counter, defaultdict
from typing import Literal

import database
import deletion_service
import federated_collections
import library_service
import manager
from aoede_config import settings
from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from http_client import http_client
from PIL import Image
from playlist_files import MAX_PLAYLIST_NAME_LENGTH, normalize_playlist_name, playlist_m3u_filename
from pydantic import BaseModel as PydanticBaseModel
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, aliased, joinedload

from .core import get_current_user_safe, get_db
from .favorites import schedule_navidrome_sync

router = APIRouter()
logger = logging.getLogger(__name__)


def _smart_rule_summary(raw_rules: str | None) -> str | None:
    if not raw_rules:
        return None
    try:
        return library_service.describe_smart_rules(json.loads(raw_rules))
    except (json.JSONDecodeError, TypeError, ValueError):
        return "Rules need attention"


# --- PYDANTIC MODELS ---


class CreatePlaylistRequest(PydanticBaseModel):
    request_id: uuid.UUID | None = None
    name: str
    kind: Literal["playlist", "album"] = "playlist"
    track_ids: list[int | str] | None = None
    is_collaborative: bool = False


class CollaboratorRequest(PydanticBaseModel):
    username: str
    profile_key: str | None = None


class PlaylistUpdateRequest(PydanticBaseModel):
    name: str


class AddToPlaylistRequest(PydanticBaseModel):
    track_id: int | str


class PublishPlaylistRequest(PydanticBaseModel):
    is_public: bool


class PlaylistCoverTrackRequest(PydanticBaseModel):
    track_id: int


class ReorderItemSchema(PydanticBaseModel):
    track_id: int | str
    position: int
    item_id: int | None = None


class ReorderRequest(PydanticBaseModel):
    items: list[ReorderItemSchema]
    revision: int | None = None


SYSTEM_PLAYLIST_NAMES = {"music", "pool", "users", "podcasts", "downloads"}
ALLOWED_PLAYLIST_COVER_TYPES = {
    "image/jpeg": [b"\xff\xd8\xff"],
    "image/png": [b"\x89PNG"],
    "image/webp": [b"RIFF"],
    "image/gif": [b"GIF87a", b"GIF89a"],
}
MAX_PLAYLIST_COVER_SIZE = 5 * 1024 * 1024
PLAYLIST_COVER_SIZE = (640, 640)


# --- PLAYLIST ACCESS HELPERS ---


def get_playlist_or_404(db: Session, playlist_id: int, user):
    playlist = db.query(database.Playlist).filter(database.Playlist.id == playlist_id).first()
    if not playlist:
        return None

    is_owner = playlist.owner_id == user.id
    if not is_owner and not playlist.is_public and not playlist_has_collaborator(playlist, user.id):
        return None
    return playlist


def playlist_is_editable_by_user(playlist, user) -> bool:
    return (
        (playlist.owner_id == user.id or playlist_has_collaborator(playlist, user.id))
        and playlist.source_playlist_id is None
        and playlist.source_remote_playlist_id is None
        and playlist.smart_rules_json is None
    )


def playlist_has_collaborator(playlist, user_id):
    return playlist.is_collaborative and (
        any(member.user_id == user_id for member in playlist.collaborators)
        or any(member.user_key == user_id and not member.peer.revoked for member in playlist.remote_collaborators)
    )


def accessible_playlist_filter(user_id):
    if isinstance(user_id, str):
        return database.Playlist.is_collaborative & database.Playlist.remote_collaborators.any(
            database.FederatedPlaylistCollaborator.user_key == user_id
        )
    return or_(
        database.Playlist.owner_id == user_id,
        database.Playlist.is_collaborative
        & database.Playlist.collaborators.any(database.PlaylistCollaborator.user_id == user_id),
    )


def sync_edited_playlist(db, playlist):
    # Shared edits always regenerate the owner's export, never the editor's path.
    db.expire(playlist, ["items"])
    generate_m3u_for_playlist(db, playlist, playlist.owner.username)
    schedule_playlist_sync(db, playlist.owner)
    schedule_navidrome_sync(playlist.owner_id, playlist.owner.username, delay_seconds=2.0)


def serialize_playlist_track(item):
    if item.track:
        track = item.track
        result = {
            "id": track.id,
            "catalog_remote_id": track.id,
            "catalog_source_url": "",
            "db_id": track.id,
            "title": track.title,
            "artist": track.artist,
            "album": track.album,
            "duration": track.duration,
            "thumbnail": f"/api/cover/{track.id}",
            "is_local": True,
            "source": "local",
        }
    elif item.federated_track:
        track = item.federated_track
        result = {
            **federated_collections.track_metadata(vars(track)),
            "id": f"fed_{track.instance_id}_{track.remote_id}",
            "catalog_remote_id": track.remote_id,
            "catalog_source_url": track.instance.base_url.rstrip("/"),
            "db_id": None,
            "fed_instance_id": track.instance_id,
            "fed_instance_name": track.instance.name,
            "fed_instance_status": track.instance.status,
            "fed_remote_id": track.remote_id,
            "is_local": False,
            "source": "federation",
            "thumbnail": f"/api/federation/proxy/{track.instance_id}/images/track/{track.remote_id}",
        }
    elif item.remote_instance:
        result = federated_collections.remote_track(
            item.remote_instance,
            item.remote_playlist_id,
            {
                **json.loads(item.remote_metadata_json or "{}"),
                "playlist_item_id": item.remote_item_id,
            },
        )
    else:
        return None
    return {**result, "position": item.position, "playlist_item_id": item.id}


def playlist_item_source(item):
    return {
        field: getattr(item, field)
        for field in (
            "track_id",
            "federated_track_id",
            "remote_instance_id",
            "remote_playlist_id",
            "remote_item_id",
            "remote_metadata_json",
        )
    }


def _playlist_cover_dir(username: str) -> str:
    cover_dir = f"{settings.MUSIC_ROOT}/{username}/playlists/.covers"
    os.makedirs(cover_dir, mode=0o750, exist_ok=True)
    return cover_dir


def _playlist_cover_url(playlist_id: int, cover_path: str | None = None) -> str:
    """Build the public cover URL for a playlist with a cache-buster.

    The cover endpoint (`/api/playlists/{id}/cover`) is a stable path, so
    when a user replaces their playlist cover the browser keeps showing
    the previously-cached image until a hard reload. Appending the file
    mtime as `?v=` makes the URL change with the underlying file — the
    server still serves the same path, but the browser fetches it fresh.
    Falls back to the bare URL when no path / file is available (the
    default-cover and track-cover code paths derive URLs elsewhere).
    """
    base = f"/api/playlists/{playlist_id}/cover"
    if cover_path:
        try:
            return f"{base}?v={int(os.path.getmtime(cover_path))}"
        except OSError:
            pass
    return base


def _validate_playlist_cover_bytes(file_content: bytes, content_type: str) -> bool:
    if content_type not in ALLOWED_PLAYLIST_COVER_TYPES:
        return False
    return any(file_content[: len(pattern)] == pattern for pattern in ALLOWED_PLAYLIST_COVER_TYPES[content_type])


def _remove_playlist_cover_file(playlist) -> None:
    if playlist.cover_path and os.path.exists(playlist.cover_path):
        try:
            os.remove(playlist.cover_path)
        except Exception as e:
            logger.warning("Error removing playlist cover file: %s", e)


def get_playlist_thumbnail(db: Session, playlist) -> str:
    if playlist.cover_path:
        return _playlist_cover_url(playlist.id, playlist.cover_path)
    if playlist.cover_track_id:
        return f"/api/cover/{playlist.cover_track_id}"
    first_item = (
        db.query(database.PlaylistItem)
        .filter(database.PlaylistItem.playlist_id == playlist.id)
        .order_by(database.PlaylistItem.position)
        .first()
    )
    if first_item and first_item.track:
        return f"/api/cover/{first_item.track.id}"
    if first_item:
        data = serialize_playlist_track(first_item)
        if data:
            return data["thumbnail"]
    return "/static/img/default_cover.png"


def fetch_playlist_summaries(
    db: Session,
    viewer_id: int | None = None,
    *,
    owner_id: int | None = None,
    public_only: bool = False,
    include_shared: bool = False,
):
    count_subquery = (
        db.query(
            database.PlaylistItem.playlist_id.label("playlist_id"),
            func.count(database.PlaylistItem.id).label("track_count"),
        )
        .group_by(database.PlaylistItem.playlist_id)
        .subquery()
    )

    source_playlist = aliased(database.Playlist)
    source_owner = aliased(database.User)
    query = (
        db.query(
            database.Playlist.id.label("id"),
            database.Playlist.name.label("name"),
            database.Playlist.kind.label("kind"),
            database.Playlist.owner_id.label("owner_id"),
            database.Playlist.is_public.label("is_public"),
            database.Playlist.is_collaborative.label("is_collaborative"),
            database.Playlist.source_playlist_id.label("source_playlist_id"),
            database.Playlist.source_instance_id.label("source_instance_id"),
            database.Playlist.source_remote_playlist_id.label("source_remote_playlist_id"),
            database.Playlist.cover_path.label("cover_path"),
            database.Playlist.cover_track_id.label("cover_track_id"),
            database.Playlist.smart_rules_json.label("smart_rules_json"),
            database.Playlist.smart_updated_at.label("smart_updated_at"),
            database.User.username.label("owner_username"),
            source_owner.username.label("source_owner_username"),
            func.coalesce(count_subquery.c.track_count, 0).label("track_count"),
        )
        .join(database.User, database.User.id == database.Playlist.owner_id)
        .outerjoin(source_playlist, source_playlist.id == database.Playlist.source_playlist_id)
        .outerjoin(source_owner, source_owner.id == source_playlist.owner_id)
        .outerjoin(count_subquery, count_subquery.c.playlist_id == database.Playlist.id)
    )

    if owner_id is not None:
        query = query.filter(
            accessible_playlist_filter(owner_id) if include_shared else database.Playlist.owner_id == owner_id
        )
    if public_only or isinstance(viewer_id, str):
        query = query.filter(database.User.is_active.is_(True), database.User.is_service_account.is_(False))
    if public_only:
        query = query.filter(
            database.Playlist.is_public == True,
            database.User.is_active.is_(True),
            database.User.is_service_account.is_(False),
        )

    member_ids = (
        {
            row[0]
            for row in db.query(database.PlaylistCollaborator.playlist_id)
            .filter(database.PlaylistCollaborator.user_id == viewer_id)
            .all()
        }
        if viewer_id is not None
        else set()
    )
    summaries = []
    for row in query.order_by(database.Playlist.id.desc()).all():
        if not row.name or row.name.lower() in SYSTEM_PLAYLIST_NAMES:
            continue
        owner_username = row.owner_username or "Unknown"
        source_owner_username = row.source_owner_username or owner_username
        summaries.append(
            {
                "id": row.id,
                "owner_id": row.owner_id,
                "name": row.name,
                "kind": row.kind,
                "track_count": int(row.track_count or 0),
                "thumbnail": _playlist_cover_url(row.id, row.cover_path)
                if (row.cover_path or row.cover_track_id or int(row.track_count or 0) > 0)
                else "/static/img/default_cover.png",
                "is_public": bool(row.is_public),
                "is_collaborative": bool(row.is_collaborative),
                "source_playlist_id": row.source_playlist_id,
                "source_instance_id": row.source_instance_id,
                "source_remote_playlist_id": row.source_remote_playlist_id,
                "owner_username": owner_username,
                "source_owner_username": source_owner_username,
                "is_owner": viewer_id == row.owner_id if viewer_id is not None else False,
                "is_editable": row.source_playlist_id is None
                and row.source_remote_playlist_id is None
                and (viewer_id == row.owner_id or (row.is_collaborative and row.id in member_ids))
                and row.smart_rules_json is None
                if viewer_id is not None
                else False,
                "is_smart": row.smart_rules_json is not None,
                "smart_rule_summary": _smart_rule_summary(row.smart_rules_json),
                "smart_updated_at": row.smart_updated_at.isoformat() if row.smart_updated_at else None,
            }
        )
    return summaries


def serialize_playlist_summary(db: Session, playlist, viewer_id: int | None = None):
    owner_name = playlist.owner.username if playlist.owner else "Unknown"
    source_owner_name = owner_name
    if playlist.source_playlist_id:
        source_playlist = (
            db.query(database.Playlist).filter(database.Playlist.id == playlist.source_playlist_id).first()
        )
        if source_playlist and source_playlist.owner:
            source_owner_name = source_playlist.owner.username

    # Use a scalar COUNT instead of loading the full items relationship (P-01)
    track_count = (
        db.query(func.count(database.PlaylistItem.id)).filter(database.PlaylistItem.playlist_id == playlist.id).scalar()
        or 0
    )
    return {
        "id": playlist.id,
        "owner_id": playlist.owner_id,
        "name": playlist.name,
        "kind": playlist.kind,
        "track_count": track_count,
        "thumbnail": get_playlist_thumbnail(db, playlist),
        "is_public": bool(playlist.is_public),
        "is_collaborative": bool(playlist.is_collaborative),
        "source_playlist_id": playlist.source_playlist_id,
        "source_instance_id": playlist.source_instance_id,
        "source_remote_playlist_id": playlist.source_remote_playlist_id,
        "owner_username": owner_name,
        "source_owner_username": source_owner_name,
        "is_owner": viewer_id == playlist.owner_id if viewer_id is not None else False,
        "is_editable": playlist.source_playlist_id is None
        and playlist.source_remote_playlist_id is None
        and playlist.smart_rules_json is None
        and (viewer_id == playlist.owner_id or playlist_has_collaborator(playlist, viewer_id))
        if viewer_id is not None
        else False,
        "is_smart": playlist.smart_rules_json is not None,
        "smart_rule_summary": _smart_rule_summary(playlist.smart_rules_json),
        "smart_updated_at": playlist.smart_updated_at.isoformat() if playlist.smart_updated_at else None,
    }


def sync_playlist_copy_contents(db: Session, source_playlist, target_playlist):
    db.query(database.PlaylistItem).filter(database.PlaylistItem.playlist_id == target_playlist.id).delete(
        synchronize_session=False
    )

    for source_item in sorted(source_playlist.items, key=lambda x: x.position):
        db.add(
            database.PlaylistItem(
                playlist_id=target_playlist.id, **playlist_item_source(source_item), position=source_item.position
            )
        )
    db.commit()
    db.refresh(target_playlist)


def build_unique_copy_name(db: Session, user_id: int, base_name: str, exclude_playlist_id: int | None = None) -> str:
    candidate = (base_name.strip() or "Public Playlist")[:MAX_PLAYLIST_NAME_LENGTH]
    query = db.query(database.Playlist.name).filter(database.Playlist.owner_id == user_id)
    if exclude_playlist_id is not None:
        query = query.filter(database.Playlist.id != exclude_playlist_id)
    existing_names = {row[0] for row in query.all() if row[0]}
    if candidate not in existing_names:
        return candidate

    suffix = 2
    while True:
        ending = f" ({suffix})"
        name = f"{candidate[: MAX_PLAYLIST_NAME_LENGTH - len(ending)]}{ending}"
        if name not in existing_names:
            return name
        suffix += 1


# --- M3U GENERATION ---


def generate_m3u_for_playlist(db: Session, playlist, username: str):
    """Generate M3U file for a playlist so Navidrome can read it"""
    try:
        playlist_dir = f"{settings.MUSIC_ROOT}/{username}/music/playlists"
        os.makedirs(playlist_dir, mode=0o750, exist_ok=True)
        try:
            os.chmod(playlist_dir, 0o750)
        except OSError as e:
            logger.debug("Could not chmod playlist directory %s: %s", playlist_dir, e)

        previous_m3u_path = playlist.m3u_path
        m3u_path = os.path.join(playlist_dir, playlist_m3u_filename(playlist.name, playlist.id))

        with open(m3u_path, "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n")
            for item in sorted(playlist.items, key=lambda x: x.position):
                track = item.track
                # ponytail: Navidrome exports local files; federated audio uses Aoede's authenticated proxy.
                if track and track.filepath:
                    if "/pool/" in track.filepath:
                        rel_path = "../Library/" + track.filepath.split("/pool/")[-1]
                    else:
                        rel_path = track.filepath
                    f.write(f"#EXTINF:{track.duration or -1},{track.artist} - {track.title}\n")
                    f.write(f"{rel_path}\n")
            f.flush()
            os.fsync(f.fileno())

        # Update playlist record
        playlist.m3u_path = m3u_path
        db.commit()
        previous_path_is_shared = (
            previous_m3u_path
            and db.query(database.Playlist.id)
            .filter(database.Playlist.id != playlist.id, database.Playlist.m3u_path == previous_m3u_path)
            .first()
            is not None
        )
        if (
            previous_m3u_path
            and previous_m3u_path != m3u_path
            and not previous_path_is_shared
            and os.path.exists(previous_m3u_path)
        ):
            try:
                os.remove(previous_m3u_path)
            except OSError as e:
                logger.warning("Could not remove superseded playlist M3U %s: %s", previous_m3u_path, e)
        logger.info("Generated playlist M3U: %s", m3u_path)
        return m3u_path
    except Exception as e:
        logger.warning("Error generating playlist M3U: %s", e)
        return None


# --- NAVIDROME SYNC ---

# Global debouncer: {username: asyncio.Task}
_playlist_sync_tasks = {}


def schedule_playlist_sync(db, user, playlist_id=None, force_now=False):
    """
    Synchronously schedule a background scan in Navidrome.
    Debounced for 3 seconds to batch rapid updates.
    """
    # 1. Cancel previous pending task
    if user.username in _playlist_sync_tasks:
        try:
            task = _playlist_sync_tasks[user.username]
            task.cancel()
        except Exception as e:
            logger.warning("Playlist sync cancel error: %s", e)

    # 2. Define the async worker
    async def delayed_sync_worker():
        try:
            delay = 0.5 if force_now else 3.0
            await asyncio.sleep(delay)

            target_ip = await manager.get_or_spawn_container_async(user.username)
            url = f"http://{target_ip}:4533/{user.username}/rest/startScan"
            params = {"u": user.username, "p": "enc:000000", "v": "1.16.1", "c": "aoede-concierge", "f": "json"}
            headers = {"x-navidrome-user": user.username}
            await http_client.get(url, params=params, headers=headers, timeout=10.0)
            action_type = "immediate" if force_now else "batched"
            logger.info("Triggered %s playlist background scan for %s", action_type, user.username)

        except asyncio.CancelledError:
            logger.info("Playlist sync scan cancelled because a new update arrived")
        except Exception as e:
            logger.warning("Playlist sync error: %s", e)

    # 3. Schedule and store new task
    task = asyncio.create_task(delayed_sync_worker())
    _playlist_sync_tasks[user.username] = task


async def clean_remote_playlist(username: str, playlist_name: str):
    """Explicitly delete a playlist from Navidrome via API to prevent ghosting"""
    try:
        target_ip = await manager.get_or_spawn_container_async(username)
        base_url = f"http://{target_ip}:4533/{username}/rest"
        auth_params = {"u": username, "p": "enc:000000", "v": "1.16.1", "c": "aoede-concierge", "f": "json"}
        headers = {"x-navidrome-user": username}

        resp = await http_client.get(f"{base_url}/getPlaylists", params=auth_params, headers=headers, timeout=3.0)
        if resp.status_code == 200:
            data = resp.json()
            remote_playlists = data.get("subsonic-response", {}).get("playlists", {}).get("playlist", [])

            for rp in remote_playlists:
                if rp.get("name") == playlist_name:
                    rp_id = rp.get("id")
                    logger.info("Deleting remote playlist %s with id %s", playlist_name, rp_id)
                    del_params = {**auth_params, "id": rp_id}
                    await http_client.get(f"{base_url}/deletePlaylist", params=del_params, headers=headers, timeout=3.0)
                    return True
    except Exception as e:
        logger.warning("Playlist remote cleanup error: %s", e)
    return False


# --- API ENDPOINTS ---


def _local_collections(request, db, scope):
    user = get_current_user_safe(db, request)
    if not user or scope == "remote":
        return user, [], False
    local = fetch_playlist_summaries(db, viewer_id=user.id, owner_id=user.id, include_shared=True)
    enabled = scope == "local" and db.query(database.FederatedInstance.id).filter_by(enabled=True).first() is not None
    return user, local, enabled


@router.get("/api/playlists")
async def list_playlists(
    request: Request, db: Session = Depends(get_db), scope: Literal["all", "local", "remote"] = "all"
):
    user, local, enabled = await asyncio.to_thread(_local_collections, request, db, scope)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if scope == "local":
        return JSONResponse(local, headers={"X-Aoede-Remote": "1" if enabled else "0"})
    return JSONResponse(local + await federated_collections.list_remote(db, user, "collections?shared=true"))


@router.get("/api/playlists/{playlist_id}/collaborators")
async def list_collaborators(playlist_id: int, request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    playlist = get_playlist_or_404(db, playlist_id, user)
    if not playlist or (playlist.owner_id != user.id and not playlist_has_collaborator(playlist, user.id)):
        return JSONResponse({"error": "Playlist not found"}, status_code=404)
    instances = db.query(database.FederatedInstance).all()
    return JSONResponse(
        {
            "is_owner": playlist.owner_id == user.id,
            "viewer_member_id": user.id,
            "members": [{"id": member.user_id, "username": member.user.username} for member in playlist.collaborators]
            + [
                {
                    "id": member.user_key,
                    "username": member.username,
                    "profile_key": next(
                        (
                            f"fed:{instance.id}:{member.remote_user_id}"
                            for instance in instances
                            if instance.base_url.rstrip("/") == (member.peer.peer_url or "").rstrip("/")
                        ),
                        member.user_key,
                    ),
                    "is_federated": True,
                    "fed_instance_name": member.peer.name,
                }
                for member in playlist.remote_collaborators
                if not member.peer.revoked
            ],
        }
    )


@router.post("/api/playlists/{playlist_id}/collaborators")
async def add_collaborator(
    playlist_id: int, payload: CollaboratorRequest, request: Request, db: Session = Depends(get_db)
):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    playlist = db.query(database.Playlist).filter_by(id=playlist_id, owner_id=user.id).first()
    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)
    if not playlist_is_editable_by_user(playlist, user):
        return JSONResponse({"error": "Smart playlists and synced copies cannot have collaborators."}, status_code=403)
    if payload.profile_key:
        await federated_collections.invite_remote(db, playlist, payload.profile_key)
        playlist.is_collaborative = True
        playlist.revision = database.Playlist.revision + 1
        db.commit()
        return JSONResponse({"status": "added"})
    member = (
        db.query(database.User)
        .filter_by(username=payload.username.strip(), is_service_account=False, is_active=True)
        .first()
    )
    if not member:
        return JSONResponse({"error": "No user with that username."}, status_code=404)
    if member.id == user.id:
        return JSONResponse({"error": "You already own this playlist."}, status_code=400)
    if not db.get(database.PlaylistCollaborator, (playlist.id, member.id)):
        db.add(database.PlaylistCollaborator(playlist_id=playlist.id, user_id=member.id))
    playlist.is_collaborative = True
    playlist.revision = database.Playlist.revision + 1
    db.commit()
    return JSONResponse({"status": "added"})


@router.delete("/api/playlists/{playlist_id}/collaborators/{user_id}")
async def remove_collaborator(playlist_id: int, user_id: str, request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    playlist = db.get(database.Playlist, playlist_id)
    member_id = int(user_id) if str(user_id).isdigit() else user_id
    if not playlist or (playlist.owner_id != user.id and user.id != member_id):
        return JSONResponse({"error": "Playlist not found"}, status_code=404)
    member = db.get(
        database.PlaylistCollaborator if isinstance(member_id, int) else database.FederatedPlaylistCollaborator,
        (playlist_id, member_id),
    )
    if not member:
        return JSONResponse({"error": "Collaborator not found"}, status_code=404)
    db.delete(member)
    playlist.revision = database.Playlist.revision + 1
    db.commit()
    return JSONResponse({"status": "removed"})


@router.get("/api/public/playlists")
async def list_public_playlists(request: Request, db: Session = Depends(get_db)):
    """List all public playlists from all users."""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    return JSONResponse(
        fetch_playlist_summaries(db, viewer_id=user.id, public_only=True)
        + await federated_collections.list_remote(db, user, "collections")
    )


@router.post("/api/playlists")
async def create_playlist(req: CreatePlaylistRequest, request: Request, db: Session = Depends(get_db)):
    """Create a new playlist"""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    try:
        playlist_name = normalize_playlist_name(req.name)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    operation_id = f"{user.id}:{req.request_id}" if req.request_id else None
    operation_hash = hashlib.sha256(
        json.dumps(req.model_dump(mode="json", exclude={"request_id"}), sort_keys=True).encode()
    ).hexdigest()

    def previous_operation():
        operation = db.get(database.NativeCollectionOperation, operation_id) if operation_id else None
        if not operation:
            return None
        if operation.body_hash != operation_hash:
            return JSONResponse(
                {"error": "This request id was already used for a different collection"}, status_code=409
            )
        existing = db.get(database.Playlist, operation.playlist_id) if operation.playlist_id else None
        if not existing or existing.owner_id != user.id:
            return JSONResponse({"error": "The original collection is no longer available"}, status_code=409)
        return JSONResponse(serialize_playlist_summary(db, existing, user.id))

    prior = previous_operation()
    if prior is not None:
        return prior
    sources = []
    for reference in dict.fromkeys(req.track_ids or []):
        # A saved local collection can outlive a pool song; preserve the existing skip behavior.
        if str(reference).isdigit() and not db.get(database.Track, int(reference)):
            continue
        sources.append(await federated_collections.item_source(db, user, reference))
    try:
        playlist = database.Playlist(
            name=playlist_name, kind=req.kind, owner_id=user.id, is_collaborative=req.is_collaborative
        )
        db.add(playlist)
        db.flush()
        for position, source in enumerate(sources, 1):
            db.add(database.PlaylistItem(playlist_id=playlist.id, position=position, **source))
        if operation_id:
            # Commit the result and deduplication key in the same database transaction.
            db.add(
                database.NativeCollectionOperation(
                    id=operation_id, user_id=user.id, body_hash=operation_hash, playlist_id=playlist.id
                )
            )
        db.commit()

        # Generate M3U
        generate_m3u_for_playlist(db, playlist, user.username)

        # Trigger Sync
        schedule_playlist_sync(db, user)
        schedule_navidrome_sync(user.id, user.username, delay_seconds=2.0)

        return JSONResponse(serialize_playlist_summary(db, playlist, user.id))
    except Exception as exc:
        db.rollback()
        # A concurrent retry may have won the unique operation id after our initial read.
        prior = previous_operation()
        if prior is not None:
            return prior
        logger.exception("Failed to create playlist '%s': %s", playlist_name, exc)
        return JSONResponse({"error": "Failed to create playlist. Please try again."}, status_code=500)


@router.post("/api/playlists/{playlist_id}/public")
async def set_playlist_public(
    playlist_id: int, payload: PublishPlaylistRequest, request: Request, db: Session = Depends(get_db)
):
    """Publish or unpublish a playlist owned by the current user."""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    playlist = (
        db.query(database.Playlist)
        .filter(database.Playlist.id == playlist_id, database.Playlist.owner_id == user.id)
        .first()
    )
    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)

    if playlist.source_playlist_id is not None or playlist.source_remote_playlist_id is not None:
        return JSONResponse({"error": "Synced copies cannot be published directly."}, status_code=403)

    playlist.is_public = bool(payload.is_public)
    db.commit()
    schedule_navidrome_sync(user.id, user.username, delay_seconds=2.0)
    return JSONResponse({"id": playlist.id, "is_public": bool(playlist.is_public)})


@router.post("/api/playlists/{playlist_id}/copy")
async def copy_public_playlist(playlist_id: int, request: Request, db: Session = Depends(get_db)):
    """Create or refresh a local synced copy of a public playlist."""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    source_playlist = (
        db.query(database.Playlist)
        .filter(database.Playlist.id == playlist_id, database.Playlist.is_public == True)
        .first()
    )
    if not source_playlist:
        return JSONResponse({"error": "Public playlist not found"}, status_code=404)

    if source_playlist.owner_id == user.id and source_playlist.source_playlist_id is None:
        return JSONResponse({"error": "This is already your own playlist."}, status_code=400)

    local_copy = (
        db.query(database.Playlist)
        .filter(database.Playlist.owner_id == user.id, database.Playlist.source_playlist_id == source_playlist.id)
        .first()
    )
    source_owner = source_playlist.owner.username if source_playlist.owner else "Unknown"
    canonical_name = f"{source_playlist.name} - {source_owner}"

    action = "synced"
    if not local_copy:
        copy_name = build_unique_copy_name(db, user.id, canonical_name)
        local_copy = database.Playlist(
            name=copy_name,
            kind=source_playlist.kind,
            owner_id=user.id,
            source_playlist_id=source_playlist.id,
            is_public=False,
        )
        db.add(local_copy)
        db.commit()
        db.refresh(local_copy)
        action = "copied"
    else:
        local_copy.kind = source_playlist.kind
        next_name = build_unique_copy_name(db, user.id, canonical_name, exclude_playlist_id=local_copy.id)
        if local_copy.name != next_name:
            old_name = local_copy.name
            if local_copy.m3u_path and os.path.exists(local_copy.m3u_path):
                try:
                    os.remove(local_copy.m3u_path)
                except Exception as e:
                    logger.warning("Error removing old playlist copy file: %s", e)
            await clean_remote_playlist(user.username, old_name)
            local_copy.name = next_name
            db.commit()
            db.refresh(local_copy)

    sync_playlist_copy_contents(db, source_playlist, local_copy)
    generate_m3u_for_playlist(db, local_copy, user.username)
    schedule_playlist_sync(db, user, force_now=True)
    schedule_navidrome_sync(user.id, user.username, delay_seconds=2.0)

    return JSONResponse(
        {"status": action, "id": local_copy.id, "name": local_copy.name, "track_count": len(local_copy.items)}
    )


@router.get("/api/playlists/{playlist_id}")
def get_playlist(playlist_id: int, request: Request, db: Session = Depends(get_db)):
    """Get playlist with tracks"""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    playlist = get_playlist_or_404(db, playlist_id, user)

    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)

    source_playlist_exists = False
    source_playlist_public = False
    if playlist.source_playlist_id:
        source_playlist = (
            db.query(database.Playlist).filter(database.Playlist.id == playlist.source_playlist_id).first()
        )
        source_playlist_exists = source_playlist is not None
        source_playlist_public = bool(source_playlist and source_playlist.is_public)

    if playlist.cover_path:
        thumbnail = _playlist_cover_url(playlist.id, playlist.cover_path)
    elif playlist.cover_track_id:
        thumbnail = f"/api/cover/{playlist.cover_track_id}"
    else:
        thumbnail = "/static/img/default_cover.png"
    items = (
        db.query(database.PlaylistItem)
        .options(
            joinedload(database.PlaylistItem.track),
            joinedload(database.PlaylistItem.federated_track).joinedload(database.FederatedTrack.instance),
            joinedload(database.PlaylistItem.remote_instance),
        )
        .filter(database.PlaylistItem.playlist_id == playlist.id)
        .order_by(database.PlaylistItem.position, database.PlaylistItem.id)
    )
    tracks = []
    for item in items:
        track_data = serialize_playlist_track(item)
        if not track_data:
            continue
        tracks.append(track_data)
        if thumbnail == "/static/img/default_cover.png":
            thumbnail = track_data["thumbnail"]

    import_states = {
        job.target_position: job.status
        for job in db.query(database.DownloadJob.target_position, database.DownloadJob.status)
        .filter(
            database.DownloadJob.target_modern_playlist_id == playlist.id,
            database.DownloadJob.target_position.isnot(None),
        )
        .order_by(database.DownloadJob.id)
    }
    editable = playlist_is_editable_by_user(playlist, user)
    return JSONResponse(
        {
            "id": playlist.id,
            "owner_id": playlist.owner_id,
            "source_instance_id": playlist.source_instance_id,
            "source_remote_playlist_id": playlist.source_remote_playlist_id,
            "name": playlist.name,
            "kind": playlist.kind,
            "tracks": tracks,
            "thumbnail": thumbnail,
            "owner_username": playlist.owner.username if playlist.owner else "Unknown",
            "is_public": bool(playlist.is_public),
            "is_collaborative": bool(playlist.is_collaborative),
            "revision": playlist.revision,
            "source_playlist_id": playlist.source_playlist_id,
            "source_playlist_exists": source_playlist_exists,
            "source_playlist_public": source_playlist_public,
            "is_owner": playlist.owner_id == user.id,
            "is_editable": editable,
            "is_read_only": not editable,
            "cover_track_id": playlist.cover_track_id,
            "has_custom_cover": bool(playlist.cover_path),
            "import_pending": sum(
                status in ("pending", "processing", "downloading") for status in import_states.values()
            ),
            "import_failed": sum(status in ("failed", "error") for status in import_states.values()),
            "is_smart": playlist.smart_rules_json is not None,
            "smart_rules": json.loads(playlist.smart_rules_json) if playlist.smart_rules_json else None,
            "smart_updated_at": playlist.smart_updated_at.isoformat() if playlist.smart_updated_at else None,
        }
    )


@router.get("/api/playlists/{playlist_id}/cover")
async def get_playlist_cover(playlist_id: int, request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        return RedirectResponse("/static/img/default_cover.png")

    playlist = get_playlist_or_404(db, playlist_id, user)
    if not playlist:
        return RedirectResponse("/static/img/default_cover.png")

    if playlist.cover_path and os.path.exists(playlist.cover_path):
        return FileResponse(
            playlist.cover_path,
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    if playlist.cover_track_id:
        return RedirectResponse(f"/api/cover/{playlist.cover_track_id}")

    first_item = (
        db.query(database.PlaylistItem)
        .filter(database.PlaylistItem.playlist_id == playlist.id)
        .order_by(database.PlaylistItem.position)
        .first()
    )
    if first_item and first_item.track:
        return RedirectResponse(f"/api/cover/{first_item.track.id}")

    return RedirectResponse("/static/img/default_cover.png")


@router.post("/api/playlists/{playlist_id}/cover/upload")
async def upload_playlist_cover(
    playlist_id: int,
    request: Request,
    cover_file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    playlist = (
        db.query(database.Playlist)
        .filter(
            database.Playlist.id == playlist_id,
            database.Playlist.owner_id == user.id,
        )
        .first()
    )
    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)

    content = await cover_file.read(MAX_PLAYLIST_COVER_SIZE + 1)
    if len(content) > MAX_PLAYLIST_COVER_SIZE:
        return JSONResponse(
            {"error": f"Image too large. Max size: {MAX_PLAYLIST_COVER_SIZE // (1024 * 1024)}MB"}, status_code=400
        )

    filename = cover_file.filename or ""
    ext = filename.lower().split(".")[-1] if "." in filename else ""
    if ext not in {"jpg", "jpeg", "png", "webp", "gif"}:
        return JSONResponse({"error": "Invalid file type. Allowed: JPG, PNG, WEBP, GIF"}, status_code=400)

    content_type = cover_file.content_type or ""
    if not _validate_playlist_cover_bytes(content, content_type):
        return JSONResponse({"error": "File content does not match declared type"}, status_code=400)

    try:
        img = Image.open(io.BytesIO(content))
        img = img.convert("RGB")
        img.thumbnail(PLAYLIST_COVER_SIZE, Image.Resampling.LANCZOS)
    except Exception:
        return JSONResponse({"error": "Invalid or corrupt image"}, status_code=400)

    cover_dir = _playlist_cover_dir(user.username)
    cover_filename = f"playlist_{playlist.id}_{uuid.uuid4().hex[:10]}.webp"
    cover_path = os.path.join(cover_dir, cover_filename)

    _remove_playlist_cover_file(playlist)
    img.save(cover_path, "WEBP", quality=86)
    playlist.cover_path = cover_path
    playlist.cover_track_id = None
    db.commit()

    return JSONResponse({"status": "ok", "thumbnail": _playlist_cover_url(playlist.id, cover_path)})


@router.post("/api/playlists/{playlist_id}/cover/track")
async def set_playlist_cover_from_track(
    playlist_id: int,
    payload: PlaylistCoverTrackRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    playlist = (
        db.query(database.Playlist)
        .filter(
            database.Playlist.id == playlist_id,
            database.Playlist.owner_id == user.id,
        )
        .first()
    )
    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)

    item = (
        db.query(database.PlaylistItem)
        .filter(
            database.PlaylistItem.playlist_id == playlist.id,
            database.PlaylistItem.track_id == payload.track_id,
        )
        .first()
    )
    if not item:
        return JSONResponse({"error": "Track is not part of this playlist"}, status_code=400)

    _remove_playlist_cover_file(playlist)
    playlist.cover_path = None
    playlist.cover_track_id = payload.track_id
    db.commit()

    return JSONResponse({"status": "ok", "thumbnail": _playlist_cover_url(playlist.id)})


@router.delete("/api/playlists/{playlist_id}/cover")
async def reset_playlist_cover(playlist_id: int, request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    playlist = (
        db.query(database.Playlist)
        .filter(
            database.Playlist.id == playlist_id,
            database.Playlist.owner_id == user.id,
        )
        .first()
    )
    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)

    _remove_playlist_cover_file(playlist)
    playlist.cover_path = None
    playlist.cover_track_id = None
    db.commit()

    return JSONResponse({"status": "ok", "thumbnail": _playlist_cover_url(playlist.id)})


@router.get("/api/tracks/{track_id}/playlists")
async def get_playlists_containing_track(track_id: int, request: Request, db: Session = Depends(get_db)):
    """Returns the IDs of playlists owned by the current user that
    already contain this track. The "Add to playlist" modal uses this
    to render a green check (already added) instead of a "+" button
    on those playlists, so the user can't trigger the duplicate-add
    error from the UI."""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    rows = (
        db.query(database.PlaylistItem.playlist_id)
        .join(database.Playlist, database.PlaylistItem.playlist_id == database.Playlist.id)
        .filter(database.Playlist.owner_id == user.id)
        .filter(database.PlaylistItem.track_id == track_id)
        .distinct()
        .all()
    )
    return JSONResponse({"playlist_ids": [r[0] for r in rows]})


@router.post("/api/playlists/{playlist_id}/add")
async def add_to_playlist(playlist_id: int, req: AddToPlaylistRequest, request: Request, db: Session = Depends(get_db)):
    """Add track to playlist"""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    playlist = get_playlist_or_404(db, playlist_id, user)

    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)

    if not playlist_is_editable_by_user(playlist, user):
        return JSONResponse(
            {"error": "This playlist is read-only. Sync it from the public source instead."}, status_code=403
        )

    source = await federated_collections.item_source(db, user, req.track_id)
    query = db.query(database.PlaylistItem).filter_by(playlist_id=playlist_id)
    for field, value in source.items():
        if field != "remote_metadata_json":
            query = query.filter(getattr(database.PlaylistItem, field) == value)
    existing = query.first()

    if existing:
        return JSONResponse({"error": "Track already in playlist"}, status_code=400)

    # Add at end
    max_pos = (
        db.query(func.max(database.PlaylistItem.position))
        .filter(database.PlaylistItem.playlist_id == playlist_id)
        .scalar()
        or 0
    )
    reserved_pos = (
        db.query(func.max(database.DownloadJob.target_position))
        .filter(
            database.DownloadJob.target_modern_playlist_id == playlist_id,
        )
        .scalar()
        or 0
    )
    max_pos = max(max_pos, reserved_pos)

    item = database.PlaylistItem(playlist_id=playlist_id, **source, position=max_pos + 1)
    db.add(item)
    playlist.revision = database.Playlist.revision + 1
    db.commit()

    # Regenerate M3U
    sync_edited_playlist(db, playlist)

    # Return the live track count so the frontend can update its cached
    # state.userPlaylists optimistically without waiting for the next
    # /api/playlists round trip — otherwise the user adds song A, opens
    # the modal again to add song B, and still sees the old count.
    track_count = (
        db.query(func.count(database.PlaylistItem.id)).filter(database.PlaylistItem.playlist_id == playlist_id).scalar()
        or 0
    )
    return JSONResponse(
        {"status": "added", "position": max_pos + 1, "track_count": int(track_count), "playlist_item_id": item.id}
    )


@router.delete("/api/playlists/{playlist_id}/remove/{track_id}")
async def remove_from_playlist(
    playlist_id: int, track_id: str, request: Request, db: Session = Depends(get_db), item_id: int | None = None
):
    """Remove track from playlist"""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    playlist = get_playlist_or_404(db, playlist_id, user)

    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)

    if not playlist_is_editable_by_user(playlist, user):
        return JSONResponse(
            {"error": "This playlist is read-only. Sync it from the public source instead."}, status_code=403
        )

    item = next(
        (
            item
            for item in sorted(playlist.items, key=lambda item: (item.position, item.id))
            if (item_id is None or item.id == item_id)
            and str((serialize_playlist_track(item) or {}).get("id")) == str(track_id)
        ),
        None,
    )

    if not item:
        return JSONResponse({"error": "Track not in playlist"}, status_code=404)

    db.delete(item)
    playlist.revision = database.Playlist.revision + 1
    db.commit()

    # Regenerate M3U
    sync_edited_playlist(db, playlist)

    return JSONResponse({"status": "removed"})


@router.delete("/api/playlists/{playlist_id}")
async def delete_playlist(playlist_id: int, request: Request, db: Session = Depends(get_db)):
    """Delete playlist"""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    playlist = (
        db.query(database.Playlist)
        .filter(database.Playlist.id == playlist_id, database.Playlist.owner_id == user.id)
        .first()
    )

    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)

    # Delete M3U file
    m3u_path_is_shared = (
        playlist.m3u_path
        and db.query(database.Playlist.id)
        .filter(database.Playlist.id != playlist.id, database.Playlist.m3u_path == playlist.m3u_path)
        .first()
        is not None
    )
    if playlist.m3u_path and not m3u_path_is_shared and os.path.exists(playlist.m3u_path):
        try:
            os.remove(playlist.m3u_path)
        except Exception as e:
            logger.warning("Error removing playlist file: %s", e)
    _remove_playlist_cover_file(playlist)

    # Explicit Sync: Clean remote playlist immediately
    await clean_remote_playlist(user.username, playlist.name)

    deletion_service.detach_playlist_references(db, playlist.id)
    db.delete(playlist)
    db.commit()

    # Trigger scan for consistency
    schedule_playlist_sync(db, user, force_now=True)
    schedule_navidrome_sync(user.id, user.username, delay_seconds=2.0)

    return JSONResponse({"status": "deleted"})


@router.put("/api/playlists/{playlist_id}")
async def update_playlist(
    playlist_id: int, payload: PlaylistUpdateRequest, request: Request, db: Session = Depends(get_db)
):
    """Update playlist name"""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    playlist = (
        db.query(database.Playlist)
        .filter(database.Playlist.id == playlist_id, database.Playlist.owner_id == user.id)
        .first()
    )

    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)

    if not playlist_is_editable_by_user(playlist, user):
        return JSONResponse({"error": "Synced copies cannot be renamed manually."}, status_code=403)

    try:
        playlist_name = normalize_playlist_name(payload.name)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    old_name = playlist.name

    # 1. Clean old remote playlist. The local M3U stays in place until its
    # replacement has been written successfully by generate_m3u_for_playlist.
    await clean_remote_playlist(user.username, old_name)

    # 2. Update playlist name
    playlist.name = playlist_name
    db.commit()

    # 3. Generate new M3U
    generate_m3u_for_playlist(db, playlist, user.username)

    # 4. Trigger scan
    schedule_playlist_sync(db, user, force_now=True)
    schedule_navidrome_sync(user.id, user.username, delay_seconds=2.0)

    return JSONResponse({"id": playlist.id, "name": playlist.name})


@router.patch("/api/playlists/{playlist_id}/reorder")
async def reorder_playlist_tracks(
    playlist_id: int, body: ReorderRequest, request: Request, db: Session = Depends(get_db)
):
    """Bulk-update track positions for drag-and-drop reorder."""
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    playlist = get_playlist_or_404(db, playlist_id, user)
    if not playlist:
        return JSONResponse({"error": "Playlist not found"}, status_code=404)

    if not playlist_is_editable_by_user(playlist, user):
        return JSONResponse({"error": "This playlist is read-only."}, status_code=403)

    if not body.items:
        return JSONResponse({"ok": True})

    if (
        db.query(database.DownloadJob.id)
        .filter(
            database.DownloadJob.target_modern_playlist_id == playlist_id,
            database.DownloadJob.status.in_(("pending", "processing", "downloading")),
        )
        .first()
    ):
        return JSONResponse({"error": "Wait for the collection import to finish before reordering."}, status_code=409)

    if playlist.is_collaborative and body.revision is None:
        return JSONResponse({"error": "Reload this playlist before reordering."}, status_code=409)
    use_item_ids = all(item.item_id is not None for item in body.items)
    ids = [item.item_id if use_item_ids else str(item.track_id) for item in body.items]
    positions = [item.position for item in body.items]
    current_ids = [
        item.id if use_item_ids else str((serialize_playlist_track(item) or {}).get("id")) for item in playlist.items
    ]
    if Counter(ids) != Counter(current_ids) or sorted(positions) != list(range(1, len(ids) + 1)):
        return JSONResponse(
            {"error": "Reorder must contain every song once with consecutive positions."}, status_code=400
        )
    revision_query = db.query(database.Playlist).filter(database.Playlist.id == playlist_id)
    if body.revision is not None:
        revision_query = revision_query.filter(database.Playlist.revision == body.revision)
    if not revision_query.update({database.Playlist.revision: database.Playlist.revision + 1}):
        db.rollback()
        return JSONResponse({"error": "Playlist changed. Reload and try again."}, status_code=409)

    by_track = defaultdict(list)
    for item in sorted(playlist.items, key=lambda item: (item.position, item.id)):
        by_track[item.id if use_item_ids else str((serialize_playlist_track(item) or {}).get("id"))].append(item)
    for item in body.items:
        by_track[item.item_id if use_item_ids else str(item.track_id)].pop(0).position = item.position

    db.commit()
    sync_edited_playlist(db, playlist)

    return JSONResponse({"ok": True, "revision": playlist.revision})
