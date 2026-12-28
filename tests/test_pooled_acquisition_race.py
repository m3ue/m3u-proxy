"""Concurrent acquisition of pooled (transcoded) streams, issue #77.

Starts are stubbed with a real child process (`sleep`) instead of FFmpeg, so
these check real PIDs and teardown without needing FFmpeg or a provider.
"""

import asyncio
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pooled_stream_manager as psm  # noqa: E402

URL = "http://example.test/live.ts"
ARGS = ["-c:v", "libx264", "-f", "mpegts"]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def starts(monkeypatch):
    """Stub start_process: spawn a real child after a delay, record each start."""
    record = {"pids": [], "gate": None, "in_flight": 0, "max_in_flight": 0}

    async def fake_start(self):
        record["in_flight"] += 1
        record["max_in_flight"] = max(record["max_in_flight"], record["in_flight"])
        try:
            self.process = await asyncio.create_subprocess_exec("sleep", "30")
            record["pids"].append(self.process.pid)
            if record["gate"] is not None:
                await record["gate"].wait()
            else:
                await asyncio.sleep(0.05)
            self.status = "running"
            return True
        finally:
            record["in_flight"] -= 1

    monkeypatch.setattr(psm.SharedTranscodingProcess, "start_process", fake_start)
    yield record
    for pid in record["pids"]:
        if _alive(pid):
            os.kill(pid, 9)


async def _acquire(manager, client_id, url=URL):
    return await manager.get_or_create_shared_stream(
        url=url, profile="custom", ffmpeg_args=ARGS, client_id=client_id
    )


@pytest.mark.asyncio
async def test_concurrent_equal_key_callers_share_one_producer(starts):
    manager = psm.PooledStreamManager(enable_sharing=False)

    results = await asyncio.gather(*(_acquire(manager, f"c{i}") for i in range(3)))

    assert len(starts["pids"]) == 1
    keys = {key for key, _ in results}
    processes = {id(process) for _, process in results}
    assert len(keys) == 1 and len(processes) == 1
    (key,) = keys
    assert set(manager.shared_processes[key].clients) == {"c0", "c1", "c2"}
    assert not manager._acquisition_locks

    await manager.stop()
    await asyncio.sleep(0.05)
    assert not any(_alive(pid) for pid in starts["pids"])


@pytest.mark.asyncio
async def test_different_keys_still_start_concurrently(starts):
    manager = psm.PooledStreamManager(enable_sharing=False)
    starts["gate"] = asyncio.Event()

    tasks = [
        asyncio.create_task(_acquire(manager, "a", "http://example.test/a.ts")),
        asyncio.create_task(_acquire(manager, "b", "http://example.test/b.ts")),
    ]
    for _ in range(50):
        if starts["in_flight"] == 2:
            break
        await asyncio.sleep(0.01)
    assert starts["max_in_flight"] == 2

    starts["gate"].set()
    await asyncio.gather(*tasks)
    assert len(manager.shared_processes) == 2
    await manager.stop()


@pytest.mark.asyncio
async def test_cancelled_acquisition_leaves_no_child(starts):
    manager = psm.PooledStreamManager(enable_sharing=False)
    starts["gate"] = asyncio.Event()

    task = asyncio.create_task(_acquire(manager, "viewer"))
    for _ in range(50):
        if starts["pids"]:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)

    assert not manager.shared_processes
    assert not manager._acquisition_locks
    assert not _alive(starts["pids"][0])


@pytest.mark.asyncio
async def test_failed_start_leaves_no_child(monkeypatch):
    pids = []

    async def failing_start(self):
        self.process = await asyncio.create_subprocess_exec("sleep", "30")
        pids.append(self.process.pid)
        self.status = "failed"
        return False

    monkeypatch.setattr(psm.SharedTranscodingProcess, "start_process", failing_start)
    manager = psm.PooledStreamManager(enable_sharing=False)

    with pytest.raises(Exception, match="failed to start"):
        await _acquire(manager, "viewer")
    await asyncio.sleep(0.05)

    assert not manager.shared_processes
    assert not _alive(pids[0])


@pytest.mark.asyncio
async def test_start_finishing_after_stop_is_discarded(starts):
    manager = psm.PooledStreamManager(enable_sharing=False)
    starts["gate"] = asyncio.Event()

    task = asyncio.create_task(_acquire(manager, "viewer"))
    for _ in range(50):
        if starts["pids"]:
            break
        await asyncio.sleep(0.01)
    await manager.stop()
    starts["gate"].set()
    with pytest.raises(Exception, match="manager stopped"):
        await task
    await asyncio.sleep(0.05)

    assert not manager.shared_processes
    assert not _alive(starts["pids"][0])


# --- Multi-worker (Redis) ------------------------------------------------------

try:
    import fakeredis
except ImportError:  # pragma: no cover
    fakeredis = None

requires_fakeredis = pytest.mark.skipif(
    fakeredis is None, reason="fakeredis[lua] required"
)


@pytest.fixture
def redis_server():
    return fakeredis.FakeServer()


async def _worker(server, worker_id):
    manager = psm.PooledStreamManager(worker_id=worker_id, enable_sharing=True)
    manager.enable_sharing = True

    def from_url(*_args, **_kwargs):
        return fakeredis.FakeAsyncRedis(
            server=server, decode_responses=True, protocol=2
        )

    with patch("redis.asyncio.from_url", from_url):
        await manager.start()
    assert manager.redis_client is not None
    return manager


