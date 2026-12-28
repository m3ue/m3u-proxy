"""Direct VOD must not claim success when startup never reached the origin."""

from datetime import timedelta

import httpx
import pytest

from config import settings
from tests.test_source_headers import proxy, set_origin  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [503, 404, "disconnect"])
@pytest.mark.parametrize("recover", [False, True])
async def test_vod_startup(proxy, monkeypatch, failure, recover):  # noqa: F811
    manager, client = proxy
    monkeypatch.setattr(settings, "STREAM_RETRY_ATTEMPTS", 2)
    monkeypatch.setattr(settings, "STREAM_RETRY_DELAY", 0.0)
    requests = []

    def origin(request):
        requests.append(request.method)
        if recover and len(requests) == 2:
            return httpx.Response(200, content=b"movie")
        if failure == "disconnect":
            raise httpx.RemoteProtocolError("no response", request=request)
        return httpx.Response(failure, content=b"origin error")

    set_origin(manager, origin)
    sid = await manager.get_or_create_stream("https://origin.test/movie.mp4")
    response = await client.get(f"/stream/{sid}")
    if recover:
        assert requests == ["GET"] * 2
        assert response.status_code == 200
        assert response.content == b"movie"
        # Natural completion retains a disconnected record for subsequent seeks.
        (record,) = manager.clients.values()
        assert not record.is_connected and record.active_connection_id is None
        idle = timedelta(
            seconds=max(manager.client_timeout, settings.LIVE_CHUNK_TIMEOUT_SECONDS) + 1
        )
        record.last_data_time -= idle
        record.last_access -= idle
        await manager._cleanup_inactive_clients()
    else:
        assert requests == ["GET"] * 3
        assert response.status_code == 502
        assert b"origin error" not in response.content
    assert not manager.clients
    assert not manager.connection_cancel_events
