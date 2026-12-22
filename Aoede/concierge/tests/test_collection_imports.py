import asyncio
import json
from unittest.mock import MagicMock, patch

import collection_service as collections
import database
import httpx
import pytest
import track_identity
from fastapi import BackgroundTasks, FastAPI
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

with patch("docker.from_env", return_value=MagicMock()):
    import downloader_service
    from routers.music import downloads, favorites, playlists, sync


@pytest.fixture
def importer(db_session, monkeypatch, tmp_path):
    user = database.User(username="collector", hashed_password="unused")
    db_session.add(user)
    db_session.commit()
    monkeypatch.setattr(downloads, "get_current_user_safe", lambda *_: user)
    monkeypatch.setattr(playlists, "get_current_user_safe", lambda *_: user)
    monkeypatch.setattr(downloads.manager, "get_pool_status", lambda *_: (0, 100, 0))
    monkeypatch.setattr(downloader_service.storage_maintenance, "require_free_space", lambda _: None)
    monkeypatch.setattr(collections.metadata_cache, "CACHE_DB_PATH", str(tmp_path / "cache.db"))
    return user, Request({"type": "http", "headers": []}), BackgroundTasks()


@pytest.mark.parametrize(
    "url",
    [
        "https://open.spotify.com.evil.test/album/" + "a" * 22,
        "https://evil.test/?url=https://youtube.com/playlist&list=PL1234567890",
        "https://user:password@youtube.com/playlist?list=PL1234567890",
        "file:///youtube.com/playlist?list=PL1234567890",
        "https://youtube.com:9999/playlist?list=PL1234567890",
        "https://youtube.com:broken/playlist?list=PL1234567890",
        "https://youtube.com/playlist?list=short",
        "https://[broken/playlist?list=PL1234567890",
        "https://youtube.com/watch?v=abcdefghijk",
    ],
)
def test_collection_url_boundary(url):
    assert collections.parse_collection_url(url) is None


def test_collection_urls_are_canonical_and_locale_aware():
    album_id = "a" * 22
    assert collections.parse_collection_url(f"https://open.spotify.com/intl-es/album/{album_id}?si=share") == (
        "spotify",
        "album",
        album_id,
        f"https://open.spotify.com/album/{album_id}",
    )
    assert (
        collections.parse_collection_url("https://youtu.be/abcdefghijk?list=PL1234567890")[3]
        == "https://www.youtube.com/playlist?list=PL1234567890"
    )


def test_spotify_collection_paginates_modern_items_preserving_repeats_and_skips(importer, monkeypatch):
    user, _, _ = importer
    pages = [
        {
            "name": "Ordered",
            "items": {
                "items": [{"item": {"id": "a" * 22, "name": "First"}}, {"item": None}],
                "offset": 0,
                "total": 4,
                "next": "https://evil.test/steal-token",
            },
        },
        {
            "items": [{"item": {"id": "b" * 22, "name": "Second"}}, {"item": {"id": "a" * 22, "name": "First"}}],
            "next": None,
        },
    ]
    calls = []

    async def get(_user, path, params=None):
        calls.append((path, params))
        return pages.pop(0)

    monkeypatch.setattr(collections, "_spotify_get", get)
    data = asyncio.run(collections.resolve_collection(user, "https://open.spotify.com/playlist/" + "c" * 22))
    assert [track["position"] for track in data["tracks"]] == [1, 3, 4]
    assert data["tracks"][0]["url"] == data["tracks"][2]["url"]
    assert data["skipped"] == 1 and data["track_count"] == 3
    assert calls[1] == (f"playlists/{'c' * 22}/items", {"limit": 50, "offset": 2})
    assert asyncio.run(collections.resolve_collection(user, data["url"])) == data  # Preview + import fetch once.


def test_youtube_album_search_and_ordered_metadata(importer, monkeypatch):
    user, _, _ = importer

    class Music:
        def search(self, query, filter, limit):
            assert query == "Album" and limit == 10
            return (
                [{"title": "Album", "browseId": "MPREb_123456789", "artists": [{"name": "Artist"}]}]
                if filter == "albums"
                else []
            )

        def get_album(self, identifier):
            assert identifier == "MPREb_123456789"
            return {
                "title": "Album",
                "artists": [{"name": "Artist"}],
                "tracks": [
                    {"videoId": "abcdefghijk", "title": "First", "album": "Album", "artists": [{"name": "Artist"}]},
                    {"videoId": "lmnopqrstuv", "title": "Unavailable", "isAvailable": False},
                    {"videoId": "abcdefghijk", "title": "First again", "album": {"name": "Album"}},
                ],
            }

    monkeypatch.setattr(collections, "YTMusic", Music)
    search = asyncio.run(collections.search_collections(user, "Album", "youtube"))
    assert len(search["items"]) == 1 and search["items"][0]["kind"] == "album"
    album = asyncio.run(collections.resolve_collection(user, search["items"][0]["url"]))
    assert [track["position"] for track in album["tracks"]] == [1, 3]
    assert album["skipped"] == 1 and album["tracks"][0]["album"] == "Album"
    assert album["tracks"][1]["album"] == "Album"
    assert album["tracks"][1]["artist"] == "Artist"  # Album-level metadata covers sparse track entries.


