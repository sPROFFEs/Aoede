from search_utils import build_fts_query, spotify_source_candidates, youtube_source_candidates


def test_build_fts_query_tokenizes_and_adds_prefix_wildcards():
    assert build_fts_query('Metallica "Master of Puppets"') == "metallica* master* of* puppets*"


def test_build_fts_query_strips_empty_tokens():
    assert build_fts_query("   ") == ""


def test_youtube_source_candidates_include_both_formats():
    assert youtube_source_candidates("abc123xyz00") == {"abc123xyz00", "youtube:abc123xyz00"}


def test_spotify_source_candidates_include_both_formats():
    assert spotify_source_candidates("7ouMYWpwJ422jRcDASZB7P") == {
        "7ouMYWpwJ422jRcDASZB7P",
        "spotify:track:7ouMYWpwJ422jRcDASZB7P",
    }


def test_unified_search_returns_completed_sources_when_an_optional_provider_stalls(db_session, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from starlette.requests import Request

    with patch("docker.from_env", return_value=MagicMock()):
        from routers.music import search

    stopped = []

    async def slow(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(True)

    async def fast(*args, **kwargs):
        return [{"id": "recording", "name": "Track", "artist": "MusicBrainz Artist"}]

    monkeypatch.setattr(search, "ALL_PROVIDERS_TIMEOUT", 0.02)
    monkeypatch.setattr(search, "get_current_user_safe", lambda *_: SimpleNamespace(download_settings=None))
    monkeypatch.setattr(search.metadata_cache, "ensure_available", lambda: None)
    monkeypatch.setattr(
        search,
        "_search_local_tracks",
        lambda *a, **k: [
            SimpleNamespace(
                id=1,
                source_id=None,
                title="Local track",
                artist="Local artist",
                album="Album",
                duration=60,
                file_hash=None,
            )
        ],
    )
    monkeypatch.setattr(search.youtube_service.youtube_service, "search_videos", slow)
    monkeypatch.setattr(search.musicbrainz_service, "search_recordings", fast)
    request = Request({"type": "http", "method": "GET", "path": "/api/search", "headers": []})

    async def scenario():
        response = await asyncio.wait_for(search.unified_search.__wrapped__(request, "Track", "all", db_session), 1)
        assert [item["source"] for item in json.loads(response.body)] == ["local", "musicbrainz"]

    asyncio.run(scenario())
    assert stopped == [True]
