from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.metadata
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
import yt_dlp
from auth_browser import manager as auth_browser_manager
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

# Raw HTTP logs include query credentials, signed paths and provider keys.
for _http_logger in ("uvicorn.access", "httpx", "httpcore"):
    logging.getLogger(_http_logger).setLevel(logging.WARNING)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("aoede.downloader_worker")

DOWNLOAD_ROOT = Path(os.getenv("DOWNLOAD_ROOT", "/downloads")).resolve()
TOKEN_FILE = DOWNLOAD_ROOT / ".worker-token"
MAX_COOKIE_BYTES = 1024 * 1024
MAX_LOG_LENGTH = 2000
TERMINAL_JOB_TTL_SECONDS = max(300, int(os.getenv("TERMINAL_JOB_TTL_SECONDS", "3600")))
JOB_TIMEOUT_SECONDS = max(60, int(os.getenv("JOB_TIMEOUT_SECONDS", "2400")))
SPOTIFLAC_SESSION_REFRESH_INTERVAL_SECONDS = min(
    3600,
    max(60, int(os.getenv("SPOTIFLAC_SESSION_REFRESH_INTERVAL_SECONDS", "900"))),
)
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".flac", ".opus", ".ogg", ".wav", ".aac", ".webm"}
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
PERCENT_RE = re.compile(r"(?<!\d)(\d{1,3}(?:\.\d+)?)%")
SPOTIFLAC_PROVIDERS = {
    "tidal": {"extension": "tidal-web", "service": "ext:tidal-web", "label": "TIDAL"},
    "qobuz": {"extension": "qobuz-web", "service": "ext:qobuz-web", "label": "Qobuz"},
    "deezer": {"extension": "deezer", "service": "ext:deezer", "label": "Deezer"},
    "amazon": {"extension": "amazon", "service": "ext:amazon", "label": "Amazon Music"},
}
SPOTIFLAC_AUTH_LOCKS = {provider: asyncio.Lock() for provider in SPOTIFLAC_PROVIDERS}
SPOTIFLAC_SESSION_LOCKS = {provider: threading.Lock() for provider in SPOTIFLAC_PROVIDERS}
SPOTIFLAC_PENDING_AUTH: dict[str, dict[str, str | float]] = {}
SPOTIFLAC_AUTH_CALLBACK_TTL_SECONDS = 300
SPOTIFLAC_RETRY_AFTER: dict[str, float] = {}
SESSION_HEALTH: dict[str, dict] = {}


def _session_failed(provider, *, idle=False):
    health = SESSION_HEALTH.setdefault(provider, {})
    failures = min(7, health.get("failures", 0) + 1)
    base = SPOTIFLAC_SESSION_REFRESH_INTERVAL_SECONDS if idle else 60
    delay = min(3600, base * 2 ** (failures - 1))
    SPOTIFLAC_RETRY_AFTER[provider] = time.monotonic() + delay
    health.update(failures=failures, retry_at=int(time.time()) + delay)


def _session_ok(provider, renewed=False):
    health = SESSION_HEALTH.setdefault(provider, {})
    health.update(failures=0, retry_at=None)
    if renewed:
        health["last_renewal"] = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    SPOTIFLAC_RETRY_AFTER.pop(provider, None)


class DownloadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=4096)
    spotify_client_id: str | None = Field(default=None, max_length=512)
    spotify_client_secret: str | None = Field(default=None, max_length=512)
    youtube_cookies: str | None = Field(default=None, max_length=MAX_COOKIE_BYTES)

    @field_validator("job_id")
    @classmethod
    def validate_job_id(_cls, value: str) -> str:
        if not JOB_ID_RE.fullmatch(value):
            raise ValueError("job_id contains unsupported characters")
        return value

    @field_validator("url")
    @classmethod
    def validate_url(_cls, value: str) -> str:
        value = value.strip()
        if value.startswith("ytsearch1:"):
            return value
        if not value.startswith(("https://", "http://")):
            raise ValueError("only HTTP(S) media URLs are accepted")
        return value


class ProviderGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grant: str = Field(min_length=16, max_length=4096)

    @field_validator("grant")
    @classmethod
    def validate_grant(_cls, value: str) -> str:
        value = value.strip()
        if not value or any(char.isspace() for char in value):
            raise ValueError("grant is malformed")
        return value


class BrowserStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=1, max_length=4096)


class BrowserOpenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=8, max_length=128)
    url: str = Field(min_length=1, max_length=4096)


class JobCancelled(RuntimeError):
    pass


class JobState:
    def __init__(self, request: DownloadRequest):
        self.request = request
        self.status = "pending"
        self.progress = 0
        self.message = "Queued"
        self.engine: str | None = None
        self.error: str | None = None
        self.error_type: str | None = None
        self.fallback_reasons: list[str] = []
        self.files: list[str] = []
        self.created_at = time.time()
        self.updated_at = self.created_at
        self.deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
        self.cancel_event = threading.Event()
        self.lock = threading.RLock()

    def update(self, **values) -> None:
        with self.lock:
            for key, value in values.items():
                setattr(self, key, value)
            self.updated_at = time.time()

    def append_fallback(self, reason: str | None) -> None:
        reason = (reason or "").strip()
        if not reason:
            return
        with self.lock:
            clipped = _redact_output(reason, self.request)[-500:]
            if clipped not in self.fallback_reasons:
                self.fallback_reasons.append(clipped)
            self.updated_at = time.time()

    def serialize(self) -> dict:
        with self.lock:
            return {
                "job_id": self.request.job_id,
                "status": self.status,
                "progress": self.progress,
                "message": self.message,
                "engine": self.engine,
                "error": self.error,
                "error_type": self.error_type,
                "fallback_reasons": list(self.fallback_reasons),
                "files": list(self.files),
                "created_at": self.created_at,
                "updated_at": self.updated_at,
            }