def test_spotify_restrictions_are_visible_without_breaking_youtube(importer, monkeypatch):
    user, _, _ = importer
    monkeypatch.setattr(collections, "_youtube_search", lambda _: [{"name": "YouTube album"}])
    data = asyncio.run(collections.search_collections(user, "Album", "all"))
    assert data["items"] == [{"name": "YouTube album"}]
    assert "Configure Spotify" in data["warnings"][0]
    with pytest.raises(collections.CollectionError, match="Configure Spotify"):
        asyncio.run(collections.resolve_collection(user, "https://open.spotify.com/album/" + "a" * 22))


def test_collection_routes_return_json_on_provider_timeout_and_keep_other_search_results(
    db_session, importer, monkeypatch
):
    async def stalled_provider(*_):
        await asyncio.Event().wait()

    async def spotify_search(*_):
        return {"albums": {"items": [{"id": "a" * 22, "name": "Available album"}]}}

    async def get_db():
        return db_session

    monkeypatch.setattr(collections.asyncio, "to_thread", stalled_provider)
    monkeypatch.setattr(collections, "COLLECTION_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(collections, "_spotify_get", spotify_search)
    app = FastAPI()
    app.state.limiter = downloads.limiter
    app.include_router(downloads.router)
    app.dependency_overrides[downloads.get_db] = get_db

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/collections/search", params={"q": "Album", "source": "all"})
            assert response.status_code == 200
            assert response.json()["items"][0]["name"] == "Available album"
            assert "YouTube search took too long" in response.json()["warnings"][0]
            url = "https://music.youtube.com/browse/MPREb_123456789"
            responses = [
                await client.get("/api/collections/resolve", params={"url": url}),
                await client.post("/api/download/collection", json={"url": url}),
            ]
            for response in responses:
                assert response.status_code == 504
                assert response.headers["content-type"].startswith("application/json")
                assert "YouTube took too long" in response.json()["error"]

    asyncio.run(exercise())
    assert db_session.query(database.Playlist).count() == db_session.query(database.DownloadJob).count() == 0


def test_import_ownership_job_order_retry_and_pool_reuse(db_session, importer, monkeypatch):
    user, request, background = importer
    data = {
        "name": "Album's name",
        "source": "youtube",
        "kind": "album",
        "skipped": 1,
        "tracks": [
            {
                "url": "https://www.youtube.com/watch?v=abcdefghijk",
                "title": "First",
                "artist": "Artist",
                "album": "Album",
                "position": 1,
            },
            {
                "url": "https://www.youtube.com/watch?v=lmnopqrstuv",
                "title": "Third",
                "artist": "Artist",
                "album": "Album",
                "position": 3,
            },
            {
                "url": "https://www.youtube.com/watch?v=abcdefghijk",
                "title": "First",
                "artist": "Artist",
                "album": "Album",
                "position": 4,
            },
        ],
    }

    async def resolve(*_):
        return data

    monkeypatch.setattr(collections, "resolve_collection", resolve)
    result = asyncio.run(
        downloads.import_collection.__wrapped__(
            downloads.CollectionDownloadRequest(url="https://www.youtube.com/playlist?list=PL1234567890"),
            background,
            request,
            db_session,
        )
    )
    playlist = db_session.get(database.Playlist, result["playlist_id"])
    assert playlist.owner_id == user.id and playlist.kind == "album" and playlist.name == data["name"]
    jobs = db_session.query(database.DownloadJob).order_by(database.DownloadJob.id).all()
    assert [job.target_position for job in jobs] == [1, 3, 4]
    assert all(job.user_id == user.id and job.target_modern_playlist_id == playlist.id for job in jobs)
    assert result["skipped"] == 1 and len(background.tasks) == 1
    jobs[0].status = "failed"
    db_session.commit()
    retry = asyncio.run(downloads.retry_download(jobs[0].id, background, request, db_session))
    retried = db_session.get(database.DownloadJob, retry["job_id"])
    assert retried.target_position == 1 and retried.target_modern_playlist_id == playlist.id

    tracks = [database.Track(title=title, filepath=f"/pool/{title}.mp3") for title in ("First", "Third")]
    db_session.add_all(tracks)
    db_session.commit()
    manager = downloader_service.DownloadManager(db_session, user.id)
    assert manager._link_track_to_playlist(playlist, tracks[1], 3)
    assert manager._link_track_to_playlist(playlist, tracks[0], 4)
    assert manager._link_track_to_playlist(playlist, tracks[0], 1)
    assert not manager._link_track_to_playlist(playlist, tracks[0], 1)
    assert [item.track_id for item in sorted(playlist.items, key=lambda item: item.position)] == [
        tracks[0].id,
        tracks[1].id,
        tracks[0].id,
    ]
    assert db_session.query(database.Track).count() == 2


def test_concurrent_collection_imports_keep_their_targets_through_navidrome_sync(
    db_session, importer, monkeypatch, tmp_path
):
    user, request, first_batch = importer
    second_batch = BackgroundTasks()
    audio = tmp_path / "shared.mp3"
    audio.write_bytes(b"fixture")
    track = database.Track(title="Shared Song", artist="Artist", filepath=str(audio), source_id="youtube:abcdefghijk")
    db_session.add(track)
    db_session.commit()
    track_id = track.id

    async def resolve(_user, _url):
        return {
            "name": "Collection",
            "kind": "playlist",
            "source": "youtube",
            "skipped": 0,
            "tracks": [
                {
                    "url": "https://www.youtube.com/watch?v=abcdefghijk",
                    "title": "Shared Song",
                    "artist": "Artist",
                    "album": "Source",
                    "position": 1,
                }
            ],
        }

    class Navidrome:
        async def get(self, url, **_kwargs):
            if url.endswith("/getStarred"):
                return httpx.Response(503)
            return httpx.Response(200, json={"subsonic-response": {"status": "ok", "playlists": {"playlist": []}}})

    sessions = sessionmaker(bind=db_session.get_bind())
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(collections, "resolve_collection", resolve)
    monkeypatch.setattr(favorites, "http_client", Navidrome())
    monkeypatch.setattr(favorites.manager, "get_or_spawn_container", lambda _username: "navidrome", raising=False)
    monkeypatch.setattr(playlists.settings, "MUSIC_ROOT", str(tmp_path))
    monkeypatch.setattr(playlists, "schedule_playlist_sync", lambda *_: None)
    monkeypatch.setattr(playlists, "schedule_navidrome_sync", lambda *_, **_kw: None)
    download = MagicMock(side_effect=AssertionError("The shared recording should be reused"))
    monkeypatch.setattr(downloader_service.DownloadManager, "_download_source", download)

    async def exercise():
        first, second = await asyncio.gather(
            downloads.import_collection.__wrapped__(
                downloads.CollectionDownloadRequest(url="first", kind="album"), first_batch, request, db_session
            ),
            downloads.import_collection.__wrapped__(
                downloads.CollectionDownloadRequest(url="second"), second_batch, request, db_session
            ),
        )
        first_id, second_id = first["playlist_id"], second["playlist_id"]
        assert first_id != second_id
        await first_batch()
        await favorites.sync_navidrome_to_local(db_session, user)
        waiting = db_session.get(database.Playlist, second_id)
        assert waiting is not None and not waiting.m3u_path
        await second_batch()
        db_session.expire_all()
        for collection_id, kind in [(first_id, "album"), (second_id, "playlist")]:
            collection = db_session.get(database.Playlist, collection_id)
            assert collection.kind == kind and collection.owner_id == user.id
            assert [(item.position, item.track_id) for item in collection.items] == [(1, track_id)]
            job = db_session.query(database.DownloadJob).filter_by(target_modern_playlist_id=collection_id).one()
            assert job.status == "finished" and job.resolved_track_id == track_id

    asyncio.run(exercise())
    download.assert_not_called()


@pytest.mark.parametrize("source_id", ["youtube:abcdefghijk", "spotify:track:" + "a" * 22])
def test_collection_reuses_pool_song_across_sources_without_duplicate_entries(
    db_session, importer, monkeypatch, tmp_path, source_id
):
    user, request, _ = importer
    audio = tmp_path / "existing.mp3"
    audio.write_bytes(b"existing audio")
    track = database.Track(
        title="Song", artist="Artist", album="Original tags", filepath=str(audio), source_id=source_id
    )
    track_identity.apply_identity_fields(track)
    album = database.Playlist(name="Imported album", kind="album", owner_id=user.id)
    db_session.add_all([track, album])
    db_session.commit()
    jobs = [
        database.DownloadJob(
            user_id=user.id,
            input_url="https://www.youtube.com/watch?v=abcdefghijk",
            requested_title="Song",
            requested_artist="ARTIST",
            requested_album="Imported album",
            target_modern_playlist_id=album.id,
            target_position=position,
        )
        for position in (1, 3)
    ]
    db_session.add_all(jobs)
    db_session.commit()
    download = downloader_service.DownloadManager(db_session, user.id)
    engine = MagicMock(side_effect=AssertionError("An existing song must not be downloaded again"))
    monkeypatch.setattr(download, "_download_source", engine)
    monkeypatch.setattr(playlists, "sync_edited_playlist", lambda *_: None)
    for job in jobs:
        download._process_download_sync(job.id)
        download._process_download_sync(job.id)  # Retrying a completed position does not append a duplicate.
        assert job.status == "finished" and job.engine_used == "dedupe" and job.resolved_track_id == track.id
    engine.assert_not_called()
    assert db_session.query(database.Track).count() == 1
    assert [(item.position, item.track_id) for item in album.items] == [(1, track.id), (3, track.id)]
    assert track.album == "Original tags" and audio.read_bytes() == b"existing audio"

    # Imported albums expose the existing ordered collection controls, including
    # removing one of the source's repeated entries without deleting the pool file.
    reordered = asyncio.run(
        playlists.reorder_playlist_tracks(
            album.id,
            playlists.ReorderRequest(
                revision=album.revision,
                items=[
                    {"track_id": track.id, "item_id": item.id, "position": index + 1}
                    for index, item in enumerate(reversed(album.items))
                ],
            ),
            request,
            db_session,
        )
    )
    assert reordered.status_code == 200
    first = min(album.items, key=lambda item: item.position)
    removed = asyncio.run(
        playlists.remove_from_playlist(album.id, str(track.id), request, db_session, item_id=first.id)
    )
    assert removed.status_code == 200
    assert db_session.query(database.PlaylistItem).filter_by(playlist_id=album.id).count() == 1
    assert db_session.get(database.Track, track.id) and audio.exists()


@pytest.mark.parametrize("variant", ["missing_file", "live_version"])
def test_collection_does_not_reuse_missing_audio_or_a_different_version(
    db_session, importer, monkeypatch, tmp_path, variant
):
    user, _, _ = importer
    audio = tmp_path / "existing.mp3"
    if variant == "live_version":
        audio.write_bytes(b"studio recording")
    track = database.Track(title="Song", artist="Artist", filepath=str(audio), source_id="youtube:abcdefghijk")
    track_identity.apply_identity_fields(track)
    album = database.Playlist(name="Imported album", kind="album", owner_id=user.id)
    db_session.add_all([track, album])
    db_session.commit()
    job = database.DownloadJob(
        user_id=user.id,
        input_url="https://www.youtube.com/watch?v=abcdefghijk"
        if variant == "missing_file"
        else "https://open.spotify.com/track/" + "b" * 22,
        requested_title="Song" if variant == "missing_file" else "Song (Live)",
        requested_artist="Artist",
        target_modern_playlist_id=album.id,
        target_position=1,
    )
    db_session.add(job)
    db_session.commit()
    download = downloader_service.DownloadManager(db_session, user.id)
    engine = MagicMock(return_value=False)  # Isolated check: no actual provider request.
    monkeypatch.setattr(download, "_download_source", engine)
    download._process_download_sync(job.id)
    engine.assert_called_once()
    assert job.status == "failed" and job.engine_used != "dedupe"
    assert db_session.query(database.PlaylistItem).count() == 0


@pytest.mark.parametrize("track_count", [0, collections.MAX_COLLECTION_TRACKS + 1])
def test_oversized_or_empty_collection_creates_nothing(db_session, importer, monkeypatch, track_count):
    user, request, background = importer

    class Music:
        def get_playlist(self, *_args, **_kwargs):
            return {"title": "Collection", "trackCount": track_count, "tracks": []}

    monkeypatch.setattr(collections, "YTMusic", Music)
    result = asyncio.run(
        downloads.import_collection.__wrapped__(
            downloads.CollectionDownloadRequest(url="https://www.youtube.com/playlist?list=PL1234567890"),
            background,
            request,
            db_session,
        )
    )
    expected = "limited" if track_count else "no available"
    assert result.status_code == 400 and expected in json.loads(result.body)["error"]
    assert db_session.query(database.Playlist).count() == db_session.query(database.DownloadJob).count() == 0
    assert not background.tasks


def test_youtube_playlist_falls_back_to_flat_metadata_without_downloading(importer, monkeypatch):
    user, _, _ = importer

    class Music:
        def get_playlist(self, *_args, **_kwargs):
            raise ValueError("Not available on YouTube Music")

    class FlatPlaylist:
        def __init__(self, options):
            assert options["skip_download"] and options["playlistend"] == collections.MAX_COLLECTION_TRACKS + 1

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def extract_info(self, url, download):
            assert not download and url == "https://www.youtube.com/playlist?list=PL1234567890"
            return {
                "title": "Playlist",
                "entries": [
                    {"id": "abcdefghijk", "title": "First", "uploader": "Artist"},
                    {"id": "lmnopqrstuv", "title": "[Private video]"},
                    {"id": "abcdefghijk", "title": "First again"},
                ],
            }

    monkeypatch.setattr(collections, "YTMusic", Music)
    monkeypatch.setattr(collections.yt_dlp, "YoutubeDL", FlatPlaylist)
    result = asyncio.run(collections.resolve_collection(user, "https://www.youtube.com/playlist?list=PL1234567890"))
    assert [track["position"] for track in result["tracks"]] == [1, 3]
    assert result["skipped"] == 1 and result["track_count"] == 2


def test_spotify_request_never_leaks_error_body(importer, monkeypatch):
    user, _, _ = importer
    user.download_settings = database.DownloadSettings(spotify_client_id="test-id", spotify_client_secret="test-secret")
    service = collections.spotify_service.spotify_service

    async def token(*_):
        return "test-token"

    async def get(url, **kwargs):
        assert url.startswith("https://api.spotify.com/v1/")
        return httpx.Response(403, text="test-secret test-token")

    monkeypatch.setattr(service, "_get_access_token", token)
    monkeypatch.setattr(service.client, "get", get)
    with pytest.raises(collections.CollectionError) as error:
        asyncio.run(collections._spotify_get(user, "albums/" + "a" * 22))
    assert error.value.status_code == 403 and "test-secret" not in str(error.value)


def test_registered_collection_routes_and_legacy_download_path(db_session, importer, monkeypatch):
    user, _, _ = importer
    data = {
        "name": "A" * 120,
        "kind": "album",
        "source": "youtube",
        "skipped": 0,
        "url": "https://www.youtube.com/playlist?list=PL1234567890",
        "track_count": 1,
        "tracks": [
            {
                "url": "https://www.youtube.com/watch?v=abcdefghijk",
                "title": "Song",
                "artist": "Artist",
                "album": "Album",
                "position": 1,
            }
        ],
    }
    batches = []

    async def resolve(*_):
        return data

    async def batch(job_ids, owner_id):
        batches.append((job_ids, owner_id))

    async def get_db():
        return db_session

    monkeypatch.setattr(collections, "resolve_collection", resolve)
    monkeypatch.setattr(downloads, "run_collection_downloads", batch)
    monkeypatch.setattr(
        downloads,
        "get_current_user_safe",
        lambda _db, req: user if req.headers.get("authorization") == "test" else None,
    )
    app = FastAPI()
    app.state.limiter = downloads.limiter
    app.include_router(downloads.router)
    app.dependency_overrides[downloads.get_db] = get_db

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for path in ("/api/collections/resolve?url=test", "/api/collections/search?q=Album", "/api/jobs"):
                assert (await client.get(path)).status_code == 401
            assert (await client.post("/api/download/collection", json={"url": data["url"]})).status_code == 401
            client.headers["authorization"] = "test"
            assert (await client.get("/api/collections/resolve", params={"url": data["url"]})).json() == data
            assert (
                await client.post("/api/download/collection", json={"url": data["url"], "kind": "bad"})
            ).status_code == 422
            for path in ("/api/download", "/api/download/collection"):
                response = await client.post(path, json={"url": data["url"]})
                assert response.status_code == 200, response.text
                assert response.json()["kind"] == "album"
            monkeypatch.setattr(collections, "MAX_COLLECTION_TRACKS", 2)
            assert (await client.post("/api/download/collection", json={"url": data["url"]})).status_code == 409

    asyncio.run(exercise())
    assert len(batches) == 2 and all(owner == user.id for _, owner in batches)
    assert db_session.query(database.Playlist).count() == 2
    assert db_session.query(database.DownloadJob).count() == 2
    names = [playlist.name for playlist in db_session.query(database.Playlist).all()]
    assert len(set(names)) == 2 and all(len(name) <= 120 for name in names)


def test_large_failed_import_stays_retryable_and_refreshes_ui(db_session, importer, monkeypatch):
    user, request, background = importer
    monkeypatch.setattr(sync, "get_current_user_safe", lambda *_: user)
    album = database.Playlist(name="Large album", owner_id=user.id, kind="album")
    db_session.add(album)
    db_session.flush()
    jobs = [
        database.DownloadJob(
            user_id=user.id,
            input_url="https://youtu.be/abcdefghijk",
            status="failed",
            target_modern_playlist_id=album.id,
            target_position=position,
        )
        for position in range(1, 127)
    ]
    jobs[-1].status = "pending"
    db_session.add_all(jobs)
    db_session.add(
        database.DownloadJob(
            user_id=user.id,
            input_url="https://youtu.be/abcdefghijk",
            status="completed",
            target_modern_playlist_id=album.id,
            target_position=1,
        )
    )
    db_session.commit()
    assert downloads._prune_terminal_download_jobs(db_session, user.id, keep=2) == 0
    filtered = json.loads(downloads.list_download_jobs(request, db_session, album.id).body)
    assert len(filtered) == 126 and filtered[0]["status"] == "completed"
    global_jobs = json.loads(downloads.list_download_jobs(request, db_session).body)
    assert global_jobs[0]["id"] == jobs[-1].id  # Current job isn't hidden by the terminal history cap.
    detail = json.loads(playlists.get_playlist(album.id, request, db_session).body)
    assert detail["import_pending"] == 1 and detail["import_failed"] == 124
    version = json.loads(sync.get_sync_state(request, db_session).body)["version"]
    jobs[-1].status = "failed"
    db_session.commit()
    assert json.loads(sync.get_sync_state(request, db_session).body)["version"] != version
    retried = asyncio.run(downloads.retry_download(jobs[-1].id, background, request, db_session))
    assert db_session.get(database.DownloadJob, retried["job_id"]).target_position == 126
    assert asyncio.run(downloads.retry_download(jobs[-1].id, background, request, db_session)).status_code == 409
    monkeypatch.setattr(collections, "MAX_COLLECTION_TRACKS", 1)
    assert asyncio.run(downloads.retry_download(jobs[1].id, background, request, db_session)).status_code == 409


def test_retry_can_copy_job_before_old_history_is_pruned(db_session, importer):
    user, request, background = importer
    old = database.DownloadJob(user_id=user.id, input_url="https://youtu.be/abcdefghijk", status="failed")
    db_session.add(old)
    db_session.flush()
    old_id = old.id
    db_session.add_all(
        [
            database.DownloadJob(user_id=user.id, input_url="https://youtu.be/abcdefghijk", status="completed")
            for _ in range(downloads.DOWNLOAD_JOB_HISTORY_LIMIT + 1)
        ]
    )
    db_session.commit()
    result = asyncio.run(downloads.retry_download(old_id, background, request, db_session))
    assert db_session.get(database.DownloadJob, result["job_id"]).input_url == "https://youtu.be/abcdefghijk"
    assert db_session.query(database.DownloadJob).filter_by(id=old_id).first() is None


def spotify_public_pages(kind, identifier, entries, *, total=None, raw_state=False, embed_uri=None):
    import base64

    uri = f"spotify:{kind}:{identifier}"
    state = {
        "entities": {
            "items": {
                uri: {
                    "name": "Public collection",
                    "content" if kind == "playlist" else "tracksV2": {
                        "totalCount": len(entries) if total is None else total,
                    },
                }
            }
        },
        "session": {"accessToken": "must-not-leak"},
    }
    raw = json.dumps(state)
    if not raw_state:
        raw = base64.b64encode(raw.encode()).decode()
    embed = {
        "props": {
            "pageProps": {
                "state": {
                    "data": {
                        "entity": {
                            "uri": embed_uri or uri,
                            "name": "Public collection",
                            "trackList": entries,
                            "coverArt": {"sources": [{"url": "https://i.scdn.co/image/cover"}]},
                        }
                    }
                }
            }
        }
    }
    return (
        f'<script id="initialState" type="text/plain">{raw}</script>',
        f'<script id="__NEXT_DATA__">{json.dumps(embed)}</script>',
    )


@pytest.mark.parametrize("kind,status", [("playlist", 200), ("playlist", 403), ("album", 404)])
def test_spotify_public_fallback_previews_and_imports_complete_order_without_credentials_leaking(
    kind, status, importer, db_session, monkeypatch
):
    user, request, background = importer
    user.download_settings = database.DownloadSettings(spotify_client_id="client", spotify_client_secret="secret")
    identifier = "c" * 22
    entries = [
        {"uri": "spotify:track:" + "a" * 22, "title": "First", "subtitle": "Artist", "isPlayable": True},
        None,
        {"uri": "spotify:track:" + "b" * 22, "title": "Third", "subtitle": "Artist"},
        {"uri": "spotify:track:" + "a" * 22, "title": "Repeat", "subtitle": "Artist"},
        {"uri": "spotify:track:" + "d" * 22, "title": "Unavailable", "isPlayable": False},
    ]
    page, embed = spotify_public_pages(kind, identifier, entries, raw_state=kind == "album")
    calls = []

    def provider(req):
        calls.append(str(req.url))
        if req.url.host == "api.spotify.com":
            assert req.headers["authorization"] == "Bearer api-only-token"
            assert req.url.params["market"] == "ES"
            return httpx.Response(status, json={"name": "Public collection"})
        assert req.url.host == "open.spotify.com"
        assert "authorization" not in req.headers and not req.headers.get("cookie")
        assert req.url.path in {f"/{kind}/{identifier}", f"/embed/{kind}/{identifier}"}
        return httpx.Response(200, text=embed if req.url.path.startswith("/embed/") else page)

    async def token(*_):
        return "api-only-token"

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            client.cookies.set("session", "private-cookie", domain=".spotify.com")
            monkeypatch.setattr(collections.spotify_service.spotify_service, "client", client)
            monkeypatch.setattr(collections.spotify_service.spotify_service, "_get_access_token", token)
            url = f"https://open.spotify.com/{kind}/{identifier}"
            preview = await downloads.collection_preview.__wrapped__(request, url, db_session)
            assert preview["track_count"] == 3 and preview["skipped"] == 2
            assert [track["position"] for track in preview["tracks"]] == [1, 3, 4]
            assert preview["tracks"][0]["url"] == preview["tracks"][2]["url"]
            assert all(
                track["album"] == ("Public collection" if kind == "album" else "") for track in preview["tracks"]
            )
            assert "must-not-leak" not in json.dumps(preview)
            count = len(calls)
            imported = await downloads.import_collection.__wrapped__(
                downloads.CollectionDownloadRequest(url=url), background, request, db_session
            )
            assert imported["track_count"] == 3 and len(calls) == count  # Import reuses the validated preview.
            playlist = db_session.get(database.Playlist, imported["playlist_id"])
            assert playlist.owner_id == user.id and playlist.kind == kind
            jobs = db_session.query(database.DownloadJob).order_by(database.DownloadJob.id).all()
            assert [job.target_position for job in jobs] == [1, 3, 4]

    asyncio.run(check())


@pytest.mark.parametrize("kind,summary", [("playlist", False), ("playlist", True), ("album", True)])
def test_spotify_legacy_and_summary_pages_use_matching_track_endpoint(kind, summary, importer, monkeypatch):
    user, _, _ = importer
    track = {"id": "a" * 22, "name": "Song", "artists": [{"name": "Artist"}]}
    entry = track if kind == "album" else {"item": None, "track": track}
    calls = []
    pages = [
        {
            "name": "Legacy",
            "items": None,
            "tracks": {"total": 2}
            if summary
            else {
                "items": [entry],
                "total": 2,
                "next": "https://evil.test/steal",
            },
        }
    ]
    if summary:
        pages.append({"items": [entry], "total": 2, "next": "https://evil.test/steal"})
    pages.append({"items": [entry], "offset": 1, "next": None})

    async def get(_user, path, params=None):
        calls.append((path, params))
        return pages.pop(0)

    monkeypatch.setattr(collections, "_spotify_get", get)
    result = asyncio.run(collections.resolve_collection(user, f"https://open.spotify.com/{kind}/" + "c" * 22))
    assert result["track_count"] == 2 and result["skipped"] == 0
    assert calls[-1] == (f"{kind}s/{'c' * 22}/tracks", {"limit": 50, "offset": 1})
    if summary:
        assert calls[1][1] == {"limit": 50, "offset": 0}


@pytest.mark.parametrize("reason", ["partial", "unknown-total", "wrong-collection", "too-many", "invalid-json"])
def test_spotify_public_preview_never_silently_imports_incomplete_or_wrong_content(
    reason, importer, db_session, monkeypatch
):
    user, request, background = importer
    identifier = "c" * 22
    entries = [{"uri": "spotify:track:" + "a" * 22, "title": "Song", "subtitle": "Artist"}]
    page, embed = spotify_public_pages(
        "playlist",
        identifier,
        entries,
        total=2 if reason == "partial" else 501 if reason == "too-many" else 1,
        embed_uri="spotify:playlist:" + "d" * 22 if reason == "wrong-collection" else None,
    )
    if reason == "unknown-total":
        page = '<script id="initialState">{}</script>'
    if reason == "invalid-json":
        embed = '<script id="__NEXT_DATA__">broken</script>'

    async def denied(*_):
        raise collections.SpotifyAccessError("API hides tracks", 403)

    async def public(*_):
        return collections._spotify_public_metadata(page, embed, "playlist", identifier)

    monkeypatch.setattr(collections, "_spotify_get", denied)
    monkeypatch.setattr(collections, "_spotify_public_collection", public)
    result = asyncio.run(
        downloads.import_collection.__wrapped__(
            downloads.CollectionDownloadRequest(url=f"https://open.spotify.com/playlist/{identifier}"),
            background,
            request,
            db_session,
        )
    )
    assert result.status_code == (422 if reason == "partial" else 400 if reason == "too-many" else 403)
    assert "must-not-leak" not in result.body.decode()
    assert not db_session.query(database.Playlist).count() and not db_session.query(database.DownloadJob).count()
    assert not background.tasks


def test_spotify_api_market_applies_to_search_details_and_every_page(importer, monkeypatch):
    user, _, _ = importer
    user.download_settings = database.DownloadSettings(spotify_client_id="client", spotify_client_secret="secret")
    calls = []

    async def token(*_):
        return "api-only-token"

    def provider(req):
        calls.append(req)
        assert req.url.params["market"] == "ES" and req.headers["authorization"] == "Bearer api-only-token"
        return httpx.Response(200, json={"items": []})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            monkeypatch.setattr(collections.spotify_service.spotify_service, "client", client)
            monkeypatch.setattr(collections.spotify_service.spotify_service, "_get_access_token", token)
            for path, params in [
                ("search", {"q": "album", "limit": 10}),
                ("albums/" + "a" * 22, None),
                ("albums/" + "a" * 22 + "/tracks", {"offset": 50, "limit": 50}),
            ]:
                original = params.copy() if params else None
                await collections._spotify_get(user, path, params)
                assert params == original

    asyncio.run(check())
    assert len(calls) == 3


@pytest.mark.parametrize("status", [403, 429, 502])
def test_spotify_public_fallback_does_not_hide_bad_auth_rate_limits_or_outages(status, importer, monkeypatch):
    user, _, _ = importer

    async def failed(*_):
        raise collections.CollectionError("Configured credentials or provider unavailable", status)

    async def unexpected(*_):
        raise AssertionError("Only collection access restrictions may use a public fallback")

    monkeypatch.setattr(collections, "_spotify_get", failed)
    monkeypatch.setattr(collections, "_spotify_public_collection", unexpected)
    with pytest.raises(collections.CollectionError, match="Configured credentials") as error:
        asyncio.run(collections.resolve_collection(user, "https://open.spotify.com/playlist/" + "c" * 22))
    assert error.value.status_code == status


@pytest.mark.parametrize("mode", ["redirect", "oversize"])
def test_spotify_public_requests_never_follow_redirects_or_accept_unbounded_pages(mode, monkeypatch):
    hosts = []

    def provider(req):
        hosts.append(req.url.host)
        assert req.url.host == "open.spotify.com"
        if mode == "redirect":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/private"})
        return httpx.Response(200, text="x" * 65)

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider), follow_redirects=True) as client:
            monkeypatch.setattr(collections.spotify_service.spotify_service, "client", client)
            monkeypatch.setattr(collections, "MAX_SPOTIFY_PAGE_BYTES", 64)
            with pytest.raises(collections.CollectionError) as error:
                await collections._spotify_public_collection("playlist", "c" * 22)
            assert error.value.status_code == 502

    asyncio.run(check())
    assert hosts and set(hosts) == {"open.spotify.com"}


