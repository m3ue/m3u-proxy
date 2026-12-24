"""
Tests for overlap trimming on live MPEG-TS silent reconnects (issue #63).

Providers that close live connections periodically usually restart from their
rolling buffer, a few seconds behind what the client already received. With
Strict Live TS Mode, the proxy should drop that replayed overlap so the client
receives one continuous byte stream with no jump-back.
"""

import os

import httpx
import pytest

from stream_manager import StreamManager
from ts_overlap import (
    OverlapTrimmer,
    TRIM_MATCHED,
    TRIM_NO_MATCH,
    TRIM_PENDING,
)


CHUNK_SIZE = 32768


def _payload(size: int) -> bytes:
    """Random bytes with no 0x47 sync bytes, so discontinuity injection is a no-op."""
    return os.urandom(size).replace(b"\x47", b"\x00")


class _MockStreamCM:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _response_from_iter(iterator):
    class _Resp:
        status_code = 200
        headers = {"content-type": "video/mp2t"}

        def raise_for_status(self):
            pass

        def aiter_bytes(self, chunk_size=CHUNK_SIZE):
            return iterator

    return _Resp()


async def _collect(response) -> list[bytes]:
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk)
    return chunks


def _iter_bytes_then_stop(data: bytes, chunk_size: int = CHUNK_SIZE):
    """Async iterator yielding `data` in fixed-size chunks, then a clean close."""

    class _Iter:
        def __init__(self):
            self._offset = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._offset >= len(data):
                raise StopAsyncIteration
            chunk = data[self._offset : self._offset + chunk_size]
            self._offset += chunk_size
            return chunk

    return _Iter()


# ---------------------------------------------------------------------------
# OverlapTrimmer unit tests
# ---------------------------------------------------------------------------


def _trimmer(max_search=1 << 20, max_wait=5.0):
    return OverlapTrimmer(
        signature_bytes=4096, max_search_bytes=max_search, max_wait_seconds=max_wait
    )


def test_trimmer_drops_overlap_and_returns_exact_continuation():
    stream = _payload(100_000)
    trimmer = _trimmer()
    trimmer.record(stream[:60_000])
    assert trimmer.arm() is True

    # New connection restarts 20 KB behind the last delivered byte
    out, result = trimmer.feed(stream[40_000:], now=0.0)

    assert result == TRIM_MATCHED
    assert out == stream[60_000:]
    assert trimmer.last_trimmed_bytes == 20_000
    assert trimmer.pending is False


def test_trimmer_holds_until_signature_spans_multiple_chunks():
    stream = _payload(100_000)
    trimmer = _trimmer()
    trimmer.record(stream[:60_000])
    trimmer.arm()

    # Signature (last 4096 bytes delivered) straddles the two chunks
    out, result = trimmer.feed(stream[50_000:58_000], now=0.0)
    assert (out, result) == (b"", TRIM_PENDING)

    out, result = trimmer.feed(stream[58_000:70_000], now=0.1)
    assert result == TRIM_MATCHED
    assert out == stream[60_000:70_000]


def test_trimmer_releases_held_bytes_unchanged_when_search_window_exhausted():
    trimmer = _trimmer(max_search=10_000)
    trimmer.record(_payload(20_000))
    trimmer.arm()

    unrelated = _payload(12_000)
    out, result = trimmer.feed(unrelated[:6_000], now=0.0)
    assert result == TRIM_PENDING
    out, result = trimmer.feed(unrelated[6_000:], now=0.1)

    assert result == TRIM_NO_MATCH
    assert out == unrelated
    assert trimmer.pending is False


def test_trimmer_releases_held_bytes_after_max_wait():
    trimmer = _trimmer(max_wait=1.0)
    trimmer.record(_payload(20_000))
    trimmer.arm()

    first, second = _payload(1_000), _payload(1_000)
    assert trimmer.feed(first, now=10.0) == (b"", TRIM_PENDING)
    out, result = trimmer.feed(second, now=11.5)

    assert result == TRIM_NO_MATCH
    assert out == first + second


def test_trimmer_does_not_arm_without_enough_delivered_data():
    trimmer = _trimmer()
    trimmer.record(b"\x47" * 100)
    assert trimmer.arm() is False
    assert trimmer.pending is False


