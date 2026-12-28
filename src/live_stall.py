"""Bounded, non-destructive resolver probe for a stalled live primary."""

import asyncio


async def probe_primary(read, stop, lock, signal, resolve, delay, budget):
    """Borrow the pending read. Only the caller may commit a selection."""

    def ended():
        return read.done() or stop.is_set() or signal.is_set()

    if ended():
        return None

    acquired = False
    loop = asyncio.get_running_loop()

    async def lookup():
        nonlocal acquired
        await lock.acquire()
        acquired = True
        if ended() or loop.time() >= deadline:
            return None
        return await resolve()

    def finished(task):
        if acquired:
            lock.release()
        if not task.cancelled():
            task.exception()

    watchers = {asyncio.create_task(event.wait()) for event in (stop, signal)}
    try:
        watch = watchers | {read}
        await asyncio.wait(watch, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
        if ended():
            return None
        if lock.locked():
            # A manual selector is already resolving this source.
            await asyncio.wait(
                watch, timeout=budget, return_when=asyncio.FIRST_COMPLETED
            )
            return None
        deadline = loop.time() + budget
        task = asyncio.create_task(lookup())
        try:
            await asyncio.wait(
                watch | {task}, timeout=budget, return_when=asyncio.FIRST_COMPLETED
            )
            if ended() or not task.done() or loop.time() >= deadline:
                return None
            return task.result()
        finally:
            # Never delay media for callback cleanup. Keep selection serialized
            # until cleanup finishes, even when cancellation is not immediate.
            if task.done():
                finished(task)
            else:
                task.cancel()
                task.add_done_callback(finished)
    finally:
        for watcher in watchers:
            watcher.cancel()