@pytest.mark.parametrize("reason", ["no-next", "wrong-offset", "empty-page"])
def test_spotify_api_rejects_truncated_or_repeated_pagination(reason, importer, monkeypatch):
    user, _, _ = importer
    entry = {"item": {"id": "a" * 22, "name": "Song"}}
    pages = [
        {
            "name": "Incomplete",
            "items": {
                "items": [] if reason == "empty-page" else [entry],
                "total": 2,
                "next": None if reason == "no-next" else "https://evil.test/steal",
            },
        },
        {"items": [entry], "offset": 0, "next": None},
    ]

    async def get(*_):
        return pages.pop(0)

    monkeypatch.setattr(collections, "_spotify_get", get)
    with pytest.raises(collections.CollectionError, match="incomplete") as error:
        asyncio.run(collections.resolve_collection(user, "https://open.spotify.com/playlist/" + "c" * 22))
    assert error.value.status_code == 502


def test_job_listing_preserves_other_users_and_loads_titles_in_bulk(db_session, importer):
    from sqlalchemy import event

    user, request, _ = importer
    another = database.User(username="elsewhere", hashed_password="unused")
    db_session.add(another)
    db_session.flush()
    for i in range(120):
        track = database.Track(title=f"Track {i}", artist="Artist", filepath=f"/pool/new-{i}.mp3")
        db_session.add(track)
        db_session.flush()
        db_session.add(database.DownloadJob(user_id=user.id, status="completed", resolved_track_id=track.id))
    db_session.add(database.DownloadJob(user_id=another.id, status="completed"))
    db_session.commit()
    statements = []
    engine = db_session.get_bind()

    def record(_connection, _cursor, statement, *_):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        jobs = json.loads(downloads.list_download_jobs(request, db_session).body)
        assert len(jobs) == 50 and jobs[0]["resolved_track_title"] == "Artist - Track 119"
        assert db_session.query(database.DownloadJob).filter_by(user_id=user.id).count() == 100
        assert db_session.query(database.DownloadJob).filter_by(user_id=another.id).count() == 1
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(statements) <= 9