@requires_fakeredis
@pytest.mark.asyncio
async def test_second_worker_backs_off_before_first_heartbeat(starts, redis_server):
    a = await _worker(redis_server, "worker-a")
    b = await _worker(redis_server, "worker-b")
    try:
        key, _ = await _acquire(a, "c1")

        # The default heartbeat interval hasn't elapsed, so this relies on
        # worker-a registering itself at start().
        with pytest.raises(ConnectionAbortedError):
            await _acquire(b, "c2")

        assert len(starts["pids"]) == 1
        entry = await b.redis_client.hgetall(f"stream:{key}")
        assert entry["owner"] == "worker-a"
        assert entry["status"] == "running"
    finally:
        await a.stop()
        await b.stop()


@requires_fakeredis
@pytest.mark.asyncio
async def test_racing_workers_start_one_producer(starts, redis_server):
    a = await _worker(redis_server, "worker-a")
    b = await _worker(redis_server, "worker-b")
    try:
        results = await asyncio.gather(
            _acquire(a, "c1"), _acquire(b, "c2"), return_exceptions=True
        )

        errors = [r for r in results if isinstance(r, BaseException)]
        assert len(errors) == 1 and isinstance(errors[0], ConnectionAbortedError)
        assert len(starts["pids"]) == 1
        assert len(a.shared_processes) + len(b.shared_processes) == 1
    finally:
        await a.stop()
        await b.stop()


@requires_fakeredis
@pytest.mark.asyncio
async def test_dead_owner_is_taken_over_and_not_cleaned_up_later(starts, redis_server):
    a = await _worker(redis_server, "worker-a")
    b = await _worker(redis_server, "worker-b")
    try:
        key, _ = await _acquire(a, "c1")
        redis_key = f"stream:{key}"

        # worker-a goes silent: its heartbeat ages past the stale threshold.
        await b.redis_client.hset(
            "workers", "worker-a", '{"last_seen": 0, "worker_id": "worker-a"}'
        )
        await b.redis_client.zadd("worker_heartbeats", {"worker-a": 0})

        await _acquire(b, "c2")
        assert (await b.redis_client.hget(redis_key, "owner")) == "worker-b"

        # Cleaning up the dead worker, and worker-a tearing down its own old
        # copy, must not delete worker-b's entry.
        await b._cleanup_stale_redis_streams()
        await a._cleanup_local_process(key)
        assert (await b.redis_client.hget(redis_key, "owner")) == "worker-b"

        await b._cleanup_local_process(key)
        assert not await b.redis_client.exists(redis_key)
    finally:
        await a.stop()
        await b.stop()


@requires_fakeredis
@pytest.mark.asyncio
async def test_failed_start_releases_redis_claim(monkeypatch, redis_server):
    async def failing_start(self):
        self.status = "failed"
        return False

    monkeypatch.setattr(psm.SharedTranscodingProcess, "start_process", failing_start)
    a = await _worker(redis_server, "worker-a")
    try:
        with pytest.raises(Exception, match="failed to start"):
            await _acquire(a, "c1")
        assert await a.redis_client.keys("stream:*") == []
        assert await a.redis_client.smembers("worker:worker-a:streams") == set()
    finally:
        await a.stop()


@requires_fakeredis
@pytest.mark.asyncio
@pytest.mark.parametrize("teardown", ["force_stop_stream", "_cleanup_local_process"])
async def test_slow_teardown_keeps_a_new_claim_at_the_same_key(
    starts, redis_server, teardown
):
    a = await _worker(redis_server, "worker-a")
    try:
        key, old = await a.get_or_create_shared_stream(
            url=URL, profile="custom", ffmpeg_args=ARGS, client_id="c1", stream_id="s1"
        )
        redis_key = f"stream:{key}"

        # Hold the old process's shutdown open, as a slow FFmpeg exit would.
        release = asyncio.Event()
        real_cleanup = old.cleanup

        async def slow_cleanup():
            await release.wait()
            await real_cleanup()

        old.cleanup = slow_cleanup
        task = asyncio.create_task(getattr(a, teardown)(key))
        while key in a.shared_processes:
            await asyncio.sleep(0.01)

        # A failover client starts a new producer at the same key meanwhile.
        _, new = await a.get_or_create_shared_stream(
            url=URL, profile="custom", ffmpeg_args=ARGS, client_id="c2", stream_id="s1"
        )
        assert new is not old and new.redis_claim != old.redis_claim

        release.set()
        await task

        entry = await a.redis_client.hgetall(redis_key)
        assert entry["owner"] == "worker-a"
        assert entry["claim"] == new.redis_claim
        assert redis_key in await a.redis_client.smembers("worker:worker-a:streams")
        assert a.stream_key_to_id[key] == "s1"
    finally:
        await a.stop()


@requires_fakeredis
@pytest.mark.asyncio
async def test_lost_claim_drops_the_stream_mapping(starts, redis_server):
    a = await _worker(redis_server, "worker-a")
    b = await _worker(redis_server, "worker-b")
    try:
        key, _ = await _acquire(a, "c1")
        with pytest.raises(ConnectionAbortedError):
            await b.get_or_create_shared_stream(
                url=URL,
                profile="custom",
                ffmpeg_args=ARGS,
                client_id="c2",
                stream_id="s1",
            )
        assert key not in b.stream_key_to_id
    finally:
        await a.stop()
        await b.stop()