def _feed_in_chunks(trimmer, data: bytes, sizes):
    """Feed `data` using the repeating chunk-size pattern `sizes` until the
    trimmer stops pending. Returns (bytes emitted, result, bytes consumed)."""
    out, offset, i, result = [], 0, 0, TRIM_PENDING
    while trimmer.pending and offset < len(data):
        size = sizes[i % len(sizes)]
        chunk, result = trimmer.feed(data[offset : offset + size], now=0.0)
        out.append(chunk)
        offset += size
        i += 1
    return b"".join(out), result, offset


def test_trimmer_finds_overlap_when_fed_one_byte_at_a_time():
    stream = _payload(100_000)
    trimmer = _trimmer()
    trimmer.record(stream[:60_000])
    trimmer.arm()

    out, result, consumed = _feed_in_chunks(trimmer, stream[40_000:], [1])

    assert result == TRIM_MATCHED
    assert trimmer.last_trimmed_bytes == 20_000
    assert consumed == 20_000  # stopped on the exact last byte of the signature
    assert out == b""


def test_trimmer_finds_signature_split_at_any_chunk_boundary():
    stream = _payload(100_000)
    # signature = stream[55_904:60_000]; split it 1 byte, mid-way and 1 byte from the end
    for split in (55_905, 57_952, 59_999):
        trimmer = _trimmer()
        trimmer.record(stream[:60_000])
        trimmer.arm()

        assert trimmer.feed(stream[50_000:split], now=0.0) == (b"", TRIM_PENDING)
        out, result = trimmer.feed(stream[split:70_000], now=0.1)

        assert result == TRIM_MATCHED, split
        assert out == stream[60_000:70_000], split


def test_trimmer_result_does_not_depend_on_chunking():
    """The search only scans new data (plus a signature-length overlap), so the
    match must be identical however the upstream bytes are chunked, including
    repetitive data where the earliest of several matches must win."""
    unit = _payload(1_000)
    cases = {
        "random": _payload(200_000),
        "repetitive": unit * 200,
    }
    patterns = [[200_000], [1], [7], [4095, 1], [32768], [1, 3000, 17, 65536]]
    for name, stream in cases.items():
        expected = None
        for sizes in patterns:
            trimmer = _trimmer()
            trimmer.record(stream[:150_000])
            trimmer.arm()
            out, result, consumed = _feed_in_chunks(trimmer, stream[100_000:], sizes)
            # out ends wherever the last chunk did, so compare it against the
            # stream position that chunk reached rather than across patterns
            assert (
                out == stream[100_000 + trimmer.last_trimmed_bytes : 100_000 + consumed]
            ), (name, sizes)
            got = (result, trimmer.last_trimmed_bytes)
            if expected is None:
                expected = got
            assert got == expected, (name, sizes)
            assert result == TRIM_MATCHED, (name, sizes)


# ---------------------------------------------------------------------------
# End-to-end: silent reconnect through stream_continuous_direct
# ---------------------------------------------------------------------------


async def _run_reconnect(monkeypatch, first: bytes, second: bytes, strict: bool):
    manager = StreamManager()

    monkeypatch.setattr("config.settings.STRICT_LIVE_TS", strict)
    monkeypatch.setattr("config.settings.STRICT_LIVE_TS_PREBUFFER_SIZE", 0)
    monkeypatch.setattr("config.settings.STREAM_RETRY_ATTEMPTS", 0)
    monkeypatch.setattr("config.settings.LIVE_SILENT_RECONNECT_MIN_CHUNKS", 5)
    monkeypatch.setattr("config.settings.LIVE_CHUNK_TIMEOUT_SECONDS", 1.0)

    stream_id = await manager.get_or_create_stream(
        "http://provider.example.com/live/channel.ts"
    )

    responses = [
        _response_from_iter(_iter_bytes_then_stop(first)),
        _response_from_iter(_iter_bytes_then_stop(second)),
        # Third connection ends immediately (below min chunks -> stream end)
        _response_from_iter(_iter_bytes_then_stop(b"")),
    ]
    call_count = 0

    async def fake_stream(method, url, headers=None, follow_redirects=True):
        nonlocal call_count
        resp = responses[min(call_count, len(responses) - 1)]
        call_count += 1
        return _MockStreamCM(resp)

    monkeypatch.setattr(manager.live_stream_client, "stream", fake_stream)

    response = await manager.stream_continuous_direct(stream_id, "test_client")
    return b"".join(await _collect(response))