def test_playlist_detail_loads_large_track_lists_in_bulk(db_session, importer):
    from sqlalchemy import event

    user, request, _ = importer
    playlist = database.Playlist(owner_id=user.id, name="Large playlist")
    db_session.add(playlist)
    db_session.flush()
    playlist_id = playlist.id
    tracks = [database.Track(title=f"Track {i}", artist="Artist", filepath=f"/pool/detail-{i}.mp3") for i in range(120)]
    db_session.add_all(tracks)
    db_session.flush()
    first_track_id = tracks[0].id
    db_session.add_all(
        database.PlaylistItem(playlist_id=playlist_id, track_id=track.id, position=i)
        for i, track in reversed(list(enumerate(tracks)))
    )
    db_session.commit()
    db_session.refresh(user)
    db_session.expunge_all()

    statements = []
    engine = db_session.get_bind()

    def record(_connection, _cursor, statement, *_):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        detail = json.loads(playlists.get_playlist(playlist_id, request, db_session).body)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert [track["title"] for track in detail["tracks"]] == [f"Track {i}" for i in range(120)]
    assert detail["thumbnail"] == f"/api/cover/{first_track_id}"
    assert detail["is_editable"] and len(statements) <= 5


def test_low_space_fails_before_contacting_provider(db_session, importer, monkeypatch):
    user, _, _ = importer
    job = database.DownloadJob(user_id=user.id, input_url="https://youtu.be/abcdefghijk")
    db_session.add(job)
    db_session.commit()
    manager = downloader_service.DownloadManager(db_session, user.id)
    monkeypatch.setattr(
        downloader_service.storage_maintenance, "require_free_space", MagicMock(side_effect=OSError("Low disk space"))
    )
    provider = MagicMock()
    monkeypatch.setattr(manager, "_download_source", provider)
    manager._process_download_sync(job.id)
    assert job.status == "failed" and job.error_type == "storage_limit"
    provider.assert_not_called()


