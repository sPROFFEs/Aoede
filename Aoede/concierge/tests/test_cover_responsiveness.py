import asyncio
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

with patch("docker.from_env", return_value=MagicMock()):
    from routers.music import streaming


def test_uncached_covers_leave_the_event_loop_free_and_limit_concurrent_parsing(tmp_path, monkeypatch):
    monkeypatch.setattr(streaming, "_cover_lookup", lambda track_id, *_: tmp_path / str(track_id))
    monkeypatch.setattr(streaming, "CACHE_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(streaming.cover_cache, "COVER_CACHE_DIR", tmp_path)
    monkeypatch.setattr(streaming, "_extract_embedded_cover", lambda audio: audio)
    monkeypatch.setattr(streaming, "_resize_cover", lambda _: b"jpeg")
    entered = []
    unblock = threading.Event()

    async def exercise():
        loop = asyncio.get_running_loop()
        workers_busy = asyncio.Event()

        def parse(path):
            entered.append((Path(path).name, threading.get_ident()))
            if len(entered) == 2:
                loop.call_soon_threadsafe(workers_busy.set)
            assert unblock.wait(3), "Audio metadata parser blocked the event loop"
            return b"cover"

        monkeypatch.setattr(streaming.mutagen, "File", parse)
        requests = [asyncio.create_task(streaming.get_cover(track_id, None, None)) for track_id in range(8)]
        try:
            await asyncio.wait_for(workers_busy.wait(), timeout=2)
            assert len(entered) == 2
            assert all(thread != threading.get_ident() for _, thread in entered)
            assert not any(task.done() for task in requests)
        finally:
            unblock.set()
            responses = await asyncio.gather(*requests)
        assert all(response.status_code == 200 for response in responses)
        assert {file.name for file in tmp_path.iterdir()} == {f"{index}.jpg" for index in range(8)}
        assert all(file.read_bytes() == b"jpeg" for file in tmp_path.iterdir())

    asyncio.run(exercise())


def test_resolved_cover_reuses_atomic_file_without_touching_metadata(tmp_path, monkeypatch):
    seen_metadata = []
    main_thread = threading.get_ident()
    monkeypatch.setattr(streaming, "CACHE_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(streaming, "get_current_user_safe", lambda *_: True)

    def metadata(key):
        seen_metadata.append(key)
        assert threading.get_ident() != main_thread
        return {"image_url": "https://cover.example/art.jpg"}

    async def download(url):
        assert url == "https://cover.example/art.jpg"
        return b"x" * 800

    def resize(_):
        assert threading.get_ident() != main_thread
        return b"cached jpeg"

    monkeypatch.setattr(streaming.metadata_cache, "get", metadata)
    monkeypatch.setattr(streaming.metadata_cache, "set", lambda *_: seen_metadata.append("write"))
    monkeypatch.setattr(streaming, "_fetch_cover_payload", download)
    monkeypatch.setattr(streaming, "_resize_cover", resize)

    async def scenario():
        fresh = await streaming.resolve_cover(None, "Artist", "Track", None)
        warm = await streaming.resolve_cover(None, "Artist", "Track", None)
        assert fresh.path == warm.path
        assert Path(warm.path).read_bytes() == b"cached jpeg"
        assert len(seen_metadata) == 1 and seen_metadata[0] != "write"

    asyncio.run(scenario())