app = FastAPI(title="Aoede Downloader Worker", docs_url=None, redoc_url=None, openapi_url=None)
jobs: dict[str, JobState] = {}
jobs_lock = threading.RLock()
executor = ThreadPoolExecutor(max_workers=max(1, int(os.getenv("CONCURRENT_DOWNLOADS", "3"))))
spotiflac_refresh_task: asyncio.Task | None = None


def _ensure_token() -> str:
    DOWNLOAD_ROOT.mkdir(parents=True, exist_ok=True)
    if not TOKEN_FILE.exists():
        temporary = TOKEN_FILE.with_suffix(".tmp")
        temporary.write_text(secrets.token_urlsafe(48), encoding="utf-8")
        os.chmod(temporary, 0o640)
        os.replace(temporary, TOKEN_FILE)
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def require_auth(authorization: str | None = Header(default=None)) -> None:
    expected = _ensure_token()
    supplied = ""
    if authorization and authorization.startswith("Bearer "):
        supplied = authorization[7:].strip()
    if not supplied or not secrets.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Invalid worker token")


def _package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "unavailable"


def _installed_extensions() -> dict[str, str]:
    result = {}
    root = Path.home() / ".spotiflac" / "extensions"
    for manifest_path in root.glob("*/manifest.json"):
        try:
            import json

            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            result[str(manifest.get("name") or manifest_path.parent.name)] = str(manifest.get("version") or "unknown")
        except Exception:
            continue
    return result


def _spotiflac_provider(provider: str) -> dict[str, str]:
    definition = SPOTIFLAC_PROVIDERS.get((provider or "").strip().lower())
    if not definition:
        raise HTTPException(status_code=404, detail="Unknown SpotiFLAC provider")
    return definition


def _spotiflac_client(provider: str):
    definition = _spotiflac_provider(provider)
    manifest_path = Path.home() / ".spotiflac" / "extensions" / definition["extension"] / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if str(manifest.get("name") or "") != definition["extension"]:
            raise ValueError("extension manifest name mismatch")
        signed_session = manifest.get("signedSession") or {}
        if signed_session.get("baseUrl") != "https://api.zarz.moe/v2":
            raise ValueError("extension signed-session endpoint is not trusted")
        from SpotiFLAC.extensions.runtime_features import signed_session_client

        client = signed_session_client(manifest)
        if client is None:
            raise ValueError("extension does not provide signed-session support")
        return client
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Could not initialize SpotiFLAC provider %s: %s", provider, type(exc).__name__)
        raise HTTPException(status_code=503, detail="SpotiFLAC provider runtime is unavailable") from exc


def _spotiflac_provider_status(provider: str) -> dict:
    definition = _spotiflac_provider(provider)
    try:
        client = _spotiflac_client(provider)
    except HTTPException as exc:
        return {
            "provider": provider,
            "label": definition["label"],
            "service": definition["service"],
            "status": "unavailable",
            "connected": False,
            "error": str(exc.detail),
        }
    return {
        "provider": provider,
        "label": definition["label"],
        "service": definition["service"],
        "status": "connected" if client.authenticated else "disconnected",
        "connected": bool(client.authenticated),
        "expires_at": client.expires_at,
        "refresh_after": client.refresh_after,
        "session_health": SESSION_HEALTH.get(provider, {}).copy(),
        "capabilities": list(client.capabilities or []),
    }


def _spotiflac_challenge_url(client, provider: str) -> str:
    """Build the callback-bearing URL required by signedSession@1."""
    challenge_id = str(client.pending_challenge_id or "").strip()
    if not challenge_id:
        raise RuntimeError("provider bootstrap returned no challenge")

    callback_token = secrets.token_urlsafe(32)
    callback_url = f"http://127.0.0.1:8081/providers/{provider}/auth/callback?{urlencode({'token': callback_token})}"
    callback_parts = list(urlparse(callback_url))
    callback_query = dict(parse_qsl(callback_parts[4]))
    callback_query["cb_version"] = "v2grant"
    callback_query["state"] = str(client.namespace)
    callback_parts[4] = urlencode(callback_query)

    challenge_path = str(client.endpoints.get("challenge") or "/challenge")
    challenge_parts = list(urlparse(f"{client.base_url}{challenge_path}"))
    challenge_query = dict(parse_qsl(challenge_parts[4]))
    challenge_query["id"] = challenge_id
    challenge_query["cb"] = urlunparse(callback_parts)
    challenge_parts[4] = urlencode(challenge_query)

    SPOTIFLAC_PENDING_AUTH[provider] = {
        "token": callback_token,
        "state": str(client.namespace),
        "expires_at": time.time() + SPOTIFLAC_AUTH_CALLBACK_TTL_SECONDS,
    }
    return urlunparse(challenge_parts)


