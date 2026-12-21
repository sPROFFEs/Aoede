import asyncio
import logging
import os
import socket
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import auth
import cache_maintenance
import database
import httpx
import i18n
import lastfm_service
import manager
import media_metadata
import musicbrainz_service
import operations_service
import party_service
import ram_audit
import reaper
import release_service
import security
import spotify_service
import storage_maintenance
import track_identity
import wrapped_service
from aoede_config import settings
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from http_client import http_client, public_http_client
from limiter import limiter
from network_security import is_public_address, safe_relay_content_type
from request_middleware import RequestContextMiddleware
from routers import admin, user
from routers.music import router as music_router
from shared_templates import templates
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

logging.basicConfig(
    level=os.getenv("AOEDE_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

# Initialize rate limiter
# (limiter is imported from limiter.py)

app = FastAPI()
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# --- SECURITY MIDDLEWARE ---
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Range"],
)

app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=settings.all_allowed_hosts + ["*.localhost"],  # Allow subdomains if needed
)
# ---------------------------

app.mount("/assets", StaticFiles(directory="assets"), name="assets")
app.mount("/static", StaticFiles(directory="assets"), name="static")  # Alias for legacy paths

# templates = Jinja2Templates(directory="templates")  <-- Eliminado, usamos el compartido

RESERVED_GATEWAY_PREFIXES = {
    "admin",
    "api",
    "assets",
    "downloads",
    "favicon.ico",
    "health",
    "help",
    "index.html",
    "library",
    "login",
    "logout",
    "portal",
    "robots.txt",
    "search",
    "settings",
    "sitemap.xml",
    "static",
    "updater",
    "user",
    "wrapped",
}

# --- I18N SETUP ---
current_lang = ContextVar("current_lang", default="es")


def get_text_context(key: str):
    return i18n.get_text(key, current_lang.get())


templates.env.globals["_"] = get_text_context
templates.env.globals["domain"] = settings.DOMAIN
templates.env.globals["current_lang"] = lambda: current_lang.get()

INSECURE_DEFAULT_SECRET_KEY = "unsafe-default-secret-key-change-me-in-production"


def _assert_secure_runtime_settings() -> None:
    secret = (settings.SECRET_KEY or "").strip()
    if not secret or secret == INSECURE_DEFAULT_SECRET_KEY or len(secret) < 32:
        raise RuntimeError(
            "Insecure SECRET_KEY detected. Configure a strong SECRET_KEY in environment before starting Aoede."
        )
    # Warn (don't hard-fail — existing deployments must keep booting) when
    # the concierge↔Navidrome internal password is still the shipped default.
    if (settings.NAVIDROME_INTERNAL_PASSWORD or "").strip() == "enc:000000":
        logger.critical(
            "NAVIDROME_INTERNAL_PASSWORD is still the shipped default. Set a strong value via the env file (aoede.env)."
        )


app.add_middleware(
    RequestContextMiddleware,
    language_context=current_lang,
    supported_languages=i18n.SUPPORTED_LANGS,
    default_language=i18n.DEFAULT_LANG,
    validate_request=security.validate_same_origin,
)


# ...


