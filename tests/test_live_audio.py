"""One owned input generation, including cancellation during subscriber handoff."""

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import live_audio
from stream_manager import StreamManager, settings


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled,parent,encoder,expected",
    [
        (False, "inner", "cpu", False),
        (True, "other", "cpu", False),
        (True, "inner", "qsv", False),
        (True, "inner", "vaapi", True),
        (True, "inner", "cpu", True),
    ],
)
async def test_owned_reader(monkeypatch, enabled, parent, encoder, expected):
    monkeypatch.setattr(settings, "LIVE_NORMALIZE_MPEG_AUDIO", enabled)
    outer = SimpleNamespace(
        normalization_input_id=parent, metadata={"normalization_encoder": encoder}
    )
    manager = SimpleNamespace(streams={"outer": outer})
    info = SimpleNamespace(stream_id="inner", normalization_parent_id="outer")
    entered, resume = asyncio.Event(), asyncio.Event()
    events = []

    @asynccontextmanager
    async def upstream():
        try:
            yield
        finally:
            events.append("closed")

    async def chunks(chunk_size):
        assert chunk_size == 32768
        entered.set()
        await resume.wait()
        yield b"one"
        await asyncio.Event().wait()

    async def adapter(source):
        try:
            async for chunk in source:
                yield chunk.upper()
        finally:
            events.append("adapter")

    monkeypatch.setattr(live_audio, "adapt_audio", adapter)
    context = upstream()
    await context.__aenter__()
    lifetime, reader = StreamManager._live_audio_reader(
        manager, info, context, SimpleNamespace(aiter_bytes=chunks)
    )
    first = asyncio.create_task(reader.__anext__())
    await asyncio.wait_for(entered.wait(), 2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    resume.set()
    assert await anext(reader) == (b"ONE" if expected else b"one")
    if expected:
        pending = asyncio.create_task(reader.__anext__())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    await asyncio.wait_for(lifetime.__aexit__(None, None, None), 2)
    if expected:
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert events == (["adapter", "closed"] if expected else ["closed"])


@pytest.mark.asyncio
async def test_bypass_preserves_chunks():
    async def source():
        yield b"unrecognized"
        yield b"data"

    assert [part async for part in live_audio.adapt_audio(source())] == [
        b"unrecognized",
        b"data",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["eof", "error", "cancel"])
async def test_pipe_reaped(monkeypatch, mode):
    spawn = asyncio.create_subprocess_exec
    children = []

    async def local_pipe(*args, **kwargs):
        assert args[args.index("-c:v") + 1] == "copy"
        assert args[args.index("-c:a") + 1] == "aac"
        script = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read(1)); sys.stdout.flush(); sys.stdin.buffer.read()"
        if mode == "error":
            script = "import sys; sys.exit(1)"
        child = await spawn(sys.executable, "-c", script, **kwargs)
        children.append(child)
        return child

    async def chunks():
        yield b"a"
        if mode != "eof":
            await asyncio.Event().wait()

    monkeypatch.setattr(live_audio, "has_single_mpeg_audio", lambda data: True)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", local_pipe)
    audio = live_audio.adapt_audio(chunks())
    try:
        if mode == "error":
            with pytest.raises(OSError, match="before source EOF"):
                await asyncio.wait_for(anext(audio), 4)
        else:
            assert await asyncio.wait_for(anext(audio), 4) == b"a"
            if mode == "eof":
                assert await asyncio.wait_for(anext(audio, None), 4) is None
    finally:
        await asyncio.wait_for(audio.aclose(), 4)
    assert len(children) == 1 and children[0].returncode is not None
