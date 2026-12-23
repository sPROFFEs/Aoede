import errno
import os
import time
from pathlib import Path
from types import SimpleNamespace

import storage_maintenance


def _set_age(path, seconds_ago):
    timestamp = time.time() - seconds_ago
    os.utime(path, (timestamp, timestamp))


def test_storage_cleanup_removes_only_stale_aoede_residue(tmp_path):
    staging = tmp_path / "staging" / "jobs"
    users = tmp_path / "users"
    stale_job = staging / "old-job"
    fresh_job = staging / "active-job"
    stale_job.mkdir(parents=True)
    fresh_job.mkdir(parents=True)
    stale_part = stale_job / "track.part"
    fresh_part = fresh_job / "track.part"
    stale_part.write_bytes(b"old")
    fresh_part.write_bytes(b"new")
    _set_age(stale_part, 48 * 60 * 60)

    stale_user_file = users / "alice" / "music" / "failed.tmp"
    protected_user_file = users / "bob" / "music" / "active.tmp"
    ordinary_file = users / "alice" / "music" / "song.mp3"
    stale_user_file.parent.mkdir(parents=True)
    protected_user_file.parent.mkdir(parents=True)
    stale_user_file.write_bytes(b"trash")
    protected_user_file.write_bytes(b"active")
    ordinary_file.write_bytes(b"music")
    _set_age(stale_user_file, 48 * 60 * 60)
    _set_age(protected_user_file, 48 * 60 * 60)

    result = storage_maintenance.purge_stale_storage(
        staging_roots=(staging,),
        users_root=users,
        protected_usernames={"bob"},
        protected_staging_names={"active-job"},
        minimum_age_seconds=24 * 60 * 60,
    )

    assert not stale_part.exists()
    assert fresh_part.exists()
    assert not stale_user_file.exists()
    assert protected_user_file.exists()
    assert ordinary_file.exists()
    assert result["files_removed"] == 2
    assert result["bytes_freed"] == len(b"old") + len(b"trash")


def test_storage_cleanup_keeps_stale_files_for_active_download_job(tmp_path):
    staging = tmp_path / "jobs"
    active_file = staging / "42" / "still-downloading.part"
    active_file.parent.mkdir(parents=True)
    active_file.write_bytes(b"active")
    _set_age(active_file, 48 * 60 * 60)

    result = storage_maintenance.purge_stale_storage(
        staging_roots=(staging,),
        users_root=tmp_path / "users",
        protected_staging_names={"42"},
        minimum_age_seconds=24 * 60 * 60,
    )

    assert active_file.exists()
    assert result["files_removed"] == 0


def test_storage_cleanup_never_targets_global_tmp():
    source = (Path(__file__).resolve().parents[1] / "routers" / "admin.py").read_text(encoding="utf-8")

    route_start = source.index('@router.post("/system/purge-storage")')
    route_end = source.index("\n\n@router.", route_start)
    route = source[route_start:route_end]
    assert 'paths_to_clean = ["/tmp"' not in route
    assert "background_tasks.add_task(_run_storage_purge_job" in route


def test_cleanup_preview_preserves_active_worker_empty_dirs_links_and_user_data(tmp_path, monkeypatch):
    staging = tmp_path / "jobs"
    users = tmp_path / "users"
    covers = tmp_path / "covers"
    active = staging / "aoede-42-abc123"
    (active / "empty").mkdir(parents=True)
    protected = [
        active / "song.part",
        users / "alice/data/navidrome.tmp",
        users / "alice/music/song.mp3",
        covers / "custom.jpg",
        tmp_path / "outside" / "track.tmp",
    ]
    trash = [staging / "aoede-43-old" / "failed.part", users / "alice/music/.spotdl-cache/old", covers / "1.jpg"]
    for path in protected + trash:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"1234")
        _set_age(path, 48 * 3600)
    (covers / "2.jpg").write_bytes(b"new")
    (users / "alice/music/link").symlink_to(tmp_path / "outside", target_is_directory=True)
    (users / "alice/music/external.tmp").symlink_to(protected[-1])
    monkeypatch.setattr(storage_maintenance, "COVER_CACHE_LIMIT", 4)
    options = dict(
        staging_roots=(staging,),
        users_root=users,
        protected_staging_names={"42"},
        cover_roots=((covers, r"[0-9]+\.jpg"),),
    )
    preview = storage_maintenance.purge_stale_storage(**options, dry_run=True)
    assert preview["eligible_bytes"] == 12 and preview["files_removed"] == 0
    assert all(path.exists() for path in trash)
    report = storage_maintenance.purge_stale_storage(**options)
    assert report["bytes_freed"] == preview["eligible_bytes"]
    assert all(path.exists() for path in protected)
    assert (active / "empty").is_dir() and (covers / "2.jpg").exists()
    assert storage_maintenance.purge_stale_storage(**options)["files_removed"] == 0


