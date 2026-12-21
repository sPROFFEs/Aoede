import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import database
import pytest
import track_identity
import yaml
from sqlalchemy.pool import NullPool
from starlette.requests import Request
from starlette.responses import JSONResponse

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def main_app(monkeypatch):
    monkeypatch.chdir(PROJECT_ROOT)
    with patch("docker.from_env", return_value=MagicMock()):
        import main

    monkeypatch.setattr(main.settings, "SECRET_KEY", "test-startup-secret-" * 3)
    return main


def test_startup_recovers_jobs_before_serving_without_scanning_library(main_app, db_session, monkeypatch, caplog):
    main = main_app
    interrupted = database.AdminJob(job_type="backup", status="running", triggered_by="system")
    updating = database.AdminJob(job_type="apply_update", status="running", triggered_by="system")
    db_session.add_all([interrupted, updating])
    db_session.commit()
    interrupted_id, updating_id = interrupted.id, updating.id
    monkeypatch.setattr(main.database, "SessionLocal", lambda: db_session)
    migrations = MagicMock(return_value=[])
    scan = MagicMock(side_effect=AssertionError("Library scan must not gate startup"))
    monkeypatch.setattr(main.operations_service, "apply_schema_migrations", migrations)
    monkeypatch.setattr(main.track_identity, "sync_track_identities", scan)
    monkeypatch.setattr(main.media_metadata, "backfill_library_metadata", scan)
    monkeypatch.setattr(main.settings, "STARTUP_LOUDNESS_BACKFILL", False)
    tasks = []
    monkeypatch.setattr(main.asyncio, "create_task", tasks.append)
    with caplog.at_level("INFO"):
        try:
            asyncio.run(main.startup_event())
        finally:
            for task in tasks:
                task.close()
    migrations.assert_called_once()
    scan.assert_not_called()
    assert db_session.get(database.AdminJob, interrupted_id).status == "failed"
    assert db_session.get(database.AdminJob, updating_id).status == "running"
    assert "Startup ready in" in caplog.text


def test_library_maintenance_waits_then_scans_off_loop_and_survives_identity_failure(main_app, db_session, monkeypatch):
    main = main_app
    calls = []
    monkeypatch.setattr(main.database, "SessionLocal", lambda: db_session)

    def identity(db):
        calls.append("identity")
        raise RuntimeError("test identity failure")

    monkeypatch.setattr(main.track_identity, "sync_track_identities", identity)
    monkeypatch.setattr(main.media_metadata, "backfill_library_metadata", lambda: calls.append("metadata"))

    async def check():
        waiting, proceed = asyncio.Event(), asyncio.Event()

        async def sleep(seconds):
            calls.append(seconds)
            waiting.set()
            await proceed.wait()

        monkeypatch.setattr(main.asyncio, "sleep", sleep)
        task = asyncio.create_task(main.library_metadata_backfill())
        await waiting.wait()
        assert calls == [30]
        proceed.set()
        await task
        assert calls == [30, "identity", "metadata"]

    asyncio.run(check())


def test_maintenance_schedulers_wait_before_first_work(main_app, monkeypatch):
    import backup_service

    main = main_app
    delays = []

    async def stop_at_delay(seconds):
        delays.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(main.asyncio, "sleep", stop_at_delay)
    for scheduler, delay in [
        (main.cache_cleanup_scheduler, 60),
        (backup_service.autobackup_scheduler, 90),
        (main.wrapped_daily_scheduler, 120),
        (main.loudness_backfill, 180),
    ]:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(scheduler())
        assert delays[-1] == delay


def test_portal_uses_cached_quota_and_refreshes_after_sending_html(main_app, db_session, monkeypatch):
    request = Request({"type": "http", "path": "/portal", "headers": []})
    monkeypatch.setattr(main_app.auth, "get_current_user", lambda *_: SimpleNamespace(username="alice", is_admin=False))
    quota = MagicMock(return_value=(2, 10, 20))
    measure = MagicMock()
    monkeypatch.setattr(main_app.manager, "get_pool_status", quota)
    monkeypatch.setattr(main_app.manager, "refresh_pool_status_cache", measure, raising=False)
    monkeypatch.setattr(
        main_app.templates,
        "TemplateResponse",
        lambda _request, _template, context, **kwargs: JSONResponse(context["pool"], **kwargs),
    )
    response = main_app.portal(request, db_session)
    quota.assert_called_once_with(db_session, cached_only=True)
    measure.assert_not_called()

    async def send(_message):
        measure.assert_not_called()

    asyncio.run(response({"type": "http"}, None, send))
    measure.assert_called_once()

    monkeypatch.setattr(main_app.auth, "get_current_user", MagicMock(side_effect=RuntimeError("database busy")))
    assert main_app.portal(request, db_session).status_code == 503


