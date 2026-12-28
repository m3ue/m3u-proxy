"""Pausing a direct VOD response must not cut a range short at the next sweep."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio

from config import settings
from stream_manager import StreamManager

MOVIE = "https://provider.test/movie/1.mp4"
LIVE = "https://provider.test/live/1.ts"
CHUNKS = [b"a" * 32768, b"b" * 32768, b"c" * 32768]


@pytest_asyncio.fixture
async def manager(monkeypatch):
    monkeypatch.setattr(settings, "CLIENT_TIMEOUT", 10)
    monkeypatch.setattr(settings, "LIVE_CHUNK_TIMEOUT_SECONDS", 15)
    monkeypatch.setattr(settings, "VOD_PAUSE_GRACE_SECONDS", 300)
    manager = StreamManager(enable_pooling=False)
    await manager.http_client.aclose()
    await manager.live_stream_client.aclose()
    yield manager
    await manager.stop()


def set_provider(manager, handler):
    transport = httpx.MockTransport(handler)
    manager.http_client = httpx.AsyncClient(transport=transport)
    manager.live_stream_client = httpx.AsyncClient(transport=transport)


async def sweep_after(manager, seconds):
    """Run the idle sweep without making the test wait for the player."""
    with patch("stream_manager.datetime") as clock:
        clock.now.return_value = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        await manager._cleanup_inactive_clients()
        await manager._cleanup_inactive_streams()


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_after", [1, 2])
async def test_paused_range_resumes_at_the_next_byte(manager, pause_after):
    requests = []
    body = b"".join(CHUNKS)
    content_range = f"bytes 42-{41 + len(body)}/{42 + len(body)}"

    def provider(request):
        requests.append(request.headers["range"])
        return httpx.Response(
            206, content=body, headers={"Content-Range": content_range}
        )

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(MOVIE)
    response = await manager.stream_continuous_direct(
        sid, "player", range_header="bytes=42-"
    )
    assert response.status_code == 206
    assert response.headers["content-range"] == content_range

    received = [await anext(response.body_iterator) for _ in range(pause_after)]
    await sweep_after(manager, 120)
    received.extend([chunk async for chunk in response.body_iterator])

    assert b"".join(received) == body
    assert int(response.headers["content-length"]) == len(body)
    assert requests == ["bytes=42-"]

    # The completed range is kept for a seek, but can't hold a slot open.
    assert not manager.clients["player"].is_connected
    await sweep_after(manager, 30)
    assert "player" not in manager.clients


@pytest.mark.asyncio
@pytest.mark.parametrize("url, seconds", [(MOVIE, 301), (LIVE, 30)])
async def test_an_abandoned_response_still_expires(manager, url, seconds):
    set_provider(manager, lambda request: httpx.Response(200, content=b"".join(CHUNKS)))
    sid = await manager.get_or_create_stream(url)
    response = await manager.stream_continuous_direct(sid, "player")
    assert await anext(response.body_iterator) == CHUNKS[0]
    connection = manager.clients["player"].active_connection_id
    cancelled = manager.connection_cancel_events[connection]

    await sweep_after(manager, seconds)

    assert cancelled.is_set()
    assert "player" not in manager.clients
    await response.body_iterator.aclose()


@pytest.mark.asyncio
async def test_a_paused_player_is_dropped_when_grace_is_off(manager, monkeypatch):
    monkeypatch.setattr(settings, "VOD_PAUSE_GRACE_SECONDS", 0)
    set_provider(manager, lambda request: httpx.Response(200, content=b"".join(CHUNKS)))
    sid = await manager.get_or_create_stream(MOVIE)
    response = await manager.stream_continuous_direct(sid, "player")
    assert await anext(response.body_iterator) == CHUNKS[0]
    assert not manager._vod_writes

    await sweep_after(manager, 30)

    assert "player" not in manager.clients
    await response.body_iterator.aclose()


@pytest.mark.asyncio
async def test_a_slow_provider_does_not_get_the_players_pause_time(manager):
    class SlowProvider(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield CHUNKS[0]
            # The player asked for more, but upstream hasn't delivered it yet.
            await sweep_after(manager, 30)
            yield CHUNKS[1]

    set_provider(manager, lambda request: httpx.Response(200, stream=SlowProvider()))
    sid = await manager.get_or_create_stream(MOVIE)
    response = await manager.stream_continuous_direct(sid, "player")
    assert [chunk async for chunk in response.body_iterator] == [CHUNKS[0]]
    assert "player" not in manager.clients


@pytest.mark.asyncio
async def test_a_disconnect_releases_a_paused_player_immediately(manager):
    set_provider(manager, lambda request: httpx.Response(200, content=b"".join(CHUNKS)))
    sid = await manager.get_or_create_stream(MOVIE)
    response = await manager.stream_continuous_direct(sid, "player")
    assert await anext(response.body_iterator) == CHUNKS[0]
    connection = manager.clients["player"].active_connection_id

    await manager.cleanup_client("player", connection)

    assert "player" not in manager.clients
    assert connection not in manager._vod_writes
    assert [chunk async for chunk in response.body_iterator] == []


@pytest.mark.asyncio
async def test_closing_the_old_range_after_a_seek_keeps_the_new_one_alive(manager):
    def provider(request):
        if request.headers.get("range") == "bytes=32768-":
            return httpx.Response(
                206,
                content=CHUNKS[1] + CHUNKS[2],
                headers={"Content-Range": "bytes 32768-98303/98304"},
            )
        return httpx.Response(200, content=b"".join(CHUNKS))

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(MOVIE)
    old = await manager.stream_continuous_direct(sid, "player")
    old_connection = manager.clients["player"].active_connection_id

    new = await manager.stream_continuous_direct(
        sid, "player", range_header="bytes=32768-"
    )
    assert await anext(new.body_iterator) == CHUNKS[1]
    await manager.cleanup_client("player", old_connection)
    await old.body_iterator.aclose()
    await sweep_after(manager, 120)

    assert [chunk async for chunk in new.body_iterator] == [CHUNKS[2]]
