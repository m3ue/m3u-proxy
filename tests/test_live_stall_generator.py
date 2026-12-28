"""Exercise primary recovery across real generator connection boundaries."""

import asyncio
import unittest
from contextlib import aclosing
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

import stream_manager as sm
from live_stall import probe_primary


class Body(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __aiter__(self):
        return self.chunks


class LiveStallGenerator(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, case):
        manager = sm.StreamManager(enable_pooling=False)
        self.addAsyncCleanup(manager.http_client.aclose)
        await manager.live_stream_client.aclose()
        urls = [f"http://{host}.test/live.ts" for host in "abc"]
        attempts, reasons, released = [], [], []
        missed = asyncio.Event()
        ended = asyncio.Event()
        manual = []
        expired = asyncio.Event()
        cancelled = asyncio.Event()
        sleep, wait_for = asyncio.sleep, asyncio.wait_for

        async def timed(aw, timeout):
            if (
                case == "deadline"
                and getattr(aw, "__name__", None) == "next_live_chunk"
                and attempts == ["a"]
            ):
                timeout = 0.6
            return await wait_for(aw, timeout)

        async def tick(delay, *args, **kwargs):
            # Hold the post-commit yield until the real outer wait_for cancels it.
            if (
                case == "deadline"
                and not delay
                and info.stall_switch_pending
                and not ended.is_set()
            ):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            return await sleep(delay, *args, **kwargs)

        async def chunks(host):
            if host == "a":
                if len(attempts) > 1:
                    await asyncio.sleep(0.1)
                    yield b"R" * 32768
                    return
                yield b"A" * 32768
                if case in ("resume", "tight", "guarded", "guarded_outer"):
                    await sleep(4 if case == "resume" else 0.1)
                    yield b"R" * 32768
                    return
                if case == "retry":
                    raise httpx.ReadTimeout("primary timeout")
                if case != "fresh":
                    try:
                        await asyncio.Event().wait()
                    finally:
                        ended.set()
                return
            if host == "b":
                released.append(ended.is_set())
                if case in ("deadline", "eof"):
                    return
                if case == "timeout":
                    raise httpx.ReadTimeout("reserve timeout")
            yield host.upper().encode() * 32768

        def provider(request):
            host = request.url.host[0]
            if len(attempts) >= 4:
                raise AssertionError("unexpected reconnect loop")
            attempts.append(host)
            return httpx.Response(
                200, headers={"content-type": "video/mp2t"}, stream=Body(chunks(host))
            )

        async def resolve(client, url, *, json):
            reasons.append(json["reason"])
            if case == "deadline" and len(reasons) == 1:
                try:
                    await asyncio.Event().wait()
                finally:
                    expired.set()
            target = urls[1] if json["current_url"] == urls[0] else urls[2]
            if case == "window" and len(reasons) == 1:
                target = None
            return httpx.Response(200, json={"next_url": target})

        async def probe(*args):
            if case == "resume":
                return await probe_primary(*args)
            if case == "tight":
                reasons.append("unexpected_probe")
                return None
            result = await probe_primary(
                *args[:5], 0.02, 0.04 if case == "deadline" else 1
            )
            if result is None:
                missed.set()
            return result

        async def emit(*args, **kwargs):
            if case == "after" and info.stall_switch_pending and not manual:
                manual.append(await manager._try_update_failover_url(sid, "manual"))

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
        info.silent_close_retry_window = 60
        now = datetime.now(timezone.utc)
        manager.streams["outer"] = sm.StreamInfo(
            "outer",
            urls[0],
            now,
            now,
            normalization_input_id=sid,
            metadata={"normalization_encoder": "vaapi"},
        )
        if case == "guarded":
            info.private_origins = []
        if case == "guarded_outer":
            manager.streams["outer"].private_origins = ["http://editor.test"]
        with (
            patch.multiple(
                sm.settings,
                LIVE_PRIMARY_STALL_PROBE=True,
                STRICT_LIVE_TS_PREBUFFER_SIZE=0,
                STRICT_LIVE_TS_OVERLAP_TRIM=False,
                STREAM_RETRY_ATTEMPTS=int(case == "retry"),
                STREAM_RETRY_DELAY=0.01,
                LIVE_CHUNK_TIMEOUT_SECONDS=6.5 if case == "tight" else 10,
                LIVE_SILENT_RECONNECT_MIN_CHUNKS=1,
            ),
            patch.object(httpx.AsyncClient, "post", resolve),
            patch.object(sm, "probe_primary", probe),
            patch.object(asyncio, "sleep", tick),
            patch.object(asyncio, "wait_for", timed),
            patch.object(manager, "_emit_event", emit),
        ):
            response = await manager.stream_continuous_direct(sid, "viewer")
            async with aclosing(response.body_iterator) as body:
                self.assertEqual(await anext(body), b"A" * 32768)
                if case == "between":
                    self.assertTrue(
                        await manager._try_update_failover_url(sid, "manual")
                    )
                next_chunk = asyncio.create_task(anext(body))
                try:
                    if case in ("window", "deadline"):
                        await missed.wait()
                        if case == "deadline":
                            await expired.wait()
                        self.assertTrue(
                            await manager._try_update_failover_url(sid, "manual")
                        )
                    expected = {
                        "resume": b"R",
                        "guarded": b"R",
                        "guarded_outer": b"R",
                        "tight": b"R",
                        "retry": b"R",
                        "fresh": b"R",
                        "timeout": b"C",
                        "eof": b"C",
                        "deadline": b"C",
                    }.get(case, b"B")
                    self.assertEqual(await next_chunk, expected * 32768)
                finally:
                    next_chunk.cancel()
                    await asyncio.gather(next_chunk, return_exceptions=True)
        if case in ("resume", "tight", "guarded", "guarded_outer"):
            self.assertEqual(attempts, ["a"])
            self.assertEqual(reasons, [])
            return
        if case in ("fresh", "retry"):
            self.assertEqual(attempts, ["a", "a"])
            self.assertEqual(reasons, [])
            return
        self.assertEqual(
            attempts, list("abc" if case in ("eof", "timeout", "deadline") else "ab")
        )
        if case == "between":
            self.assertEqual(reasons, ["manual"])
            return
        self.assertEqual(reasons.count("primary_stall"), 1)
        if case == "after":
            self.assertEqual(manual, [True])
            self.assertEqual(len(reasons), 1)
        if case == "window":
            self.assertEqual(reasons, ["primary_stall", "manual"])
        if case == "deadline":
            self.assertTrue(cancelled.is_set())
            self.assertEqual(
                reasons, ["primary_stall", "manual", "live_stream_silent_close"]
            )
        self.assertEqual(released, [True])

    async def test_primary_resumes_after_four_seconds(self):
        await asyncio.wait_for(self.exercise("resume"), 8)

    async def test_no_room_for_lookup(self):
        await asyncio.wait_for(self.exercise("tight"), 4)

    async def test_guarded_input_keeps_primary(self):
        await asyncio.wait_for(self.exercise("guarded"), 4)

    async def test_guarded_output_keeps_primary(self):
        await asyncio.wait_for(self.exercise("guarded_outer"), 4)

    async def test_eof(self):
        await asyncio.wait_for(self.exercise("eof"), 4)

    async def test_timeout(self):
        await asyncio.wait_for(self.exercise("timeout"), 4)

    async def test_fresh(self):
        await asyncio.wait_for(self.exercise("fresh"), 4)

    async def test_after(self):
        await asyncio.wait_for(self.exercise("after"), 4)

    async def test_window(self):
        await asyncio.wait_for(self.exercise("window"), 4)

    async def test_manual_commit_at_chunk_deadline(self):
        await asyncio.wait_for(self.exercise("deadline"), 4)

    async def test_between_reads(self):
        await asyncio.wait_for(self.exercise("between"), 4)

    async def test_retry_first_read(self):
        await asyncio.wait_for(self.exercise("retry"), 4)
