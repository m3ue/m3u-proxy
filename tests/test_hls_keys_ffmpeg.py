"""FFmpeg plays clear and AES-128 HLS both from the source and through the proxy (#79).

The origin is a local HTTP server over FFmpeg-generated HLS, and the proxy runs
under Uvicorn, so the player follows the real rewritten key and segment links.
"""

import asyncio
import functools
import http.server
import shutil
import socket
import subprocess
import threading

import httpx
import pytest
import uvicorn

import api
from stream_manager import StreamManager

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required"),
]

KEY = bytes(range(16))


def _make_hls(directory, encrypted):
    directory.mkdir()
    args = []
    if encrypted:
        (directory / "enc.key").write_bytes(KEY)
        # Key info file: URI written into the playlist, then the local key path
        info = directory / "key_info"
        info.write_text(f"enc.key\n{directory / 'enc.key'}\n")
        args = ["-hls_key_info_file", str(info)]
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x120:rate=10",
            "-t",
            "3",
            "-c:v",
            "mpeg2video",
            "-f",
            "hls",
            "-hls_time",
            "1",
            "-hls_playlist_type",
            "vod",
            *args,
            str(directory / "index.m3u8"),
        ],
        check=True,
        timeout=60,
    )


@pytest.fixture(scope="module")
def origin(tmp_path_factory):
    root = tmp_path_factory.mktemp("origin")
    _make_hls(root / "clear", encrypted=False)
    _make_hls(root / "enc", encrypted=True)
    assert "#EXT-X-KEY:METHOD=AES-128" in (root / "enc" / "index.m3u8").read_text()

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(root))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


async def _ffmpeg_decodes(url):
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-i",
        url,
        "-f",
        "null",
        "-",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
    return process.returncode, stderr.decode(errors="replace")


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["clear", "enc"])
@pytest.mark.parametrize("via_proxy", [False, True], ids=["source", "proxy"])
async def test_ffmpeg_plays_hls(origin, monkeypatch, variant, via_proxy):
    source = f"{origin}/{variant}/index.m3u8"
    if not via_proxy:
        code, stderr = await _ffmpeg_decodes(source)
        assert code == 0, stderr
        return

    monkeypatch.setattr(api.settings, "ROOT_PATH", "")
    manager = StreamManager()
    monkeypatch.setattr(api, "stream_manager", manager)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            api.app, lifespan="off", log_level="critical", timeout_graceful_shutdown=1
        )
    )
    server_task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        base = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
            created = await client.post("/streams", json={"url": source})
            assert created.status_code == 200, created.text
            endpoint = created.json()["stream_endpoint"]

        code, stderr = await _ffmpeg_decodes(base + endpoint)
        assert code == 0, stderr
    finally:
        server.should_exit = True
        await server_task
        await manager.stop()
