import asyncio
import logging
import os
import shutil
import socket
import threading
import time

import docker
import storage_maintenance
from aoede_config import settings
from starlette.concurrency import run_in_threadpool

client = docker.from_env()
POOL_ROOT = "/saas-data/pool"
DATA_ROOT = f"{settings.MUSIC_ROOT}"  # Ruta interna del contenedor (/saas-data/users)
logger = logging.getLogger(__name__)

# --- GLOBAL IP CACHE ---
# Avoids saturating the system with constant Health Checks
# Estructura: { "username": ("172.xx.xx.xx", timestamp) }
ip_cache = {}
_navidrome_starting: dict[str, asyncio.Task[str]] = {}
_pool_status_lock = threading.Lock()
_pool_refresh_lock = threading.Lock()
_pool_status_cache = {
    "measure_root": None,
    "used_bytes": 0,
    "timestamp": 0.0,
}


def provision_user_env(username: str):
    """Creates folders and initial configuration"""
    user_dir = f"{DATA_ROOT}/{username}"

    # Aoede and per-user Navidrome containers share UID 1000.
    dirs_to_create = [
        f"{user_dir}/data",
        f"{user_dir}/music",
        f"{user_dir}/music/playlists",
        f"{user_dir}/music/Library",  # For downloaded tracks
    ]

    for dir_path in dirs_to_create:
        os.makedirs(dir_path, mode=0o750, exist_ok=True)
        try:
            # Force permissions even if directory existed
            os.chmod(dir_path, 0o750)
        except Exception:
            pass

    logger.info("Provisioned user environment for %s", username)


def wait_for_port(ip, port, timeout=15):
    """Waits until the port responds or times out"""
    # print(f"[HEALTH-CHECK] Waiting for {ip}:{port}...") # Commented out to clean logs
    start_time = time.time()
    while time.time() - start_time < timeout:
        try:
            with socket.create_connection((ip, port), timeout=1):
                # print(f"[HEALTH-CHECK] Success connection with {ip}!")
                return True
        except (OSError, ConnectionRefusedError):
            time.sleep(0.5)
    return False


def _navidrome_ip(container) -> str:
    networks = container.attrs["NetworkSettings"]["Networks"]
    network = networks.get("aoede-global") or next(iter(networks.values()), {})
    return network.get("IPAddress", "")


def get_or_spawn_container(username: str) -> str:
    container_name = f"navidrome-{username}"
    cached = ip_cache.get(username)
    data_dir = f"{settings.HOST_DATA_ROOT}/users/{username}/data"

    try:
        container = client.containers.get(container_name)
        if container.status != "running":
            ip_cache.pop(username, None)
            # Legacy containers drop all capabilities but default to UID 0,
            # which cannot write the SQLite files owned by UID 1000.
            config = container.attrs.get("Config", {})
            logs = container.attrs.get("HostConfig", {}).get("LogConfig", {})
            unlimited = logs.get("Type") == "json-file" and not (logs.get("Config") or {}).get("max-size")
            legacy = (
                container.status == "exited"
                and (
                    config.get("User", "") in {"", "0", "root", "0:0"}
                    or (config.get("User") == "1000:1000" and unlimited)
                )
                and any(
                    mount.get("Type") == "bind"
                    and mount.get("Destination") == "/data"
                    and mount.get("Source") == data_dir
                    and mount.get("RW")
                    for mount in container.attrs.get("Mounts", [])
                )
            )
            if container.status in {"dead", "removing", "restarting", "paused"}:
                raise RuntimeError(f"Navidrome is {container.status}. Check the container in System Monitor.")
            if legacy:
                container.remove()
                container = None
            else:
                container.start()
        elif cached and time.time() - cached[1] < 300 and _navidrome_ip(container) == cached[0]:
            return cached[0]

    except docker.errors.NotFound:
        container = None

    if container is None:
        ip_cache.pop(username, None)
        logger.info("Creating Navidrome container for %s", username)
        container = client.containers.run(
            image=settings.NAVIDROME_IMAGE,
            name=container_name,
            detach=True,
            user="1000:1000",
            log_config=docker.types.LogConfig(type="json-file", config={"max-size": "10m", "max-file": "3"}),
            network="aoede-global",  # Ensure this network exists in your docker-compose
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            environment={
                "ND_BASEURL": f"/{username}",
                "ND_MUSICROOT": "/music",
                "ND_LOGLEVEL": "info",
                "ND_PORT": "4533",
                "ND_SCANSCHEDULE": "1h",
                "ND_REVERSEPROXYUSERHEADER": "x-navidrome-user",
                "ND_REVERSEPROXYWHITELIST": settings.NAVIDROME_REVERSE_PROXY_WHITELIST,
                "ND_ENABLELOGINFORM": "false",
                "ND_PROMOTEUSERTOADMIN": "true",
                "ND_ENABLEUSEREDITING": "false",
                "ND_DEFAULTTHEME": "Spotify-ish",
            },
            volumes={
                # Data persistence
                data_dir: {"bind": "/data", "mode": "rw"},
                # Global Music Pool (Shared, Read-Only)
                f"{settings.HOST_DATA_ROOT}/pool": {"bind": "/music/Library", "mode": "ro"},
                # User Playlists (Private, Read-Write) - Mounted so M3U files generated by Aoede are seen
                f"{settings.HOST_DATA_ROOT}/users/{username}/music/playlists": {
                    "bind": "/music/Playlists",
                    "mode": "rw",
                },
            },
        )

    # Reload info to get updated IP
    container.reload()
    ip_address = _navidrome_ip(container)
    if not ip_address:
        ip_cache.pop(username, None)
        raise RuntimeError("Navidrome has no network address.")

    # 2. HEALTH CHECK (Only if not in cache or just started)
    if wait_for_port(ip_address, 4533):
        # 3. SAVE TO CACHE
        ip_cache[username] = (ip_address, time.time())
        return ip_address
    else:
        raise Exception(f"Navidrome at {ip_address} did not respond after 15s. Check logs.")


