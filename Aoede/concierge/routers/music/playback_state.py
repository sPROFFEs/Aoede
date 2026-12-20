"""
Persistent playback queue state per user.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

import database
import library_service
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from limiter import limiter
from pydantic import BaseModel, Field
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from .core import get_current_user_safe, get_db

router = APIRouter()

MAX_QUEUE_ITEMS = 500
MAX_TRACK_PAYLOAD_CHARS = 4000


class PlaybackQueueStateRequest(BaseModel):
    manual_queue: list[dict[str, Any]] = Field(default_factory=list)
    context_queue: list[dict[str, Any]] = Field(default_factory=list)
    original_matches_context: bool = False
    original_context_queue: list[dict[str, Any]] = Field(default_factory=list)
    current_track: dict[str, Any] | None = None
    current_view_name: str | None = None
    current_view_param: Any = None
    context_index: int = -1
    shuffle_mode: bool = False
    repeat_mode: str = "off"
    current_time: float | int = 0
    duration: float | int = 0
    was_playing: bool = False
    volume: float | None = None
    persist_enabled: bool = True


def _safe_json_loads(raw: str | None, fallback):
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except Exception:
        return fallback


def _isoformat(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime) and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _trim_track_payload(track: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(track, dict):
        return None

    allowed_keys = {
        "id",
        "db_id",
        "title",
        "artist",
        "album",
        "duration",
        "thumbnail",
        "source",
        "is_local",
        "mix_key",
        "fed_instance_id",
        "fed_remote_id",
        "stream_url",
    }
    trimmed = {key: track.get(key) for key in allowed_keys if key in track}
    encoded = json.dumps(trimmed, ensure_ascii=False)
    if len(encoded) > MAX_TRACK_PAYLOAD_CHARS:
        trimmed.pop("thumbnail", None)
    return trimmed


def _trim_queue(raw_queue: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(raw_queue, list):
        return []
    trimmed = []
    for item in raw_queue[:MAX_QUEUE_ITEMS]:
        track = _trim_track_payload(item)
        if track:
            trimmed.append(track)
    return trimmed


def _serialize_state(row: database.PlaybackQueueState | None):
    if not row:
        return {
            "manual_queue": [],
            "context_queue": [],
            "original_context_queue": [],
            "current_track": None,
            "current_view_name": None,
            "current_view_param": None,
            "context_index": -1,
            "shuffle_mode": False,
            "repeat_mode": "off",
            "current_time": 0,
            "duration": 0,
            "was_playing": False,
            "volume": None,
            "persist_enabled": True,
            "updated_at": None,
        }

    return {
        "manual_queue": _safe_json_loads(row.manual_queue_json, []),
        "context_queue": _safe_json_loads(row.context_queue_json, []),
        "original_context_queue": _safe_json_loads(row.original_context_queue_json, []),
        "current_track": _safe_json_loads(row.current_track_json, None),
        "current_view_name": row.current_view_name,
        "current_view_param": _safe_json_loads(row.current_view_param_json, None),
        "context_index": row.context_index if row.context_index is not None else -1,
        "shuffle_mode": bool(row.shuffle_mode),
        "repeat_mode": row.repeat_mode or "off",
        "current_time": row.current_time or 0,
        "duration": row.duration or 0,
        "was_playing": bool(row.was_playing),
        "volume": row.volume if row.volume is not None else None,
        "persist_enabled": True,
        "updated_at": _isoformat(row.updated_at),
    }


@router.get("/api/playback/queue-state")
def get_playback_queue_state(request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    row = db.query(database.PlaybackQueueState).filter(database.PlaybackQueueState.user_id == user.id).first()
    return JSONResponse(_serialize_state(row))


def _save_fields(db, user_id, values):
    state = database.PlaybackQueueState
    statement = insert(state).values(user_id=user_id, **values)
    db.execute(
        statement.on_conflict_do_update(
            index_elements=[state.user_id], set_={key: statement.excluded[key] for key in values}
        )
    )
    db.commit()


@router.put("/api/playback/queue-state")
def save_playback_queue_state(payload: PlaybackQueueStateRequest, request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    if not payload.persist_enabled:
        db.query(database.PlaybackQueueState).filter_by(user_id=user.id).delete(synchronize_session=False)
        db.commit()
        return JSONResponse({"status": "disabled"})

    # An insert with conflict handling avoids loading the old queue and racing
    # a first volume save from another request.
    context = json.dumps(_trim_queue(payload.context_queue), ensure_ascii=False)
    stamp = datetime.now(timezone.utc).replace(tzinfo=None)
    values = dict(
        manual_queue_json=json.dumps(_trim_queue(payload.manual_queue), ensure_ascii=False),
        context_queue_json=context,
        original_context_queue_json=(
            context
            if payload.original_matches_context or payload.original_context_queue == payload.context_queue
            else json.dumps(_trim_queue(payload.original_context_queue), ensure_ascii=False)
        ),
        current_track_json=json.dumps(_trim_track_payload(payload.current_track), ensure_ascii=False),
        current_view_name=(payload.current_view_name or "")[:120] or None,
        current_view_param_json=json.dumps(payload.current_view_param, ensure_ascii=False),
        context_index=payload.context_index,
        shuffle_mode=payload.shuffle_mode,
        repeat_mode=(payload.repeat_mode or "off")[:20],
        current_time=max(0, int(payload.current_time)),
        duration=max(0, int(payload.duration)),
        was_playing=payload.was_playing,
        updated_at=stamp,
    )
    if payload.volume is not None:
        values["volume"] = max(0.0, min(1.0, payload.volume))
    # Legacy clients resend an identical snapshot every ten seconds in pause.
    if not payload.was_playing and request and request.headers.get("user-agent", "").startswith("AoedeAndroid/"):
        state = database.PlaybackQueueState
        existing = db.query(state).filter_by(user_id=user.id).first()
        if existing and all(getattr(existing, key) == value for key, value in values.items() if key != "updated_at"):
            return JSONResponse(
                {"status": "saved", "updated_at": _isoformat(existing.updated_at), "progress_sync": True}
            )
    _save_fields(db, user.id, values)
    return JSONResponse({"status": "saved", "updated_at": _isoformat(stamp), "progress_sync": True})


class PlaybackProgress(BaseModel):
    updated_at: datetime
    current_time: int = Field(ge=0, le=2**31 - 1)
    was_playing: bool


@router.post("/api/playback/queue-state/progress")
def save_playback_progress(payload: PlaybackProgress, request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    stamp = datetime.now(timezone.utc).replace(tzinfo=None)
    state = database.PlaybackQueueState
    changed = (
        db.query(state)
        .filter(state.user_id == user.id, state.updated_at == payload.updated_at)
        .update(
            {
                state.current_time: payload.current_time,
                state.was_playing: payload.was_playing,
                state.updated_at: stamp,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    if not changed:
        return JSONResponse({"error": "Queue has changed"}, status_code=409)
    return JSONResponse({"status": "saved", "updated_at": _isoformat(stamp), "progress_sync": True})


@router.delete("/api/playback/queue-state")
def clear_playback_queue_state(request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    # Natural completion clears the queue, not the listener's volume preference.
    db.query(database.PlaybackQueueState).filter_by(user_id=user.id).update(
        {
            "manual_queue_json": None,
            "context_queue_json": None,
            "original_context_queue_json": None,
            "current_track_json": None,
            "current_view_name": None,
            "current_view_param_json": None,
            "context_index": -1,
            "shuffle_mode": False,
            "repeat_mode": "off",
            "current_time": 0,
            "duration": 0,
            "was_playing": False,
            "updated_at": datetime.now(timezone.utc).replace(tzinfo=None),
        },
        synchronize_session=False,
    )
    db.commit()
    return JSONResponse({"status": "cleared"})


class VolumeRequest(BaseModel):
    volume: float


@router.get("/api/playback/volume")
def get_playback_volume(request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    volume = db.query(database.PlaybackQueueState.volume).filter_by(user_id=user.id).scalar()
    return JSONResponse({"volume": volume})


@router.put("/api/playback/volume")
def save_playback_volume(payload: VolumeRequest, request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    volume = max(0.0, min(1.0, payload.volume))
    # A volume change is independent of the queue revision used for progress.
    _save_fields(db, user.id, {"volume": volume})
    return JSONResponse({"status": "saved", "volume": volume})


class DeviceState(BaseModel):
    device: UUID
    platform: Literal["Android", "Web"]
    track: int = Field(default=0, ge=0, le=2**63 - 1)
    position: int = Field(default=0, ge=0, le=2**31 - 1)
    playing: bool = False
    target: UUID | None = None
    expected: int = 0
    action: Literal["take", "play", "pause", "nexttrack", "previoustrack"] | None = None


# Single-worker deployment. Sessions and commands expire rather than surviving a restart.
_devices = {}
_device_lock = threading.Lock()


@router.post("/api/playback/devices")
@limiter.limit("60/minute")
def exchange_devices(payload: DeviceState, request: Request, db: Session = Depends(get_db)):
    user = get_current_user_safe(db, request)
    if not user:
        raise HTTPException(401)
    uid = user.id
    now = time.monotonic()
    response = {}
    with _device_lock:
        for key in [key for key, row in _devices.items() if now - row["seen"] > 18]:
            del _devices[key]
        key = uid, payload.device
        peers = {dev: row for (owner, dev), row in _devices.items() if owner == uid and dev != payload.device}
        if len(peers) >= 12 or (key not in _devices and len(_devices) >= 4096):
            raise HTTPException(429)
        if payload.action:
            peer = peers.get(payload.target)
            if not peer or payload.expected != peer["track"]:
                raise HTTPException(409, "Device or track changed")
            if payload.action == "take":
                if not peer["track"]:
                    raise HTTPException(409, "Select a library track")
                response.update(
                    position=peer["position"] + (int((now - peer["seen"]) * 1000) if peer["playing"] else 0),
                    playing=peer["playing"],
                )
            else:
                peer["command"] = (payload.action, now)
        prev = _devices.get(key, {})
        cmd, sent = prev.get("command", (None, 0))
        if cmd and now - sent < 10 and prev.get("track") == payload.track:
            response["command"] = cmd
        _devices[key] = dict(
            platform=payload.platform, track=payload.track, playing=payload.playing, position=payload.position, seen=now
        )
        peers = {dev: row.copy() for dev, row in peers.items()}
    ids = {row["track"] for row in peers.values() if row["track"]}
    songs = {t.id: t for t in db.query(database.Track).filter(database.Track.id.in_(ids))} if ids else {}
    if payload.action == "take":
        song = songs.get(payload.expected)
        if not song:
            raise HTTPException(404)
        response["track"] = library_service.serialize_track(song)
    response["devices"] = [
        dict(
            device=str(dev),
            name=f"{row['platform']} · {str(dev)[:4]}",
            track=row["track"],
            playing=row["playing"],
            title=(songs[row["track"]].title or "Track") if row["track"] in songs else "Idle",
        )
        for dev, row in peers.items()
    ]
    return JSONResponse(response, headers={"Cache-Control": "private, no-store"})
