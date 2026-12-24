"""A real DASH player plays hierarchical-BaseURL and absolute-template DASH through
the proxy (#87).

An FFmpeg-generated stream is served from a local origin under two manifests:
BaseURLs split across MPD/Period/Representation, and SegmentTemplate URLs that
are absolute. Each is played from the source and through the proxy under Uvicorn.
The player is GStreamer's dashdemux: common FFmpeg builds have no DASH demuxer.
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
    pytest.mark.skipif(
        shutil.which("ffmpeg") is None or shutil.which("gst-launch-1.0") is None,
        reason="ffmpeg and GStreamer required",
    ),
]

TEMPLATE = (
    'initialization="init-stream$RepresentationID$.m4s" '
    'media="chunk-stream$RepresentationID$-$Number%05d$.m4s"'
)


@pytest.fixture(scope="module")
def origin(tmp_path_factory):
    root = tmp_path_factory.mktemp("origin")
    media = root / "media"
    media.mkdir()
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
            "mpeg4",
            "-f",
            "dash",
            "-seg_duration",
            "1",
            "-use_template",
            "1",
            "-use_timeline",
            "0",
            str(media / "manifest.mpd"),
        ],
        check=True,
        timeout=60,
    )
    generated = (media / "manifest.mpd").read_text()
    assert TEMPLATE in generated

    # Same segments, one directory per BaseURL level
    nested = root / "root" / "period" / "video"
    shutil.copytree(media, nested)

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(root))
    )
    base = f"http://127.0.0.1:{server.server_address[1]}"

    manifests = root / "manifests"
    manifests.mkdir()
    (manifests / "nested.mpd").write_text(
        generated.replace("<Period ", f"<BaseURL>{base}/root/</BaseURL>\n\t<Period ", 1)
        .replace(
            "<AdaptationSet ", "<BaseURL>period/</BaseURL>\n\t\t<AdaptationSet ", 1
        )
        .replace(
            "<SegmentTemplate ",
            "<BaseURL>video/</BaseURL>\n\t\t\t\t<SegmentTemplate ",
            1,
        )
    )
    (manifests / "absolute.mpd").write_text(
        generated.replace(
            TEMPLATE,
            f'initialization="{base}/media/init-stream$RepresentationID$.m4s" '
            f'media="{base}/media/chunk-stream$RepresentationID$-$Number%05d$.m4s"',
        )
    )

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield base
    finally:
        server.shutdown()


async def _player_plays(url):
    """Play to the end with no output; exits non-zero on any playback error."""
    process = await asyncio.create_subprocess_exec(
        "gst-launch-1.0",
        "-q",
        "playbin",
        f"uri={url}",
        "video-sink=fakesink",
        "audio-sink=fakesink",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await asyncio.wait_for(process.communicate(), timeout=60)
    return process.returncode, output.decode(errors="replace")


@pytest.mark.asyncio
@pytest.mark.parametrize("manifest", ["nested", "absolute"])
@pytest.mark.parametrize("via_proxy", [False, True], ids=["source", "proxy"])
async def test_player_plays_dash(origin, monkeypatch, manifest, via_proxy):
    source = f"{origin}/manifests/{manifest}.mpd"
    if not via_proxy:
        code, stderr = await _player_plays(source)
        assert code == 0, stderr
        return

    monkeypatch.setattr(api.settings, "ROOT_PATH", "")
    manager = StreamManager()
    monkeypatch.setattr(api, "stream_manager", manager)
    requested = []
    original_proxy = manager.proxy_dash_segment

    async def record(stream_id, client_id, url, *args, **kwargs):
        requested.append(url)
        return await original_proxy(stream_id, client_id, url, *args, **kwargs)

    monkeypatch.setattr(manager, "proxy_dash_segment", record)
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

        code, stderr = await _player_plays(base + endpoint)
        assert code == 0, stderr
        # Every segment went through the proxy, from the right upstream folder
        folder = "/root/period/video/" if manifest == "nested" else "/media/"
        assert len(requested) == 4
        assert all(url.startswith(origin + folder) for url in requested)
    finally:
        server.should_exit = True
        await server_task
        await manager.stop()