@app.on_event("startup")
async def startup_event():
    started_at = time.perf_counter()
    _assert_secure_runtime_settings()
    # Force reload on startup to be sure
    i18n.load_translations()
    logger.info("Loaded languages: %s", list(i18n.translations.keys()))
    applied_migrations = operations_service.apply_schema_migrations()
    if applied_migrations:
        logger.info("Applied migrations: %s", ", ".join(applied_migrations))
    logger.info("Startup schema ready in %.2fs", time.perf_counter() - started_at)
    db = database.SessionLocal()
    try:
        # Mark any download job that was mid-flight when the previous
        # concierge process exited as failed. The BackgroundTasks worker
        # that was driving it died with the process; without this sweep
        # the row stays at status="processing" forever and the Downloads
        # Manager keeps showing it.
        from job_service import recover_interrupted_updates
        from routers.music.downloads import mark_stuck_download_jobs_failed

        recover_interrupted_updates(db)

        stuck = mark_stuck_download_jobs_failed(db)
        if stuck:
            logger.info("Marked %s stuck download job(s) as failed on startup", stuck)

        # Mark admin jobs that were mid-flight when the previous process
        # exited as failed — BackgroundTasks workers died with the process.
        # EXCEPTION: apply_update jobs are executed inside the independent
        # 'updater' container, NOT by concierge. When concierge restarts
        # mid-update, it must NOT kill the updater's active job.
        stuck_admin = (
            db.query(database.AdminJob)
            .filter(
                database.AdminJob.status.in_(["queued", "running"]),
                database.AdminJob.job_type != "apply_update",
            )
            .all()
        )
        for job in stuck_admin:
            job.status = "failed"
            job.message = (job.message or "") + " (interrupted by restart)"
            job.finished_at = datetime.now(timezone.utc)
        if stuck_admin:
            db.commit()
            logger.info("Marked %s stuck admin job(s) as failed on startup", len(stuck_admin))
        # Clear any stale operation locks left over from the previous process,
        # but keep the lock if an apply_update job is actively running in the updater container.
        active_updater_job = (
            db.query(database.AdminJob)
            .filter(
                database.AdminJob.job_type == "apply_update",
                database.AdminJob.status.in_(["queued", "running"]),
            )
            .first()
        )
        if not active_updater_job:
            db.query(database.AdminOperationLock).delete(synchronize_session=False)
            db.commit()

        paused_rooms = party_service.pause_all_rooms(db)
        if paused_rooms:
            logger.info("Paused %s party room(s) after restart", paused_rooms)
    finally:
        db.close()
    logger.info("Startup recovery complete in %.2fs", time.perf_counter() - started_at)

    # Start Reaper Background Loop
    asyncio.create_task(reaper_scheduler())
    asyncio.create_task(cache_cleanup_scheduler())
    asyncio.create_task(operations_service.autobackup_scheduler())
    asyncio.create_task(operations_service.updater_runtime_handoff_scheduler())
    asyncio.create_task(wrapped_daily_scheduler())
    asyncio.create_task(library_metadata_backfill())
    if settings.STARTUP_LOUDNESS_BACKFILL:
        asyncio.create_task(loudness_backfill())
    else:
        logger.info("Startup loudness backfill disabled; use the admin library scan when needed")
    asyncio.create_task(party_service.party_clock_scheduler())
    # Keep memory history on the writable data volume.
    asyncio.create_task(ram_audit.audit_scheduler())
    import runtime_metrics

    app.state.metrics_task = asyncio.create_task(runtime_metrics.sample())

    # Federation periodic loop (no-op when there are no enabled peers)
    import federation_service

    federation_service.start_background_loop()
    logger.info("Startup ready in %.2fs; library maintenance deferred", time.perf_counter() - started_at)


async def reaper_scheduler():
    check_interval = settings.CHECK_INTERVAL_MINUTES
    logger.info("Starting reaper scheduler every %s minutes", check_interval)
    while True:
        try:
            # Esperar primero, para no matar nada más arrancar
            await asyncio.sleep(check_interval * 60)

            logger.info("Running reaper")
            # Ejecutar en thread aparte para no bloquear el loop principal
            await asyncio.to_thread(reaper.reap_idle_containers)
        except Exception as e:
            logger.exception("Reaper scheduler failed: %s", e)
            await asyncio.sleep(60)  # En caso de error, reintentar en 1 min


async def library_metadata_backfill():
    # Leave cold disks available for login/playback before scanning the library.
    await asyncio.sleep(30)
    try:

        def sync_identities():
            with database.SessionLocal() as db:
                return track_identity.sync_track_identities(db)

        refreshed = await asyncio.to_thread(sync_identities)
        if refreshed:
            logger.info("Synced track identities: %s tracks", refreshed)
    except Exception as exc:
        logger.warning("Track identity backfill failed: %s", exc)
    try:
        indexed = await asyncio.to_thread(media_metadata.backfill_library_metadata)
        if indexed:
            logger.info("Indexed local metadata for %s existing track(s)", indexed)
    except Exception as exc:
        logger.warning("Library metadata backfill failed: %s", exc)