def test_metadata_pruning_stops_when_sqlite_can_reuse_pages(tmp_path, monkeypatch):
    import metadata_cache

    path = tmp_path / "metadata.db"
    monkeypatch.setattr(metadata_cache, "CACHE_DB_PATH", str(path))
    with metadata_cache._get_conn() as db:
        now = time.time()
        db.executemany(
            "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?)",
            [(str(i), "a" * 16000, now, now, now, i) for i in range(50)],
        )
        db.commit()
    monkeypatch.setattr(metadata_cache, "CACHE_DB_MAX_BYTES", path.stat().st_size * 3 // 4)
    assert 0 < metadata_cache.purge_expired() < 30
    assert metadata_cache.purge_expired() == 0
    with metadata_cache._get_conn() as db:
        assert db.execute("SELECT MAX(access_count) FROM metadata_cache").fetchone()[0] == 49


def test_hot_metadata_reads_do_not_write_on_each_hit(tmp_path, monkeypatch):
    import metadata_cache

    monkeypatch.setattr(metadata_cache, "CACHE_DB_PATH", str(tmp_path / "metadata.db"))
    metadata_cache.set("song", {"duration": 30})
    with metadata_cache._get_conn() as db:
        db.execute("UPDATE metadata_cache SET last_accessed_at = ?", (time.time() - 65,))
        db.commit()
    for _ in range(5):
        assert metadata_cache.get("song") == {"duration": 30}
    with metadata_cache._get_conn() as db:
        assert db.execute("SELECT access_count FROM metadata_cache").fetchone()[0] == 2


def test_parallel_imports_cannot_overrun_library_quota(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import patch

    with patch("docker.from_env"):
        import manager

    pool = tmp_path / "pool"
    pool.mkdir()
    with (pool / "sample.flac").open("wb") as existing:
        existing.truncate(1024**3 - 10)
    monkeypatch.setattr(manager, "POOL_ROOT", str(pool))
    monkeypatch.setattr(manager, "_pool_status_cache", dict(measure_root=None, used_bytes=0, timestamp=0.0))

    def cross_device(*args):
        raise OSError(errno.EXDEV, "Separate mount")

    monkeypatch.setattr(manager.os, "rename", cross_device)
    monkeypatch.setattr(
        manager.shutil,
        "disk_usage",
        lambda _: SimpleNamespace(total=10 * 1024**3, free=1024**3 + 10 - 10 * len(list(pool.glob("[12]")))),
    )

    def upload(index):
        source = tmp_path / str(index)
        source.write_bytes(b"0123456789")
        try:
            manager.move_into_pool(source, pool / source.name)
            return True
        except OSError as exc:
            assert "Low disk space" in str(exc) and source.exists()
            return False

    with ThreadPoolExecutor(2) as executor:
        assert sum(executor.map(upload, [1, 2])) == 1
    assert manager._measure_pool_bytes() == manager.get_dir_size(pool) == 1024**3


def test_volume_and_quota_headroom_are_independent(tmp_path, monkeypatch):
    import json
    from unittest.mock import MagicMock, patch

    with patch("docker.from_env"):
        from routers import admin

    (tmp_path / "users").mkdir()
    monkeypatch.setattr(admin.manager, "DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setattr(admin.manager, "POOL_ROOT", str(tmp_path / "pool"))
    monkeypatch.setattr(admin.manager, "_measure_pool_bytes", lambda **k: 39 * 1024**3)
    monkeypatch.setattr(admin.manager, "get_dir_size", lambda *_: 0)
    client = MagicMock()
    client.df.return_value = {"LayersSize": 0, "BuildCache": [{"Size": 1024**3}, {"Size": 1024**3, "Shared": True}]}
    monkeypatch.setattr(admin.manager, "client", client)
    monkeypatch.setattr(admin.shutil, "disk_usage", lambda _: SimpleNamespace(total=79 * 1024**3, free=16 * 1024**3))
    monkeypatch.setattr(admin.httpx, "get", MagicMock(side_effect=admin.httpx.ConnectError("unavailable")))
    preview = MagicMock(return_value={"eligible_bytes": 4 * 1024**2})
    monkeypatch.setattr(storage_maintenance, "maintain_storage", preview)
    report = json.loads(admin.inspect_installation(db=None, admin=None).body)
    preview.assert_called_once_with(dry_run=True)
    assert report["Available for music"] == "8.10 GiB"
    assert report["System reserve"] == "7.90 GiB"
    assert report["Music in library"] == "39.00 GiB"
    assert report["Automatic library capacity"] == "47.10 GiB"
    assert report["Docker build cache (including shared layers)"] == "2.00 GiB"
    assert report["Docker build cache (unshared)"] == "1.00 GiB"
    assert "7 days" in report["Docker cleanup after a successful rebuild"]
    assert storage_maintenance.pool_reserve(5 * 1024**3) == 1024**3
    assert storage_maintenance.pool_reserve(500 * 1024**3) == 16 * 1024**3
    assert report["Eligible for cleanup (estimate)"] == "4.00 MiB"


def test_installation_report_keeps_partition_details_when_storage_checks_fail(tmp_path, monkeypatch):
    import json
    from unittest.mock import Mock, patch

    with patch("docker.from_env"):
        from routers import admin

    partition = {"Library partition": "79.87 GiB on a 100.00 GiB disk", "Space after library partition": "20 GiB"}
    monkeypatch.setattr(admin.volume_growth, "describe_partition", Mock(return_value=partition))
    monkeypatch.setattr(admin.manager, "DATA_ROOT", tmp_path / "nonexistent-users")
    monkeypatch.setattr(admin.manager, "pool_volume", lambda: tmp_path)
    monkeypatch.setattr(admin.manager, "get_dir_size", Mock(side_effect=PermissionError))
    monkeypatch.setattr(admin.manager, "get_pool_status", Mock(side_effect=PermissionError))
    monkeypatch.setattr(storage_maintenance, "maintain_storage", Mock(side_effect=PermissionError))
    monkeypatch.setattr(admin.httpx, "get", Mock(side_effect=admin.httpx.ConnectError("unavailable")))
    monkeypatch.setattr(admin.manager, "client", Mock(df=Mock(side_effect=OSError)))

    response = admin.inspect_installation(db=None, admin=None)
    assert response.status_code == 200
    report = json.loads(response.body)
    assert partition.items() <= report.items()
    assert report["Music in library"] == "Could not measure the library"
    assert report["Backups"] == "Could not read this directory"
    assert report["Docker storage"] == "unavailable"


def test_build_cache_cleaner_respects_admin_lock_and_reports_reclaimed_space(monkeypatch, db_session):
    from unittest.mock import MagicMock, patch

    with patch("docker.from_env"):
        from routers import admin

    client = MagicMock()
    client.api.prune_builds.return_value = {"SpaceReclaimed": 2 * 1024**2}
    monkeypatch.setattr(admin.manager, "client", client)
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = db_session
    monkeypatch.setattr(admin.database, "SessionLocal", session_factory)
    acquire = MagicMock(side_effect=[False, True])
    release = MagicMock()
    progress = MagicMock()
    monkeypatch.setattr(admin.operations_service, "acquire_lock", acquire)
    monkeypatch.setattr(admin.operations_service, "release_lock", release)
    monkeypatch.setattr(admin.operations_service, "update_admin_job_progress", progress)

    admin._run_build_cache_cleanup(1)
    client.api.prune_builds.assert_not_called()
    assert progress.call_args.kwargs["status"] == "failed"

    admin._run_build_cache_cleanup(2)
    client.api.prune_builds.assert_called_once_with(filters={"until": "168h"})
    release.assert_called_with(db_session, 2)
    assert progress.call_args.kwargs["status"] == "completed"
    assert progress.call_args.kwargs["extra"]["bytes_freed"] == 2 * 1024**2


def test_library_expansion_queues_only_when_guest_socket_is_enabled(monkeypatch):
    from unittest.mock import Mock, patch

    import pytest
    from fastapi import BackgroundTasks, HTTPException

    with patch("docker.from_env"):
        from routers import admin

    guest_socket = Mock()
    guest_socket.is_socket.side_effect = [False, True]
    monkeypatch.setattr(admin.volume_growth, "GROWTH_SOCKET", guest_socket)
    create_job = Mock(return_value=17)
    monkeypatch.setattr(admin.operations_service, "create_admin_job", create_job)
    tasks = BackgroundTasks()
    user = SimpleNamespace(username="admin")

    with pytest.raises(HTTPException) as unavailable:
        admin.grow_library(tasks, user)
    assert unavailable.value.status_code == 503
    create_job.assert_not_called()

    response = admin.grow_library(tasks, user)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/system/updates/jobs/17"
    assert tasks.tasks[0].func == admin._run_volume_growth_job
    assert tasks.tasks[0].args == (17,)
