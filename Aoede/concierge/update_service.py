from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import database
import httpx
import ops_core as ops
import storage_maintenance
from aoede_config import normalize_update_repo_url
from build_info_service import _get_revision_since_version_bump, get_build_info
from job_service import (
    acquire_lock,
    create_admin_job,
    get_active_operation_lock,
    last_job_activity,
    release_lock,
    update_admin_job_progress,
)

try:
    COMPOSE_UPDATE_TIMEOUT_SECONDS = min(7200, max(300, int(os.getenv("COMPOSE_UPDATE_TIMEOUT_SECONDS", "2400"))))
except ValueError:
    COMPOSE_UPDATE_TIMEOUT_SECONDS = 2400
DOCKER_PRUNE_TIMEOUT_SECONDS = 120
BUILD_CACHE_RETENTION_DAYS = 7
HEALTH_CHECK_TIMEOUT_SECONDS = 180
UPDATER_RUNTIME_GENERATION = 2
UPDATER_HANDOFF_DELAY_SECONDS = max(60, int(os.getenv("UPDATER_HANDOFF_DELAY_SECONDS", "600")))
# How long an admin job can sit at status="running" without progressing
# before apply-update treats it as a zombie and forcibly reclaims its
# lock. Real apply-update runs in 2-5 minutes; the default 30 min leaves
# plenty of headroom for a slow backup or fetch while still unblocking
# the operator far sooner than the 120-min hard lock timeout.
ADMIN_LOCK_ZOMBIE_SECONDS = int(os.getenv("ADMIN_LOCK_ZOMBIE_SECONDS", "1800"))


def get_internal_updater_token():
    return hashlib.sha256(f"aoede-updater:{ops.settings.SECRET_KEY}".encode("utf-8")).hexdigest()