async def get_or_spawn_container_async(username: str) -> str:
    task = _navidrome_starting.get(username)
    if task is None:
        task = asyncio.create_task(run_in_threadpool(get_or_spawn_container, username))
        _navidrome_starting[username] = task

        def finish(completed):
            _navidrome_starting.pop(username, None)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finish)
    # A caller navigating away must not cancel the shared container startup.
    return await asyncio.shield(task)


def stop_user_container(username: str):
    """Detiene y elimina el contenedor del usuario para liberar recursos"""
    container_name = f"navidrome-{username}"
    try:
        container = client.containers.get(container_name)
        if container.status == "running":
            logger.info("Stopping container %s", container_name)
            container.stop()

        logger.info("Removing container %s", container_name)
        container.remove()

    except docker.errors.NotFound:
        pass  # Ya no existe
    except Exception as e:
        logger.warning("Failed to remove container %s: %s", container_name, e)
    finally:
        ip_cache.pop(username, None)


def get_dir_size(path):
    """Count regular files only. A concurrent deletion is harmless, a partial scan is not."""
    total = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                    elif entry.is_dir(follow_symlinks=False):
                        total += get_dir_size(entry.path)
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        pass
    return total


def invalidate_pool_status_cache():
    with _pool_status_lock:
        _pool_status_cache["timestamp"] = 0.0


def pool_volume():
    return POOL_ROOT if os.path.isdir(POOL_ROOT) else os.path.dirname(POOL_ROOT)


def move_into_pool(source, destination, *, limit_gb=None):
    # A full scan must see the file either before or after this increment, never both.
    size = os.path.getsize(source)
    with _pool_refresh_lock:
        if limit_gb is not None:
            if _measure_pool_bytes() + size > limit_gb * 1024**3:
                raise OSError("Track exceeds the remaining library quota.")
            parent = os.path.dirname(destination)
            copying = os.stat(source).st_dev != os.stat(parent).st_dev
            storage_maintenance.require_free_space(
                parent, storage_maintenance.MIN_FREE_BYTES + (size if copying else 0)
            )
        if os.path.lexists(destination):
            raise FileExistsError("Library destination already exists")
        shutil.move(source, destination)
        with _pool_status_lock:
            if _pool_status_cache["timestamp"]:
                _pool_status_cache["used_bytes"] += size


def _measure_pool_bytes(force_refresh: bool = False, cached_only: bool = False):
    measure_root = POOL_ROOT

    now = time.time()
    ttl = max(int(getattr(settings, "POOL_STATUS_CACHE_TTL_SECONDS", 60) or 0), 0)

    with _pool_status_lock:
        if cached_only:
            return (
                int(_pool_status_cache["used_bytes"] or 0) if _pool_status_cache["measure_root"] == measure_root else 0
            )
        cache_fresh = (
            not force_refresh
            and ttl > 0
            and _pool_status_cache["measure_root"] == measure_root
            and now - float(_pool_status_cache["timestamp"] or 0) < ttl
        )
        if cache_fresh:
            return int(_pool_status_cache["used_bytes"] or 0)

        previous = _pool_status_cache["timestamp"]
    used_bytes = get_dir_size(measure_root)
    with _pool_status_lock:
        _pool_status_cache.update(
            {
                "measure_root": measure_root,
                "used_bytes": used_bytes,
                "timestamp": time.time() if _pool_status_cache["timestamp"] == previous else 0.0,
            }
        )
    return used_bytes


def refresh_pool_status_cache():
    if not _pool_refresh_lock.acquire(blocking=False):
        return
    try:
        _measure_pool_bytes()
    except OSError as exc:
        logger.warning("Cannot refresh library size: %s", exc)
    finally:
        _pool_refresh_lock.release()


def get_pool_status(db, force_refresh: bool = False, cached_only: bool = False):
    """
    Retorna (used_gb, limit_gb, percent) del Global Pool.
    Cuenta solo los archivos de la biblioteca.
    Lee el limit_gb de SystemSettings.
    """
    try:
        if cached_only:
            used_bytes = _measure_pool_bytes(cached_only=True)
        else:
            # Queue admission and background refresh share one directory walk.
            with _pool_refresh_lock:
                used_bytes = _measure_pool_bytes(force_refresh=force_refresh)
        used_gb = used_bytes / (1024**3)

        # 2. Obtener Límite Global
        # Importación local para evitar ciclo
        from database import SystemSettings

        sys_settings = db.query(SystemSettings).first()
        if not sys_settings:
            sys_settings = SystemSettings(pool_limit_gb=100)
            db.add(sys_settings)
            db.commit()

        limit_gb = sys_settings.pool_limit_gb

        percent = (used_gb / limit_gb) * 100 if limit_gb > 0 else 0
        return (used_bytes * 100 // 1024**3) / 100, limit_gb, round(min(percent, 100), 1)

    except Exception as e:
        logger.warning("Failed to compute pool quota status: %s", e)
        if not cached_only:
            raise OSError("Cannot verify library quota. Check storage and permissions.") from e
        return 0.0, 0, 0.0