def test_album_import_counts_each_new_file_without_rescanning_the_library(tmp_path, monkeypatch):
    manager = downloads.manager
    cache = {"measure_root": None, "used_bytes": 0, "timestamp": 0.0}
    monkeypatch.setattr(manager, "_pool_status_cache", cache)
    monkeypatch.setattr(manager, "POOL_ROOT", str(tmp_path / "pool"))
    (tmp_path / "users").mkdir()
    (tmp_path / "users" / "database").write_bytes(b"not music")
    monkeypatch.setattr(manager.settings, "POOL_STATUS_CACHE_TTL_SECONDS", 60)
    pool = tmp_path / "pool"
    pool.mkdir()
    scans = []
    measure = manager.get_dir_size
    monkeypatch.setattr(manager, "get_dir_size", lambda path: scans.append(path) or measure(path))
    assert manager._measure_pool_bytes() == 0
    started = cache["timestamp"]
    disk = MagicMock(total=80 * 1024**3, free=8 * 1024**3)
    monkeypatch.setattr(manager.shutil, "disk_usage", lambda _: disk)
    for index in range(1, 21):
        source = tmp_path / "temp"
        source.write_bytes(b"abcd")
        manager.move_into_pool(source, pool / str(index))
        assert manager._measure_pool_bytes() == index * 4
    source.write_bytes(b"more")
    disk.free -= 1
    assert manager.get_pool_status(None, cached_only=True) == (0, 0, 100)
    with pytest.raises(OSError, match="Low disk space"):
        manager.move_into_pool(source, pool / "overflow")
    disk.free += 3 * 1024**3
    assert manager.get_pool_status(None, cached_only=True) == (0, 2.99, 0)
    assert source.exists()
    assert len(scans) == 1 and started == cache["timestamp"]
    manager.invalidate_pool_status_cache()
    assert manager._measure_pool_bytes() == 80 and len(scans) == 2


def test_unreadable_pool_does_not_replace_last_measurement_or_admit_jobs(monkeypatch, db_session):
    manager = downloads.manager
    cache = {"measure_root": manager.POOL_ROOT, "used_bytes": 100, "timestamp": 0.0}
    monkeypatch.setattr(manager, "_pool_status_cache", cache)
    monkeypatch.setattr(manager, "get_dir_size", MagicMock(side_effect=PermissionError("unreadable")))
    assert asyncio.run(downloads._quota_error(db_session)).status_code == 503
    assert cache["used_bytes"] == 100