def test_sqlite_does_not_cap_concurrent_streaming_requests():
    assert isinstance(database.engine.pool, NullPool)


def test_identity_sync_only_reads_tracks_missing_identity_fields(db_session, monkeypatch):
    complete = database.Track(
        title="Complete",
        artist="Artist",
        filepath="/music/complete.mp3",
        artist_norm="artist",
        title_norm="complete",
        version_tag="original",
        fingerprint="artist::complete::original",
    )
    incomplete = database.Track(title="Missing", artist="Artist", filepath="/music/missing.mp3")
    db_session.add_all([complete, incomplete])
    db_session.commit()

    calls = []
    original = track_identity.compute_track_identity

    def recording_identity(artist, title):
        calls.append((artist, title))
        return original(artist, title)

    monkeypatch.setattr(track_identity, "compute_track_identity", recording_identity)

    assert track_identity.sync_track_identities(db_session) == 1
    assert calls == [("Artist", "Missing")]


def test_concierge_permission_repair_is_guarded_by_a_migration_marker():
    entrypoint = (PROJECT_ROOT / "concierge" / "entrypoint.sh").read_text(encoding="utf-8")

    assert 'PERMISSION_MARKER="/saas-data/.permissions-v2"' in entrypoint
    assert 'if [ ! -f "$PERMISSION_MARKER" ]; then' in entrypoint
    assert 'touch "$PERMISSION_MARKER"' in entrypoint


def test_runtime_tracing_and_startup_loudness_are_opt_in_in_all_compose_variants():
    compose_paths = [
        PROJECT_ROOT / "docker-compose.yaml",
        PROJECT_ROOT / "deployment-templates" / "internal" / "docker-compose.yaml",
        PROJECT_ROOT / "deployment-templates" / "domain" / "docker-compose.yaml",
    ]

    for compose_path in compose_paths:
        payload = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        environment = payload["services"]["concierge"]["environment"]
        assert "PYTHONTRACEMALLOC=${PYTHONTRACEMALLOC:-0}" in environment
        assert "STARTUP_LOUDNESS_BACKFILL=${STARTUP_LOUDNESS_BACKFILL:-false}" in environment


def test_short_remote_requests_share_connection_pool_and_shutdown_closes_provider_clients():
    concierge_root = PROJECT_ROOT / "concierge"
    request_sources = [
        concierge_root / "lyrics_service.py",
        concierge_root / "routers" / "music" / "favorites.py",
        concierge_root / "routers" / "music" / "playlists.py",
    ]

    for path in request_sources:
        source = path.read_text(encoding="utf-8")
        assert "from http_client import http_client" in source
        assert "httpx.AsyncClient" not in source

    main_source = (concierge_root / "main.py").read_text(encoding="utf-8")
    assert "lastfm_service.lastfm_service.client.aclose()" in main_source
    assert "musicbrainz_service.musicbrainz_service.client.aclose()" in main_source
    assert "spotify_service.spotify_service.client.aclose()" in main_source