def _verification_result_page(message: str, *, success: bool, status_code: int = 200) -> HTMLResponse:
    title = "Verification complete" if success else "Verification failed"
    color = "#1ed760" if success else "#ff5c5c"
    body = (
        "You can return to Aoede and select Check verification."
        if success
        else "Return to Aoede and start a new verification session."
    )
    return HTMLResponse(
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' "
        "content='width=device-width,initial-scale=1'><title>Aoede provider verification</title>"
        "<style>body{margin:0;background:#101215;color:#f5f7fa;font:16px system-ui;display:grid;"
        "min-height:100vh;place-items:center}.card{max-width:34rem;padding:2rem;border:1px solid #343942;"
        "border-radius:1rem;background:#181b20}h1{color:"
        + color
        + ";margin-top:0}p{line-height:1.5;color:#bac2ce}</style></head><body><main class='card'>"
        f"<h1>{title}</h1><p>{message}</p><p>{body}</p></main></body></html>",
        status_code=status_code,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
        },
    )


def _disconnect_marker(provider: str) -> Path:
    return Path.home() / ".spotiflac" / f".aoede-disconnected-{provider}"


def _manual_connection_succeeded(provider: str) -> None:
    _disconnect_marker(provider).unlink(missing_ok=True)
    _session_ok(provider, renewed=True)
    SPOTIFLAC_PENDING_AUTH.pop(provider, None)


async def _prepare_spotiflac_session(provider: str, *, allow_start: bool) -> bool:
    """Called under the provider job lock. Never open a browser or consume a manual challenge."""
    if _disconnect_marker(provider).exists():
        return False
    if SPOTIFLAC_PENDING_AUTH.get(provider, {}).get("expires_at", 0) > time.time():
        return False
    if time.monotonic() < SPOTIFLAC_RETRY_AFTER.get(provider, 0):
        return False
    try:
        client = _spotiflac_client(provider)
        try:
            async with asyncio.timeout(5):
                was_connected = client.authenticated
                if was_connected:
                    await client.ensure_session()
                elif allow_start:
                    # Only a successful non-interactive bootstrap can unlock a download.
                    if await client.bootstrap() is not True:
                        SPOTIFLAC_RETRY_AFTER[provider] = time.monotonic() + 300
                        return False
                else:
                    return False
                if client.authenticated:
                    _session_ok(provider, renewed=not was_connected)
                    return True
        finally:
            with suppress(Exception):
                await client.aclose()
    except Exception as exc:
        logger.warning("Provider session check failed for %s (%s)", provider, type(exc).__name__)
    _session_failed(provider)
    return False


@asynccontextmanager
async def _spotiflac_session_guard(provider: str):
    """Coordinate async session mutation with synchronous SpotiFLAC jobs."""
    lock = SPOTIFLAC_SESSION_LOCKS[provider]
    while not lock.acquire(blocking=False):
        await asyncio.sleep(0.1)
    try:
        yield
    finally:
        lock.release()


async def _refresh_spotiflac_sessions_once() -> dict[str, str]:
    results = {}
    for provider in SPOTIFLAC_PROVIDERS:
        async with SPOTIFLAC_AUTH_LOCKS[provider]:
            async with _spotiflac_session_guard(provider):
                if _disconnect_marker(provider).exists():
                    results[provider] = "disconnected"
                    continue
                if (
                    time.monotonic() < SPOTIFLAC_RETRY_AFTER.get(provider, 0)
                    or SPOTIFLAC_PENDING_AUTH.get(provider, {}).get("expires_at", 0) > time.time()
                ):
                    results[provider] = "deferred"
                    continue
                try:
                    client = _spotiflac_client(provider)
                except HTTPException:
                    results[provider] = "unavailable"
                    continue
                try:
                    if not client.authenticated:
                        results[provider] = "disconnected"
                        continue
                    previous_session = client.session_id
                    previous_expiry = client.expires_at
                    async with asyncio.timeout(10):
                        await client.ensure_session()
                    refreshed = client.session_id != previous_session or client.expires_at != previous_expiry
                    _session_ok(provider, refreshed)
                    results[provider] = "refreshed" if refreshed else "current"
                    if refreshed:
                        logger.info("Refreshed SpotiFLAC provider session: %s", provider)
                except Exception as exc:
                    results[provider] = "refresh_failed"
                    _session_failed(provider, idle=True)
                    logger.warning("Provider refresh failed for %s (%s)", provider, type(exc).__name__)
                finally:
                    with suppress(Exception):
                        await client.aclose()
    return results


async def _spotiflac_session_refresh_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(_prune_terminal_jobs)
            await _refresh_spotiflac_sessions_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected SpotiFLAC session refresh failure")
        await asyncio.sleep(SPOTIFLAC_SESSION_REFRESH_INTERVAL_SECONDS)


@app.on_event("startup")
async def startup() -> None:
    global spotiflac_refresh_task
    _ensure_token()
    (DOWNLOAD_ROOT / "jobs").mkdir(parents=True, exist_ok=True)
    # A container restart invalidates any previous remote desktop session, but
    # keeps the persistent Chromium profile and provider state intact.
    auth_browser_manager.cleanup_stale()
    if spotiflac_refresh_task is None or spotiflac_refresh_task.done():
        spotiflac_refresh_task = asyncio.create_task(
            _spotiflac_session_refresh_loop(),
            name="spotiflac-session-refresh",
        )