async def loudness_backfill():
    """Measure loudness for existing tracks that haven't been measured yet.

    Runs in a background thread at startup. Each track is measured once;
    new tracks are measured on import/download so this only backfills the
    pre-existing library. Non-blocking — if it fails, playback falls
    back to ReplayGain tags or 0 dB default.
    """
    await asyncio.sleep(180)
    try:
        import loudness

        measured = await asyncio.to_thread(loudness.backfill_loudness)
        if measured:
            logger.info("Measured loudness for %s existing track(s)", measured)
    except Exception as exc:
        logger.warning("Loudness backfill failed: %s", exc)


async def cache_cleanup_scheduler():
    logger.info("Starting cache cleanup every %s hours", cache_maintenance.CACHE_CLEAN_INTERVAL_SECONDS // 3600)
    await asyncio.sleep(60)
    while True:
        try:
            removed = await asyncio.to_thread(cache_maintenance.purge_expired_cache_files)
            if removed:
                logger.info("Removed expired cache files: %s", removed)
            cleanup = await asyncio.to_thread(storage_maintenance.maintain_storage)
            if cleanup["files_removed"] or cleanup["errors"]:
                logger.info("Scheduled storage maintenance: %s", cleanup)
            pruned_tokens = await asyncio.to_thread(auth.prune_token_blacklist)
            if pruned_tokens:
                logger.info("Pruned %s expired token-blacklist row(s)", pruned_tokens)
            await asyncio.sleep(cache_maintenance.CACHE_CLEAN_INTERVAL_SECONDS)
        except Exception as e:
            logger.exception("Cache cleanup failed: %s", e)
            await asyncio.sleep(300)


async def wrapped_daily_scheduler():
    logger.info("Starting wrapped daily scheduler (UTC)")
    await asyncio.sleep(120)
    while True:
        try:
            result = await asyncio.to_thread(wrapped_service.run_daily_wrapped_pipeline)
            if result.get("ran"):
                logger.info("Wrapped daily pipeline completed: %s", result.get("result", {}))
            await asyncio.sleep(3600)
        except Exception as e:
            logger.exception("Wrapped daily scheduler failed: %s", e)
            await asyncio.sleep(300)


# Load immediately on import too, just in case
i18n.load_translations()

# --- CLIENTE HTTP GLOBAL (Proxy Navidrome) ---
proxy_client = httpx.AsyncClient(
    limits=httpx.Limits(max_keepalive_connections=20, max_connections=100), timeout=httpx.Timeout(60.0, read=None)
)

RADIO_PROXY_ALLOWED_SCHEMES = {"http", "https"}
RADIO_PROXY_MAX_REDIRECTS = 5


def _is_public_ip_address(host: str) -> bool:
    return is_public_address(host)


def _validate_radio_proxy_url(url: str) -> tuple[bool, str]:
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Invalid URL."

    if parsed.scheme.lower() not in RADIO_PROXY_ALLOWED_SCHEMES:
        return False, "Unsupported URL scheme."

    if not parsed.hostname:
        return False, "Missing target host."

    host = parsed.hostname.strip()
    lowered_host = host.lower()
    if lowered_host in {"localhost"}:
        return False, "Target host is not allowed."

    try:
        if _is_public_ip_address(host):
            return True, ""
    except Exception:
        return False, "Invalid target host."

    try:
        resolved_ips = {
            info[4][0]
            for info in socket.getaddrinfo(
                host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM
            )
        }
    except socket.gaierror:
        return False, "Unable to resolve target host."
    except Exception:
        return False, "Failed to validate target host."

    if not resolved_ips:
        return False, "Unable to resolve target host."

    for resolved_ip in resolved_ips:
        if not _is_public_ip_address(resolved_ip):
            return False, "Target host resolved to a private or reserved address."

    return True, ""


async def _fetch_radio_proxy_response(url: str) -> httpx.Response:
    current_url = url
    for _ in range(RADIO_PROXY_MAX_REDIRECTS + 1):
        is_valid, error_message = await asyncio.to_thread(_validate_radio_proxy_url, current_url)
        if not is_valid:
            raise ValueError(error_message)

        request = public_http_client.build_request("GET", current_url)
        response = await public_http_client.send(request, stream=True, follow_redirects=False)

        if response.status_code not in {301, 302, 303, 307, 308}:
            return response

        location = response.headers.get("location")
        if not location:
            await response.aclose()
            raise ValueError("Upstream redirect missing location header.")

        next_url = urljoin(str(response.url), location)
        await response.aclose()
        current_url = next_url

    raise ValueError("Too many upstream redirects.")


def get_db():
    db = database.SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.on_event("shutdown")
async def shutdown_event():
    if task := getattr(app.state, "metrics_task", None):
        task.cancel()
    await asyncio.gather(
        proxy_client.aclose(),
        http_client.aclose(),
        public_http_client.aclose(),
        lastfm_service.lastfm_service.client.aclose(),
        musicbrainz_service.musicbrainz_service.client.aclose(),
        spotify_service.spotify_service.client.aclose(),
        return_exceptions=True,
    )


@app.get("/api/proxy/radio")
async def general_stream_proxy(url: str, request: Request, db: Session = Depends(get_db)):
    """General proxy for any stream URL to bypass CORS."""
    user = auth.get_current_user(request, db)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    try:
        rp_resp = await _fetch_radio_proxy_response(url)

        content_type = safe_relay_content_type(rp_resp.headers.get("content-type"))
        if not content_type:
            await rp_resp.aclose()
            return JSONResponse({"error": "The radio source returned unsupported content"}, status_code=502)

        # Forward essential headers for audio streaming
        headers = {
            k: v for k, v in rp_resp.headers.items() if k.lower() in {"content-type", "accept-ranges", "content-length"}
        }
        headers["content-type"] = content_type

        return StreamingResponse(
            rp_resp.aiter_bytes(),
            status_code=rp_resp.status_code,
            headers=headers,
            background=BackgroundTask(rp_resp.aclose),
        )
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"error": f"Stream proxy error: {str(e)}"}, status_code=502)