def test_queue_progress_is_account_scoped_and_rejects_late_updates(main_app, db_session, monkeypatch):
    import json

    from routers.music import playback_state as playback

    user = database.User(username="listener", hashed_password="unused")
    other = database.User(username="other", hashed_password="unused")
    db_session.add_all([user, other])
    db_session.commit()
    monkeypatch.setattr(playback, "get_current_user_safe", lambda *_: user)
    tracks = [{"id": 1, "title": "Track"}]
    payload = playback.PlaybackQueueStateRequest(context_queue=tracks, original_matches_context=True)
    response = playback.save_playback_queue_state(payload, None, db_session)
    data = json.loads(response.body)
    assert data["progress_sync"]
    update = playback.PlaybackProgress(updated_at=data["updated_at"], current_time=15, was_playing=True)
    monkeypatch.setattr(playback, "get_current_user_safe", lambda *_: None)
    assert playback.save_playback_progress(update, None, db_session).status_code == 401
    monkeypatch.setattr(playback, "get_current_user_safe", lambda *_: other)
    assert playback.save_playback_progress(update, None, db_session).status_code == 409
    monkeypatch.setattr(playback, "get_current_user_safe", lambda *_: user)
    assert playback.save_playback_progress(update, None, db_session).status_code == 200
    assert playback.save_playback_progress(update, None, db_session).status_code == 409
    state = db_session.query(database.PlaybackQueueState).one()
    assert state.current_time == 15 and state.was_playing
    assert json.loads(state.context_queue_json) == json.loads(state.original_context_queue_json) == tracks


def test_restore_does_not_revive_backup_lock_or_overwrite_live_data_on_invalid_input(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    import backup_service

    snapshot = tmp_path / "snapshot.db"
    live = tmp_path / "live.db"
    monkeypatch.setattr(backup_service.ops, "DB_FILE_PATH", str(live))
    monkeypatch.setattr(database, "engine", MagicMock())
    with closing(sqlite3.connect(snapshot)) as db:
        db.executescript(
            "CREATE TABLE users(id INTEGER); INSERT INTO users VALUES (1);"
            "CREATE TABLE admin_operation_locks(job_id INTEGER); INSERT INTO admin_operation_locks VALUES (5);"
            "CREATE TABLE admin_jobs(status TEXT, finished_at TEXT, message TEXT);"
            "INSERT INTO admin_jobs(status) VALUES ('running'), ('completed');"
        )
    with closing(sqlite3.connect(live)) as db:
        db.executescript("PRAGMA journal_mode=WAL; CREATE TABLE users(id INTEGER); INSERT INTO users VALUES (2);")
        with pytest.raises(RuntimeError, match="integrity"):
            backup_service._restore_database(tmp_path / "empty.db")
        assert db.execute("SELECT id FROM users").fetchall() == [(2,)]
        backup_service._restore_database(snapshot)
        assert db.execute("SELECT id FROM users").fetchall() == [(1,)]
        assert db.execute("SELECT * FROM admin_operation_locks").fetchall() == []
        assert db.execute("SELECT status FROM admin_jobs ORDER BY rowid").fetchall() == [("failed",), ("completed",)]


def test_failed_backup_does_not_leave_sqlite_temporary_files(tmp_path, monkeypatch):
    import sqlite3

    import backup_service
    import storage_maintenance

    monkeypatch.setattr(backup_service.ops, "BACKUP_ROOT", tmp_path)
    with pytest.raises(sqlite3.OperationalError):
        backup_service._write_sqlite_db_to_zip(None, tmp_path / "missing.db", "db")
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(storage_maintenance.shutil, "disk_usage", lambda _: SimpleNamespace(free=100))
    with pytest.raises(OSError, match="Low disk space"):
        storage_maintenance.require_free_space(tmp_path)


def test_monitor_connectivity_is_admin_only_and_handles_dns_failure(main_app, monkeypatch, db_session):
    import httpx
    from fastapi import FastAPI
    from routers import admin

    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[admin.get_db] = lambda: db_session
    account = SimpleNamespace(is_admin=False)
    monkeypatch.setattr(admin.auth, "get_current_user", lambda *_: account)
    monkeypatch.setattr(admin, "_tunnel_state", lambda: "running · 2 restarts")

    async def head(self, url):
        assert url == "https://github.com/"
        return httpx.Response(200)

    async def fail_dns(*args, **kwargs):
        raise OSError("no DNS")

    async def check():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fail_dns)
        monkeypatch.setattr(httpx.AsyncClient, "head", head)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            assert (await client.get("/admin/api/system-connectivity")).status_code == 403
            account.is_admin = True
            response = await client.get("/admin/api/system-connectivity")
            assert response.headers["cache-control"] == "private, no-store"
            data = response.json()
            assert data["dns"] == "Failed" and data["https"].endswith(" ms")
            assert data["tunnel"] == "running · 2 restarts"

    asyncio.run(check())


