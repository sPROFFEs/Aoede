"""
Federation router.

Three groups of endpoints:

1. PUBLISH (token-authenticated, used by REMOTE peers calling us)
   - GET  /api/federation/health
   - GET  /api/federation/stats
   - GET  /api/federation/catalog?after=&limit=
   - GET  /api/federation/stream/{track_id}    (with Range passthrough)

2. ADMIN (cookie-authenticated as admin user, manages peers we trust)
   - GET    /api/admin/federation/instances
   - POST   /api/admin/federation/instances
   - PATCH  /api/admin/federation/instances/{id}
   - DELETE /api/admin/federation/instances/{id}
   - POST   /api/admin/federation/instances/{id}/sync   (manual trigger)
   - GET    /api/admin/federation/service-account
   - POST   /api/admin/federation/service-account/rotate

3. PROXY (regular user, plays a remote track via us)
   - GET /api/federation/{instance_id}/stream/{remote_id}
     (filters out OFFLINE peers — that's the user-experience guarantee)
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import database
import federated_collections
import federation_service
import httpx
import party_service
from aoede_config import settings
from auth import get_current_user, get_password_hash
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from network_security import PinnedAsyncTransport, safe_relay_content_type
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .music import party as party_routes
from .music.core import get_db

router = APIRouter()
logger = logging.getLogger(__name__)


SERVICE_ACCOUNT_USERNAME = "__federation__"
TOKEN_PREFIX_LEN = 12

# How big each chunk we relay through the stream proxy is. 64 KiB
# matches the local /api/stream chunk size and keeps memory steady.
PROXY_CHUNK_BYTES = 64 * 1024

# Throttle window for last_seen_at writes. A peer pings /health every
# minute and may issue many catalog/stream requests during sync — we
# only need ~30s freshness to compute online/idle/offline status, so
# coalesce into one write per peer per 30s and avoid SQLite's writer
# lock contention.
LAST_SEEN_WRITE_INTERVAL_S = 30.0
_last_seen_writes: dict[int, float] = {}

# Hold references to detached `asyncio.create_task` work so Python
# doesn't garbage-collect the coroutine mid-flight (asyncio docs warn
# about this explicitly).
_pending_tasks: set[asyncio.Task] = set()


def _spawn(coro):
    task = asyncio.create_task(coro)
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)
    return task


# === SSRF GUARD =============================================================
#
# The admin can register a remote `base_url` and the federation worker
# will issue authenticated GETs against it (forwarding the bearer token
# to the URL). Without a guard, `http://127.0.0.1:6379/`, AWS metadata
# (`http://169.254.169.254/...`), or other internal hosts could be
# probed via Aoede, leaking the federation token to those services.
#
# We resolve the URL's host to one or more IPs and block any of:
#   - loopback (127/8, ::1)
#   - link-local (169.254/16, fe80::/10)
#   - private RFC1918 + ULA (10/8, 172.16/12, 192.168/16, fc00::/7)
#   - 0.0.0.0 / unspecified
#
# An admin who genuinely needs to federate against a private network
# (homelab over Tailscale, dev) can opt in via env var.
import ipaddress
import socket
from urllib.parse import urlparse

_FEDERATION_ALLOW_PRIVATE = settings.FEDERATION_ALLOW_PRIVATE_HOSTS


def _validate_federation_base_url(url: str) -> str:
    """Returns a normalized URL, or raises HTTPException with a
    user-readable message. Idempotent on already-validated URLs."""
    if not url:
        raise HTTPException(status_code=400, detail="base_url is required")
    url = url.strip().rstrip("/")
    if not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="base_url must be http(s)://")

    parsed = urlparse(url)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise HTTPException(status_code=400, detail="base_url must not contain credentials, query or fragment")
    host = parsed.hostname
    if not host:
        raise HTTPException(status_code=400, detail="base_url has no host")

    if _FEDERATION_ALLOW_PRIVATE:
        return url

    # Resolve and inspect every address — `getaddrinfo` returns AAAA
    # and A records, so a hostname that resolves to BOTH a public IPv4
    # and a private IPv6 (or vice versa) is rejected.
    try:
        addrinfos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise HTTPException(status_code=400, detail=f"Could not resolve host: {e}")

    for af, _, _, _, sockaddr in addrinfos:
        ip_str = sockaddr[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if (
            ip.is_loopback
            or ip.is_link_local
            or ip.is_private
            or ip.is_unspecified
            or ip.is_multicast
            or ip.is_reserved
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Refusing to federate against {host} ({ip_str}): private/loopback/"
                    "link-local addresses are blocked. Set FEDERATION_ALLOW_PRIVATE_HOSTS=1 "
                    "in the env file if you really mean this (e.g. Tailscale homelab)."
                ),
            )
    return url


# ============================================================================
# AUTH HELPERS
# ============================================================================


def _require_admin(user: database.User):
    if not user or not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin only")


def _verify_federation_token(
    db: Session, request: Request, authorization: str | None
) -> database.FederationOutboundPeer:
    """Validate a Bearer token against the federation_outbound_peers
    table.

    Two-tier lookup to defend against the O(N) bcrypt-everything DoS:

    1. Fast path — the token's first 12 chars are stored in an indexed
       `token_prefix` column. We do a single indexed query for that
       prefix and bcrypt-verify only the matching row(s). With
       `secrets.token_urlsafe(40)` collisions on 12 chars are
       astronomically unlikely (>10^21 keyspace), so this is O(1) in
       practice.

    2. Slow path (legacy) — peers issued before migration 021 have
       NULL prefix. We fall back to bcrypting against just those rows.
       Once an admin rotates each token the slow set drains to empty.

    Side-effect: stamp last_seen_at on the matched peer so the admin
    panel can show "online <90s / idle / offline". Writes are
    throttled to one per peer per 30s — a hot peer pinging us every
    second otherwise locks SQLite's writer.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing federation token")
    token = authorization[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Empty federation token")

    from auth import verify_password

    prefix = token[:TOKEN_PREFIX_LEN]
    Peer = database.FederationOutboundPeer

    # Build candidate set: matches on the prefix index PLUS any legacy
    # rows with NULL prefix. The latter set is bounded by the number
    # of pre-migration peers (typically 0–few).
    base_q = db.query(Peer).filter(Peer.revoked == False)  # noqa: E712
    fast_candidates = base_q.filter(Peer.token_prefix == prefix).all()
    legacy_candidates = base_q.filter(Peer.token_prefix.is_(None)).all()

    if not fast_candidates and not legacy_candidates:
        raise HTTPException(status_code=403, detail="Federation publishing disabled")

    matched: database.FederationOutboundPeer | None = None
    for peer in (*fast_candidates, *legacy_candidates):
        try:
            if verify_password(token, peer.token_hash):
                matched = peer
                break
        except Exception:
            continue

    if not matched:
        raise HTTPException(status_code=401, detail="Invalid federation token")

    # Throttle last_seen_at writes. Status (online/idle/offline) is
    # computed against `last_seen_at` with a >=90s "online" window, so
    # 30s staleness is invisible to the UI.
    now_ts = time.time()
    last_write = _last_seen_writes.get(matched.id, 0.0)
    if now_ts - last_write >= LAST_SEEN_WRITE_INTERVAL_S:
        _last_seen_writes[matched.id] = now_ts
        # X-Forwarded-For is trusted ONLY when the deployment is
        # actually behind a reverse proxy that strips/replaces it
        # (cloudflared, nginx with the right headers). In a direct-
        # exposure setup any client can spoof it and pollute the audit
        # trail. Gate on the existing TRUST_PROXY_HEADERS setting.
        from aoede_config import settings as _settings

        ip = None
        if getattr(_settings, "TRUST_PROXY_HEADERS", False):
            fwd = request.headers.get("x-forwarded-for")
            if fwd:
                ip = fwd.split(",")[0].strip()
        if not ip:
            ip = request.client.host if request.client else None
        matched.last_seen_at = datetime.now(timezone.utc)
        matched.last_seen_ip = ip
        matched.last_seen_user_agent = (request.headers.get("user-agent") or "")[:240]
        try:
            db.commit()
        except Exception as e:
            logger.warning("Failed to stamp last_seen_at for peer %s: %s", matched.id, e)
            db.rollback()

    return matched


# ============================================================================
# PUBLISH ENDPOINTS (called BY remote peers)
# ============================================================================


def _peer_viewer(peer, request, *, required=False):
    try:
        depth = int(request.headers.get("x-federation-depth", "0"))
    except ValueError:
        raise HTTPException(400, "Invalid federation depth")
    if depth < 0 or depth >= 8:
        raise HTTPException(508, "Federated collection reference loop")
    request.state.federation_depth = depth
    try:
        user_id = int(request.headers.get("x-party-user-id", "0"))
        username = bytes.fromhex(request.headers.get("x-party-username", "")).decode("utf-8")
        if user_id < 0 or (required and user_id == 0) or (user_id > 0 and not username) or len(username) > 200:
            raise ValueError
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Invalid remote user")
    return SimpleNamespace(
        id=f"peer:{peer.id}:{user_id}",
        username=username,
        is_service_account=False,
        peer_id=peer.id,
        remote_user_id=user_id,
    )


@router.get("/api/federation/users")
@router.get("/api/federation/users/{user_id}")
def federation_users(
    request: Request,
    user_id: int | None = None,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    from . import user as user_routes

    peer = _verify_federation_token(db, request, authorization)
    viewer = _peer_viewer(peer, request)
    if user_id is None:
        return {"users": user_routes.list_local_users(db, viewer)}
    user = db.query(database.User).filter_by(id=user_id, is_active=True, is_service_account=False).first()
    if not user:
        raise HTTPException(404, "User not found")
    return user_routes.serialize_public_profile(db, user, viewer)


@router.get("/api/federation/collections")
def federation_collections(
    request: Request,
    shared: bool = False,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    from .music import playlists

    peer = _verify_federation_token(db, request, authorization)
    viewer = _peer_viewer(peer, request, required=shared)
    items = playlists.fetch_playlist_summaries(
        db, viewer_id=viewer.id, owner_id=viewer.id if shared else None, include_shared=shared, public_only=not shared
    )
    for item in items:
        item["is_editable"] = playlists.playlist_is_editable_by_user(db.get(database.Playlist, item["id"]), viewer)
    return {"collections": items}


async def _collection_item_response(playlist_id, item_id, request, db, *, image=False):
    from .music import playlists, streaming

    user = request.state.federation_user
    playlist = playlists.get_playlist_or_404(db, playlist_id, user)
    if not playlist:
        raise HTTPException(404, "Collection not found")
    item = next((item for item in playlist.items if item.id == item_id), None)
    if not item:
        raise HTTPException(404, "Song not in collection")
    if item.track_id:
        if image:
            response = await streaming.get_cover(item.track_id, request, db)
            if isinstance(response, RedirectResponse):
                return FileResponse(
                    Path(__file__).resolve().parents[2] / "assets/img/default_cover.png", media_type="image/png"
                )
            return response
        return streaming.stream_track_authorized(item.track_id, request, db)
    if item.federated_track:
        track = item.federated_track
        if not image:
            return await _proxy_federated_stream(track.instance_id, track.remote_id, request, db)
        instance = federated_collections.get_instance(db, track.instance_id)
        upstream = f"images/track/{track.remote_id}"
    elif item.remote_instance:
        instance = federated_collections.get_instance(db, item.remote_instance_id)
        upstream = f"collections/{item.remote_playlist_id}/{'images' if image else 'stream'}/{item.remote_item_id}"
    else:
        raise HTTPException(404, "Song source unavailable")
    return await party_routes.relay_party_request(instance, user, 0, "", request, upstream_path=upstream)


@router.get("/api/federation/images/{kind}/{item_id}")
async def federation_image(
    kind: str,
    item_id: int,
    request: Request,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    from . import user as user_routes
    from .music import playlists, streaming

    peer = await run_in_threadpool(_verify_federation_token, db, request, authorization)
    request.state.federation_user = _peer_viewer(peer, request)
    if kind == "avatar":
        user = db.query(database.User).filter_by(id=item_id, is_active=True, is_service_account=False).first()
        if not user:
            raise HTTPException(404, "User not found")
        response = await user_routes.get_avatar(user.username, db)
    elif kind == "track":
        response = await streaming.get_cover(item_id, request, db)
    elif kind == "collection":
        collection = playlists.get_playlist_or_404(db, item_id, request.state.federation_user)
        if not collection:
            raise HTTPException(404, "Collection not found")
        first = min(collection.items, key=lambda item: (item.position, item.id), default=None)
        if first and not first.track_id and not collection.cover_track_id and not collection.cover_path:
            return await _collection_item_response(item_id, first.id, request, db, image=True)
        response = await playlists.get_playlist_cover(item_id, request, db)
        if isinstance(response, RedirectResponse) and re.fullmatch(r"/api/cover/\d+", response.headers["location"]):
            response = await streaming.get_cover(int(response.headers["location"].rsplit("/", 1)[1]), request, db)
    else:
        raise HTTPException(404, "Image not found")
    if isinstance(response, RedirectResponse):
        return FileResponse(
            Path(__file__).resolve().parents[2] / "assets/img/default_cover.png", media_type="image/png"
        )
    return response


@router.api_route("/api/federation/collections/{playlist_id}", methods=["GET"])
@router.api_route("/api/federation/collections/{playlist_id}/{path:path}", methods=["GET", "POST", "DELETE", "PATCH"])
async def federation_collection(
    playlist_id: int,
    request: Request,
    path: str = "",
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    from .music import playlists

    peer = await run_in_threadpool(_verify_federation_token, db, request, authorization)
    viewer = _peer_viewer(peer, request, required=request.method != "GET")
    request.state.federation_user = viewer
    playlist = playlists.get_playlist_or_404(db, playlist_id, viewer)
    if not playlist or not playlist.owner.is_active or playlist.owner.is_service_account:
        raise HTTPException(404, "Collection not found")
    if request.method == "GET" and not path:
        response = await run_in_threadpool(playlists.get_playlist, playlist_id, request, db)
        data = json.loads(response.body)
        data["viewer_member_id"] = viewer.id
        return JSONResponse(data)
    if request.method == "GET" and path == "collaborators":
        return await playlists.list_collaborators(playlist_id, request, db)
    match = re.fullmatch(r"(stream|images)/(\d+)", path)
    if request.method == "GET" and match:
        return await _collection_item_response(playlist_id, int(match[2]), request, db, image=match[1] == "images")
    try:
        if request.method == "POST" and path == "add":
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError
            if payload.get("origin_url"):
                origin_url = peer.peer_url if payload["origin_url"] == "listener" else payload["origin_url"]
                if payload["origin_url"] == "host":
                    original = playlists.get_playlist_or_404(db, int(payload["remote_playlist_id"]), viewer)
                    original_item = (
                        next((item for item in original.items if item.id == int(payload["remote_item_id"])), None)
                        if original
                        else None
                    )
                    if not original_item:
                        raise HTTPException(404, "Song source unavailable")
                    reference = playlists.serialize_playlist_track(original_item)["id"]
                else:
                    origin = federated_collections.instance_for_url(db, origin_url)
                    reference = (
                        f"fedpl_{origin.id}_{int(payload['remote_playlist_id'])}_{int(payload['remote_item_id'])}"
                        if payload.get("remote_playlist_id")
                        else f"fed_{origin.id}_{int(payload['fed_remote_id'])}"
                    )
                payload = {"track_id": reference}
            return await playlists.add_to_playlist(playlist_id, playlists.AddToPlaylistRequest(**payload), request, db)
        if request.method == "PATCH" and path == "reorder":
            return await playlists.reorder_playlist_tracks(
                playlist_id, playlists.ReorderRequest(**await request.json()), request, db
            )
    except (ValidationError, ValueError, TypeError, KeyError):
        raise HTTPException(422, "Invalid collection operation")
    if request.method == "DELETE" and path.startswith("remove/"):
        try:
            item_id = int(request.query_params.get("item_id", "0"))
        except ValueError:
            raise HTTPException(422, "Invalid collection item")
        item = next((item for item in playlist.items if item.id == item_id), None)
        if not item or not playlists.serialize_playlist_track(item):
            raise HTTPException(404, "Song not in collection")
        return await playlists.remove_from_playlist(
            playlist_id,
            str((playlists.serialize_playlist_track(item) or {}).get("id", "")),
            request,
            db,
            item_id=item_id,
        )
    if request.method == "DELETE" and path.startswith("collaborators/"):
        return await playlists.remove_collaborator(playlist_id, path.removeprefix("collaborators/"), request, db)
    raise HTTPException(403, "Only the collection owner can change sharing, invitations or delete it")


@router.get("/api/federation/proxy/{instance_id}/users/{user_id}")
async def federation_proxy_user(instance_id: int, user_id: int, request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not user or user.is_service_account:
        raise HTTPException(401, "Unauthorized")
    instance = federated_collections.get_instance(db, instance_id)
    data = await federated_collections.fetch_remote(instance, f"users/{user_id}", user)
    try:
        result = federated_collections.user_summary(instance, data)
        collections = [
            federated_collections.collection_summary(instance, item)
            for item in data.get("public_playlists", [])
            if isinstance(item, dict) and item.get("is_public")
        ]
        favorites = [
            {
                **federated_collections.track_metadata(track),
                "id": f"fed_{instance.id}_{int(track['id'])}",
                "db_id": None,
                "fed_instance_id": instance.id,
                "fed_remote_id": int(track["id"]),
                "fed_instance_name": instance.name,
                "fed_instance_status": instance.status,
                "source": "federation",
                "is_local": False,
                "thumbnail": f"/api/federation/proxy/{instance.id}/images/track/{int(track['id'])}",
            }
            for track in data.get("favorites", [])
            if int(track["id"]) > 0
        ]
        return {**result, "public_playlists": collections, "favorites": favorites, "stats": data.get("stats") or {}}
    except (ValueError, TypeError, KeyError, OverflowError):
        raise HTTPException(502, "Invalid remote profile")


@router.get("/api/federation/proxy/{instance_id}/images/{kind}/{item_id}")
async def federation_proxy_image(
    instance_id: int, kind: str, item_id: int, request: Request, db: Session = Depends(get_db)
):
    user = get_current_user(request, db)
    if not user or user.is_service_account:
        raise HTTPException(401, "Unauthorized")
    if kind not in {"avatar", "collection", "track"} or item_id <= 0:
        raise HTTPException(404, "Image not found")
    instance = federated_collections.get_instance(db, instance_id)
    return await party_routes.relay_party_request(
        instance, user, 0, "", request, upstream_path=f"images/{kind}/{item_id}"
    )


@router.api_route("/api/federation/proxy/{instance_id}/collections/{playlist_id}", methods=["GET"])
@router.api_route(
    "/api/federation/proxy/{instance_id}/collections/{playlist_id}/{path:path}",
    methods=["GET", "POST", "DELETE", "PATCH"],
)
async def federation_proxy_collection(
    instance_id: int, playlist_id: int, request: Request, path: str = "", db: Session = Depends(get_db)
):
    user = get_current_user(request, db)
    if not user or user.is_service_account:
        raise HTTPException(401, "Unauthorized")
    instance = federated_collections.get_instance(db, instance_id)
    if playlist_id <= 0:
        raise HTTPException(404, "Collection not found")
    if request.method == "GET" and not path:
        return await federated_collections.get_remote_collection(instance, playlist_id, user)
    if request.method == "GET" and path == "collaborators":
        data = await federated_collections.fetch_remote(instance, f"collections/{playlist_id}/collaborators", user)
        return {**data, "is_owner": False}
    if request.method == "POST" and path == "copy":
        return await federated_collections.copy_remote(db, user, instance, playlist_id)
    payload = None
    if request.method == "POST" and path == "add":
        try:
            data = await request.json()
            reference = str(data["track_id"])
            match = re.fullmatch(r"fed(?:pl)?_(\d+)_(\d+)(?:_(\d+))?", reference)
            if match:
                origin = federated_collections.get_instance(db, int(match[1]))
                if match[3]:
                    data = {
                        "origin_url": "host" if origin.id == instance.id else origin.base_url,
                        "remote_playlist_id": int(match[2]),
                        "remote_item_id": int(match[3]),
                    }
                else:
                    data = (
                        {"track_id": int(match[2])}
                        if origin.id == instance.id
                        else {"origin_url": origin.base_url, "fed_remote_id": int(match[2])}
                    )
            elif reference.isdigit() and int(reference) > 0 and db.get(database.Track, int(reference)):
                data = {"origin_url": "listener", "fed_remote_id": int(reference)}
            else:
                raise ValueError
            payload = json.dumps(data).encode()
        except (ValueError, TypeError, KeyError):
            raise HTTPException(422, "Invalid song reference")
    allowed = (
        (request.method == "GET" and re.fullmatch(r"(stream|images)/\d+", path))
        or (request.method == "POST" and path == "add")
        or (request.method == "PATCH" and path == "reorder")
        or (request.method == "DELETE" and (path.startswith("remove/") or path.startswith("collaborators/")))
    )
    if not allowed:
        raise HTTPException(403, "Collection operation not allowed")
    return await party_routes.relay_party_request(
        instance, user, 0, "", request, payload, upstream_path=f"collections/{playlist_id}/{path}"
    )


@router.get("/api/federation/parties")
async def federation_parties(
    request: Request,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    """List active federated party rooms on this instance for peers."""
    peer = await run_in_threadpool(_verify_federation_token, db, request, authorization)
    rooms = (
        db.query(database.PartyRoom)
        .filter(database.PartyRoom.is_federated.is_(True))
        .order_by(database.PartyRoom.created_at.desc())
        .all()
    )
    visible_rooms = [
        party_service.serialize_room(r, party_service.hub.presence(r.id), include_queue=False)
        for r in rooms
        if party_service.visible_to_peer(r, peer)
    ]
    return JSONResponse({"rooms": visible_rooms})


@router.api_route("/api/federation/parties/{room_id}", methods=["GET"])
@router.api_route("/api/federation/parties/{room_id}/{path:path}", methods=["GET", "POST", "DELETE"])
async def federation_party(
    room_id: int,
    request: Request,
    path: str = "",
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    peer = await run_in_threadpool(_verify_federation_token, db, request, authorization)
    try:
        room = party_service.get_room(db, room_id)
        if not party_service.visible_to_peer(room, peer):
            raise party_service.PartyError("Party room not found", 404)
        user_id = int(request.headers.get("x-party-user-id", "0"))
        username = bytes.fromhex(request.headers.get("x-party-username", "")).decode("utf-8")
        if user_id <= 0 or not username or len(username) > 200:
            raise ValueError("Invalid remote listener")
    except party_service.PartyError as exc:
        return party_routes._error(exc)
    except (ValueError, UnicodeError):
        return JSONResponse({"error": "Invalid remote listener"}, status_code=400)

    # Peer/user identity cannot collide with a local owner or another peer.
    user = SimpleNamespace(
        id=f"peer:{peer.id}:{user_id}", username=f"{username} @ {peer.name}", is_service_account=False
    )
    request.state.party_peer_user = user
    method = request.method
    if method == "GET" and path == "":
        return await party_routes.room_detail(room_id, request, db)
    if method == "GET" and path == "events":
        return await party_routes.room_events(room_id, request, db)
    if method == "GET" and path == "tracks":
        return await party_routes.room_track_search(room_id, request, request.query_params.get("q", ""), db)
    if method == "POST" and path == "join":
        return await party_routes.check_join(room_id, request, db)
    try:
        if method == "POST" and path == "queue":
            payload = party_routes.AddTrackRequest(**await request.json())
            if payload.origin_url:
                origin_url = peer.peer_url if payload.origin_url == "listener" else payload.origin_url
                origin = (
                    db.query(database.FederatedInstance)
                    .filter(
                        database.FederatedInstance.base_url.in_([origin_url.rstrip("/"), origin_url.rstrip("/") + "/"]),
                        database.FederatedInstance.enabled.is_(True),
                    )
                    .first()
                    if origin_url
                    else None
                )
                if not origin or not payload.fed_remote_id:
                    return JSONResponse(
                        {
                            "error": "The party host must subscribe to the song's source server. Refresh its federation catalogue first."
                        },
                        status_code=409,
                    )
                payload.track_id = None
                payload.fed_instance_id = origin.id
            return await party_routes.add_queue_track(room_id, payload, request, db)
        if method == "POST" and path == "control":
            payload = party_routes.ControlRequest(**await request.json())
            return await party_routes.control_playback(room_id, payload, request, db)
    except (ValidationError, ValueError, TypeError):
        return JSONResponse({"error": "Invalid party payload"}, status_code=422)
    if method == "GET" and path.startswith("stream/") and path[7:].isdigit():
        try:
            party_service.require_membership(room, user)
            item = next((item for item in room.queue_items if item.id == int(path[7:])), None)
            if not item:
                raise party_service.PartyError("Queue item not found", 404)
            if item.track_id:
                from .music.streaming import stream_track_authorized

                return stream_track_authorized(item.track_id, request, db)
            return await _proxy_federated_stream(item.fed_instance_id, item.fed_remote_id, request, db)
        except party_service.PartyError as exc:
            return party_routes._error(exc)
    if method == "DELETE" and path.startswith("queue/") and path[6:].isdigit():
        return await party_routes.remove_queue_track(room_id, int(path[6:]), request, db)
    return JSONResponse({"error": "Party operation not found"}, status_code=404)


@router.get("/api/federation/health")
def federation_health(
    request: Request,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    """Lightweight probe. The remote calls this every minute; we just
    confirm we're alive and the token is good."""
    _verify_federation_token(db, request, authorization)
    return {"status": "ok", "ts": datetime.now(timezone.utc).isoformat()}


@router.get("/api/federation/stats")
def federation_stats(
    request: Request,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    _verify_federation_token(db, request, authorization)
    total = db.query(database.Track).count()
    return {"total": total}


@router.get("/api/federation/catalog")
def federation_catalog(
    request: Request,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
    after: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    """Paginated catalog dump. The remote sends us a cursor (`after`)
    and we return tracks with id > cursor, ordered by id ASC. The peer
    persists the highest id seen and uses it as the next cursor."""
    _verify_federation_token(db, request, authorization)

    rows = (
        db.query(database.Track).filter(database.Track.id > after).order_by(database.Track.id.asc()).limit(limit).all()
    )
    out = []
    for t in rows:
        out.append(
            {
                "id": t.id,
                "title": t.title,
                "artist": t.artist,
                "album": t.album,
                "duration": t.duration,
                # Cover URL points back at us — peers fetch it on demand.
                "cover_url": f"/api/cover/{t.id}",
            }
        )
    return {"tracks": out, "next_cursor": rows[-1].id if rows else after}


@router.get("/api/federation/stream/{track_id}")
def federation_stream(
    track_id: int,
    request: Request,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    """Direct file stream with Range passthrough. Authenticated by
    federation token (NOT user cookie) so peers can fetch without
    impersonating a real user."""
    _verify_federation_token(db, request, authorization)

    # Defer to the local streaming logic by importing the existing
    # helper. Range header is taken from the original request and
    # forwarded transparently.
    from routers.music.streaming import stream_track_authorized

    return stream_track_authorized(track_id, request, db)


# ============================================================================
# ADMIN CRUD
# ============================================================================


def _serialize_instance(inst: database.FederatedInstance, *, include_token: bool = False) -> dict:
    out = {
        "id": inst.id,
        "name": inst.name,
        "base_url": inst.base_url,
        "enabled": bool(inst.enabled),
        "status": inst.status,
        "last_seen_at": inst.last_seen_at.isoformat() if inst.last_seen_at else None,
        "last_error": inst.last_error,
        "sync_state": inst.sync_state,
        "sync_total": inst.sync_total or 0,
        "sync_done": inst.sync_done or 0,
        "sync_cursor": inst.sync_cursor or 0,
        "last_sync_at": inst.last_sync_at.isoformat() if inst.last_sync_at else None,
        "has_token": bool(inst._api_token),
    }
    if include_token:
        out["api_token"] = inst.api_token
    return out


@router.get("/api/admin/federation/instances")
async def admin_list_instances(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    _require_admin(user)
    rows = db.query(database.FederatedInstance).order_by(database.FederatedInstance.id.asc()).all()
    return [_serialize_instance(r) for r in rows]


@router.post("/api/admin/federation/instances")
async def admin_create_instance(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    _require_admin(user)

    payload = await request.json()
    name = (payload.get("name") or "").strip()
    base_url_raw = (payload.get("base_url") or "").strip()
    api_token = (payload.get("api_token") or "").strip()
    enabled = bool(payload.get("enabled", True))

    if not name or not base_url_raw:
        raise HTTPException(status_code=400, detail="name and base_url are required")
    # SSRF guard: rejects loopback / private / link-local hosts unless
    # FEDERATION_ALLOW_PRIVATE_HOSTS=1 is set.
    base_url = _validate_federation_base_url(base_url_raw)

    inst = database.FederatedInstance(
        name=name,
        base_url=base_url,
        enabled=enabled,
    )
    if api_token:
        inst.api_token = api_token
    db.add(inst)
    db.commit()
    db.refresh(inst)
    return _serialize_instance(inst)


@router.patch("/api/admin/federation/instances/{instance_id}")
async def admin_update_instance(instance_id: int, request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    _require_admin(user)

    inst = db.query(database.FederatedInstance).filter(database.FederatedInstance.id == instance_id).first()
    if not inst:
        raise HTTPException(status_code=404, detail="Not found")

    payload = await request.json()
    if "name" in payload:
        inst.name = (payload["name"] or "").strip() or inst.name
    if "base_url" in payload:
        # Same SSRF guard as create — admin can't sneak a private
        # address in via PATCH after creation.
        inst.base_url = _validate_federation_base_url(payload["base_url"] or "")
    if "enabled" in payload:
        inst.enabled = bool(payload["enabled"])
    if "api_token" in payload and payload["api_token"]:
        inst.api_token = str(payload["api_token"]).strip()

    db.commit()
    return _serialize_instance(inst)


@router.delete("/api/admin/federation/instances/{instance_id}")
async def admin_delete_instance(instance_id: int, request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    _require_admin(user)

    inst = db.query(database.FederatedInstance).filter(database.FederatedInstance.id == instance_id).first()
    if not inst:
        raise HTTPException(status_code=404, detail="Not found")

    # CASCADE on federated_tracks via FK. Drop the instance row.
    db.delete(inst)
    db.commit()
    return {"deleted": instance_id}


@router.post("/api/admin/federation/instances/{instance_id}/sync")
async def admin_sync_instance(instance_id: int, request: Request, db: Session = Depends(get_db)):
    """Manual sync trigger. Returns immediately — sync runs in the
    background and progress is observable via the instance's
    sync_state / sync_done fields."""
    user = get_current_user(request, db)
    _require_admin(user)

    inst = db.query(database.FederatedInstance).filter(database.FederatedInstance.id == instance_id).first()
    if not inst:
        raise HTTPException(status_code=404, detail="Not found")
    if not inst.enabled:
        raise HTTPException(status_code=400, detail="Instance is disabled")

    # Detached background work — must hold a reference to the task or
    # Python may GC the coroutine mid-flight. `_spawn` keeps it alive
    # until completion. (See PEP-3156 / asyncio docs warning on
    # `create_task` return value.)
    _spawn(_run_manual_sync(instance_id))
    return {"status": "scheduled"}


async def _run_manual_sync(instance_id: int):
    db = database.SessionLocal()
    try:
        inst = db.query(database.FederatedInstance).filter(database.FederatedInstance.id == instance_id).first()
        if not inst:
            return
        # Fresh health check before sync — gives the user immediate
        # feedback if the URL/token is wrong.
        await federation_service.check_instance_health(db, inst)
        if federation_service.status_is_playable(inst.status):
            await federation_service.sync_instance(db, inst)
    finally:
        db.close()


# === OUTBOUND PEERS (publishing side) =======================================
#
# Each row in federation_outbound_peers represents a remote instance
# we *let* federate from us. The admin creates one row per peer, gets
# back the cleartext token ONCE, and shares it with the remote admin.
# From then on every incoming federation request stamps that row with
# last_seen_at + last_seen_ip so the admin can see who's online.


def _outbound_status(peer: database.FederationOutboundPeer) -> str:
    if peer.revoked:
        return "revoked"
    if not peer.last_seen_at:
        return "never"
    last = peer.last_seen_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    delta = (datetime.now(timezone.utc) - last).total_seconds()
    if delta <= 90:
        return "online"
    if delta <= 15 * 60:
        return "idle"
    return "offline"


def _serialize_outbound(peer: database.FederationOutboundPeer) -> dict:
    return {
        "id": peer.id,
        "name": peer.name,
        "peer_url": peer.peer_url,
        "status": _outbound_status(peer),
        "revoked": bool(peer.revoked),
        "revoked_at": peer.revoked_at.isoformat() if peer.revoked_at else None,
        "last_seen_at": peer.last_seen_at.isoformat() if peer.last_seen_at else None,
        "last_seen_ip": peer.last_seen_ip,
        "last_seen_user_agent": peer.last_seen_user_agent,
        "created_at": peer.created_at.isoformat() if peer.created_at else None,
    }


@router.get("/api/admin/federation/outbound")
async def admin_list_outbound(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    _require_admin(user)
    rows = db.query(database.FederationOutboundPeer).order_by(database.FederationOutboundPeer.id.asc()).all()
    return [_serialize_outbound(r) for r in rows]


@router.post("/api/admin/federation/outbound")
async def admin_create_outbound(request: Request, db: Session = Depends(get_db)):
    """Issue a new federation token bound to a named peer. Returns the
    cleartext ONCE — the admin must copy it before navigating away."""
    user = get_current_user(request, db)
    _require_admin(user)

    payload = await request.json()
    name = (payload.get("name") or "").strip()
    peer_url = (payload.get("peer_url") or "").strip().rstrip("/") or None
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    if peer_url and not (peer_url.startswith("http://") or peer_url.startswith("https://")):
        raise HTTPException(status_code=400, detail="peer_url must be http(s)://")

    token = secrets.token_urlsafe(40)
    peer = database.FederationOutboundPeer(
        name=name,
        peer_url=peer_url,
        token_hash=get_password_hash(token),
        token_prefix=token[:TOKEN_PREFIX_LEN],
    )
    db.add(peer)
    db.commit()
    db.refresh(peer)
    out = _serialize_outbound(peer)
    out["token"] = token  # plaintext, last time it's ever in the response
    return out


@router.post("/api/admin/federation/outbound/{peer_id}/revoke")
async def admin_revoke_outbound(peer_id: int, request: Request, db: Session = Depends(get_db)):
    """Soft-revoke: token stops working immediately, row stays so the
    admin can still see "this peer was online until X". Use DELETE for
    a permanent removal."""
    user = get_current_user(request, db)
    _require_admin(user)

    peer = db.query(database.FederationOutboundPeer).filter(database.FederationOutboundPeer.id == peer_id).first()
    if not peer:
        raise HTTPException(status_code=404, detail="Not found")
    peer.revoked = True
    peer.revoked_at = datetime.now(timezone.utc)
    db.commit()
    return _serialize_outbound(peer)


@router.delete("/api/admin/federation/outbound/{peer_id}")
async def admin_delete_outbound(peer_id: int, request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    _require_admin(user)

    peer = db.query(database.FederationOutboundPeer).filter(database.FederationOutboundPeer.id == peer_id).first()
    if not peer:
        raise HTTPException(status_code=404, detail="Not found")
    db.delete(peer)
    db.commit()
    return {"deleted": peer_id}


# ============================================================================
# PROXY (regular user listening to a remote track)
# ============================================================================


@router.get("/api/federation/proxy/{instance_id}/stream/{remote_id}")
async def federation_proxy_stream(
    instance_id: int,
    remote_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Stream a remote track through us. Cookie auth (regular user).
    Hard-blocks playback when the peer is offline — that's the
    user-experience guarantee: a remote track that surfaced in search
    a moment ago becomes a 503 here, never a half-played corrupted
    file."""
    user = get_current_user(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="Unauthorized")

    return await _proxy_federated_stream(instance_id, remote_id, request, db)


async def _proxy_federated_stream(instance_id: int, remote_id: int, request: Request, db: Session):
    inst = db.query(database.FederatedInstance).filter(database.FederatedInstance.id == instance_id).first()
    if not inst or not inst.enabled:
        raise HTTPException(status_code=404, detail="Instance not found")
    if not federation_service.status_is_playable(inst.status):
        # 503 + Retry-After so progressive players treat it as a
        # transient outage rather than a hard 404.
        return JSONResponse(
            {"error": "Federated source is offline"},
            status_code=503,
            headers={"Retry-After": "60"},
        )

    # Forward Range header to preserve seeking.
    upstream_headers = {
        "User-Agent": "Aoede-Federation/1.0",
    }
    if inst.api_token:
        upstream_headers["Authorization"] = f"Bearer {inst.api_token}"
    if request.headers.get("range"):
        upstream_headers["Range"] = request.headers["range"]

    upstream_url = inst.base_url.rstrip("/") + f"/api/federation/stream/{remote_id}"

    # Open the upstream stream RIGHT NOW (not lazily inside the
    # generator) so we can inspect the upstream response status and
    # headers BEFORE we commit to a status code on our own response.
    # This avoids the previous bug where we returned a 200/206 wrapper
    # around an upstream 4xx — the browser saw an empty body and
    # raised a generic media error.
    upstream_client = httpx.AsyncClient(
        timeout=30.0,
        transport=PinnedAsyncTransport(allow_private=settings.FEDERATION_ALLOW_PRIVATE_HOSTS),
        trust_env=False,
    )
    try:
        upstream_req = upstream_client.build_request("GET", upstream_url, headers=upstream_headers)
        upstream_resp = await upstream_client.send(upstream_req, stream=True)
    except Exception as e:
        await upstream_client.aclose()
        logger.warning("Federation upstream connect failed for inst=%s remote=%s: %s", instance_id, remote_id, e)
        return JSONResponse(
            {"error": "Could not reach federated source"},
            status_code=502,
        )

    if upstream_resp.status_code >= 400:
        # Read at most 256 bytes of the error body for the log; bound
        # the read so a malicious peer can't OOM us with a huge body.
        body_preview = b""
        try:
            async for chunk in upstream_resp.aiter_bytes(256):
                body_preview = chunk
                break
        except Exception:
            pass
        await upstream_resp.aclose()
        await upstream_client.aclose()
        logger.warning(
            "Federation upstream rejected inst=%s remote=%s: HTTP %s — %r",
            instance_id,
            remote_id,
            upstream_resp.status_code,
            body_preview,
        )
        return JSONResponse(
            {"error": f"Upstream returned {upstream_resp.status_code}"},
            status_code=502,
        )

    content_type = safe_relay_content_type(upstream_resp.headers.get("content-type"))
    if not content_type:
        await upstream_resp.aclose()
        await upstream_client.aclose()
        return JSONResponse({"error": "Federated source returned unsupported content"}, status_code=502)

    # Forward the headers the audio element actually cares about.
    forwarded_headers = {}
    for key in ("content-type", "content-length", "content-range", "accept-ranges"):
        if key in upstream_resp.headers:
            forwarded_headers[key.title()] = upstream_resp.headers[key]
    if "Accept-Ranges" not in forwarded_headers:
        forwarded_headers["Accept-Ranges"] = "bytes"

    forwarded_headers["Content-Type"] = content_type
    media_type = content_type
    upstream_status = upstream_resp.status_code  # 200 or 206

    async def _streamer():
        # Body-only generator. Cleanup is delegated to the
        # BackgroundTask below so it ALWAYS runs — including when the
        # client disconnects before we yield the first chunk (in which
        # case this generator's `finally` would never have executed).
        try:
            async for chunk in upstream_resp.aiter_bytes(PROXY_CHUNK_BYTES):
                yield chunk
        except Exception as e:
            logger.warning("Federation stream interrupted for inst=%s remote=%s: %s", instance_id, remote_id, e)

    async def _cleanup_upstream():
        # Idempotent close — fine to call multiple times, fine if the
        # streamer already broke out. Without this, an early-disconnect
        # client leaks the httpx.AsyncClient + the authenticated peer
        # session indefinitely.
        try:
            await upstream_resp.aclose()
        except Exception:
            pass
        try:
            await upstream_client.aclose()
        except Exception:
            pass

    return StreamingResponse(
        _streamer(),
        media_type=media_type,
        status_code=upstream_status,
        headers=forwarded_headers,
        background=BackgroundTask(_cleanup_upstream),
    )