# --- CONNECT MUSIC ROUTER (LIBRARY & DOWNLOADS) ---
# This automatically adds: /downloads, /library, /api/downloads..., /api/library...
app.include_router(music_router)
app.include_router(admin.router)
app.include_router(user.router)
from routers import mobile

app.include_router(mobile.router)

from routers import federation as federation_router

app.include_router(federation_router.router)
# ---------------------------------------------------------------


# --- AUTH & SYSTEM ROUTES ---


@app.get("/login")
def login_page(request: Request):
    return templates.TemplateResponse(
        request,
        "login.html",
        {"request": request, "error": request.query_params.get("error"), "next": request.query_params.get("next", "")},
    )


@app.post("/login")
@limiter.limit("20/minute")
async def login(
    request: Request,
    username: str = Form(..., min_length=2, max_length=32),
    password: str = Form(..., max_length=1024),
    remember_me: bool = Form(False),
    next: str = Form(""),
    db: Session = Depends(get_db),
):

    # 1. SHIELD: Is banned? (Thows exception and cuts here if yes)
    # Important: If this hits, FastAPI returns a 429 automatically.
    # But as it is an HTML form, sometimes it is better to capture it to show it nicely,
    # although HTTPException works well.
    try:
        security.check_brute_force(request, username)
    except HTTPException as e:
        # B-01: .detail only exists on HTTPException; use getattr as safe fallback
        detail = getattr(e, "detail", str(e))
        return RedirectResponse(f"/login?error={detail}", status_code=303)

    user = auth.get_user_by_username(db, username)

    # Verify even unknown/unavailable users, away from the ASGI event loop.
    verified = await asyncio.to_thread(auth.verify_password, password, user.hashed_password if user else None)
    if not auth.user_can_login(user) or not verified:
        # Register the hit
        is_blocked = security.register_failed_attempt(request, username)

        msg = "Invalid credentials"
        if is_blocked:
            msg = "Temporarily blocked for security (15 min)."

        return RedirectResponse(f"/login?error={msg}", status_code=303)

    # 3. SUCCESS -> Clear criminal record
    security.clear_attempts(request)

    session_lifetime = auth.session_expiry(remember_me)
    access_token = auth.create_access_token(
        data={
            "sub": user.username,
            "sv": int(user.session_version or 0),
            **({"aid": user.native_account_id} if getattr(user, "native_account_id", None) else {}),
        },
        expires_delta=session_lifetime,
    )
    redirect_url = "/portal"

    if next and next != "None":
        # SECURITY: reject any next= value that looks like an absolute URL or
        # contains a scheme/authority to prevent open-redirect attacks.
        _next_stripped = next.strip()
        _is_safe = (
            _next_stripped
            and "://" not in _next_stripped
            and not _next_stripped.startswith("//")
            and not _next_stripped.startswith("\\")
        )
        if _is_safe:
            clean_next = _next_stripped.strip("/")
            redirect_url = f"/portal/{username}/{clean_next}"

    response = RedirectResponse(url=redirect_url, status_code=303)
    # SECURITY HARDENING: HttpOnly, configurable Secure flag, SameSite=Lax
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        # Keep the pre-"Remember me" behavior: ordinary logins persist for
        # their configured token lifetime (24h by default). Remembered logins
        # use the longer bounded lifetime selected by auth.session_expiry().
        max_age=int(session_lifetime.total_seconds()),
    )
    if user.is_admin:
        try:
            operations_service.queue_silent_update_refresh_if_stale(force=True)
        except Exception:
            pass
    return response


