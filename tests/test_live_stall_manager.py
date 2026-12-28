"""Exercise the live manager with only the HTTP boundary and event sink mocked."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

import stream_manager as sm
from live_stall import probe_primary

A = "http://a.test/hd.ts"
B = "http://b.test/hd.ts"


@pytest.fixture
def pair(monkeypatch):
    monkeypatch.setattr(sm.settings, "LIVE_PRIMARY_STALL_PROBE", True)
    monkeypatch.setattr(
        sm, "probe_primary", lambda *args: probe_primary(*args[:5], 0, 1)
    )
    manager = object.__new__(sm.StreamManager)
    manager._emit_event = AsyncMock()
    now = datetime.now(timezone.utc)
    info = sm.StreamInfo(
        "in",
        A,
        now,
        now,
        current_url=A,
        normalization_parent_id="out",
        is_live_continuous=True,
        strict_live_ts=True,
        single_recovery_per_exit=True,
        end_session_on_reconnect=False,
        failover_resolver_url="http://editor.test/resolve",
        metadata={"source_playlist_uuid": "first"},
    )
    parent = sm.StreamInfo(
        "out",
        A,
        now,
        now,
        normalization_input_id="in",
        metadata={"normalization_encoder": "vaapi"},
    )
    manager.streams = {"in": info, "out": parent}
    return manager, info, parent


def test_scope(pair, monkeypatch):
    manager, info, parent = pair
    assert manager._probe_parent(info) is parent
    for obj, key, value in [
        (sm.settings, "LIVE_PRIMARY_STALL_PROBE", False),
        (info, "is_vod", True),
        (info, "current_failover_index", 0),
        (info, "failover_attempts", 1),
        (info, "failover_resolver_url", None),
        (parent, "normalization_input_id", "other"),
    ]:
        with monkeypatch.context() as change:
            change.setattr(obj, key, value)
            assert manager._probe_parent(info) is None
    for encoder in ("cpu", "qsv"):
        parent.metadata["normalization_encoder"] = encoder
        assert manager._probe_parent(info) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "winner", ["media", "lost_owner", "manual_first", "probe_first"]
)
async def test_single_selection(pair, monkeypatch, winner):
    manager, info, parent = pair
    read = asyncio.get_running_loop().create_future()
    entered, release = asyncio.Event(), asyncio.Event()
    reasons = []

    async def post(client, url, *, json):
        reasons.append(json["reason"])
        entered.set()
        await release.wait()
        if winner == "media":
            read.set_result(b"resumed")
        if winner == "lost_owner":
            parent.normalization_input_id = None
        return httpx.Response(
            200, json={"next_url": B, "metadata": {"source_playlist_uuid": "second"}}
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    async def probe():
        return await manager._probe_live_primary(
            info, read, asyncio.Event(), lambda: parent.normalization_input_id == "in"
        )

    async def manual():
        return await manager._try_update_failover_url("in", "manual")

    first = asyncio.create_task(manual() if winner == "manual_first" else probe())
    await asyncio.wait_for(entered.wait(), 2)
    if winner in ("manual_first", "probe_first"):
        second = asyncio.create_task(probe() if winner == "manual_first" else manual())
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.wait_for(asyncio.gather(first, second), 2) == [True, True]
        if info.stall_notification is not None:
            await info.stall_notification
        assert reasons == ["manual" if winner == "manual_first" else "primary_stall"]
        assert (
            info.current_url,
            info.current_failover_index,
            info.failover_attempts,
        ) == (B, 0, 1)
        assert info.metadata["source_playlist_uuid"] == "second"
        manager._emit_event.assert_awaited_once()
    else:
        release.set()
        if winner == "lost_owner":
            with pytest.raises(sm._DirectGenerationEnded):
                await first
        else:
            assert not await first
            assert read.result() == b"resumed"
        assert (
            info.current_url,
            info.current_failover_index,
            info.failover_attempts,
        ) == (A, -1, 0)
        assert info.metadata["source_playlist_uuid"] == "first"
        manager._emit_event.assert_not_awaited()
    assert info.pending_failover_metadata is None
    assert not info.direct_recovery_lock.locked()
    assert not read.cancelled()