def _restart_updater_container() -> None:
    result = ops._run_compose_command(
        ["up", "-d", "--build", "--force-recreate", "--no-deps", "updater"],
        check=False,
        timeout_seconds=COMPOSE_UPDATE_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        error = (result.stderr or result.stdout or "updater rebuild failed").strip()
        raise RuntimeError(error)


def refresh_stale_updater_runtime() -> bool | None:
    """Restart an updater that predates the current bind-mounted source.

    The updater deliberately stays alive while Compose recreates Concierge so
    its progress page remains available. After the first upgrade that adds a
    new updater capability, the old Python process still has the prior modules
    in memory. Concierge performs this delayed one-time handoff after the apply
    job has had time to finish; subsequent health checks carry the generation.
    """

    try:
        response = httpx.get("http://updater:8090/health", timeout=3.0)
        response.raise_for_status()
        payload = response.json()
        generation = int(payload.get("runtime_generation") or 0)
        source_current = bool(payload.get("source_current"))
    except Exception:
        generation = 0
        source_current = False
    if generation >= UPDATER_RUNTIME_GENERATION and source_current:
        return False
    # A slow update can still be active when the handoff timer expires.
    with database.SessionLocal() as db:
        if not acquire_lock(db, None):
            return None
        try:
            _restart_updater_container()
            return True
        finally:
            release_lock(db, None)


async def updater_runtime_handoff_scheduler() -> None:
    await asyncio.sleep(UPDATER_HANDOFF_DELAY_SECONDS)
    try:
        while (restarted := await asyncio.to_thread(refresh_stale_updater_runtime)) is None:
            await asyncio.sleep(60)
        if restarted:
            print("Restarted stale updater runtime after source upgrade", flush=True)
    except Exception as exc:
        print(f"Could not refresh stale updater runtime: {exc}", flush=True)


def get_update_monitor_token(job_id: int) -> str:
    return hmac.new(
        ops.settings.SECRET_KEY.encode("utf-8"),
        f"update-monitor:{job_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def get_update_monitor_path(job_id: int) -> str:
    return f"/updater/jobs/{job_id}?access={get_update_monitor_token(job_id)}"


def is_updater_monitor_available(job_id: int) -> bool:
    try:
        response = httpx.get(
            f"http://nginx/updater/api/jobs/{job_id}",
            params={"access": get_update_monitor_token(job_id)},
            timeout=2.0,
            follow_redirects=False,
        )
        return response.status_code == 200
    except Exception:
        return False


def _select_services_for_update(changed_files: list[str]) -> tuple[list[str], list[str]]:
    selected = []
    deferred = ["updater"]

    compose_changed = any(ops._path_matches_required_target(path, "docker-compose.yaml") for path in changed_files)

    concierge_backend_changed = compose_changed or any(
        (variant.endswith(".py") and "concierge/" in variant and "concierge/tests/" not in variant)
        or ops._path_matches_required_target(path, "concierge/requirements.txt")
        or ops._path_matches_required_target(path, "concierge/requirements-spotdl.txt")
        or ops._path_matches_required_target(path, "concierge/Dockerfile")
        or ops._path_matches_required_target(path, "concierge/Dockerfile.updater")
        or ops._path_matches_required_target(path, "concierge/entrypoint.sh")
        for path in changed_files
        for variant in ops._path_variants_for_match(path)
    )

    if concierge_backend_changed:
        selected.append("concierge")

    worker_changed = any(
        "downloader-worker/" in variant for path in changed_files for variant in ops._path_variants_for_match(path)
    )
    worker_protocol_changed = any(
        ops._path_matches_required_target(path, "concierge/downloader_worker_client.py") for path in changed_files
    )
    compose_changed = any(ops._path_matches_required_target(path, "docker-compose.yaml") for path in changed_files)

    if worker_changed or worker_protocol_changed or compose_changed:
        selected.append("downloader")

    if any(ops._path_matches_required_target(path, "nginx.conf") for path in changed_files):
        selected.append("nginx")
    if compose_changed:
        if "nginx" not in selected:
            selected.append("nginx")
        # Keep the externally-facing Cloudflare tunnel alive while application
        # services are recreated. It has no runtime dependency on the changed
        # Python/Compose source, and recreating it interrupts the update monitor
        # precisely when the rest of the stack is temporarily unavailable.

    return selected, deferred


def _truncate_log_text(value, limit: int = 700):
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value or "")
    text = text.strip()
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _log_command_result(
    job_id: int,
    label: str,
    result,
    *,
    include_command_on_success: bool = False,
    include_output_on_success: bool = False,
):
    if isinstance(result, dict):
        ok = bool(result.get("ok"))
        command = result.get("command")
        stdout = _truncate_log_text(result.get("stdout"))
        stderr = _truncate_log_text(result.get("stderr"))
        returncode = result.get("returncode")
    else:
        ok = getattr(result, "returncode", 1) == 0
        command = None
        stdout = _truncate_log_text(getattr(result, "stdout", ""))
        stderr = _truncate_log_text(getattr(result, "stderr", ""))
        returncode = getattr(result, "returncode", None)

    status_label = "succeeded" if ok else "failed"
    suffix = f" (exit {returncode})" if returncode is not None else ""
    update_admin_job_progress(job_id, message=f"{label} {status_label}{suffix}")
    if command and (not ok or include_command_on_success):
        update_admin_job_progress(job_id, message=f"{label} command: {command}")
    if stdout and (not ok or include_output_on_success):
        update_admin_job_progress(job_id, message=f"{label} stdout: {stdout}")
    if stderr and (not ok or include_output_on_success):
        update_admin_job_progress(job_id, message=f"{label} stderr: {stderr}")


def _serialize_update_state_payload(payload):
    payload = payload or {}
    return json.dumps(payload, ensure_ascii=False)


def save_update_state(db, payload):
    settings_row = ops.ensure_system_settings_record(db)
    settings_row.update_state_json = _serialize_update_state_payload(payload)
    db.commit()


def _pending_update_services(db, before_job_id: int | None = None) -> tuple[list[str], bool]:
    """Recover unfinished deployments, even after a later worker-only update."""
    query = db.query(database.AdminJob).filter(database.AdminJob.job_type == "apply_update")
    if before_job_id is not None:
        query = query.filter(database.AdminJob.id < before_job_id)
    pending = []
    completed = set()
    rebuild = False
    # ponytail: recovery uses retained job history; use a deployment journal if it must outlive retention.
    for job in query.order_by(database.AdminJob.id.desc()).all():
        try:
            details = json.loads(job.details_json or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(details, dict) or not isinstance(details.get("services"), list):
            continue
        services = [name for name in ("concierge", "downloader", "nginx") if name in details["services"]]
        # Legacy updaters sometimes accepted the old healthy containers after a timeout.
        logs = details.get("logs")
        timed_out = isinstance(logs, list) and any(
            isinstance(log, dict)
            and str(log.get("message", "")).startswith(
                ("Compose update failed (exit 124)", "Compose command timed out")
            )
            for log in logs
        )
        if job.status == "completed" and not timed_out:
            completed.update(services)
        elif job.status == "failed" or timed_out:
            outstanding = [name for name in services if name not in completed]
            pending.extend(name for name in outstanding if name not in pending)
            if outstanding and (timed_out or details.get("rebuild_required") is True):
                rebuild = True
    return pending, rebuild


def get_update_state(db):
    settings_row = ops.ensure_system_settings_record(db)
    state = {}
    if settings_row.update_state_json:
        try:
            state = json.loads(settings_row.update_state_json)
        except Exception:
            state = {}
    if not isinstance(state, dict):
        state = {}
    source = ops.settings.UPDATE_SOURCE_REPO_URL
    branch = ops.settings.UPDATE_SOURCE_BRANCH
    cached_source = state.get("source_repo_url", source)
    if (
        not isinstance(cached_source, str)
        or normalize_update_repo_url(cached_source) != source
        or state.get("source_branch", branch) != branch
    ):
        state = {}
    current = state.get("current") or get_build_info()
    state["current"] = {**current, "repo_url": source}
    state["source_repo_url"] = source
    state["source_branch"] = branch
    state.setdefault("message", "No update check performed yet")
    state.setdefault("status", "idle")
    state.setdefault("behind_count", 0)
    state.setdefault("ahead_count", 0)
    state.setdefault("update_available", False)
    state.setdefault("pending_commits", [])
    state.setdefault("remote", {"commit": "unknown", "full_commit": "unknown"})
    pending_services, _ = _pending_update_services(db) if db is not None else ([], False)
    state["deployment_pending"] = bool(pending_services)
    state["pending_services"] = pending_services
    if pending_services:
        state["update_available"] = True
        state["message"] = (
            f"A previous update did not finish deploying: {', '.join(pending_services)}. "
            "Apply the update again to finish restarting these services."
        )
    return state


def _parse_state_checked_at(payload: dict):
    checked_at = (payload or {}).get("checked_at")
    if not checked_at:
        return None
    try:
        parsed = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except Exception:
        return None


def is_update_state_stale(db, max_age_hours: int = 24):
    state = get_update_state(db)
    checked_at = _parse_state_checked_at(state)
    if not checked_at:
        return True
    return (ops.utcnow() - checked_at).total_seconds() >= (max_age_hours * 3600)


def _run_git(args, *, check=True, fallback=None, include_details=False):
    return ops._run_git(args, check=check, fallback=fallback, include_details=include_details)


def _clear_git_index_lock() -> bool:
    """Remove a stale .git/index.lock left by an interrupted git operation.

    A container restart mid-update (git fetch / git reset) leaves this file
    behind, causing every subsequent git command to fail with
    'Another git process seems to be running in this repository'.
    Safe to remove when no git process is actually running.
    Returns True if the file was found and removed.
    """
    index_lock = ops.REPO_ROOT / ".git" / "index.lock"
    if index_lock.exists():
        try:
            index_lock.unlink()
            return True
        except OSError:
            pass
    return False


def _fetch_update_tracking_ref():
    return _run_git(
        [
            "fetch",
            "--prune",
            "--no-tags",
            "--no-write-fetch-head",
            ops.settings.UPDATE_SOURCE_REPO_URL,
            f"+refs/heads/{ops.settings.UPDATE_SOURCE_BRANCH}:{ops.UPDATE_TRACKING_REMOTE}",
        ],
        fallback="",
        include_details=True,
    )


def _get_remote_branch_sha_via_ls_remote():
    result = _run_git(
        ["ls-remote", ops.settings.UPDATE_SOURCE_REPO_URL, f"refs/heads/{ops.settings.UPDATE_SOURCE_BRANCH}"],
        fallback="",
        include_details=True,
    )
    if not isinstance(result, dict) or not result.get("ok"):
        return None, result
    stdout = result.get("stdout") or ""
    first_line = stdout.splitlines()[0].strip() if stdout else ""
    if not first_line:
        return None, result
    remote_sha = first_line.split()[0].strip()
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", remote_sha):
        return None, result
    return remote_sha, result


def _parse_github_repo_slug(repo_url: str):
    parsed = urlparse(repo_url)
    path = (parsed.path or "").strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [part for part in path.split("/") if part]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return None


async def _get_remote_release_version():
    repo_slug = _parse_github_repo_slug(ops.settings.UPDATE_SOURCE_REPO_URL)
    if not repo_slug:
        return None
    url = f"https://raw.githubusercontent.com/{repo_slug}/{ops.settings.UPDATE_SOURCE_BRANCH}/VERSION"
    try:
        response = httpx.get(url, timeout=10.0, follow_redirects=True)
        if response.status_code >= 400:
            return None
        raw = response.text.strip()
        if not raw:
            return None
        return raw if raw.startswith("v") else f"v{raw}"
    except Exception:
        return None


def _build_remote_version_display(
    current: dict, remote_ref: str | None, remote_release_version: str | None, remote_commit: str
):
    release_version = remote_release_version or current.get("release_version") or "v0.0.0"
    if remote_ref:
        remote_revision = _get_revision_since_version_bump(remote_ref)
        if remote_revision != "unknown":
            return f"{release_version}+r{remote_revision}"
    if remote_commit and remote_commit != "unknown":
        return f"{release_version} ({remote_commit})"
    return release_version


def _get_update_details_via_fetch(local_full_commit: str, current: dict):
    remote_release_version = None
    fetch_result = _fetch_update_tracking_ref()
    if not fetch_result or not fetch_result.get("ok"):
        return None, fetch_result
    remote_full_commit = _run_git(["rev-parse", "--verify", ops.UPDATE_TRACKING_REMOTE], fallback=None)
    if not remote_full_commit:
        return None, fetch_result
    remote_commit = remote_full_commit[:7]
    counts = _run_git(
        ["rev-list", "--left-right", "--count", f"HEAD...{ops.UPDATE_TRACKING_REMOTE}"], fallback="0	0"
    )
    ahead_count = 0
    behind_count = 0
    try:
        ahead_str, behind_str = counts.split()
        ahead_count = int(ahead_str)
        behind_count = int(behind_str)
    except Exception:
        pass
    pending_commits_raw = _run_git(["log", "--oneline", f"HEAD..{ops.UPDATE_TRACKING_REMOTE}", "-n", "10"], fallback="")
    pending_commits = [line.strip() for line in pending_commits_raw.splitlines() if line.strip()]
    payload = {
        "checked_at": ops.utcnow().isoformat(),
        "status": "ok",
        "message": "Update check completed",
        "source_repo_url": ops.settings.UPDATE_SOURCE_REPO_URL,
        "source_branch": ops.settings.UPDATE_SOURCE_BRANCH,
        "current": {**current, "full_commit": local_full_commit, "dirty": _get_worktree_dirty()},
        "remote": {
            "commit": remote_commit,
            "full_commit": remote_full_commit,
            "release_version": remote_release_version,
            "version": _build_remote_version_display(
                current, ops.UPDATE_TRACKING_REMOTE, remote_release_version, remote_commit
            ),
        },
        "ahead_count": ahead_count,
        "behind_count": behind_count,
        "update_available": behind_count > 0,
        "pending_commits": pending_commits,
        "fetch_result": fetch_result,
    }
    return payload, fetch_result


def _get_worktree_dirty():
    status = _run_git(
        ["status", "--porcelain", "--untracked-files=no", "--", ".", ":(exclude).env", ":(exclude)Aoede/.env"],
        fallback="",
    )
    return bool(status and status.strip())


async def _get_update_check_payload():
    current = get_build_info()
    local_full_commit = _run_git(["rev-parse", "HEAD"], fallback="unknown")
    remote_sha, ls_remote_result = _get_remote_branch_sha_via_ls_remote()
    if remote_sha:
        remote_release_version = await _get_remote_release_version()
        remote_short = remote_sha[:7]
        update_available = remote_sha != local_full_commit
        behind_count = 1 if update_available else 0
        payload = {
            "checked_at": ops.utcnow().isoformat(),
            "status": "ok",
            "message": "Update check completed",
            "source_repo_url": ops.settings.UPDATE_SOURCE_REPO_URL,
            "source_branch": ops.settings.UPDATE_SOURCE_BRANCH,
            "current": {**current, "full_commit": local_full_commit, "dirty": _get_worktree_dirty()},
            "remote": {
                "commit": remote_short,
                "full_commit": remote_sha,
                "release_version": remote_release_version,
                "version": _build_remote_version_display(current, None, remote_release_version, remote_short),
            },
            "ahead_count": 0,
            "behind_count": behind_count,
            "update_available": update_available,
            "pending_commits": [],
            "fetch_result": ls_remote_result,
        }
        return payload

    payload, fetch_result = _get_update_details_via_fetch(local_full_commit, current)
    if not payload:
        fetch_error = ""
        fetch_stdout = ""
        fetch_returncode = None
        if isinstance(ls_remote_result, dict) and not ls_remote_result.get("ok"):
            fetch_error = ls_remote_result.get("stderr") or ls_remote_result.get("stdout") or ""
            fetch_returncode = ls_remote_result.get("returncode")
        elif isinstance(fetch_result, dict):
            fetch_error = fetch_result.get("stderr") or ""
            fetch_stdout = fetch_result.get("stdout") or ""
            fetch_returncode = fetch_result.get("returncode")
        error_message = "Failed to fetch update reference from GitHub main"
        if fetch_error:
            error_message = f"{error_message}: {fetch_error}"
        return {
            "checked_at": ops.utcnow().isoformat(),
            "status": "error",
            "message": error_message,
            "source_repo_url": ops.settings.UPDATE_SOURCE_REPO_URL,
            "source_branch": ops.settings.UPDATE_SOURCE_BRANCH,
            "current": {**current, "full_commit": local_full_commit, "dirty": _get_worktree_dirty()},
            "remote": {"commit": "unknown", "full_commit": "unknown"},
            "ahead_count": 0,
            "behind_count": 0,
            "update_available": False,
            "pending_commits": [],
            "fetch_result": fetch_result,
            "fetch_stdout": fetch_stdout,
            "fetch_returncode": fetch_returncode,
        }

    return payload


def _fetch_update_changes(target_sha: str):
    result = _fetch_update_tracking_ref()
    if not result or not result.get("ok"):
        raise RuntimeError((result or {}).get("stderr") or "git fetch failed")
    if _run_git(["rev-parse", "--verify", ops.UPDATE_TRACKING_REMOTE]) != target_sha:
        raise RuntimeError("The remote branch changed during the update. Check for updates again.")
    diff = _run_git(["diff", "--name-only", f"HEAD..{target_sha}"])
    if diff is None:
        raise RuntimeError("Could not identify changed services. Workspace left unchanged.")
    return [line.strip() for line in diff.splitlines() if line.strip()]


def _strict_worker_mode_enabled() -> bool:
    import downloader_worker_client

    db = database.SessionLocal()
    try:
        return downloader_worker_client.get_downloader_mode(db) == "worker"
    finally:
        db.close()


def _running_container_ids(services):
    names = {"concierge": "concierge", "downloader": "aoede_downloader", "nginx": "aoede_nginx"}
    result = ops._run_docker_command(
        ["ps", "--no-trunc", "--format", "{{.Names}} {{.ID}}"], check=True, timeout_seconds=20
    )
    running = dict(line.split() for line in result.stdout.splitlines() if line.strip())
    return {service: running.get(names[service]) for service in services}


def worker_hashes():
    root = ops.COMPOSE_PROJECT_ROOT / "downloader-worker"
    try:
        return {
            name: hashlib.sha256((root / name).read_bytes()).hexdigest()
            for name in ("worker.py", "auth_browser.py", "requirements.txt", "requirements-spotdl.txt")
        }
    except OSError as exc:
        raise RuntimeError(
            f"Cannot read {exc.filename}. Check the Aoede workspace mount and restore the complete downloader-worker directory."
        ) from exc


def _worker_pin():
    requirements = ops.COMPOSE_PROJECT_ROOT / "downloader-worker" / "requirements.txt"
    match = re.search(r"^yt-dlp(?:\[[^]]+\])?==([0-9.]+)", requirements.read_text(), re.M)
    return match[1] if match else None


def _run_post_update_health_check(
    downloader_required: bool | None = None, expected_ytdlp: str | None = None, verify_nginx=False
):
    backend = "http://concierge:8000/login"
    urls = ["http://nginx/login"] if verify_nginx else [backend, "http://nginx/login"]
    host = ops.settings.DOMAIN or "localhost"
    downloader_url = "http://downloader:8081/health"
    if downloader_required is None:
        downloader_required = _strict_worker_mode_enabled()
    timeout_seconds = HEALTH_CHECK_TIMEOUT_SECONDS
    deadline = ops.utcnow().timestamp() + timeout_seconds
    last_error = "health check did not start"

    while ops.utcnow().timestamp() < deadline:
        for url in urls:
            try:
                # Docker service aliases are not necessarily in ALLOWED_HOSTS.
                response = httpx.get(url, headers={"Host": host}, timeout=5.0, follow_redirects=False)
                # The domain template redirects HTTP to HTTPS. Check the backend
                # directly instead of following a public URL from the updater.
                if (
                    verify_nginx
                    and response.status_code == 301
                    and response.headers.get("location") == f"https://{host}/login"
                ):
                    url = backend
                    response = httpx.get(url, headers={"Host": host}, timeout=5.0, follow_redirects=False)
                if response.status_code == 200:
                    worker_status = {"url": downloader_url, "available": False, "required": downloader_required}
                    try:
                        worker_response = httpx.get(downloader_url, timeout=5.0, follow_redirects=True)
                        worker_status = {
                            "url": downloader_url,
                            "available": worker_response.status_code == 200,
                            "status_code": worker_response.status_code,
                            "required": downloader_required,
                        }
                        if expected_ytdlp and worker_status["available"]:
                            report = worker_response.json()
                            if report.get("source_hashes") != worker_hashes():
                                return {"ok": False, "error": "Downloader files do not match the deployed checkout"}
                            actual = report["versions"]["yt-dlp"]
                            worker_status["yt-dlp"] = actual
                            if actual != expected_ytdlp:
                                return {
                                    "ok": False,
                                    "error": f"Downloader reports yt-dlp {actual}, expected {expected_ytdlp}",
                                }
                    except Exception as exc:
                        worker_status["available"] = False
                        worker_status["error"] = str(exc)
                    if (downloader_required or expected_ytdlp) and not worker_status["available"]:
                        last_error = (
                            "downloader worker is unavailable while worker-only mode is enabled"
                            if downloader_required
                            else "Could not verify the updated downloader version"
                        )
                        continue
                    return {
                        "ok": True,
                        "url": url,
                        "status_code": response.status_code,
                        "downloader": worker_status,
                    }
                last_error = f"{url} returned {response.status_code}"
            except Exception as e:
                last_error = str(e)
        time.sleep(2)

    return {"ok": False, "error": last_error}


def _run_check_update_job(job_id: int, triggered_by: str | None):
    db = database.SessionLocal()
    try:
        if not acquire_lock(db, job_id):
            update_admin_job_progress(
                job_id,
                message="Another admin operation is already running",
                status="failed",
                phase="error",
                progress=100,
                finished=True,
            )
            return
        update_admin_job_progress(
            job_id, message="Checking GitHub main for updates", status="running", phase="check", progress=25
        )
        payload = asyncio.run(_get_update_check_payload())
        save_update_state(db, payload)
        if payload.get("status") != "ok":
            message = payload.get("message") or "Update check failed"
            status = "failed"
        elif payload.get("update_available"):
            message = f"Update available: {payload['behind_count']} commit(s) behind"
            status = "completed"
        else:
            message = "Already up to date"
            status = "completed"
        update_admin_job_progress(
            job_id, message=message, status=status, phase="done", progress=100, extra=payload, finished=True
        )
    except Exception as e:
        update_admin_job_progress(
            job_id, message=f"Update check failed: {e}", status="failed", phase="error", progress=100, finished=True
        )
    finally:
        try:
            release_lock(db, job_id)
        finally:
            db.close()


def _build_compose_update_args(rebuild_required: bool, services: list[str]) -> list[str]:
    # Application source is bind-mounted, so rebuilding can produce the same
    # image and Compose may otherwise leave the old Python process running
    # against newly replaced templates and modules. The service selector
    # already expands every affected service, so do not let depends_on pull
    # unrelated images into this update.
    compose_args = ["up", "-d", "--force-recreate"]
    if rebuild_required:
        compose_args.append("--no-build")
    return [*compose_args, "--no-deps", "--remove-orphans", *services]


def _run_compose_update(
    job_id: int,
    changed_files: list[str],
    *,
    pending_services: list[str] | None = None,
    pending_rebuild: bool = False,
    repair=False,
):
    services, deferred_services = _select_services_for_update(changed_files)
    for service in pending_services or []:
        if service in {"concierge", "downloader", "nginx"} and service not in services:
            services.append(service)
    normalized_changed_files = ops.normalize_changed_files(changed_files)
    rebuild_targets = ops.matched_rebuild_targets(changed_files)
    rebuild_required = ops.should_rebuild_for_changed_files(changed_files) or bool(pending_services and pending_rebuild)

    if not services:
        update_admin_job_progress(
            job_id,
            message="No backend services require recreation",
            phase="skip_recreate",
            progress=85,
            status="running",
            extra={
                "changed_files": normalized_changed_files[:100],
                "rebuild_required": rebuild_required,
                "rebuild_targets": rebuild_targets,
                "services": services,
                "deferred_services": deferred_services,
            },
        )
        return (
            False,
            {"status": "skipped", "message": "No backend services require recreation"},
            normalized_changed_files,
            rebuild_targets,
        )

    if "downloader" in services:
        worker_hashes()
    compose_args = _build_compose_update_args(rebuild_required, services)
    if repair:
        compose_args.remove("--remove-orphans")
    compose_phase = "build" if rebuild_required else "recreate"
    compose_progress = 80 if rebuild_required else 85
    compose_message = (
        f"Building updated images and recreating services: {' '.join(services)}"
        if rebuild_required
        else f"Recreating services without image rebuild: {' '.join(services)}"
    )
    update_admin_job_progress(
        job_id,
        message=compose_message,
        phase=compose_phase,
        progress=compose_progress,
        status="running",
        extra={
            "changed_files": normalized_changed_files[:100],
            "rebuild_required": rebuild_required,
            "rebuild_targets": rebuild_targets,
            "services": services,
            "deferred_services": deferred_services,
        },
    )
    if rebuild_targets:
        update_admin_job_progress(job_id, message=f"Rebuild triggered by: {', '.join(rebuild_targets)}")
    else:
        update_admin_job_progress(job_id, message="No rebuild-triggering files detected in update diff")
    update_admin_job_progress(job_id, message=f"Interactive update will recreate: {', '.join(services)}")
    if deferred_services:
        update_admin_job_progress(job_id, message=f"Left running to preserve update UX: {', '.join(deferred_services)}")
    cleaned_before = ops.cleanup_stale_recreate_containers(services)
    if cleaned_before:
        update_admin_job_progress(job_id, message=f"Removed stale recreate containers: {', '.join(cleaned_before)}")

    def run_phase(args, phase, label, start, end):
        last_bucket = 0

        def heartbeat(elapsed, step=None):
            nonlocal last_bucket
            bucket = elapsed // 30
            if bucket <= last_bucket:
                return
            last_bucket = bucket
            message = f"{label} · {elapsed}s elapsed"
            if step:
                message += f" · Docker step {step}"
            update_admin_job_progress(
                job_id, message=message, phase=phase, status="running", progress=min(end, start + bucket)
            )

        update_admin_job_progress(job_id, message=label, phase=phase, progress=start, status="running")
        return ops._run_compose_command(
            args, check=False, timeout_seconds=COMPOSE_UPDATE_TIMEOUT_SECONDS, on_wait=heartbeat
        )

    # Give each image a full deadline. Keep all existing services live until every build succeeds.
    if rebuild_required:
        for index, service in enumerate(("downloader", "concierge")):
            if service not in services:
                continue
            prefix = "downloader-worker/" if service == "downloader" else "concierge/"
            if not (
                pending_rebuild
                and service in (pending_services or [])
                or "docker-compose.yaml" in rebuild_targets
                or any(target.startswith(prefix) for target in rebuild_targets)
            ):
                continue
            start = 80 + index * 4
            build = run_phase(["build", service], "build", f"Building {service}", start, start + 3)
            _log_command_result(job_id, f"Build {service}", build)
            if build.returncode:
                reason = "timed out" if build.returncode == 124 else f"failed (exit {build.returncode})"
                raise RuntimeError(
                    f"Building {service} {reason}. No services were replaced. Retry to reuse cached layers."
                )

    before_ids = _running_container_ids(services)
    completed = run_phase(compose_args, "recreate", f"Restarting {' '.join(services)}", 88, 89)
    _log_command_result(job_id, "Compose update", completed)
    compose_error = (completed.stderr or completed.stdout or "docker compose up failed").strip()
    if completed.returncode != 0:
        conflict_markers = [
            "already in use by container",
            "Conflict. The container name",
        ]
        if any(marker in compose_error for marker in conflict_markers):
            cleaned_retry = ops.cleanup_stale_recreate_containers(services)
            if cleaned_retry:
                update_admin_job_progress(
                    job_id, message=f"Retrying recreate after removing stale containers: {', '.join(cleaned_retry)}"
                )
                retry_completed = ops._run_compose_command(
                    compose_args, check=False, timeout_seconds=COMPOSE_UPDATE_TIMEOUT_SECONDS
                )
                _log_command_result(job_id, "Compose update retry", retry_completed)
                completed = retry_completed
                compose_error = (completed.stderr or completed.stdout or "docker compose up failed").strip()

        if completed.returncode == 124:
            raise RuntimeError("Docker Compose timed out. Deployment not confirmed. Apply the update again.")
        if completed.returncode != 0:
            raise RuntimeError(compose_error)

    update_admin_job_progress(
        job_id,
        message="Checking replacement containers and service health",
        phase="health",
        progress=90,
        status="running",
    )
    health_result = _run_post_update_health_check(
        expected_ytdlp=_worker_pin() if "downloader" in services else None,
        verify_nginx="nginx" in services,
    )
    after_ids = _running_container_ids(services)
    unchanged = [name for name in services if not after_ids[name] or before_ids[name] == after_ids[name]]
    if unchanged:
        raise RuntimeError(f"Replacement containers not running for {', '.join(unchanged)}. Retry the update.")
    if health_result.get("ok"):
        update_admin_job_progress(job_id, message="Health check passed", phase="cleanup", progress=95, status="running")
    else:
        update_admin_job_progress(
            job_id,
            message=f"Health check failed: {health_result.get('error', 'unknown error')}",
            phase="health",
            progress=95,
            status="running",
        )
        raise RuntimeError(f"health check failed: {health_result.get('error', 'unknown error')}")

    if repair or not rebuild_required:
        return rebuild_required, health_result, normalized_changed_files, rebuild_targets
    update_admin_job_progress(job_id, message="Cleaning Docker cache", phase="cleanup", progress=97, status="running")
    try:
        image_prune = subprocess.run(
            ["docker", "image", "prune", "-f"],
            capture_output=True,
            text=True,
            check=False,
            timeout=DOCKER_PRUNE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as e:
        stdout_text = e.stdout.decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        image_prune = subprocess.CompletedProcess(
            e.cmd,
            124,
            stdout=stdout_text,
            stderr=f"Command timed out after {DOCKER_PRUNE_TIMEOUT_SECONDS}s",
        )
    try:
        builder_prune = subprocess.run(
            ["docker", "builder", "prune", "-f", "--filter", f"until={BUILD_CACHE_RETENTION_DAYS * 24}h"],
            capture_output=True,
            text=True,
            check=False,
            timeout=DOCKER_PRUNE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as e:
        stdout_text = e.stdout.decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        builder_prune = subprocess.CompletedProcess(
            e.cmd,
            124,
            stdout=stdout_text,
            stderr=f"Command timed out after {DOCKER_PRUNE_TIMEOUT_SECONDS}s",
        )
    for label, result in (("Docker image prune", image_prune), ("Docker builder prune", builder_prune)):
        _log_command_result(job_id, label, result)
        if result.returncode == 0:
            amount = re.search(
                r"(?im)^Total(?: reclaimed space)?:[ \t]*([\d.]+[ \t]*[KMGTPE]?i?B)\s*$", result.stdout or ""
            )
            if amount:
                update_admin_job_progress(job_id, message=f"{label} reclaimed {amount[1]}")
    return rebuild_required, health_result, normalized_changed_files, rebuild_targets


def _reclaim_zombie_admin_lock(db, threshold_seconds: int = ADMIN_LOCK_ZOMBIE_SECONDS) -> dict | None:
    """If the global admin lock is held by a job that's been at
    status='running' for longer than `threshold_seconds`, mark that job
    failed, release the lock, and clear any leftover .git/index.lock.

    This is the option-3 replacement for the deleted Force Clean Workspace
    button. Crashes / interrupted apply-update runs left their job stuck
    at 'running' (because the dying process couldn't update its own status
    to 'failed'), and the lock then survived until its 120-min expiry.
    Apply-update now auto-recovers on the next invocation instead, by
    treating any job that's been 'running' beyond the threshold as a
    zombie. The threshold is much longer than a real apply-update so we
    don't trample a slow-but-legitimate backup/fetch.

    Runs in the updater container (root, can write /workspace), so the
    index-lock cleanup actually succeeds — that was the deal-breaker
    when the equivalent code ran in the concierge container.

    Returns a small report dict if it reclaimed something, otherwise None.
    """
    lock = (
        db.query(database.AdminOperationLock)
        .filter(database.AdminOperationLock.name == "admin-global-operation")
        .first()
    )
    if not lock or not lock.job_id:
        return None
    held_job = db.query(database.AdminJob).filter(database.AdminJob.id == lock.job_id).first()
    if not held_job or held_job.status in {"completed", "failed"}:
        # acquire_lock's existing self-healing path already handles this.
        return None
    if not lock.acquired_at:
        return None
    # acquired_at is timezone-aware (server_default=func.now()); coerce to UTC.
    acquired = lock.acquired_at if lock.acquired_at.tzinfo else lock.acquired_at.replace(tzinfo=timezone.utc)
    last_activity = max(acquired, last_job_activity(held_job) or acquired)
    age_seconds = (datetime.now(timezone.utc) - last_activity).total_seconds()
    if age_seconds < threshold_seconds:
        return None

    held_job.status = "failed"
    held_job.finished_at = datetime.now(timezone.utc)
    held_job.message = (
        f"Reclaimed by apply-update preflight after {int(age_seconds)}s of inactivity "
        f"(threshold {threshold_seconds}s). Original job did not finish cleanly."
    )
    db.commit()
    release_lock(db, held_job.id)
    cleared_index = _clear_git_index_lock()
    return {
        "reclaimed_job_id": held_job.id,
        "age_seconds": int(age_seconds),
        "index_lock_cleared": cleared_index,
    }


def run_apply_update_job_from_updater(job_id: int, triggered_by: str | None, *, repair=False):
    db = database.SessionLocal()
    temp_path = None
    try:
        # Preflight: free up a stuck/crashed previous apply-update run so
        # this new invocation isn't blocked for 120 min waiting on the
        # hard lock timeout. See _reclaim_zombie_admin_lock for the full
        # rationale — this replaces the deleted Force Clean Workspace
        # button with automatic recovery on the next apply-update click.
        reclaim_report = _reclaim_zombie_admin_lock(db)
        if reclaim_report:
            update_admin_job_progress(
                job_id,
                message=(
                    f"Reclaimed stale lock from job #{reclaim_report['reclaimed_job_id']} "
                    f"({reclaim_report['age_seconds']}s inactive"
                    + (", cleared stale .git/index.lock" if reclaim_report["index_lock_cleared"] else "")
                    + ")"
                ),
                status="running",
                phase="preflight",
                progress=1,
                extra=reclaim_report,
            )

        if not acquire_lock(db, job_id):
            update_admin_job_progress(
                job_id,
                message="Another admin operation is already running",
                status="failed",
                progress=100,
                finished=True,
            )
            return

        if repair:
            services = ["concierge", "downloader"]
            update_admin_job_progress(
                job_id,
                message="Rebuilding installed services",
                status="running",
                phase="build",
                progress=10,
                extra={"services": services, "rebuild_required": True},
            )
            _, health, _, _ = _run_compose_update(
                job_id, [], pending_services=services, pending_rebuild=True, repair=True
            )
            update_admin_job_progress(
                job_id,
                message="Installed services rebuilt and verified",
                status="completed",
                phase="done",
                progress=100,
                finished=True,
                extra={"health_check": health},
            )
            return

        # Clear any stale .git/index.lock left by an interrupted container
        # restart; without this, every git command fails and the update
        # never progresses past the fetch step.
        if _clear_git_index_lock():
            update_admin_job_progress(
                job_id,
                message="Removed stale .git/index.lock from previous interrupted operation",
                status="running",
                phase="preflight",
                progress=2,
            )

        # The apply phase later runs `git reset --hard <target_sha>`, which
        # overwrites tracked local modifications by design. Untracked files
        # (e.g. .env, generated configs) are NOT touched by reset --hard, so
        # discarding tracked drift is the intended behaviour for self-hosted
        # deployments where the operator has edited tracked files in place.
        # We surface the discarded paths in the activity log for traceability.
        dirty_status = (
            _run_git(
                [
                    "status",
                    "--porcelain",
                    "--untracked-files=no",
                    "--",
                    ".",
                    ":(exclude).env",
                    ":(exclude)Aoede/.env",
                ],
                fallback="",
            )
            or ""
        )
        dirty_paths = [line.strip() for line in dirty_status.splitlines() if line.strip()]
        if dirty_paths:
            preview = ", ".join(dirty_paths[:10])
            suffix = f" (+{len(dirty_paths) - 10} more)" if len(dirty_paths) > 10 else ""
            update_admin_job_progress(
                job_id,
                message=f"Local tracked changes detected; they will be overwritten by the remote update: {preview}{suffix}",
                status="running",
                phase="preflight",
                progress=5,
                extra={"dirty": True, "dirty_paths": dirty_paths[:200]},
            )

        update_admin_job_progress(
            job_id, message="Checking GitHub main for updates", status="running", phase="check", progress=10
        )
        payload = asyncio.run(_get_update_check_payload())
        save_update_state(db, payload)
        if payload.get("status") != "ok":
            update_admin_job_progress(
                job_id,
                message=payload.get("message") or "Update check failed",
                status="failed",
                phase="check",
                progress=100,
                extra=payload,
                finished=True,
            )
            return
        pending_services, pending_rebuild = _pending_update_services(db, job_id)
        if not payload.get("update_available") and not pending_services:
            update_admin_job_progress(
                job_id,
                message="Already up to date",
                status="completed",
                phase="done",
                progress=100,
                extra=payload,
                finished=True,
            )
            return

        target_sha = payload["remote"]["full_commit"]
        update_admin_job_progress(
            job_id, message="Fetching target revision from remote", status="running", phase="fetch", progress=20
        )
        changed_files = _fetch_update_changes(target_sha)

        from backup_service import (
            _build_backup_manifest,
            _rotate_current_to_previous,
            _upsert_backup_artifact,
            _write_backup_zip,
        )

        update_admin_job_progress(
            job_id, message="Creating pre-update backup", status="running", phase="backup", progress=25
        )
        ops.ensure_runtime_dirs()
        storage_maintenance.require_free_space(ops.BACKUP_ROOT)
        manifest = _build_backup_manifest(triggered_by, "pre-update")
        with tempfile.NamedTemporaryFile(delete=False, suffix=".zip", dir=ops.BACKUP_ROOT) as tmp:
            temp_path = Path(tmp.name)
        database.engine.dispose()
        _write_backup_zip(temp_path, manifest)
        _rotate_current_to_previous(db)
        current_path = ops.BACKUP_ROOT / ops.CURRENT_BACKUP_NAME
        shutil.move(str(temp_path), current_path)
        temp_path = None
        _upsert_backup_artifact(
            db,
            "current",
            filename=ops.CURRENT_BACKUP_NAME,
            file_path=str(current_path),
            size_bytes=current_path.stat().st_size,
            created_at=ops.utcnow(),
            manifest=manifest,
        )

        planned_services, _ = _select_services_for_update(changed_files)
        update_admin_job_progress(
            job_id,
            message="Applying Git update to workspace",
            status="running",
            phase="workspace",
            progress=50,
            extra={
                "services": list(dict.fromkeys([*planned_services, *pending_services])),
                "rebuild_required": ops.should_rebuild_for_changed_files(changed_files) or pending_rebuild,
            },
        )
        reset_result = _run_git(["reset", "--hard", target_sha], fallback=None, include_details=True)
        _log_command_result(job_id, "Git reset", reset_result)
        if not reset_result or not reset_result.get("ok"):
            raise RuntimeError("git reset --hard failed")

        update_admin_job_progress(
            job_id, message="Running schema migrations", status="running", phase="migrate", progress=70
        )
        applied_migrations = ops.apply_schema_migrations()
        if applied_migrations:
            update_admin_job_progress(job_id, message=f"Migrations applied: {', '.join(applied_migrations)}")
        else:
            update_admin_job_progress(job_id, message="No schema migrations needed")
        rebuild_required, health_result, normalized_changed_files, rebuild_targets = _run_compose_update(
            job_id, changed_files, pending_services=pending_services, pending_rebuild=pending_rebuild
        )

        post_payload = asyncio.run(_get_update_check_payload())
        save_update_state(db, post_payload)
        details = {
            "before": payload,
            "after": post_payload,
            "changed_files": normalized_changed_files[:100],
            "rebuild_required": rebuild_required,
            "rebuild_targets": rebuild_targets,
            "applied_migrations": applied_migrations,
            "health_check": health_result,
            "target_sha": target_sha,
        }
        update_admin_job_progress(
            job_id,
            message="Update applied and services recreated successfully",
            status="completed",
            phase="done",
            progress=100,
            extra=details,
            finished=True,
        )
    except Exception as e:
        update_admin_job_progress(
            job_id, message=f"Apply update failed: {e}", status="failed", phase="error", progress=100, finished=True
        )
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink(missing_ok=True)
        try:
            release_lock(db, job_id)
        finally:
            db.close()


def queue_check_update(triggered_by: str | None):
    job_id = create_admin_job(
        "check_update", triggered_by, "Update check queued", {"source_branch": ops.settings.UPDATE_SOURCE_BRANCH}
    )
    asyncio.create_task(asyncio.to_thread(_run_check_update_job, job_id, triggered_by))
    return job_id


def queue_apply_update(triggered_by: str | None, *, repair=False):
    job_id = create_admin_job(
        "apply_update",
        triggered_by,
        "Apply update queued",
        {
            "source_branch": ops.settings.UPDATE_SOURCE_BRANCH,
            "progress": 0,
            "phase": "queued",
            "logs": [{"at": ops.utcnow().isoformat(), "message": "Apply update queued"}],
        },
    )
    try:
        response = httpx.post(
            ops.UPDATER_INTERNAL_URL + ("/repair" if repair else ""),
            headers={"Authorization": f"Bearer {get_internal_updater_token()}"},
            json={"job_id": job_id, "triggered_by": triggered_by},
            timeout=10.0,
        )
        response.raise_for_status()
    except Exception as e:
        update_admin_job_progress(
            job_id,
            message=f"Failed to contact internal updater: {e}",
            status="failed",
            phase="error",
            progress=100,
            finished=True,
        )
    return job_id


def run_silent_update_refresh():
    acquired = False
    db = database.SessionLocal()
    try:
        acquired = acquire_lock(db, None)
        if not acquired:
            return False
        payload = asyncio.run(_get_update_check_payload())
        save_update_state(db, payload)
        return True
    except Exception:
        return False
    finally:
        try:
            if acquired:
                release_lock(db, None)
        except Exception:
            pass
        db.close()


def queue_silent_update_refresh_if_stale(max_age_hours: int = 24, force: bool = False):
    db = database.SessionLocal()
    try:
        if not force and not is_update_state_stale(db, max_age_hours=max_age_hours):
            return False
        if get_active_operation_lock(db):
            return False
    finally:
        db.close()
    asyncio.create_task(asyncio.to_thread(run_silent_update_refresh))
    return True