def _render_app_shell(
    request: Request, user: database.User, db: Session, *, initial_view: str = "home", initial_param=None
):
    username = user.username
    u_gb, l_gb, pct = manager.get_pool_status(db, cached_only=True)
    return templates.TemplateResponse(
        request,
        "app_shell.html",
        {
            "request": request,
            "username": username,
            "is_admin": user.is_admin,
            "pool": {"used": u_gb, "limit": l_gb, "percent": pct},
            "initial_view": initial_view,
            "initial_param": initial_param,
        },
        background=BackgroundTask(manager.refresh_pool_status_cache),
    )


@app.get("/portal")
def portal(request: Request, db: Session = Depends(get_db)):
    # Use robust auth checker that handles blacklist
    try:
        user = auth.get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login")
    except Exception:
        logger.warning("Portal session verification unavailable")
        return JSONResponse({"error": "Session verification unavailable"}, status_code=503)

    return _render_app_shell(request, user, db)


@app.get("/api/about")
async def about_info(request: Request, db: Session = Depends(get_db)):
    headers = {"Cache-Control": "private, no-store", "Vary": "Cookie"}
    try:
        auth.get_current_user(request, db)
    except HTTPException:
        return JSONResponse({"error": "Unauthorized"}, status_code=401, headers=headers)
    except Exception:
        return JSONResponse({"error": "Session verification unavailable"}, status_code=503, headers=headers)
    return JSONResponse(await release_service.get_about_info(), headers=headers)


@app.get("/api/mobile/bootstrap")
def mobile_bootstrap(request: Request, db: Session = Depends(get_db)):
    """Private context for the frontend installed inside the Android APK."""
    headers = {"Cache-Control": "private, no-store", "Vary": "Cookie, Accept-Language, X-Aoede-Theme-Support"}
    try:
        user = auth.get_current_user(request, db)
    except HTTPException:
        return JSONResponse({"error": "Unauthorized"}, status_code=401, headers=headers)
    except Exception:
        logger.warning("Mobile bootstrap session verification unavailable")
        return JSONResponse({"error": "Session verification unavailable"}, status_code=503, headers=headers)
    used, limit, percent = manager.get_pool_status(db, cached_only=True)
    theme = user.theme or "classic"
    support = request.headers.get("x-aoede-theme-support")
    if (theme == "vice" and support not in {"vice", "cyberpunk"}) or (theme == "cyberpunk" and support != "cyberpunk"):
        theme = "classic"  # Older installed web clients reject unknown theme names.
    return JSONResponse(
        {
            "protocol": 1,
            "username": user.username,
            "is_admin": bool(user.is_admin),
            "theme": theme,
            "language": current_lang.get(),
            "pool": {"used": used, "limit": limit, "percent": percent},
        },
        headers=headers,
        background=BackgroundTask(manager.refresh_pool_status_cache),
    )


