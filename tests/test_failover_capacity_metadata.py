"""
A failover switch moves the stream's capacity metadata to the source it now uses (#1896).

The editor's resolver answers with the next URL and the metadata its capacity checks count by
(playlist_uuid, source_playlist_uuid, provider_profile_id). The proxy merges it once the
switch takes effect, keeps the stream's identity keys so viewers keep sharing it, and leaves
the metadata alone when the switch fails or the resolver sends none (an older editor).
"""

import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from stream_manager import StreamManager  # noqa: E402

RESOLVER = "http://editor.test/api/m3u-proxy/failover-resolver"


@pytest_asyncio.fixture
async def manager():
    manager = StreamManager()
    yield manager
    manager._running = False


async def stream_on_a(manager: StreamManager) -> str:
    return await manager.get_or_create_stream(
        "http://a.test/hd.ts",
        failover_resolver_url=RESOLVER,
        metadata={
            "id": 42,
            "type": "channel",
            "playlist_uuid": "account-a",
            "source_playlist_uuid": "account-a",
            "original_playlist_uuid": "account-a",
            "original_channel_id": 42,
            "provider_profile_id": 7,
        },
    )


def resolver_answering(answer: dict):
    """Patch the resolver call to answer with `answer`."""
    response = MagicMock()
    response.is_success = True
    response.json.return_value = answer
    client = AsyncMock()
    client.post.return_value = response
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False
    return patch("stream_manager.httpx.AsyncClient", return_value=client)


@pytest.mark.asyncio
async def test_a_switch_moves_the_capacity_metadata(manager):
    stream_id = await stream_on_a(manager)
    answer = {
        "next_url": "http://b.test/hd.ts",
        "metadata": {
            "playlist_uuid": "account-b",
            "source_playlist_uuid": "account-b",
            "provider_profile_id": None,
            # Not the resolver's to change
            "id": 99,
            "original_playlist_uuid": "account-b",
        },
    }
    with resolver_answering(answer):
        assert await manager._update_failover_url(stream_id, reason="test")

    info = manager.streams[stream_id]
    assert info.current_url == "http://b.test/hd.ts"
    assert info.metadata["playlist_uuid"] == "account-b"
    assert info.metadata["source_playlist_uuid"] == "account-b"
    assert "provider_profile_id" not in info.metadata
    # The identity stays, so viewers share the stream and the next lookup walks the same list
    assert info.metadata["id"] == 42
    assert info.metadata["original_playlist_uuid"] == "account-a"
    assert info.metadata["original_channel_id"] == 42
    assert info.pending_failover_metadata is None


@pytest.mark.asyncio
async def test_an_older_editor_leaves_the_metadata(manager):
    stream_id = await stream_on_a(manager)
    with resolver_answering({"next_url": "http://b.test/hd.ts"}):
        assert await manager._update_failover_url(stream_id, reason="test")

    info = manager.streams[stream_id]
    assert info.current_url == "http://b.test/hd.ts"
    assert info.metadata["playlist_uuid"] == "account-a"
    assert info.metadata["provider_profile_id"] == 7


@pytest.mark.asyncio
async def test_no_failover_leaves_the_metadata(manager):
    stream_id = await stream_on_a(manager)
    with resolver_answering({"next_url": None}):
        assert not await manager._update_failover_url(stream_id, reason="test")

    assert manager.streams[stream_id].metadata["playlist_uuid"] == "account-a"


@pytest.mark.asyncio
async def test_a_failed_seamless_switch_leaves_the_metadata(manager):
    stream_id = await stream_on_a(manager)
    info = manager.streams[stream_id]
    info.max_retries = 0  # one attempt, no recursion

    answer = {
        "next_url": "http://b.test/hd.ts",
        "metadata": {"playlist_uuid": "account-b", "provider_profile_id": None},
    }
    failing = MagicMock()
    failing.__aenter__ = AsyncMock(side_effect=httpx.ConnectError("refused"))
    with (
        resolver_answering(answer),
        patch.object(manager.live_stream_client, "stream", return_value=failing),
        patch.object(manager.http_client, "stream", return_value=failing),
    ):
        assert await manager._seamless_failover(stream_id, Exception("ended")) is None

    assert info.metadata["playlist_uuid"] == "account-a"
    assert info.metadata["provider_profile_id"] == 7
    assert info.pending_failover_metadata is None


@pytest.mark.asyncio
async def test_a_seamless_switch_moves_the_capacity_metadata(manager):
    stream_id = await stream_on_a(manager)
    info = manager.streams[stream_id]

    answer = {
        "next_url": "http://b.test/hd.ts",
        "metadata": {"playlist_uuid": "account-b", "provider_profile_id": None},
    }
    opened = MagicMock()
    opened.raise_for_status = MagicMock()
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=opened)
    with (
        resolver_answering(answer),
        patch.object(manager.live_stream_client, "stream", return_value=context),
        patch.object(manager.http_client, "stream", return_value=context),
    ):
        assert await manager._seamless_failover(stream_id, Exception("ended")) is opened

    assert info.metadata["playlist_uuid"] == "account-b"
    assert "provider_profile_id" not in info.metadata
    assert info.metadata["original_playlist_uuid"] == "account-a"