@app.on_event("shutdown")
async def shutdown() -> None:
    global spotiflac_refresh_task
    auth_browser_manager.stop()
    if spotiflac_refresh_task is None:
        return
    spotiflac_refresh_task.cancel()
    with suppress(asyncio.CancelledError):
        await spotiflac_refresh_task
    spotiflac_refresh_task = None


SOURCE_HASHES = {
    name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
    for name in ("worker.py", "auth_browser.py", "requirements.txt", "requirements-spotdl.txt")
}


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "source_hashes": SOURCE_HASHES,
        "browser": auth_browser_manager.status(),
        "versions": {
            "yt-dlp": _package_version("yt-dlp"),
            "spotdl": _package_version("spotdl"),
            "SpotiFLAC": _package_version("SpotiFLAC"),
        },
        "extensions": _installed_extensions(),
    }


@app.get("/status", dependencies=[Depends(require_auth)])
def status() -> dict:
    _prune_terminal_jobs()
    with jobs_lock:
        active = sum(1 for job in jobs.values() if job.status in {"pending", "running"})
        failed = sum(1 for job in jobs.values() if job.status == "failed")
    return {**health(), "active_jobs": active, "failed_jobs": failed}


@app.get("/providers", dependencies=[Depends(require_auth)])
def provider_statuses() -> dict:
    return {"providers": [_spotiflac_provider_status(provider) for provider in SPOTIFLAC_PROVIDERS]}


@app.post("/browser/start", dependencies=[Depends(require_auth)], status_code=202)
def start_auth_browser(request: BrowserStartRequest) -> dict:
    """Start the private browser used for manual provider verification."""
    try:
        return auth_browser_manager.start(request.provider, request.url).serialize()
    except RuntimeError as exc:
        if str(exc) == "auth_browser_already_running":
            raise HTTPException(status_code=409, detail="auth_browser_already_running") from exc
        logger.warning(
            "Authentication browser startup failed for provider %s: %s", request.provider, type(exc).__name__
        )
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class NativeBrowserInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    session_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,128}$")
    action: str = Field(pattern=r"^(click|text|key|scroll)$")
    x: float = Field(default=0, ge=0, le=2560)
    y: float = Field(default=0, ge=0, le=1600)
    delta: float = Field(default=0, ge=-1200, le=1200)
    text: str = Field(default="", max_length=2048)
    key: str = Field(default="", max_length=20)


@app.get("/browser/native/frame", dependencies=[Depends(require_auth)])
def native_browser_frame(session_id: str = Query(pattern=r"^[A-Za-z0-9_-]{8,128}$")):
    try:
        started = time.monotonic()
        try:
            data = auth_browser_manager.native_view(session_id)
        except (OSError, RuntimeError):
            if time.monotonic() - started > 1:
                raise
            time.sleep(0.15)
            data = auth_browser_manager.native_view(session_id)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    except ValueError as exc:
        raise HTTPException(400, "Browser session unavailable") from exc
    except Exception as exc:
        raise HTTPException(503, "Browser frame not ready") from exc


@app.post("/browser/native/input", dependencies=[Depends(require_auth)])
def native_browser_input(body: NativeBrowserInput):
    try:
        auth_browser_manager.native_view(body.session_id, body.model_dump(exclude={"session_id"}))
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(400, "Invalid browser input or session") from exc
    except Exception as exc:
        raise HTTPException(503, "Browser input unavailable") from exc


@app.get("/browser/status", dependencies=[Depends(require_auth)])
def auth_browser_status() -> dict:
    return auth_browser_manager.status()


