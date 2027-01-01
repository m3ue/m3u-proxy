"""A VOD seek can overlap the previous request's first read."""

import asyncio

import httpx
import pytest
from starlette.requests import Request

import api
from config import settings
from tests import test_source_headers as sources

proxy = sources.proxy
set_origin = sources.set_origin


def player():
    messages = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": b""})
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/stream/movie",
            "headers": [(b"range", b"bytes=0-")],
            "client": ("127.0.0.1", 1234),
            "query_string": b"",
        },
        messages.get,
    )
    return request, lambda: messages.put_nowait({"type": "http.disconnect"})


@pytest.mark.asyncio
@pytest.mark.parametrize("before_headers", [True, False])
async def test_disconnect_during_first_read(proxy, before_headers):
    manager, _ = proxy
    waiting = asyncio.Event()
    closed = asyncio.Event()

    async def stall():
        waiting.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"a"
            await stall()

    async def origin(request):
        if before_headers:
            await stall()
        return httpx.Response(200, stream=Body())

    set_origin(manager, origin)
    sid = await manager.get_or_create_stream("https://origin.test/movie.mp4")
    request, disconnect = player()
    opening = asyncio.create_task(api.get_direct_stream(request, sid, "player"))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        assert manager.clients["player"].active_connection_id
        disconnect()
        await asyncio.wait_for(closed.wait(), 1)
        assert (await asyncio.wait_for(opening, 1)).status_code == 499
        assert not manager.clients and not manager.connection_cancel_events
    finally:
        opening.cancel()
        await asyncio.gather(opening, return_exceptions=True)


@pytest.mark.asyncio
async def test_old_response_does_not_monitor_the_new_seek(proxy):
    manager, _ = proxy
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    calls = iter(range(2))

    async def origin(request):
        index = next(calls)
        started[index].set()
        await release[index].wait()
        return httpx.Response(200, content=b"x" * 65536)

    set_origin(manager, origin)
    sid = await manager.get_or_create_stream("https://origin.test/movie.mp4")
    tasks = []
    closing = []
    try:
        for ready in started:
            request, disconnect = player()
            closing.append(disconnect)
            tasks.append(
                asyncio.create_task(api.get_direct_stream(request, sid, "player"))
            )
            await asyncio.wait_for(ready.wait(), 1)
        latest = manager.clients["player"].active_connection_id
        release[0].set()
        old = await asyncio.wait_for(tasks[0], 1)
        closing[0]()
        await asyncio.sleep(0)
        await old.body_iterator.aclose()
        assert manager.clients["player"].active_connection_id == latest
        assert not manager.connection_cancel_events[latest].is_set()
        release[1].set()
        new = await asyncio.wait_for(tasks[1], 1)
        assert b"".join([part async for part in new.body_iterator]) == b"x" * 65536
    finally:
        for close in closing:
            close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [True, False])
async def test_cancelling_request_does_not_leave_a_monitor(
    proxy, monkeypatch, disabled
):
    manager, _ = proxy
    monkeypatch.setattr(settings, "DISABLE_ASGI_DISCONNECT_MONITOR", disabled)
    started = asyncio.Event()
    listening = asyncio.Event()
    stopped = asyncio.Event()

    async def receive():
        listening.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def origin(request):
        started.set()
        await asyncio.Event().wait()

    set_origin(manager, origin)
    sid = await manager.get_or_create_stream("https://origin.test/movie.mp4")
    request = Request(player()[0].scope, receive)
    task = asyncio.create_task(api.get_direct_stream(request, sid, "player"))
    await asyncio.wait_for(started.wait(), 1)
    if not disabled:
        await asyncio.wait_for(listening.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    if disabled:
        assert not listening.is_set()
    else:
        await asyncio.wait_for(stopped.wait(), 1)
    assert not manager.clients and not manager.connection_cancel_events
