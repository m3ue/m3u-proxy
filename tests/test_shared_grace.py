"""Run scheduled cleanup timers in a controlled order without wall-clock sleeps."""

from unittest.mock import AsyncMock

import pytest

import pooled_stream_manager as pool


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["reconnect", "replacement", "active", "expired"])
async def test_last_disconnect_owns_grace(monkeypatch, case):
    manager = pool.PooledStreamManager(enable_sharing=False)
    timers = []
    sleep = AsyncMock()
    monkeypatch.setattr(pool.settings, "SHARED_STREAM_GRACE", 3)

    def producer():
        proc = pool.SharedTranscodingProcess("live", "http://example.test", "copy", [])
        proc.cleanup = AsyncMock()
        manager.shared_processes["key"] = proc
        return proc

    async def connect(proc, client):
        await proc.add_client(client)
        manager.client_streams[client] = "key"

    async def disconnect(client):
        with monkeypatch.context() as patch:
            patch.setattr(pool.asyncio, "create_task", timers.append)
            await manager.remove_client_from_stream(client)

    async def expire():
        with monkeypatch.context() as patch:
            patch.setattr(pool.asyncio, "sleep", sleep)
            await timers.pop(0)
        sleep.assert_awaited_with(3)

    first = producer()
    try:
        await connect(first, "one")
        await disconnect("one")
        if case == "expired":
            await expire()
            first.cleanup.assert_awaited_once()
            assert not manager.shared_processes
            return

        current = producer() if case == "replacement" else first
        await connect(current, "two")
        if case != "active":
            await disconnect("two")
        await expire()
        assert manager.shared_processes.get("key") is current
        current.cleanup.assert_not_awaited()
        if case == "active":
            await disconnect("two")
        await expire()
        current.cleanup.assert_awaited_once()
        assert not manager.shared_processes and not manager.client_streams
    finally:
        for timer in timers:
            timer.close()