@pytest.mark.asyncio
async def test_silent_reconnect_trims_replayed_overlap_in_strict_mode(monkeypatch):
    stream = _payload(CHUNK_SIZE * 20)
    cut = CHUNK_SIZE * 10
    # Provider restarts ~3.5 chunks behind the last delivered byte
    first, second = stream[:cut], stream[cut - 115_000 :]

    received = await _run_reconnect(monkeypatch, first, second, strict=True)

    assert received == stream


@pytest.mark.asyncio
async def test_silent_reconnect_forwards_unrelated_data_when_no_overlap(monkeypatch):
    first = _payload(CHUNK_SIZE * 10)
    second = _payload(CHUNK_SIZE * 10)
    monkeypatch.setattr("config.settings.STRICT_LIVE_TS_OVERLAP_MAX_SEARCH_SIZE", 65536)

    received = await _run_reconnect(monkeypatch, first, second, strict=True)

    assert received == first + second


@pytest.mark.asyncio
async def test_silent_reconnect_does_not_trim_outside_strict_mode(monkeypatch):
    stream = _payload(CHUNK_SIZE * 20)
    cut = CHUNK_SIZE * 10
    first, second = stream[:cut], stream[cut - 115_000 :]

    received = await _run_reconnect(monkeypatch, first, second, strict=False)

    assert received == first + second


@pytest.mark.asyncio
async def test_silent_reconnect_does_not_trim_when_disabled(monkeypatch):
    stream = _payload(CHUNK_SIZE * 20)
    cut = CHUNK_SIZE * 10
    first, second = stream[:cut], stream[cut - 115_000 :]
    monkeypatch.setattr("config.settings.STRICT_LIVE_TS_OVERLAP_TRIM", False)

    received = await _run_reconnect(monkeypatch, first, second, strict=True)

    assert received == first + second


# ---------------------------------------------------------------------------
# MPEG-TS aware behaviour: PCR early exits, torn packets, discontinuity flags
# ---------------------------------------------------------------------------

from ts_overlap import (  # noqa: E402
    PCR_BASE_WRAP,
    find_ts_sync,
    partial_packet_length,
    pcr_delta_seconds,
)

TS = 188
# 90 PCR ticks per packet: 1 ms of media per packet, 1000 packets per second
TICKS_PER_PACKET = 90


def _pcr_bytes(pcr_base: int) -> bytes:
    return bytes(
        [
            (pcr_base >> 25) & 0xFF,
            (pcr_base >> 17) & 0xFF,
            (pcr_base >> 9) & 0xFF,
            (pcr_base >> 1) & 0xFF,
            ((pcr_base & 1) << 7) | 0x7E,
            0x00,
        ]
    )


def _ts_packet(
    pid: int, cc: int, pcr: int | None = None, adaptation: bool = False
) -> bytes:
    header = bytes([0x47, (pid >> 8) & 0x1F, pid & 0xFF])
    if pcr is not None:
        field = bytes([7, 0x10]) + _pcr_bytes(pcr)
        return header + bytes([0x30 | cc]) + field + _payload(TS - 4 - len(field))
    if adaptation:
        field = bytes([1, 0x00])
        return header + bytes([0x30 | cc]) + field + _payload(TS - 4 - len(field))
    return header + bytes([0x10 | cc]) + _payload(TS - 4)


def _ts_stream(packets: int, start_pcr: int = 900_000, pcr_every: int = 20) -> bytes:
    """Single-PID TS where packet k is at start_pcr + k * 90 ticks (1 ms)."""
    out = bytearray()
    for k in range(packets):
        pcr = (start_pcr + k * TICKS_PER_PACKET) % PCR_BASE_WRAP
        out += _ts_packet(0x100, k & 0xF, pcr if k % pcr_every == 0 else None)
    return bytes(out)


def _ts_trimmer(max_wait=10.0):
    return OverlapTrimmer(
        signature_bytes=16384, max_search_bytes=64 << 20, max_wait_seconds=max_wait
    )


def _flagged_pids(data: bytes) -> list[int]:
    pids = []
    for i in range(0, len(data) - TS + 1, TS):
        afc = (data[i + 3] >> 4) & 0x3
        if afc & 0x2 and data[i + 4] >= 1 and data[i + 5] & 0x80:
            pids.append(((data[i + 1] & 0x1F) << 8) | data[i + 2])
    return pids


