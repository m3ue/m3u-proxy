"""Optional audio adaptation for a single owned MPEG-TS generation."""

import asyncio
from contextlib import suppress

from ts_canonicalizer import has_single_mpeg_audio


async def adapt_audio(source):
    first = await anext(source, None)
    if first is None:
        return
    if not has_single_mpeg_audio(first):
        yield first
        async for part in source:
            yield part
        return

    # One local pipe pair per MPEG audio input, never another provider GET.
    args = (
        "ffmpeg -nostdin -v error -analyzeduration 300000 -probesize 65536 "
        "-protocol_whitelist pipe -f mpegts -i pipe:0 -map 0:v:0 -map 0:a:0 "
        "-c:v copy -c:a aac -b:a 128k -threads 1 -muxdelay 0 -flush_packets 1 "
        "-f mpegts pipe:1"
    )
    process = await asyncio.create_subprocess_exec(
        *args.split(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    writer, reader = process.stdin, process.stdout
    assert writer is not None and reader is not None

    async def pump():
        try:
            writer.write(first)
            await writer.drain()
            async for part in source:
                writer.write(part)
                await writer.drain()
        finally:
            writer.close()

    feeder = asyncio.create_task(pump())
    try:
        while data := await reader.read(32768):
            yield data
        if not feeder.done():
            raise OSError("audio adapter exited before source EOF")
        await feeder
        if await asyncio.wait_for(process.wait(), 2):
            raise OSError("audio adapter failed")
    finally:
        feeder.cancel()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await asyncio.gather(feeder, return_exceptions=True)
        await asyncio.wait_for(process.communicate(), 3)