def test_queue_sync_and_volume_are_independent(db_session, monkeypatch):
    import json

    from routers.music import playback_state as playback

    user = database.User(username="sync", hashed_password="unused")
    db_session.add(user)
    db_session.commit()
    monkeypatch.setattr(playback, "get_current_user_safe", lambda *_: user)
    playback.save_playback_volume(playback.VolumeRequest(volume=0.25), None, db_session)
    payload = playback.PlaybackQueueStateRequest(context_queue=[{"id": 7}])
    stamp = json.loads(playback.save_playback_queue_state(payload, None, db_session).body)["updated_at"]
    assert stamp.endswith("+00:00")
    assert json.loads(playback.get_playback_volume(None, db_session).body)["volume"] == 0.25
    playback.save_playback_volume(playback.VolumeRequest(volume=0.8), None, db_session)
    progress = playback.PlaybackProgress(updated_at=stamp, current_time=99, was_playing=True)
    assert playback.save_playback_progress(progress, None, db_session).status_code == 200
    saved = json.loads(playback.get_playback_queue_state(None, db_session).body)
    assert saved["current_time"] == 99 and saved["context_queue"] == [{"id": 7}] and saved["volume"] == 0.8
    playback.clear_playback_queue_state(None, db_session)
    cleared = json.loads(playback.get_playback_queue_state(None, db_session).body)
    assert cleared["context_queue"] == [] and cleared["current_time"] == 0 and cleared["volume"] == 0.8
    assert playback.save_playback_progress(progress, None, db_session).status_code == 409


def test_connect_is_account_scoped_and_commands_are_consumed_once(main_app, db_session, monkeypatch):
    from uuid import uuid4

    import httpx
    from fastapi import FastAPI
    from routers.music import playback_state as playback

    app = FastAPI()
    app.include_router(playback.router)
    app.dependency_overrides[playback.get_db] = lambda: db_session
    monkeypatch.setattr(playback, "_devices", {})
    user = SimpleNamespace(id=1)
    monkeypatch.setattr(playback, "get_current_user_safe", lambda *_: user if user.id else None)
    db_session.add(database.Track(id=7, title="Example", filepath="private"))
    db_session.commit()
    a, b = str(uuid4()), str(uuid4())

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:

            async def post(device, **kw):
                return await client.post("/api/playback/devices", json=dict(device=device, platform="Web", **kw))

            user.id = 0
            assert (await post(a)).status_code == 401
            user.id = 1
            assert (await post(a, track=7, position=4000)).status_code == 200
            user.id = 2
            assert (await post(b)).json()["devices"] == []
            assert (await post(b, target=a, action="pause", expected=7)).status_code == 409
            user.id = 1
            response = (await post(b, target=a, action="take", expected=7)).json()
            assert response["position"] == 4000 and response["track"]["db_id"] == 7
            assert "filepath" not in response["track"]
            assert (await post(b, target=a, action="pause", expected=7)).status_code == 200
            assert (await post(a, track=7)).json()["command"] == "pause"
            assert "command" not in (await post(a, track=7)).json()
            assert (await post(b, target=a, action="pause", expected=6)).status_code == 409

    asyncio.run(check())


def test_metrics_aggregate_without_raw_client_data(monkeypatch):
    from collections import Counter, OrderedDict

    import runtime_metrics

    monkeypatch.setattr(runtime_metrics, "_clients", Counter())
    monkeypatch.setattr(runtime_metrics, "_latencies", OrderedDict())
    monkeypatch.setattr(runtime_metrics, "_incidents", OrderedDict())
    for _ in range(2):
        runtime_metrics.observe("/example/{id}", 503, 2250, "Chrome/123.1 AoedeAndroid/1.2.19 private")
    result = runtime_metrics.snapshot()
    assert result["incidents"][0]["count"] == 2
    assert result["clients"] == [("AoedeAndroid/1.2.19", 2)]
    assert result["latencies"] == [dict(route="/example/{id}", count=2, p50=2250, p95=2250, p99=2250)]
    assert "private" not in repr(result)