def test_pcr_delta_handles_33_bit_wrap():
    assert pcr_delta_seconds(100, PCR_BASE_WRAP - 90_000) == pytest.approx(
        90_100 / 90_000
    )
    assert pcr_delta_seconds(PCR_BASE_WRAP - 90_000, 100) == pytest.approx(
        -90_100 / 90_000
    )


def test_trimmer_releases_at_once_when_new_connection_is_past_the_splice():
    stream = _ts_stream(30_000)
    trimmer = _ts_trimmer()
    trimmer.record(stream[: 20_000 * TS])
    trimmer.arm()

    # Provider reconnects at the live edge, 5s past what was delivered
    chunk = stream[25_000 * TS : 25_000 * TS + CHUNK_SIZE]
    out, result = trimmer.feed(chunk, now=0.0)

    assert result == TRIM_NO_MATCH
    assert out == chunk
    assert "past the splice point" in trimmer.last_reason
    assert trimmer.last_rewind_seconds == pytest.approx(-5.0, abs=0.05)


def test_trimmer_releases_at_once_on_an_unrelated_timeline():
    trimmer = _ts_trimmer()
    trimmer.record(_ts_stream(5_000))
    trimmer.arm()

    chunk = _ts_stream(1_000, start_pcr=500_000_000)[:CHUNK_SIZE]
    out, result = trimmer.feed(chunk, now=0.0)

    assert result == TRIM_NO_MATCH
    assert out == chunk
    assert "unrelated timeline" in trimmer.last_reason


def test_trimmer_gives_up_early_when_rewind_arrives_at_realtime():
    stream = _ts_stream(45_000)
    trimmer = _ts_trimmer(max_wait=10.0)
    trimmer.record(stream[: 40_000 * TS])
    trimmer.arm()

    # New connection restarts 40s back and delivers 1s of media per second
    first = stream[: 1_000 * TS]
    second = stream[1_000 * TS : 2_000 * TS]
    assert trimmer.feed(first, now=0.0) == (b"", TRIM_PENDING)
    out, result = trimmer.feed(second, now=1.0)

    assert result == TRIM_NO_MATCH
    assert out == first + second
    assert "too slow" in trimmer.last_reason
    assert trimmer.last_rewind_seconds == pytest.approx(40.0, abs=0.05)


def test_trimmer_matches_a_40_second_rewind_sent_as_a_burst():
    stream = _ts_stream(50_000)
    cut = 40_000 * TS
    trimmer = _ts_trimmer()
    trimmer.record(stream[:cut])
    trimmer.arm()

    # Provider resends its 40s buffer at about 20x realtime
    out, result, now = b"", TRIM_PENDING, 0.0
    offset = 0
    while result == TRIM_PENDING:
        out, result = trimmer.feed(stream[offset : offset + 2_000 * TS], now=now)
        offset += 2_000 * TS
        now += 0.1

    assert result == TRIM_MATCHED
    assert out == stream[cut:offset]
    assert trimmer.last_trimmed_bytes == cut
    assert trimmer.last_rewind_seconds == pytest.approx(40.0, abs=0.05)


def test_completion_padding_finishes_a_torn_packet():
    stream = _ts_stream(200)
    trimmer = _ts_trimmer()

    trimmer.record(stream[: 100 * TS + 50])
    assert trimmer.completion_padding() == b"\xff" * (TS - 50)

    aligned = _ts_trimmer()
    aligned.record(stream[: 100 * TS])
    assert aligned.completion_padding() == b""

    assert partial_packet_length(_payload(5_000)) == 0


def test_discontinuity_flags_only_the_first_packets_of_each_pid():
    chunk = b"".join(
        [
            _ts_packet(0x100, 0, adaptation=True),  # first AF packet, no PCR
            _ts_packet(0x101, 0, adaptation=True),
            _ts_packet(0x100, 1, pcr=1_000),  # first PCR of the new timebase
            _ts_packet(0x101, 1, adaptation=True),
            _ts_packet(0x100, 2, pcr=2_000),
            _ts_packet(0x100, 3),
        ]
    )

    flagged = StreamManager._inject_ts_discontinuity(chunk)

    assert _flagged_pids(flagged) == [0x100, 0x101, 0x100]
    assert len(flagged) == len(chunk)


