import asyncio
import unittest
from contextlib import aclosing
from unittest.mock import patch

import httpx

from stream_manager import StreamManager, settings


class LiveResolverFirstTest(unittest.IsolatedAsyncioTestCase):
    async def test_skip_two_unavailable_sources(self):
        await self.check_path("aRbRc", failures="ab")

    async def test_same_source_is_not_a_switch(self):
        await self.check_path("aRa", choices="a")

    async def test_no_backup_retries(self):
        await self.check_path("aRa", choices="")

    async def test_default_retries(self):
        await self.check_path("aa", enabled=False)

    async def test_no_resolver_retries(self):
        await self.check_path("aa", resolver=False)

    async def test_movie_retries(self):
        await self.check_path("aa", vod=True)

    async def test_other_status_retries(self):
        await self.check_path("aa", status=500)

    async def test_exhausted_resolver_keeps_both_retries(self):
        await self.check_path("aRaa", choices="", failures="aa")

    async def test_unavailable_resolver_keeps_retries(self):
        await self.check_path("aRa", choices="!")

    async def test_cancel_during_selection(self):
        await self.check_path("aR", cancel=True)

    async def check_path(
        self,
        expected,
        *,
        choices="bc",
        failures="a",
        enabled=True,
        resolver=True,
        vod=False,
        status=503,
        cancel=False,
    ):
        manager = StreamManager(enable_pooling=False)
        self.addAsyncCleanup(manager.http_client.aclose)
        await manager.live_stream_client.aclose()
        events = []
        path = "/movie/test.mp4" if vod else "/live.ts"
        urls = {key: f"http://{key}.test{path}" for key in "abc"}
        remaining = iter(choices)

        def provider(request):
            key = request.url.host[0]
            events.append(key)
            if events.count(key) <= failures.count(key):
                return httpx.Response(status)
            return httpx.Response(
                200,
                headers={"content-type": "video/mp4" if vod else "video/mp2t"},
                content=key.encode() * 32768,
            )

        async def resolve(client, url, *, json):
            events.append("R")
            if choices == "!":
                return httpx.Response(503)
            if cancel:
                raise asyncio.CancelledError
            return httpx.Response(
                200, json={"next_url": urls.get(next(remaining, None))}
            )

        manager.live_stream_client = httpx.AsyncClient(
            transport=httpx.MockTransport(provider)
        )
        self.addAsyncCleanup(manager.live_stream_client.aclose)
        await manager.http_client.aclose()
        manager.http_client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        self.addAsyncCleanup(manager.http_client.aclose)
        sid = await manager.get_or_create_stream(
            urls["a"],
            failover_resolver_url="http://editor.test/resolve" if resolver else None,
            metadata={"id": 42},
            use_sticky_session=True,
            strict_live_ts=False,
            single_recovery_per_exit=True,
            end_session_on_reconnect=False,
        )
        with (
            patch.object(settings, "LIVE_RESOLVER_FIRST_503", enabled),
            patch.object(settings, "STREAM_RETRY_ATTEMPTS", 2),
            patch.object(settings, "STREAM_RETRY_DELAY", 0.01),
            patch.object(httpx.AsyncClient, "post", resolve),
        ):
            if cancel:
                with self.assertRaises(asyncio.CancelledError):
                    await manager.stream_continuous_direct(sid, "one")
            else:
                response = await manager.stream_continuous_direct(sid, "one")
                async with aclosing(response.body_iterator) as chunks:
                    self.assertEqual(await anext(chunks), expected[-1].encode() * 32768)
        self.assertEqual("".join(events), expected)
