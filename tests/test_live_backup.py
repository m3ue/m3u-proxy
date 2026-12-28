import asyncio
import unittest
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx

import stream_manager as sm


class Body(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __aiter__(self):
        return self.chunks


class LiveBackupGenerator(unittest.IsolatedAsyncioTestCase):
    async def test_scope(self):
        manager = sm.StreamManager(enable_pooling=False)
        self.addAsyncCleanup(manager.http_client.aclose)
        self.addAsyncCleanup(manager.live_stream_client.aclose)
        now = datetime.now(timezone.utc)
        info = sm.StreamInfo(
            "input",
            "http://a.test/live.ts",
            now,
            now,
            normalization_parent_id="outer",
            strict_live_ts=True,
            single_recovery_per_exit=True,
            end_session_on_reconnect=False,
            is_live_continuous=True,
        )
        outer = sm.StreamInfo(
            "outer",
            info.original_url,
            now,
            now,
            normalization_input_id="input",
            metadata={"normalization_encoder": "cpu"},
        )
        manager.streams["outer"] = outer
        with patch.multiple(
            sm.settings, LIVE_SKIP_MP4_BACKUPS=True, STRICT_LIVE_TS=False
        ):
            self.assertFalse(manager._check_live_backup(info))
            info.current_url = "http://b.test/live.ts"
            info.failover_attempts = 1
            self.assertTrue(manager._check_live_backup(info))
            for field in (
                "is_vod",
                "is_hls",
                "strict_live_ts",
                "is_live_continuous",
                "single_recovery_per_exit",
                "end_session_on_reconnect",
            ):
                with patch.object(info, field, not getattr(info, field)):
                    self.assertFalse(manager._check_live_backup(info), field)
            outer.metadata["normalization_encoder"] = "qsv"
            self.assertFalse(manager._check_live_backup(info))

    async def test_skip_mp4_backup(self):
        for size in (0, 65536):
            for case in (
                "skip",
                "promoted",
                "breaker",
                "manual",
                "return_primary",
                "disabled",
                "mislabeled",
                "detached",
                "limit",
                "empty",
                "cancel",
                "generation",
            ):
                with self.subTest(case=case, size=size):
                    await self.exercise(case, size)

    async def exercise(self, case, size):
        manager = sm.StreamManager(enable_pooling=False)
        self.addAsyncCleanup(manager.http_client.aclose)
        await manager.live_stream_client.aclose()
        urls = [f"http://{host}.test/live.ts" for host in "abc"]
        attempts, reasons = [], []
        packet = b"\x47\x01\x10\x10" + bytes(184)
        ts = packet * 175
        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + bytes(33000)

        async def chunks(host):
            if (host == "b" and case != "mislabeled") or (
                case == "return_primary" and len(attempts) == 3
            ):
                yield mp4[:5]
                yield mp4[5:]
            else:
                yield ts

        def provider(request):
            host = request.url.host[0]
            if len(attempts) >= 4:
                raise AssertionError("unexpected reconnect loop")
            attempts.append(host)
            return httpx.Response(
                200,
                headers={
                    "content-type": "video/mp4"
                    if case == "mislabeled"
                    else "video/mp2t"
                },
                stream=Body(chunks(host)),
            )

        async def resolve(client, url, *, json):
            reasons.append(json["reason"])
            target = {urls[0]: urls[1], urls[1]: urls[2]}.get(json["current_url"])
            if len(reasons) == 2:
                if case == "cancel":
                    manager.connection_cancel_events[
                        manager._direct_broadcast_primary[sid]
                    ].set()
                elif case == "generation":
                    info.direct_generation += 1
                elif case == "manual":
                    info.current_url = urls[2]
                    info.failover_attempts += 1
                    info.failover_event.set()
                    target = urls[0]
                elif case == "return_primary":
                    target = urls[0]
                elif case == "empty":
                    target = None
            return httpx.Response(200, json={"next_url": target})

        manager.live_stream_client = httpx.AsyncClient(
            transport=httpx.MockTransport(provider)
        )
        self.addAsyncCleanup(manager.live_stream_client.aclose)
        sid = await manager.get_or_create_stream(
            urls[0],
            failover_resolver_url="http://editor.test/resolve",
            metadata={"id": 42},
            strict_live_ts=True,
            single_recovery_per_exit=True,
            end_session_on_reconnect=False,
        )
        info = manager.streams[sid]
        info.normalization_parent_id = "outer"
        info.is_live_continuous = True
        info.silent_close_retry_window = 0
        now = datetime.now(timezone.utc)
        manager.streams["outer"] = sm.StreamInfo(
            "outer",
            urls[0],
            now,
            now,
            normalization_input_id=None if case == "detached" else sid,
            metadata={"normalization_encoder": "vaapi"},
        )
        with (
            patch.object(sm.settings, "LIVE_SKIP_MP4_BACKUPS", case != "disabled"),
            patch.multiple(
                sm.settings,
                STRICT_LIVE_TS_PREBUFFER_SIZE=size,
                STRICT_LIVE_TS_OVERLAP_TRIM=False,
                STREAM_RETRY_ATTEMPTS=0,
                LIVE_SILENT_RECONNECT_MIN_CHUNKS=1,
                MAX_FAILOVER_ATTEMPTS=1 if case in ("limit", "breaker") else 2,
            ),
            patch.object(httpx.AsyncClient, "post", resolve),
        ):
            if case == "promoted":
                info.current_url = urls[1]
                info.failover_attempts = 1
                async with aclosing(
                    manager._promoted_primary_generate(
                        sid, "viewer", "second", asyncio.Event()
                    )
                ) as promoted:
                    with self.assertRaises(StopAsyncIteration):
                        await asyncio.wait_for(anext(promoted), 3)
                self.assertEqual(attempts, ["b"])
                return
            if case == "breaker":
                info.upstream_marked_bad_until = now + timedelta(minutes=1)
            response = await manager.stream_continuous_direct(sid, "viewer")
            async with aclosing(response.body_iterator) as body:
                if case == "breaker":
                    with self.assertRaises(StopAsyncIteration):
                        await asyncio.wait_for(anext(body), 3)
                    self.assertEqual(attempts, ["b"])
                    self.assertEqual(reasons, ["circuit_breaker_bad_upstream"])
                    return
                self.assertEqual(await anext(body), ts[:32768])
                self.assertEqual(await anext(body), ts[32768:])
                if case in ("limit", "cancel", "generation", "empty"):
                    with self.assertRaises(StopAsyncIteration):
                        await asyncio.wait_for(anext(body), 3)
                    self.assertEqual(attempts, ["a", "b"])
                    self.assertEqual(len(reasons), 1 if case == "limit" else 2)
                    self.assertEqual(info.current_url, urls[1])
                    self.assertEqual(info.current_failover_index, 0)
                    return
                backup = await asyncio.wait_for(anext(body), 3)
                if case == "return_primary":
                    self.assertEqual(attempts, ["a", "b", "a"])
                    self.assertEqual(backup, mp4[:32768])
                    return
                if case == "manual":
                    self.assertEqual(info.current_failover_index, 0)
                elif case != "skip":
                    self.assertEqual(attempts, ["a", "b"])
                    self.assertEqual(len(reasons), 1)
                    self.assertEqual(
                        backup, (ts if case == "mislabeled" else mp4)[:32768]
                    )
                    return
                self.assertEqual(reasons[-1], "live_mp4_backup")
                self.assertEqual(attempts, ["a", "b", "c"])
                self.assertEqual(backup, ts[:32768])
                self.assertEqual(len(reasons), 2)
