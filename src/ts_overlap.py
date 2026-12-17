"""
Overlap trimming for live MPEG-TS silent reconnects.

Some providers close live connections periodically, or stall until the proxy
gives up and reconnects. The new connection usually starts from the provider's
rolling buffer, i.e. seconds (sometimes 30-50s) *behind* the last byte already
sent to the client. Forwarding that overlap makes players and recorders replay
that section (a "jump-back" loop).

Restreamers serving a rolling buffer typically resend byte-identical data, so
we remember the tail of what was delivered and, after a reconnect, look for it
in the new connection. On a match, everything up to and including the tail is
dropped and the stream continues seamlessly from the exact next byte. If no
match is found, the held data is released unchanged (the previous behaviour).

The search window has to be large enough to cover the provider's whole rewind,
so the PCR timestamps of the new connection are used to stop holding data as
soon as a match can no longer come: the new connection is already past the
splice point, is on an unrelated timeline, or is catching up too slowly to
reach the splice point within the wait limit.
"""

from collections import deque
from typing import Deque, Iterator, Optional, Tuple

# Result values returned by OverlapTrimmer.feed()
TRIM_PENDING = "pending"
TRIM_MATCHED = "matched"
TRIM_NO_MATCH = "no_match"

TS_PACKET_SIZE = 188
TS_SYNC_BYTE = 0x47
# Filler used to complete a TS packet that was cut short at a splice
TS_STUFFING_BYTE = 0xFF
PCR_CLOCK_HZ = 90000
PCR_BASE_WRAP = 1 << 33


def find_ts_sync(data, start: int = 0) -> int:
    """Return the first offset >= start where TS packets line up, or -1.

    A candidate needs the sync byte one packet later too, and two packets later
    when the data reaches that far, so payload bytes that happen to be 0x47 are
    not mistaken for a packet start.
    """
    size = len(data)
    offset = data.find(b"\x47", start)
    while offset != -1 and offset + TS_PACKET_SIZE < size:
        if data[offset + TS_PACKET_SIZE] == TS_SYNC_BYTE and (
            offset + 2 * TS_PACKET_SIZE >= size
            or data[offset + 2 * TS_PACKET_SIZE] == TS_SYNC_BYTE
        ):
            return offset
        offset = data.find(b"\x47", offset + 1)
    return -1


def iter_ts_packet_offsets(data, start: int = 0) -> Iterator[int]:
    """Yield the offset of every complete TS packet from start, resyncing when lost."""
    offset = find_ts_sync(data, start)
    while offset != -1 and offset + TS_PACKET_SIZE <= len(data):
        if data[offset] != TS_SYNC_BYTE:
            offset = find_ts_sync(data, offset + 1)
            continue
        yield offset
        offset += TS_PACKET_SIZE


def read_packet_pcr(data, offset: int) -> Optional[Tuple[int, int]]:
    """Return (pid, pcr_base) for the packet at offset if it carries a PCR."""
    adaptation_field_control = (data[offset + 3] >> 4) & 0x3
    if not adaptation_field_control & 0x2:
        return None
    # The adaptation field must hold the flags byte plus the 6-byte PCR
    if data[offset + 4] < 7 or not data[offset + 5] & 0x10:
        return None
    pid = ((data[offset + 1] & 0x1F) << 8) | data[offset + 2]
    b = data[offset + 6 : offset + 11]
    pcr_base = (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)
    return pid, pcr_base


def pcr_delta_seconds(new_pcr: int, old_pcr: int) -> float:
    """Signed difference new - old in seconds, allowing for the 33-bit wrap."""
    delta = (new_pcr - old_pcr) % PCR_BASE_WRAP
    if delta >= PCR_BASE_WRAP // 2:
        delta -= PCR_BASE_WRAP
    return delta / PCR_CLOCK_HZ


def partial_packet_length(tail) -> int:
    """Length of an incomplete TS packet at the end of tail (0 if aligned or unknown).

    The last packet start has to sit in the final 188 bytes, confirmed by the
    sync bytes of the two packets before it.
    """
    size = len(tail)
    if size < 3 * TS_PACKET_SIZE:
        return 0
    for offset in range(size - TS_PACKET_SIZE, size):
        if (
            tail[offset] == TS_SYNC_BYTE
            and tail[offset - TS_PACKET_SIZE] == TS_SYNC_BYTE
            and tail[offset - 2 * TS_PACKET_SIZE] == TS_SYNC_BYTE
        ):
            return size - offset if offset > size - TS_PACKET_SIZE else 0
    return 0


