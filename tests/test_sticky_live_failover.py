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


class StickyLiveHlsFailoverTest(unittest.IsolatedAsyncioTestCase):
    """The playlist fetch shares the sticky recovery: a resolver-selected B that
    fails reports B to the resolver (not null) and advances to C, never back to A."""

    async def test_failed_resolver_selection_advances_from_itself(self):
        attempts, calls = await self._fetch(redirect=False)
        self.assertEqual(attempts, ["b", "c"])
        self.assertEqual(calls, [self.url("a"), self.url("b")])

    async def test_failed_redirect_target_reverts_to_resolver_selection(self):
        attempts, calls = await self._fetch(redirect=True)
        self.assertEqual(attempts, ["b", "d", "d", "c"])
        self.assertEqual(calls, [self.url("a"), self.url("b")])

    @staticmethod
    def url(host):
        return f"http://{host}.test/live.m3u8"

    async def _fetch(self, redirect):
        manager = StreamManager(enable_pooling=False)
        self.addAsyncCleanup(manager.live_stream_client.aclose)
        await manager.http_client.aclose()
        attempts = []
        calls = []
        playlist = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg.ts\n"

        def provider(request):
            host = request.url.host[0]
            attempts.append(host)
            if host == "b" and redirect:
                return httpx.Response(302, headers={"location": self.url("d")})
            if host == "c" or (host == "d" and attempts.count("d") == 1):
                return httpx.Response(200, text=playlist)
            return httpx.Response(503)

        async def resolve(client, url, *, json):
            calls.append(json["current_url"])
            return httpx.Response(
                200, json={"next_url": self.url("bc"[len(calls) - 1])}
            )

        manager.http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(provider), follow_redirects=True
        )
        self.addAsyncCleanup(manager.http_client.aclose)
        sid = await manager.get_or_create_stream(
            self.url("a"),
            failover_resolver_url="http://editor.test/resolve",
            metadata={"id": 42},
            use_sticky_session=True,
        )
        with patch.object(httpx.AsyncClient, "post", resolve):
            self.assertTrue(await manager._update_failover_url(sid))
            if redirect:
                content = await manager.get_playlist_content(
                    sid, "one", "http://proxy.test/hls"
                )
                self.assertIsNotNone(content)
                self.assertEqual(manager.streams[sid].current_url, self.url("d"))
            content = await manager.get_playlist_content(
                sid, "one", "http://proxy.test/hls"
            )
        self.assertIsNotNone(content)
        self.assertEqual(manager.streams[sid].current_url, self.url("c"))
        return attempts, calls
