import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

with patch("os.makedirs"), patch("docker.from_env", return_value=MagicMock()):
    from routers.music import favorites


def test_playlist_sync_runs_when_navidrome_favorites_endpoint_is_unavailable(monkeypatch):
    calls = []

    class Response:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class Client:
        async def get(self, url, **_kwargs):
            calls.append(url)
            if url.endswith("/getStarred"):
                return Response(503, {})
            return Response(200, {"subsonic-response": {"playlists": {"playlist": []}}})

    monkeypatch.setattr(favorites, "http_client", Client())
    monkeypatch.setattr(favorites.manager, "get_or_spawn_container", lambda _username: "navidrome", raising=False)
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    user = SimpleNamespace(id=1, username="listener", favorites=[])

    asyncio.run(favorites.sync_navidrome_to_local(db, user))

    assert calls == [
        "http://navidrome:4533/listener/rest/getStarred",
        "http://navidrome:4533/listener/rest/getPlaylists",
    ]


def test_container_start_does_not_block_loop_and_is_shared_after_cancellation(monkeypatch):
    manager = favorites.manager
    ready = threading.Event()
    release = threading.Event()
    calls = []

    def spawn(username):
        calls.append(username)
        if username == "cold":
            ready.set()
            assert release.wait(5)
        return username

    async def check():
        first = asyncio.create_task(manager.get_or_spawn_container_async("cold"))
        try:
            assert await asyncio.to_thread(ready.wait, 3)
            second = asyncio.create_task(manager.get_or_spawn_container_async("cold"))
            first.cancel()
            await asyncio.wait({first})
            assert await asyncio.wait_for(manager.get_or_spawn_container_async("warm"), 2) == "warm"
        finally:
            release.set()
        assert await second == "cold"
        assert calls == ["cold", "warm"]

    monkeypatch.setattr(manager, "get_or_spawn_container", spawn)
    asyncio.run(check())


def test_container_address_cache_follows_docker_after_recreation(monkeypatch):
    manager = favorites.manager
    container = MagicMock(status="running")
    container.attrs = {"NetworkSettings": {"Networks": {"aoede-global": {"IPAddress": "172.20.0.12"}}}}
    client = MagicMock()
    client.containers.get.return_value = container
    probe = MagicMock(return_value=True)
    monkeypatch.setattr(manager, "client", client)
    monkeypatch.setattr(manager, "ip_cache", {"listener": ("172.20.0.11", time.time())})
    monkeypatch.setattr(manager, "wait_for_port", probe)
    assert manager.get_or_spawn_container("listener") == "172.20.0.12"
    assert manager.get_or_spawn_container("listener") == "172.20.0.12"
    probe.assert_called_once_with("172.20.0.12", 4533)


def test_stopped_root_navidrome_is_replaced_using_the_same_data(monkeypatch):
    manager = favorites.manager
    container = MagicMock(status="exited")
    path = f"{manager.settings.HOST_DATA_ROOT}/users/listener/data"
    container.attrs = {
        "Config": {"User": ""},
        "Mounts": [{"Type": "bind", "Destination": "/data", "Source": path, "RW": True}],
    }
    client = MagicMock()
    client.containers.get.return_value = container
    client.containers.run.return_value.attrs = {
        "NetworkSettings": {"Networks": {"aoede-global": {"IPAddress": "172.20.0.12"}}}
    }
    monkeypatch.setattr(manager, "client", client)
    monkeypatch.setattr(manager, "ip_cache", {})
    monkeypatch.setattr(manager, "wait_for_port", lambda *_: True)
    assert manager.get_or_spawn_container("listener") == "172.20.0.12"
    container.remove.assert_called_once_with()
    container.start.assert_not_called()
    opts = client.containers.run.call_args.kwargs
    assert opts["user"] == "1000:1000"
    assert opts["volumes"][path] == {"bind": "/data", "mode": "rw"}
    assert opts["cap_drop"] == ["ALL"]


def test_database_failure_does_not_replace_offline_favorites_with_empty_list(monkeypatch):
    monkeypatch.setattr(favorites, "get_current_user_safe", lambda *_: SimpleNamespace(id=1))
    db = MagicMock()
    db.query.side_effect = RuntimeError("unavailable")
    assert favorites.list_favorites(None, db).status_code == 503