class OverlapTrimmer:
    """Tracks delivered bytes and trims replayed overlap after a reconnect.

    Usage (per client generator):
      - record(chunk) after every chunk yielded to the client
      - arm() when silently reconnecting to the same upstream URL
      - while pending, pass each upstream chunk through feed(); emit whatever
        bytes it returns
      - completion_padding() before the first chunk of a splice that was not
        trimmed, to finish a packet the old connection cut short
    """

    # Minimum tail length required to attempt a match. Shorter signatures
    # (e.g. runs of null/stuffing packets) risk false positives.
    MIN_SIGNATURE_BYTES = 188 * 10
    # Delivered data kept to find the last PCR when arming. PCRs repeat at least
    # every 100 ms, so this covers streams up to about 40 Mbps.
    PCR_LOOKBACK_BYTES = 512 * 1024
    # A PCR this far past the last delivered one means the new connection has
    # gone past the splice point without the signature showing up.
    PASSED_SPLICE_TOLERANCE_SECONDS = 1.0
    # A first PCR further than this from the delivered one, either way, is on an
    # unrelated timeline (e.g. the provider restarted its encoder).
    UNRELATED_TIMELINE_SECONDS = 300.0
    # Wall time to measure the new connection's delivery rate before projecting
    # whether it can reach the splice point within max_wait_seconds.
    RATE_SAMPLE_SECONDS = 1.0

    def __init__(
        self,
        signature_bytes: int,
        max_search_bytes: int,
        max_wait_seconds: float,
    ):
        self.signature_bytes = max(signature_bytes, self.MIN_SIGNATURE_BYTES)
        self.max_search_bytes = max_search_bytes
        self.max_wait_seconds = max_wait_seconds
        self._keep_bytes = max(self.signature_bytes, self.PCR_LOOKBACK_BYTES)

        self._recent: Deque[bytes] = deque()
        self._recent_bytes = 0
        self._signature: Optional[bytes] = None
        self._search_buffer = bytearray()
        self._search_started_at: Optional[float] = None
        self._searched = 0
        self._parse_pos = 0
        self._pcr_pid: Optional[int] = None
        self._delivered_pcr: Optional[int] = None
        self._first_new_pcr: Optional[int] = None
        self._latest_new_pcr: Optional[int] = None

        self.last_trimmed_bytes = 0
        # Why the last search ended without a match (empty after a match)
        self.last_reason = ""
        # How far behind the delivered stream the new connection started, from
        # PCRs (None when unknown)
        self.last_rewind_seconds: Optional[float] = None
        # Wall time the last search held data before it was released
        self.last_hold_seconds = 0.0

    @property
    def pending(self) -> bool:
        return self._signature is not None

    def record(self, chunk: bytes) -> None:
        """Remember the most recent bytes delivered to the client."""
        if not chunk:
            return
        self._recent.append(bytes(chunk))
        self._recent_bytes += len(chunk)
        while self._recent_bytes - len(self._recent[0]) >= self._keep_bytes:
            self._recent_bytes -= len(self._recent.popleft())

    def _delivered(self) -> bytes:
        if len(self._recent) > 1:
            joined = b"".join(self._recent)
            self._recent.clear()
            self._recent.append(joined)
        return self._recent[0] if self._recent else b""

    def arm(self) -> bool:
        """Start looking for the delivered tail in the next upstream data.

        Returns False when not enough data has been delivered to form a
        reliable signature. Re-arming while already pending discards any held
        (never delivered) bytes; the next connection will replay them anyway.
        """
        self._reset()
        self._pcr_pid = None
        self._delivered_pcr = None
        self.last_rewind_seconds = None
        delivered = self._delivered()
        if len(delivered) < self.MIN_SIGNATURE_BYTES:
            return False
        self._signature = delivered[-self.signature_bytes :]
        for offset in iter_ts_packet_offsets(delivered):
            pcr = read_packet_pcr(delivered, offset)
            if pcr is not None:
                self._pcr_pid, self._delivered_pcr = pcr
        return True

    def completion_padding(self) -> bytes:
        """Stuffing that completes a TS packet the delivered stream ended inside.

        A connection that drops mid-packet leaves the client with a partial
        packet; data from a new connection appended straight after it would be
        misaligned, so recorders lose sync and drop the first new packets too.
        """
        tail = b""
        for chunk in reversed(self._recent):
            tail = chunk + tail
            if len(tail) >= 4 * TS_PACKET_SIZE:
                break
        partial = partial_packet_length(tail)
        if not partial:
            return b""
        return bytes([TS_STUFFING_BYTE]) * (TS_PACKET_SIZE - partial)

    def feed(self, chunk: bytes, now: float) -> Tuple[bytes, str]:
        """Consume an upstream chunk while a trim is pending.

        Returns (bytes_to_emit, result) where result is TRIM_PENDING (hold,
        emit nothing yet), TRIM_MATCHED (overlap dropped, remainder returned)
        or TRIM_NO_MATCH (no match possible, all held bytes returned as-is).
        """
        if self._signature is None:
            return chunk, TRIM_NO_MATCH

        if self._search_started_at is None:
            self._search_started_at = now
        self._search_buffer.extend(chunk)

        # Only search the new data plus enough of the old tail to catch a
        # signature that straddles the chunk boundary. Earlier calls already
        # ruled out every start position before that, so the result is the
        # same as searching the whole buffer, but the total work is linear.
        start = max(0, self._searched - len(self._signature) + 1)
        match_at = self._search_buffer.find(self._signature, start)
        self._searched = len(self._search_buffer)
        if match_at != -1:
            self._scan_new_pcrs()
            cut = match_at + len(self._signature)
            self.last_trimmed_bytes = cut
            self.last_reason = ""
            self.last_hold_seconds = now - self._search_started_at
            remainder = bytes(self._search_buffer[cut:])
            self._reset()
            return remainder, TRIM_MATCHED

        reason = self._scan_new_pcrs() or self._catch_up_too_slow(now)
        if reason is None:
            if len(self._search_buffer) >= self.max_search_bytes:
                reason = f"search limit of {self.max_search_bytes} bytes reached"
            elif now - self._search_started_at >= self.max_wait_seconds:
                reason = f"wait limit of {self.max_wait_seconds}s reached"
        if reason is not None:
            held = bytes(self._search_buffer)
            self.last_trimmed_bytes = 0
            self.last_reason = reason
            self.last_hold_seconds = now - self._search_started_at
            self._reset()
            return held, TRIM_NO_MATCH

        return b"", TRIM_PENDING

    def _scan_new_pcrs(self) -> Optional[str]:
        """Read PCRs from newly held packets; return a reason if no match can come."""
        if self._delivered_pcr is None:
            return None
        buffer = self._search_buffer
        size = len(buffer)
        offset = self._parse_pos
        reason = None
        while reason is None and offset + TS_PACKET_SIZE <= size:
            if buffer[offset] != TS_SYNC_BYTE:
                synced = find_ts_sync(buffer, offset + 1)
                if synced == -1:
                    # Candidates this close to the end can't be confirmed yet
                    offset = max(offset + 1, size - TS_PACKET_SIZE)
                    break
                offset = synced
                continue
            pcr = read_packet_pcr(buffer, offset)
            offset += TS_PACKET_SIZE
            if pcr is None or pcr[0] != self._pcr_pid:
                continue
            delta = pcr_delta_seconds(pcr[1], self._delivered_pcr)
            if self._first_new_pcr is None:
                self._first_new_pcr = pcr[1]
                self.last_rewind_seconds = -delta
                if abs(delta) > self.UNRELATED_TIMELINE_SECONDS:
                    reason = (
                        f"new connection is on an unrelated timeline "
                        f"({delta:+.0f}s from the delivered stream)"
                    )
                    break
            self._latest_new_pcr = pcr[1]
            if delta > self.PASSED_SPLICE_TOLERANCE_SECONDS:
                reason = f"new connection is already {delta:.1f}s past the splice point"
        self._parse_pos = offset
        return reason

    def _catch_up_too_slow(self, now: float) -> Optional[str]:
        """Give up early when the new connection can't reach the splice in time."""
        if (
            self._first_new_pcr is None
            or self._latest_new_pcr is None
            or self._delivered_pcr is None
            or self._search_started_at is None
        ):
            return None
        elapsed = now - self._search_started_at
        if elapsed < self.RATE_SAMPLE_SECONDS:
            return None
        behind = -pcr_delta_seconds(self._latest_new_pcr, self._delivered_pcr)
        if behind <= 0:
            return None
        rate = pcr_delta_seconds(self._latest_new_pcr, self._first_new_pcr) / elapsed
        remaining = self.max_wait_seconds - elapsed
        if rate <= 0 or behind / rate > remaining:
            return (
                f"new connection is {behind:.1f}s behind and arriving at "
                f"{max(rate, 0.0):.1f}x realtime, too slow to reach the splice "
                f"point within {self.max_wait_seconds}s"
            )
        return None

    def _reset(self) -> None:
        self._signature = None
        self._search_buffer = bytearray()
        self._search_started_at = None
        self._searched = 0
        self._parse_pos = 0
        self._first_new_pcr = None
        self._latest_new_pcr = None
