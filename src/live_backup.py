"""Bounded format check for replacement inputs to the live TS normalizer."""


class MP4Backup(Exception):
    """The selected backup starts with a complete ISO BMFF file type box."""


def starts_with_ftyp(chunk: bytes) -> bool:
    end = min(len(chunk), 4096)
    offset = 0
    while offset + 8 <= end:
        size = int.from_bytes(chunk[offset : offset + 4], "big")
        kind = chunk[offset + 4 : offset + 8]
        header = 8
        if size == 1:
            header = 16
            if offset + header > end:
                return False
            size = int.from_bytes(chunk[offset + 8 : offset + header], "big")
        if size < header or offset + size > end:
            return False
        if kind == b"ftyp":
            return size >= header + 8 and size % 4 == 0
        if kind not in (b"free", b"wide", b"skip"):
            return False
        offset += size
    return False


async def checked_backup(chunks):
    # HTTPX combines transport fragments into 32 KiB chunks (except at EOF).
    first = await anext(chunks, None)
    if first is None:
        return
    if starts_with_ftyp(first):
        raise MP4Backup
    yield first
    async for chunk in chunks:
        yield chunk