@app.get("/wrapped/story")
@app.get("/wrapped/story/")
@app.get("/wrapped/story/{year}")
async def wrapped_story_page(request: Request, year: int | None = None, db: Session = Depends(get_db)):
    try:
        user = auth.get_current_user(request, db)
    except Exception:
        return RedirectResponse("/login")

    return templates.TemplateResponse(
        request,
        "wrapped_story.html",
        {
            "request": request,
            "username": user.username,
            "year": year,
        },
    )


@app.get("/wrapped")
@app.get("/wrapped/")
@app.get("/wrapped/{year}")
def wrapped_page(request: Request, year: int | None = None, db: Session = Depends(get_db)):
    try:
        user = auth.get_current_user(request, db)
    except Exception:
        return RedirectResponse("/login")

    return _render_app_shell(request, user, db, initial_view="wrapped", initial_param=year)


@app.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    token = request.cookies.get("access_token")
    if token:
        try:
            user = auth.get_current_user(request, db)
        except HTTPException:
            user = None
        if user:
            auth.blacklist_token(db, token)
            manager.stop_user_container(user.username)

    res = RedirectResponse("/login", status_code=303)
    res.delete_cookie("access_token", path="/", httponly=True, secure=settings.COOKIE_SECURE, samesite="lax")
    return res


@app.get("/help")
def help_page(request: Request, db: Session = Depends(get_db)):
    try:
        user = auth.get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login")
    # Pool Status
    u_gb, l_gb, pct = manager.get_pool_status(db, cached_only=True)

    return templates.TemplateResponse(
        request,
        "help.html",
        {
            "request": request,
            "username": user.username,
            "is_admin": user.is_admin,
            "pool": {"used": u_gb, "limit": l_gb, "percent": pct},
        },
        background=BackgroundTask(manager.refresh_pool_status_cache),
    )


@app.get("/settings")
@app.get("/settings/downloader")
async def legacy_settings_redirect():
    return RedirectResponse("/user/settings", status_code=308)


@app.get("/")
def home(request: Request):
    return RedirectResponse("/portal") if request.cookies.get("access_token") else RedirectResponse("/login")


@app.get("/set-language/{lang}")
async def set_language(lang: str, request: Request):
    if lang not in i18n.SUPPORTED_LANGS:
        lang = i18n.DEFAULT_LANG

    # Redirect back only to an internal path; never trust external Referer.
    referer = request.headers.get("referer", "")
    safe_redirect = "/portal"
    if referer:
        parsed = urlparse(referer)
        current_host = (request.headers.get("host") or "").strip().lower()
        referer_host = (parsed.netloc or "").strip().lower()
        is_same_host = not referer_host or referer_host == current_host
        path = parsed.path or "/"
        if is_same_host and path.startswith("/") and not path.startswith("//"):
            safe_redirect = path + (f"?{parsed.query}" if parsed.query else "")

    response = RedirectResponse(safe_redirect, status_code=303)
    response.set_cookie(
        key="lang", value=lang, httponly=True, secure=settings.COOKIE_SECURE, samesite="lax", max_age=31536000
    )  # 1 year
    return response