@app.post("/browser/open", dependencies=[Depends(require_auth)])
def open_auth_browser(request: BrowserOpenRequest) -> dict:
    try:
        return auth_browser_manager.open_url(request.session_id, request.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.delete("/browser/stop", dependencies=[Depends(require_auth)])
def stop_auth_browser() -> dict:
    return auth_browser_manager.stop()


@app.post("/providers/{provider}/auth/start", dependencies=[Depends(require_auth)])
async def start_provider_auth(provider: str) -> dict:
    provider = (provider or "").strip().lower()
    definition = _spotiflac_provider(provider)
    async with SPOTIFLAC_AUTH_LOCKS[provider]:
        async with _spotiflac_session_guard(provider):
            client = _spotiflac_client(provider)
            try:
                result = await client.bootstrap()
                if result is True and client.authenticated:
                    _manual_connection_succeeded(provider)
                    return {"status": "connected", "provider": _spotiflac_provider_status(provider)}
                verification_url = _spotiflac_challenge_url(client, provider)
                return {
                    "status": "verification_required",
                    "provider": provider,
                    "label": definition["label"],
                    "verification_url": verification_url,
                    "expires_in": 300,
                }
            except HTTPException:
                raise
            except Exception as exc:
                logger.warning("SpotiFLAC provider %s bootstrap failed: %s", provider, type(exc).__name__)
                raise HTTPException(status_code=502, detail="Provider verification could not be started") from exc
            finally:
                await client.aclose()


@app.get("/providers/{provider}/auth/callback", response_class=HTMLResponse)
async def complete_provider_auth_callback(
    provider: str,
    token: str = Query(min_length=32, max_length=256),
    grant: str = Query(min_length=16, max_length=4096),
    state: str = Query(min_length=1, max_length=128),
    cb_version: str = Query(min_length=1, max_length=32),
) -> HTMLResponse:
    """Receive the one-time signed-session grant from worker-local Chromium."""
    provider = (provider or "").strip().lower()
    try:
        _spotiflac_provider(provider)
    except HTTPException:
        return _verification_result_page("Unknown provider.", success=False, status_code=404)

    pending = SPOTIFLAC_PENDING_AUTH.get(provider)
    valid = bool(
        pending
        and time.time() < float(pending["expires_at"])
        and secrets.compare_digest(token, str(pending["token"]))
        and secrets.compare_digest(state, str(pending["state"]))
        and cb_version == "v2grant"
    )
    if not valid:
        if pending and time.time() >= float(pending["expires_at"]):
            SPOTIFLAC_PENDING_AUTH.pop(provider, None)
        return _verification_result_page(
            "The verification session is invalid or expired.", success=False, status_code=403
        )

    if any(char.isspace() for char in grant):
        return _verification_result_page("The provider returned a malformed grant.", success=False, status_code=400)

    async with SPOTIFLAC_AUTH_LOCKS[provider]:
        async with _spotiflac_session_guard(provider):
            client = _spotiflac_client(provider)
            try:
                await client.exchange_grant(grant)
                if not client.authenticated:
                    raise RuntimeError("provider did not return an authenticated session")
                _manual_connection_succeeded(provider)
            except Exception as exc:
                logger.warning("SpotiFLAC provider %s callback exchange failed: %s", provider, type(exc).__name__)
                return _verification_result_page(
                    "The provider grant could not be exchanged.", success=False, status_code=502
                )
            finally:
                await client.aclose()

    auth_browser_manager.clear_captured_grant(provider)
    return _verification_result_page("The provider session is now connected.", success=True)


@app.post("/providers/{provider}/auth/complete", dependencies=[Depends(require_auth)])
async def complete_provider_auth(provider: str, request: ProviderGrantRequest) -> dict:
    provider = (provider or "").strip().lower()
    _spotiflac_provider(provider)
    async with SPOTIFLAC_AUTH_LOCKS[provider]:
        async with _spotiflac_session_guard(provider):
            client = _spotiflac_client(provider)
            try:
                await client.exchange_grant(request.grant)
                if not client.authenticated:
                    raise RuntimeError("provider did not return an authenticated session")
                _manual_connection_succeeded(provider)
                return {"status": "connected", "provider": _spotiflac_provider_status(provider)}
            except Exception as exc:
                logger.warning("SpotiFLAC provider %s grant exchange failed: %s", provider, type(exc).__name__)
                raise HTTPException(status_code=502, detail="Provider verification could not be completed") from exc
            finally:
                await client.aclose()


@app.post("/providers/{provider}/auth/browser-complete", dependencies=[Depends(require_auth)])
async def complete_provider_browser_auth(provider: str) -> dict:
    """Exchange a grant captured inside the worker without exposing it."""
    provider = (provider or "").strip().lower()
    _spotiflac_provider(provider)
    current = _spotiflac_provider_status(provider)
    if current.get("connected"):
        auth_browser_manager.clear_captured_grant(provider)
        return current
    grant = auth_browser_manager.captured_grant(provider)
    if not grant:
        return _spotiflac_provider_status(provider)

    async with SPOTIFLAC_AUTH_LOCKS[provider]:
        async with _spotiflac_session_guard(provider):
            client = _spotiflac_client(provider)
            try:
                await client.exchange_grant(grant)
                if not client.authenticated:
                    raise RuntimeError("provider did not return an authenticated session")
                _manual_connection_succeeded(provider)
                result = _spotiflac_provider_status(provider)
                auth_browser_manager.clear_captured_grant(provider)
                return result
            except Exception as exc:
                logger.warning("SpotiFLAC provider %s captured grant exchange failed: %s", provider, type(exc).__name__)
                raise HTTPException(status_code=502, detail="Provider verification could not be completed") from exc
            finally:
                await client.aclose()


@app.delete("/providers/{provider}/auth", dependencies=[Depends(require_auth)])
async def disconnect_provider(provider: str) -> dict:
    provider = (provider or "").strip().lower()
    _spotiflac_provider(provider)
    SPOTIFLAC_PENDING_AUTH.pop(provider, None)
    async with SPOTIFLAC_AUTH_LOCKS[provider]:
        async with _spotiflac_session_guard(provider):
            client = _spotiflac_client(provider)
            try:
                _disconnect_marker(provider).touch(mode=0o600)
                client.clear()
                SESSION_HEALTH.pop(provider, None)
                SPOTIFLAC_RETRY_AFTER.pop(provider, None)
                return {"status": "disconnected", "provider": _spotiflac_provider_status(provider)}
            finally:
                await client.aclose()


@app.post("/jobs", dependencies=[Depends(require_auth)], status_code=202)
def create_job(request: DownloadRequest) -> dict:
    _prune_terminal_jobs()
    with jobs_lock:
        existing = jobs.get(request.job_id)
        if existing:
            return existing.serialize()
        state = JobState(request)
        jobs[request.job_id] = state
    executor.submit(_run_job, state)
    return state.serialize()


@app.get("/jobs/{job_id}", dependencies=[Depends(require_auth)])
def get_job(job_id: str) -> dict:
    if not JOB_ID_RE.fullmatch(job_id):
        raise HTTPException(status_code=404, detail="Job not found")
    with jobs_lock:
        state = jobs.get(job_id)
    if not state:
        raise HTTPException(status_code=404, detail="Job not found")
    return state.serialize()


@app.delete("/jobs/{job_id}", dependencies=[Depends(require_auth)])
def delete_job(job_id: str) -> dict:
    if not JOB_ID_RE.fullmatch(job_id):
        raise HTTPException(status_code=404, detail="Job not found")
    with jobs_lock:
        state = jobs.get(job_id)
        if not state:
            return {"status": "absent"}
        if state.status in {"pending", "running"}:
            state.cancel_event.set()
            state.update(message="Cancelling download")
            return {"status": "cancelling"}
        jobs.pop(job_id, None)
    shutil.rmtree(_job_dir(job_id), ignore_errors=True)
    return {"status": "deleted"}


def _job_dir(job_id: str) -> Path:
    if not JOB_ID_RE.fullmatch(job_id):
        raise ValueError("invalid worker job id")
    path = (DOWNLOAD_ROOT / "jobs" / job_id).resolve()
    path.relative_to((DOWNLOAD_ROOT / "jobs").resolve())
    return path


def _prune_terminal_jobs() -> None:
    cutoff = time.time() - TERMINAL_JOB_TTL_SECONDS
    expired_ids = []
    with jobs_lock:
        for job_id, state in list(jobs.items()):
            if state.status in {"completed", "failed", "cancelled"} and state.updated_at < cutoff:
                jobs.pop(job_id, None)
                expired_ids.append(job_id)
    for job_id in expired_ids:
        shutil.rmtree(_job_dir(job_id), ignore_errors=True)


def _audio_files(folder: Path) -> list[Path]:
    return sorted(path for path in folder.rglob("*") if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS)


def _redact_output(value: str, request: DownloadRequest) -> str:
    cleaned = value or ""
    for secret in (request.spotify_client_secret, request.youtube_cookies):
        if secret:
            cleaned = cleaned.replace(secret, "***")
    # Provider URLs may contain signed paths, OAuth parameters or search terms.
    cleaned = re.sub(r"https?://[^\s]+", "[url]", cleaned, flags=re.IGNORECASE)
    return cleaned[-MAX_LOG_LENGTH:]


def _raise_if_cancelled(state: JobState) -> None:
    if state.cancel_event.is_set():
        raise JobCancelled("Download cancelled")
    if time.monotonic() >= state.deadline:
        state.cancel_event.set()
        raise JobCancelled(f"Worker job exceeded its {JOB_TIMEOUT_SECONDS} second limit")


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
        process.wait(timeout=5)


def _run_command(state: JobState, command: list[str], timeout: int = 2400) -> tuple[bool, str]:
    logger.info("Worker job %s starting %s", state.request.job_id, Path(command[0]).name)
    _raise_if_cancelled(state)
    process = None
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        command_deadline = min(state.deadline, time.monotonic() + timeout)
        while True:
            _raise_if_cancelled(state)
            remaining = command_deadline - time.monotonic()
            if remaining <= 0:
                state.cancel_event.set()
                raise JobCancelled("Downloader command timed out")
            try:
                stdout, stderr = process.communicate(timeout=min(1.0, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
    except JobCancelled:
        if process is not None:
            _stop_process(process)
        raise
    except Exception as exc:
        if process is not None:
            _stop_process(process)
        return False, _redact_output(str(exc), state.request)
    output = _redact_output((stderr or stdout or "").strip(), state.request)
    return process.returncode == 0, output or f"Command exited with code {process.returncode}"


def _write_cookie_file(folder: Path, request: DownloadRequest) -> Path | None:
    if not request.youtube_cookies:
        return None
    cookie_path = folder / ".cookies.txt"
    try:
        cookie_path.write_text(request.youtube_cookies, encoding="utf-8")
        os.chmod(cookie_path, 0o600)
    except Exception:
        cookie_path.unlink(missing_ok=True)
        raise
    return cookie_path


def _run_spotiflac(state: JobState, folder: Path) -> bool:
    _raise_if_cancelled(state)
    state.update(progress=5, message="Checking lossless provider sessions")
    # Check every existing session before attempting any new connection.
    candidates = [(p, False) for p in SPOTIFLAC_PROVIDERS] + [(p, True) for p in SPOTIFLAC_PROVIDERS]
    attempted = False

    # SpotiFLAC's extension bridge creates signed-session asyncio primitives
    # per process. After one provider times out, reusing that process for the
    # next provider can bind those primitives to a closed event loop. Keep the
    # providers isolated so one unhealthy service cannot poison every fallback.
    for provider, allow_start in candidates:
        if attempted and allow_start:
            break
        _raise_if_cancelled(state)
        service = SPOTIFLAC_PROVIDERS[provider]["service"]
        command = [
            "spotiflac",
            state.request.url,
            str(folder),
            "--service",
            service,
            "--max-concurrent",
            "1",
            "--timeout",
            "90",
            "--no-lyrics",
            "--no-enrich",
        ]
        with SPOTIFLAC_SESSION_LOCKS[provider]:
            _raise_if_cancelled(state)
            if not asyncio.run(_prepare_spotiflac_session(provider, allow_start=allow_start)):
                continue
            _raise_if_cancelled(state)
            attempted = True
            state.update(progress=8, message=f"Trying SpotiFLAC provider {service.removeprefix('ext:')}")
            ok, output = _run_command(state, command)
        if ok and _audio_files(folder):
            state.update(engine="spotiflac")
            return True
        reason = output if not ok else "SpotiFLAC produced no audio files"
        state.append_fallback(f"{service}: {reason}")
        lowered = reason.lower()
        if any(
            marker in lowered
            for marker in (
                "provider timed out",
                "turnstile",
                "cloudflare bypass",
                "signed session",
                "signed-session",
                "session grant",
            )
        ):
            state.append_fallback(
                "SpotiFLAC shared signed-session authentication failed; skipped equivalent provider retries"
            )
            break
    if not attempted:
        state.append_fallback(
            "No connected SpotiFLAC lossless provider session; check verification in Download Manager. Using fallbacks"
        )
    return False


def _run_spotdl(state: JobState, folder: Path, cookie_path: Path | None, *, authenticated: bool, basic: bool) -> bool:
    _raise_if_cancelled(state)
    label = "authenticated" if authenticated else ("basic" if basic else "anonymous")
    state.update(progress=25 if not basic else 45, message=f"Trying spotDL {label} mode")
    command = ["spotdl", "download", state.request.url]
    if authenticated and state.request.spotify_client_id and state.request.spotify_client_secret:
        command.extend(
            ["--client-id", state.request.spotify_client_id, "--client-secret", state.request.spotify_client_secret]
        )
    if cookie_path:
        command.extend(["--cookie-file", str(cookie_path)])
    command.extend(["--yt-dlp-args", "--remote-components ejs:github --js-runtimes deno,node"])
    command.extend(
        [
            "--output",
            f"{folder}/{{artist}} - {{title}}.{{ext}}",
            "--format",
            "mp3",
            "--bitrate",
            "128k" if basic else "256k",
            "--overwrite",
            "skip",
            "--print-errors",
        ]
    )
    ok, output = _run_command(state, command)
    if ok and _audio_files(folder):
        state.update(engine=f"spotdl-{'auth' if authenticated else ('basic' if basic else 'anonymous')}")
        return True
    state.append_fallback(output if not ok else f"spotDL {label} mode produced no audio files")
    return False


def _spotify_search_queries(request: DownloadRequest) -> list[str]:
    if not (request.spotify_client_id and request.spotify_client_secret):
        return []
    match = re.search(r"spotify\.com/track/([A-Za-z0-9]+)", request.url)
    if not match:
        return []
    try:
        raw_auth = f"{request.spotify_client_id}:{request.spotify_client_secret}".encode()
        with httpx.Client(timeout=10.0) as client:
            token_response = client.post(
                "https://accounts.spotify.com/api/token",
                headers={"Authorization": f"Basic {base64.b64encode(raw_auth).decode()}"},
                data={"grant_type": "client_credentials"},
            )
            token_response.raise_for_status()
            token = token_response.json().get("access_token")
            track_response = client.get(
                f"https://api.spotify.com/v1/tracks/{match.group(1)}",
                headers={"Authorization": f"Bearer {token}"},
            )
            track_response.raise_for_status()
            track = track_response.json()
        artists = track.get("artists") or []
        artist = artists[0].get("name", "") if artists else ""
        title = track.get("name") or ""
        base = re.sub(r"\s+", " ", f"{artist} {title}").strip()
        no_parens = re.sub(r"\([^)]*\)|\[[^\]]*\]", "", base).strip()
        candidates = [f"{base} audio", f"{base} topic", f"{base} official audio"]
        if no_parens and no_parens != base:
            candidates.extend([f"{no_parens} audio", f"{no_parens} topic", f"{no_parens} official audio"])
        return [f"ytsearch1:{candidate}" for candidate in dict.fromkeys(candidates) if candidate.strip()]
    except Exception as exc:
        logger.warning("Spotify metadata fallback failed for worker job %s: %s", request.job_id, type(exc).__name__)
        return []


def _is_age_gate(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in ("confirm your age", "age-restricted", "may be inappropriate"))


def _run_ytdlp(state: JobState, url: str, folder: Path, cookie_path: Path | None) -> bool:
    client_strategies = [
        {},
        {"player_client": ["web"], "skip": ["dash", "hls"]},
        {"player_client": ["web_embedded"], "skip": ["dash", "hls"]},
        {"player_client": ["ios", "web"], "skip": ["dash", "hls"]},
        {"player_client": ["android", "web"], "skip": ["dash", "hls"]},
        {"player_client": ["android_vr"], "skip": ["dash", "hls"]},
    ]
    cookie_strategies = [
        {},
        {"player_client": ["tv", "web_safari"], "skip": []},
        {"player_client": ["tv_embedded", "web_safari"], "skip": []},
        {"player_client": ["web_embedded", "web_safari"], "skip": []},
        {"player_client": ["web", "web_safari"], "skip": []},
    ]
    last_error = "yt-dlp exhausted all strategies"
    host = urlparse(url).hostname or ""
    youtube = url.startswith("ytsearch") or host in {"youtube.com", "youtu.be"} or host.endswith(".youtube.com")
    media_forbidden = False

    def progress_hook(payload: dict) -> None:
        _raise_if_cancelled(state)
        if payload.get("status") != "downloading":
            return
        match = PERCENT_RE.search(str(payload.get("_percent_str") or ""))
        percent = min(85, max(5, int(float(match.group(1))))) if match else state.progress
        filename = Path(str(payload.get("filename") or "Downloading")).name
        state.update(progress=percent, message=f"Downloading: {filename}")

    def attempt(strategies: list[dict], use_cookies: bool) -> bool:
        nonlocal last_error, media_forbidden
        for strategy in strategies:
            _raise_if_cancelled(state)
            opts = {
                "format": "bestaudio/best",
                "outtmpl": f"{folder}/%(artist)s - %(title)s.%(ext)s",
                "writethumbnail": True,
                "age_limit": 99,
                "noplaylist": "list=" not in url,
                "extract_flat": False,
                "ignoreerrors": False,
                "source_address": "0.0.0.0",
                "force_ipv4": True,
                "postprocessors": [
                    {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"},
                    {"key": "EmbedThumbnail"},
                    {"key": "FFmpegMetadata"},
                ],
                "progress_hooks": [progress_hook],
                "js_runtimes": {"deno": {}, "node": {}},
                "remote_components": ["ejs:github"],
                "sleep_interval": 5,
                "max_sleep_interval": 10,
                "retries": 2,
                "extractor_retries": 2,
                "file_access_retries": 2,
                "socket_timeout": 30,
                "extractor_args": {"youtube": strategy},
            }
            if use_cookies and cookie_path:
                opts["cookiefile"] = str(cookie_path)
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.extract_info(url, download=True)
                if _audio_files(folder):
                    state.update(engine="yt-dlp")
                    return True
                last_error = "yt-dlp finished without producing an audio file"
            except JobCancelled:
                raise
            except Exception as exc:
                if youtube and re.search(r"\bhttp(?: error| status)? 403\b", str(exc), re.IGNORECASE):
                    media_forbidden = True
                    logger.warning(
                        "Worker job %s: YouTube returned HTTP 403 (cookies=%s)", state.request.job_id, use_cookies
                    )
                    continue
                last_error = _redact_output(str(exc), state.request)
                logger.warning("Worker job %s yt-dlp strategy failed: %s", state.request.job_id, type(exc).__name__)
        return False

    state.update(progress=max(55, state.progress), message="Trying yt-dlp source strategies")
    prefer_cookieless = url.startswith("ytsearch")
    if prefer_cookieless:
        if attempt(client_strategies, False):
            return True
        if cookie_path and attempt(cookie_strategies if _is_age_gate(last_error) else client_strategies, True):
            return True
    else:
        initial = cookie_strategies if cookie_path else client_strategies
        if attempt(initial, bool(cookie_path)):
            return True
        if cookie_path and attempt(client_strategies, False):
            return True
    if media_forbidden:
        last_error = (
            "YouTube returned HTTP 403 on a download attempt. Check a public video from the server and review "
            "the downloader version, any account restrictions and the server's outbound connection."
        )
    state.append_fallback(last_error)
    return False


def _run_job(state: JobState) -> None:
    folder = None
    cookie_path = None
    try:
        _raise_if_cancelled(state)
        folder = _job_dir(state.request.job_id)
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, mode=0o770)
        cookie_path = _write_cookie_file(folder, state.request)
        state.update(status="running", progress=3, message="Starting isolated downloader")
        success = False
        if "spotify.com" in state.request.url:
            success = _run_spotiflac(state, folder)
            if not success and state.request.spotify_client_id:
                success = _run_spotdl(state, folder, cookie_path, authenticated=True, basic=False)
            if not success:
                success = _run_spotdl(state, folder, cookie_path, authenticated=False, basic=False)
            if not success:
                success = _run_spotdl(state, folder, cookie_path, authenticated=False, basic=True)
            if not success:
                for query in _spotify_search_queries(state.request):
                    _raise_if_cancelled(state)
                    if _run_ytdlp(state, query, folder, cookie_path):
                        state.update(engine="yt-dlp-spotify-fallback")
                        success = True
                        break
        else:
            success = _run_ytdlp(state, state.request.url, folder, cookie_path)

        files = [str(path.relative_to(folder)) for path in _audio_files(folder)]
        if not success or not files:
            reason = state.fallback_reasons[-1] if state.fallback_reasons else "Downloader produced no audio files"
            state.update(
                status="failed", progress=100, message="Download failed", error=reason, error_type="download_failed"
            )
            return
        state.update(status="completed", progress=100, message="Audio ready for import", files=files)
    except JobCancelled as exc:
        state.update(
            status="cancelled",
            progress=100,
            message="Download cancelled",
            error=str(exc),
            error_type="cancelled",
        )
    except Exception as exc:
        logger.error("Worker job %s failed (%s)", state.request.job_id, type(exc).__name__)
        state.update(
            status="failed",
            progress=100,
            message="Download failed",
            error=_redact_output(str(exc), state.request),
            error_type="worker_error",
        )
    finally:
        if cookie_path:
            cookie_path.unlink(missing_ok=True)
        # Credentials are needed only while the job is running. Do not retain
        # them in terminal in-memory job records if Concierge cannot clean up.
        state.request.spotify_client_id = None
        state.request.spotify_client_secret = None
        state.request.youtube_cookies = None
