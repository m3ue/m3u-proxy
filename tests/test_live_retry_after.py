import unittest
from contextlib import aclosing
from unittest.mock import patch

import httpx

from stream_manager import StreamManager, _retry_after_exceeds, settings


class LiveRetryAfterTest(unittest.IsolatedAsyncioTestCase):
    def test_only_advance_if_retry_would_be_early(self):
        def exceeds(code, value):
            response = httpx.Response(code, headers={"Retry-After": value})
            return _retry_after_exceeds(response, 2)

        self.assertFalse(exceeds(429, "2"))
        self.assertFalse(exceeds(503, "1"))
        self.assertFalse(exceeds(500, "10"))
        self.assertTrue(exceeds(503, "0003"))
        self.assertTrue(exceeds(429, "9" * 5000))

    async def test_rate_limit_advances(self):
        await self.check_attempts(429, "10", ["a", "b"])

    async def test_unavailable_advances(self):
        await self.check_attempts(503, "10", ["a", "b"])

    async def test_future_date_advances(self):
        await self.check_attempts(503, "Wed, 21 Oct 2099 07:28:00 GMT", ["a", "b"])

    async def test_transient_retries(self):
        for header in (None, "0", "invalid", "Wed, 21 Oct 2015 07:28:00 GMT"):
            with self.subTest(header=header):
                await self.check_attempts(503, header, ["a", "a", "a", "b"])

    async def check_attempts(self, status, header, expected):
        manager = StreamManager(enable_pooling=False)
        self.addAsyncCleanup(manager.http_client.aclose)
        await manager.live_stream_client.aclose()
        attempts = []
        reports = []
        urls = [f"http://{host}.test/live.ts" for host in "ab"]

        def provider(request):
            attempts.append(request.url.host[0])
            if str(request.url) == urls[0]:
                headers = {} if header is None else {"Retry-After": header}
                return httpx.Response(status, headers=headers)
            return httpx.Response(
                200, headers={"content-type": "video/mp2t"}, content=b"B" * 32768
            )

        async def resolve(client, url, *, json):
            reports.append((json["current_url"], json["status_code"]))
            return httpx.Response(200, json={"next_url": urls[1]})

        manager.live_stream_client = httpx.AsyncClient(
            transport=httpx.MockTransport(provider)
        )
        self.addAsyncCleanup(manager.live_stream_client.aclose)
        sid = await manager.get_or_create_stream(
            urls[0],
            failover_resolver_url="http://editor.test/resolve",
            metadata={"id": 42},
            use_sticky_session=True,
            strict_live_ts=False,
            single_recovery_per_exit=True,
            end_session_on_reconnect=False,
        )
        with (
            patch.object(settings, "STREAM_RETRY_ATTEMPTS", 2),
            patch.object(settings, "STREAM_RETRY_DELAY", 0.01),
            patch.object(httpx.AsyncClient, "post", resolve),
        ):
            response = await manager.stream_continuous_direct(sid, "one")
            async with aclosing(response.body_iterator) as chunks:
                self.assertEqual(await anext(chunks), b"B" * 32768)
        self.assertEqual(reports, [(urls[0], status)])
        self.assertEqual(attempts, expected)
