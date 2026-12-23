import asyncio
import unittest
from contextlib import aclosing
from unittest.mock import patch

import httpx

from stream_manager import StreamManager, settings


class StickyLiveFailoverTest(unittest.IsolatedAsyncioTestCase):
    async def test_resolver_selection_is_not_a_stale_redirect(self):
        await self._check_attempts(["a", "b", "c"])

    async def test_stale_backend_retries_selected_entry_before_advancing(self):
        await self._check_attempts(["d", "b", "c"], stale_backend=True)

    async def test_resolver_can_explicitly_reselect_recovered_primary(self):
        await self._check_attempts(["a", "b", "a"], next_host="a")

    async def test_no_implicit_primary_retry_after_resolver_stops(self):
        for status in (200, 403, 429, 503):
            with self.subTest(status=status):
                await self._check_attempts(["a", "b"], next_host=None, status=status)

    async def _check_attempts(
        self, hosts, stale_backend=False, next_host="c", status=200
    ):
        manager = StreamManager(enable_pooling=False)
        self.addAsyncCleanup(manager.http_client.aclose)
        await manager.live_stream_client.aclose()
        urls = [f"http://{host}.test/live.ts" for host in "abc"]
        attempts = []
        calls = []

        def provider(request):
            attempts.append(str(request.url))
            if len(attempts) < 3:
                return httpx.Response(503)
            return httpx.Response(
                200,
                headers={"content-type": "video/mp2t"},
                content=request.url.host[0].upper().encode() * 32768,
            )

        async def resolve(client, url, *, json):
            metadata = json["metadata"]
            calls.append(
                (
                    json["current_url"],
                    json["current_failover_index"],
                    metadata["source_playlist_uuid"],
                    metadata["id"],
                )
            )
            if len(calls) == 2 and status != 200:
                return httpx.Response(status)
            next_url = f"http://{next_host}.test/live.ts" if next_host else None
            return httpx.Response(
                200,
                json={
                    "next_url": urls[1] if len(calls) == 1 else next_url,
                    "metadata": {"source_playlist_uuid": f"source-{len(calls)}"},
                },
            )

        manager.live_stream_client = httpx.AsyncClient(
            transport=httpx.MockTransport(provider)
        )
        self.addAsyncCleanup(manager.live_stream_client.aclose)
        sid = await manager.get_or_create_stream(
            urls[0],
            failover_resolver_url="http://editor.test/resolve",
            metadata={"id": 42, "source_playlist_uuid": "source-0"},
            use_sticky_session=True,
            strict_live_ts=False,
            single_recovery_per_exit=True,
            end_session_on_reconnect=False,
        )
        with (
            patch.object(settings, "STREAM_RETRY_ATTEMPTS", 0),
            patch.object(httpx.AsyncClient, "post", resolve),
        ):
            if stale_backend:
                self.assertTrue(await manager._update_failover_url(sid))
                manager.streams[sid].current_url = "http://d.test/live.ts"
            response = await asyncio.wait_for(
                manager.stream_continuous_direct(sid, "one"), 5
            )
            async with aclosing(response.body_iterator) as chunks:
                if next_host is None:
                    with self.assertRaises(StopAsyncIteration):
                        await anext(chunks)
                else:
                    self.assertEqual(
                        await anext(chunks), next_host.upper().encode() * 32768
                    )
        self.assertEqual(attempts, [f"http://{host}.test/live.ts" for host in hosts])
        self.assertEqual(
            calls, [(urls[0], -1, "source-0", 42), (urls[1], 0, "source-1", 42)]
        )
