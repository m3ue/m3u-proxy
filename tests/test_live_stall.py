"""The primary stall probe borrows the read; it must never cancel it."""

import asyncio
import unittest

from src.live_stall import probe_primary


class TestPrimaryProbe(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.read = asyncio.get_running_loop().create_future()
        self.stop = asyncio.Event()
        self.started = asyncio.Event()
        self.lock = asyncio.Lock()
        self.signal = asyncio.Event()
        self.calls = 0

    async def resolve(self):
        self.calls += 1
        self.started.set()
        return "reserve"

    async def probe(self, resolve, delay=0, budget=1):
        return await probe_primary(
            self.read, self.stop, self.lock, self.signal, resolve, delay, budget
        )

    async def test_data_wins_same_turn(self):
        async def resume():
            self.read.set_result(b"media")
            return await self.resolve()

        self.assertIsNone(await self.probe(resume))
        self.assertEqual(await self.read, b"media")

    async def test_already_readable_no_callback(self):
        self.read.set_result(b"media")
        self.assertIsNone(await self.probe(self.resolve))
        self.assertEqual(self.calls, 0)

    async def test_candidate_does_not_consume_read(self):
        self.assertEqual(await self.probe(self.resolve), "reserve")
        self.assertFalse(self.read.done())

    async def test_manual_selection_owns_lock(self):
        async with self.lock:
            self.signal.set()
            self.assertIsNone(await self.probe(self.resolve))
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.read.done())

    async def test_stop_wakes_delay(self):
        task = asyncio.create_task(self.probe(self.resolve, delay=60))
        await asyncio.sleep(0)
        self.stop.set()
        self.assertIsNone(await asyncio.wait_for(task, 1))
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.read.done())

    async def test_stop_does_not_wait_for_resolver_cleanup(self):
        release = asyncio.Event()

        async def slow():
            self.started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return "stale"

        task = asyncio.create_task(self.probe(slow, budget=60))
        try:
            await asyncio.wait_for(self.started.wait(), 1)
            self.stop.set()
            self.assertIsNone(await asyncio.wait_for(task, 1))
            self.assertFalse(self.read.done())
            self.assertTrue(self.lock.locked())
        finally:
            release.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        self.assertFalse(self.lock.locked())

    async def test_cancel_caller_keeps_read(self):
        async def slow():
            self.started.set()
            await self.stop.wait()

        task = asyncio.create_task(self.probe(slow))
        await asyncio.wait_for(self.started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        self.assertFalse(self.lock.locked())
        self.assertFalse(self.read.done())

    async def test_busy_selector_does_not_spend_second_attempt(self):
        async with self.lock:
            task = asyncio.create_task(self.probe(self.resolve))
            await asyncio.sleep(0.01)
        self.assertIsNone(await task)
        self.assertEqual(self.calls, 0)

    async def test_timeout_keeps_read(self):
        self.assertIsNone(await self.probe(self.stop.wait, budget=0.01))
        self.assertFalse(self.read.done())