# --- PROXY GATEWAY (SIEMPRE EL ÚLTIMO) ---
@app.api_route("/{username}/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"])
async def gateway(username: str, path: str, request: Request, db: Session = Depends(get_db)):
    # Keep internal/static/admin routes out of the per-user Navidrome gateway,
    # even when traffic bypasses nginx and reaches concierge directly.
    if (username or "").lower() in RESERVED_GATEWAY_PREFIXES:
        return JSONResponse({"error": "Not found"}, status_code=404)

    # 1. DEBUG LOGS FOR SUBSONIC (Only Errors/Warns)
    # k = request.method + " " + path

    # 2. AUTH RÁPIDA (Sin DB)
    authorized = False

    # Check cookie token — pass db so blacklisted (logged-out) tokens are rejected
    token = request.cookies.get("access_token")
    if token and auth.verify_token(token, username, db=db):
        authorized = True

    # 3. AUTH LENTA (Legacy / Subsonic API)
    if not authorized:
        user_db = auth.get_user_by_username(db, username)
        # Check Subsonic Params (GET or POST)
        if "rest/" in path or "view.view" in path:
            params = dict(request.query_params)

            # If POST, check form body for credentials too
            if request.method == "POST" and (not params.get("u") or not params.get("p")):
                try:
                    form_data = await request.form()
                    params.update(form_data)
                except:
                    pass

            u = params.get("u")
            p = params.get("p")

            if u == username and isinstance(p, str) and 0 < len(p) <= 2048:
                security.check_brute_force(request, username)
                # Handle hex-encoded passwords (enc:)
                if p.startswith("enc:"):
                    try:
                        hex_str = p[4:]
                        p = bytes.fromhex(hex_str).decode("utf-8")
                    except Exception as ex:
                        logger.warning("Failed to decode enc password for user %s: %s", username, ex)
                        pass

                valid = await asyncio.to_thread(auth.verify_password, p, user_db.hashed_password if user_db else None)
                if auth.user_can_login(user_db) and valid:
                    authorized = True
                    security.clear_attempts(request)
                else:
                    security.register_failed_attempt(request, username)
                    logger.warning("Invalid password for user %s from client %s", username, params.get("c"))
            else:
                if not u or not p:
                    # Silent fail for missing credentials is ok, but log if it looks like a login attempt
                    if "ping" in path:
                        logger.warning("Missing credentials for %s", path)

    if not authorized:
        if "rest/" in path:
            logger.warning("Returning 403 for path %s and user %s", path, username)
            return JSONResponse({"error": {"code": 40, "message": "Auth failed"}}, status_code=403)
        return RedirectResponse(f"/login?next={username}/{path}")

    # --- 3.5 REGISTRAR ACTIVIDAD ---
    from starlette.background import BackgroundTasks as StarletteBackgroundTasks

    bg = StarletteBackgroundTasks()

    def update_last_access(uname):
        try:
            from database import SessionLocal

            with SessionLocal() as session:
                from database import User
                from sqlalchemy import func

                session.query(User).filter(User.username == uname).update({User.last_access: func.now()})
                session.commit()
        except:
            pass

    bg.add_task(update_last_access, username)

    # 3. IP CACHÉ
    try:
        target_ip = await manager.get_or_spawn_container_async(username)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

    # 4. PROXY
    target_url = f"http://{target_ip}:4533/{username}/{path}"
    if request.query_params:
        target_url += f"?{str(request.query_params)}"

    # Whitelist de cabeceras seguras (NUNCA pasar cookies o IPs externas)
    safe_keys = {"user-agent", "accept", "accept-encoding", "accept-language", "range", "content-type"}
    req_headers = {k: v for k, v in request.headers.items() if k.lower() in safe_keys}

    # Inyectar la identidad de forma limpia
    req_headers["x-navidrome-user"] = username
    # print(f"[DEBUG-PROXY] Clean Headers for {username}: {req_headers}")

    try:
        body = await request.body()
        rp_req = proxy_client.build_request(request.method, target_url, headers=req_headers, content=body)
        rp_resp = await proxy_client.send(rp_req, stream=True)

        # Agregamos el cierre del proxy al grupo de tareas de fondo
        bg.add_task(rp_resp.aclose)

        headers = {
            k: v
            for k, v in rp_resp.headers.items()
            if k.lower() not in {"content-encoding", "content-length", "transfer-encoding", "connection"}
        }

        return StreamingResponse(rp_resp.aiter_bytes(), status_code=rp_resp.status_code, headers=headers, background=bg)
    except Exception as e:
        return JSONResponse({"error": f"Proxy error: {str(e)}"}, status_code=502)