@pytest.mark.asyncio
async def test_untrimmed_splice_after_a_torn_packet_stays_aligned(monkeypatch):
    # Old connection drops partway through a packet; the new one is on an
    # unrelated timeline, so nothing can be trimmed.
    first = _ts_stream(2_000)[: 1_999 * TS + 100]
    second = _ts_stream(2_000, start_pcr=900_000_000)

    received = await _run_reconnect(monkeypatch, first, second, strict=True)

    padding = TS - 100
    assert received[: len(first)] == first
    assert received[len(first) : len(first) + padding] == b"\xff" * padding
    spliced = received[len(first) + padding :]
    assert len(spliced) == len(second)
    assert all(received[i] == 0x47 for i in range(0, len(received), TS))
    assert find_ts_sync(received) == 0
    assert _flagged_pids(spliced) == [0x100]


@pytest.mark.asyncio
async def test_trimmed_splice_heals_a_torn_packet(monkeypatch):
    stream = _ts_stream(8_000)
    cut = 6_000 * TS + 77
    # Provider restarts 2s behind the torn last packet
    first, second = stream[:cut], stream[4_000 * TS :]

    received = await _run_reconnect(monkeypatch, first, second, strict=True)

    assert received == stream


# ---------------------------------------------------------------------------
# Failover between accounts of one provider (#104)
# ---------------------------------------------------------------------------

BACKUP_URL = "http://backup.example.com/live/channel.ts"


def _iter_then_manual_failover(data: bytes, manager, stream_ids: list, at_chunk: int):
    """Serve `data` and trigger the API's manual failover while serving chunk at_chunk.

    The generator sees the failover after receiving that chunk and drops it, so
    the client has exactly the chunks before it.
    """

    class _Iter:
        def __init__(self):
            self._offset = 0
            self._served = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._offset >= len(data):
                raise StopAsyncIteration
            if self._served == at_chunk:
                await manager._try_update_failover_url(stream_ids[0], "manual")
            chunk = data[self._offset : self._offset + CHUNK_SIZE]
            self._offset += CHUNK_SIZE
            self._served += 1
            return chunk

    return _Iter()


def _iter_bytes_then_protocol_error(data: bytes):
    """Serve `data`, then fail the way a provider closing mid-response does."""
    inner = _iter_bytes_then_stop(data)

    class _Iter:
        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return await inner.__anext__()
            except StopAsyncIteration:
                raise httpx.RemoteProtocolError("peer closed connection") from None

    return _Iter()


async def _run_failover(
    monkeypatch,
    first,
    second,
    *,
    trim_failover,
    prebuffer=0,
    manual_at=None,
    backup_iters=None,
    retries=0,
):
    manager = StreamManager()

    monkeypatch.setattr("config.settings.STRICT_LIVE_TS", True)
    monkeypatch.setattr("config.settings.STRICT_LIVE_TS_PREBUFFER_SIZE", prebuffer)
    monkeypatch.setattr("config.settings.STREAM_RETRY_ATTEMPTS", retries)
    monkeypatch.setattr("config.settings.STREAM_RETRY_DELAY", 0.01)
    monkeypatch.setattr("config.settings.LIVE_SILENT_RECONNECT_MIN_CHUNKS", 5)
    monkeypatch.setattr("config.settings.LIVE_CHUNK_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(
        "config.settings.STRICT_LIVE_TS_FAILOVER_OVERLAP_TRIM", trim_failover
    )

    stream_ids = [
        await manager.get_or_create_stream(
            "http://provider.example.com/live/channel.ts", [BACKUP_URL]
        )
    ]
    first_iter = (
        _iter_then_manual_failover(first, manager, stream_ids, manual_at)
        if manual_at is not None
        else _iter_bytes_then_stop(first)
    )
    if backup_iters is None:
        backup_iters = [_iter_bytes_then_stop(second)]
    responses = [
        _response_from_iter(first_iter),
        *(_response_from_iter(it) for it in backup_iters),
        _response_from_iter(_iter_bytes_then_stop(b"")),
    ]
    requested = []

    async def fake_stream(method, url, headers=None, follow_redirects=True):
        requested.append(url)
        return _MockStreamCM(responses[min(len(requested) - 1, len(responses) - 1)])

    monkeypatch.setattr(manager.live_stream_client, "stream", fake_stream)

    response = await manager.stream_continuous_direct(stream_ids[0], "test_client")
    received = b"".join(await _collect(response))
    assert requested[1] == BACKUP_URL
    return received


@pytest.mark.asyncio
async def test_failover_trims_replayed_overlap_when_enabled(monkeypatch):
    stream = _payload(CHUNK_SIZE * 20)
    cut = CHUNK_SIZE * 10
    # The backup account starts ~3.5 chunks behind what the client already has
    first, second = stream[:cut], stream[cut - 115_000 :]

    received = await _run_failover(monkeypatch, first, second, trim_failover=True)

    assert received == stream


@pytest.mark.asyncio
async def test_failover_does_not_trim_by_default(monkeypatch):
    stream = _payload(CHUNK_SIZE * 20)
    cut = CHUNK_SIZE * 10
    first, second = stream[:cut], stream[cut - 115_000 :]

    received = await _run_failover(monkeypatch, first, second, trim_failover=False)

    assert received == first + second


@pytest.mark.asyncio
async def test_failover_trim_is_not_bypassed_by_the_prebuffer(monkeypatch):
    """Strict mode pre-buffers a new connection straight to the client; while a
    trim is pending that would send the replayed overlap past the trimmer."""
    stream = _payload(CHUNK_SIZE * 20)
    cut = CHUNK_SIZE * 10
    first, second = stream[:cut], stream[cut - 115_000 :]

    received = await _run_failover(
        monkeypatch, first, second, trim_failover=True, prebuffer=CHUNK_SIZE * 4
    )

    assert received == stream


@pytest.mark.asyncio
async def test_failover_without_overlap_forwards_the_replacement(monkeypatch):
    first = _payload(CHUNK_SIZE * 10)
    second = _payload(CHUNK_SIZE * 10)
    monkeypatch.setattr("config.settings.STRICT_LIVE_TS_OVERLAP_MAX_SEARCH_SIZE", 65536)

    received = await _run_failover(monkeypatch, first, second, trim_failover=True)

    assert received == first + second


@pytest.mark.asyncio
async def test_manual_failover_trims_replayed_overlap(monkeypatch):
    """A manual account switch through the failover API, mid-stream."""
    stream = _payload(CHUNK_SIZE * 24)
    delivered = CHUNK_SIZE * 8
    first = stream[: CHUNK_SIZE * 12]
    second = stream[delivered - 115_000 :]

    received = await _run_failover(
        monkeypatch, first, second, trim_failover=True, manual_at=8
    )

    assert received == stream


@pytest.mark.asyncio
async def test_retry_mid_search_drops_the_dead_connections_held_bytes(monkeypatch):
    """The backup dies partway through a packet while the search is still
    holding its data, and the retry is forwarded unmatched. Only the retry's
    data reaches the client, packet-aligned: the dead connection's held bytes
    are not spliced in front of it."""
    first = _ts_stream(6_000)
    # Same clock, 2s behind, different bytes: held until it passes the splice
    dead = _ts_stream(1_000, start_pcr=900_000 + 4_000 * TICKS_PER_PACKET)
    dead = dead[: 999 * TS + 77]
    retry = _ts_stream(4_000, start_pcr=900_000 + 4_000 * TICKS_PER_PACKET)

    received = await _run_failover(
        monkeypatch,
        first,
        None,
        trim_failover=True,
        backup_iters=[
            _iter_bytes_then_protocol_error(dead),
            _iter_bytes_then_stop(retry),
        ],
        retries=3,
    )

    assert received[: len(first)] == first
    spliced = received[len(first) :]
    assert len(spliced) == len(retry)
    assert all(received[i] == 0x47 for i in range(0, len(received), TS))
    assert _flagged_pids(spliced) == [0x100]


@pytest.mark.asyncio
async def test_failover_trim_on_ts_leaves_no_discontinuity_marker(monkeypatch):
    stream = _ts_stream(8_000)
    cut = 6_000 * TS
    # The backup account starts 2s (2000 packets) behind
    first, second = stream[:cut], stream[4_000 * TS :]

    received = await _run_failover(monkeypatch, first, second, trim_failover=True)

    assert received == stream
    assert _flagged_pids(received) == []


@pytest.mark.asyncio
async def test_failover_to_an_unrelated_ts_timeline_is_released_early(monkeypatch):
    """A backup from another provider is on its own clock: the PCR check gives
    up long before the search limits and forwards it with a marker."""
    first = _ts_stream(2_000)
    second = _ts_stream(2_000, start_pcr=900_000_000)

    received = await _run_failover(monkeypatch, first, second, trim_failover=True)

    assert received[: len(first)] == first
    spliced = received[len(first) :]
    assert len(spliced) == len(second)
    assert _flagged_pids(spliced) == [0x100]
    assert all(received[i] == 0x47 for i in range(0, len(received), TS))
