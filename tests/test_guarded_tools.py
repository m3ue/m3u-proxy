"""FFmpeg, yt-dlp and Streamlink held to a stream's private-address rule.

Most of these run the real tools against two local servers: the first stands for an origin
the stream may reach (as a public one would be), the second for the local network.
"""

import asyncio
import contextlib
import shutil
import socket
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import guarded_tools
from broadcast_manager import BroadcastConfig, NetworkBroadcastProcess
from guarded_tools import GuardProxy, Route, start_tool
from network_guard import ip_is_private
from pooled_stream_manager import PooledStreamManager, SharedTranscodingProcess

BIN = Path(sys.executable).parent


class Server:
    """Serves `pages` (path -> status, headers, body) and records every connection."""

    def __init__(self):
        self.pages = {}
        self.connections = 0
        self.requests = []

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        return self

    async def __aexit__(self, *_):
        self._server.close()

    async def _serve(self, reader, writer):
        self.connections += 1
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            # Keeps the connection open, as a server ignoring `Connection: close` does
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode()
                self.requests.append(head)
                path = head.split(" ")[1]
                status, headers, body = self.pages.get(path, (404, {}, b""))
                lines = [f"HTTP/1.1 {status} X", f"Content-Length: {len(body)}"]
                lines += [f"{name}: {value}" for name, value in headers.items()]
                writer.write("\r\n".join([*lines, "", ""]).encode())
                writer.write(b"" if head.startswith("HEAD") else body)
                await writer.drain()
        writer.close()


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg isn't installed")
    import subprocess

    path = tmp_path_factory.mktemp("media") / "a.ts"
    subprocess.run(
        "ffmpeg -v error -f lavfi -i testsrc2=size=160x90:rate=10 -f lavfi -i sine "
        "-t 2 -c:v mpeg2video -c:a mp2 -f mpegts".split()
        + [str(path)],
        check=True,
    )
    return path.read_bytes()


def playlist(segment, key=None):
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2"]
    if key:
        lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="{key}"')
    lines += ["#EXTINF:2,", segment, "#EXT-X-ENDLIST", ""]
    return (
        200,
        {"Content-Type": "application/vnd.apple.mpegurl"},
        "\n".join(lines).encode(),
    )


def pages(own, private, media):
    video = {"Content-Type": "video/mp2t"}
    own.pages = private.pages = {
        "/a.ts": (200, video, media),
        "/redirect.ts": (302, {"Location": f"{private.url}/a.ts"}, b""),
        "/tls.ts": (302, {"Location": f"https://127.0.0.1:{private.port}/a.ts"}, b""),
        "/tcp.ts": (302, {"Location": f"tcp://127.0.0.1:{private.port}"}, b""),
        "/hop.ts": (302, {"Location": "/redirect.ts"}, b""),
        "/good.m3u8": playlist("/a.ts"),
        "/segment.m3u8": playlist(f"{private.url}/a.ts"),
        "/segment-redirect.m3u8": playlist("/redirect.ts"),
        "/tcp.m3u8": playlist(f"tcp://127.0.0.1:{private.port}/a.ts"),
        "/nested.m3u8": playlist(f"hls+tcp://127.0.0.1:{private.port}/a.ts"),
        "/concat.txt": (
            200,
            {},
            f"ffconcat version 1.0\nfile tcp://127.0.0.1:{private.port}\n".encode(),
        ),
        "/session.sdp": (
            200,
            {"Content-Type": "application/sdp"},
            b"v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=x\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            + f"a=control:rtsp://127.0.0.1:{private.port}/\r\n".encode()
            + b"m=video 5004 RTP/AVP 33\r\n",
        ),
        "/manifest.mpd": (
            200,
            {"Content-Type": "application/dash+xml"},
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" '
            'mediaPresentationDuration="PT2S" profiles="x"><Period><AdaptationSet '
            'mimeType="video/mp4"><Representation id="1" bandwidth="1"><BaseURL>'
            f"tcp://127.0.0.1:{private.port}/a.ts</BaseURL></Representation>"
            "</AdaptationSet></Period></MPD>".encode(),
        ),
        "/key.m3u8": playlist("/a.ts", f"{private.url}/key"),
    }


def command(tool, url):
    if tool == "ffmpeg":
        if not shutil.which("ffmpeg"):
            pytest.skip("ffmpeg isn't installed")
        return ["ffmpeg", "-v", "error", "-i", url, "-c", "copy", "-f", "mpegts", "-"]
    path = BIN / tool
    if not path.exists():
        pytest.skip(f"{tool} isn't installed")
    if tool == "yt-dlp":
        return [str(path), url, "--no-cache-dir", "--retries", "0", "-o", "-"]
    if url.endswith(".ts"):
        url = f"httpstream://{url}"
    return [str(path), url, "best", "--retry-open", "1", "-O"]


async def run(tool_command, origins, trusted=True):
    process = await start_tool(
        tool_command,
        origins,
        trusted_profile=trusted,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        return await asyncio.wait_for(process.communicate(), 60)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


TOOLS = ["ffmpeg", "yt-dlp", "streamlink"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("path", ["/a.ts", "/good.m3u8"])
async def test_a_restricted_tool_plays_what_it_may_reach(tool, path, media):
    async with Server() as own, Server() as private:
        pages(own, private, media)
        output, errors = await run(command(tool, own.url + path), [own.url])
        assert len(output) > 10_000, errors


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize(
    "path",
    [
        "/redirect.ts",
        "/hop.ts",
        "/tls.ts",
        "/tcp.ts",
        "/segment.m3u8",
        "/segment-redirect.m3u8",
        "/key.m3u8",
        "/tcp.m3u8",
        "/nested.m3u8",
        "/concat.txt",
        "/session.sdp",
        "/manifest.mpd",
    ],
)
async def test_a_restricted_tool_never_reaches_a_private_address(tool, path, media):
    async with Server() as own, Server() as private:
        pages(own, private, media)
        with patch.dict("os.environ", {"no_proxy": "*", "NO_PROXY": "127.0.0.1"}):
            await run(command(tool, own.url + path), [own.url])
        assert own.requests
        assert private.connections == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_an_unrestricted_tool_is_left_alone(tool, media):
    async with Server() as own, Server() as private:
        pages(own, private, media)
        output, errors = await run(command(tool, own.url + "/redirect.ts"), None)
        assert len(output) > 10_000, errors
        assert private.connections


@pytest.mark.asyncio
async def test_yt_dlps_own_ffmpeg_is_held_too(media):
    async with Server() as own, Server() as private:
        pages(own, private, media)
        for path in ("/segment.m3u8", "/key.m3u8"):
            await run(
                command("yt-dlp", own.url + path) + ["--downloader=ffmpeg"], [own.url]
            )
        assert private.connections == 0
        output, errors = await run(
            command("yt-dlp", own.url + "/good.m3u8") + ["--downloader=ffmpeg"],
            [own.url],
        )
        assert len(output) > 10_000, errors


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,option",
    [
        ("yt-dlp", ["--proxy={}"]),
        ("yt-dlp", ["--geo-verification-proxy", "{}"]),
        ("streamlink", ["--http-proxy", "{}"]),
        ("streamlink", ["--https-proxy={}"]),
        ("streamlink", ["--http-prox={}"]),
        ("ffmpeg", ["-http_proxy", "{}"]),
    ],
)
async def test_a_profiles_proxy_cannot_be_on_a_private_address(tool, option, media):
    async with Server() as own, Server() as private:
        pages(own, private, media)
        option = [part.format(private.url) for part in option]
        tool_command = command(tool, own.url + "/a.ts")
        at = 1 if tool == "ffmpeg" else len(tool_command)
        tool_command[at:at] = option
        await run(tool_command, [own.url], trusted=False)
        assert private.connections == 0


@pytest.mark.asyncio
async def test_an_admins_proxy_carries_the_checked_requests(media):
    async with Server() as own, Server() as proxy:
        proxy.pages = {f"{own.url}/a.ts": (200, {}, media)}
        address = proxy.url.replace("//", "//user:p%40ss@")
        tool_command = command("yt-dlp", own.url + "/a.ts") + ["--proxy", address]
        output, errors = await run(tool_command, [own.url])
        assert len(output) > 10_000, errors
        assert own.connections == 0
        assert "Proxy-Authorization: Basic dXNlcjpwQHNz" in proxy.requests[0]


@pytest.mark.asyncio
async def test_a_socks_proxy_fails_closed(media):
    async with Server() as own, Server() as private:
        pages(own, private, media)
        tool_command = command("yt-dlp", own.url + "/a.ts")
        output, _ = await run(
            [*tool_command, "--proxy", f"socks5://127.0.0.1:{private.port}"], [own.url]
        )
        assert output == b""
        assert own.connections == private.connections == 0


@pytest.mark.parametrize(
    "arguments,route",
    [
        (["-6"], Route(family=socket.AF_INET6)),
        (["--force-ipv4"], Route(family=socket.AF_INET)),
        (["--source-address", "192.0.2.7"], Route(source="192.0.2.7")),
        (["--proxy", "http://p.example:1"], Route(proxy="http://p.example:1")),
    ],
)
def test_a_profiles_network_options_move_to_the_guard(arguments, route):
    kept, taken = guarded_tools._take_route(["yt-dlp", "u", *arguments, "-q"], True)
    assert kept == ["yt-dlp", "u", "-q"]
    assert taken == route


async def ask(proxy_url, request):
    port = int(proxy_url.rsplit(":", 1)[1])
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    answer = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    return answer


@contextlib.asynccontextmanager
async def guard(origins):
    proxy = GuardProxy(origins)
    try:
        yield await proxy.start()
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_line",
    [
        "GET http://127.0.0.1:{port}/ HTTP/1.1",
        "GET http://public@127.0.0.1:{port}/ HTTP/1.1",
        "GET http://127.1:{port}/ HTTP/1.1",
        "GET http://2130706433:{port}/ HTTP/1.1",
        "GET http://localhost:{port}/ HTTP/1.1",
        "GET http://[::ffff:127.0.0.1]:{port}/ HTTP/1.1",
        "CONNECT 127.0.0.1:{port} HTTP/1.1",
        "CONNECT [::1]:{port} HTTP/1.1",
        "GET ftp://127.0.0.1:{port}/ HTTP/1.1",
        "GET / HTTP/1.1",
    ],
)
async def test_the_guard_refuses(request_line):
    async with Server() as private, guard([]) as proxy:
        line = request_line.format(port=private.port)
        answer = await ask(proxy, f"{line}\r\nHost: public.example\r\n\r\n".encode())
        assert answer.startswith(b"HTTP/1.1 403")
        assert private.connections == 0


@pytest.mark.asyncio
async def test_the_guard_connects_to_the_address_it_checked():
    """A name that answers differently the second time (DNS rebinding) changes nothing."""
    answers = ["93.184.216.34", "127.0.0.1"]
    opened = []

    async def getaddrinfo(self, host, port, **_):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answers.pop(0), 0))]

    async def open_connection(host, port, **_):
        opened.append((host, port))
        raise OSError("unreachable")

    remote = GuardProxy([])
    with (
        patch("asyncio.base_events.BaseEventLoop.getaddrinfo", getaddrinfo),
        patch("guarded_tools.asyncio.open_connection", open_connection),
        patch("guarded_tools.getproxies", return_value={}),
        pytest.raises(OSError),
    ):
        await remote._connect("http", "rebind.example", 80, tunnel=False)
    assert opened == [("93.184.216.34", 80)]
    assert not ip_is_private(opened[0][0])


@pytest.mark.asyncio
async def test_the_guard_forwards_one_request_per_connection():
    async with Server() as own, guard([own.url]) as proxy:
        own.pages = {"/x?a=1%2F2": (200, {"Connection": "keep-alive"}, b"body")}
        request = (
            f"GET {own.url}/x?a=1%2F2 HTTP/1.1\r\nHost: h\r\nRange: bytes=0-\r\n"
            "Proxy-Connection: keep-alive\r\nConnection: keep-alive\r\n\r\n"
        )
        port = int(proxy.rsplit(":", 1)[1])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request.encode())
        head = await reader.readuntil(b"\r\n\r\n")
        assert b"Connection: close" in head and b"keep-alive" not in head
        assert await reader.readexactly(4) == b"body"
        writer.close()
        assert own.requests[0].startswith("GET /x?a=1%2F2 HTTP/1.1\r\n")
        assert "Range: bytes=0-" in own.requests[0]
        assert "keep-alive" not in own.requests[0]


@pytest.mark.asyncio
async def test_a_non_http_answer_is_passed_through():
    """Icecast's `ICY 200 OK`."""

    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"ICY 200 OK\r\nicy-name: x\r\n\r\naudio")
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    async with guard([url]) as proxy:
        answer = await ask(proxy, f"GET {url}/ HTTP/1.1\r\n\r\n".encode())
    server.close()
    assert answer == b"ICY 200 OK\r\nicy-name: x\r\n\r\naudio"


@pytest.mark.asyncio
async def test_the_guard_goes_when_the_tool_does():
    # Not FFmpeg, which CI's runners don't have
    process = await start_tool(
        [str(BIN / "yt-dlp"), "--version"], [], stdout=asyncio.subprocess.DEVNULL
    )
    assert guarded_tools._running
    await process.wait()
    async with asyncio.timeout(5):
        while guarded_tools._running:
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("dvr_mode", [True, False])
async def test_a_recording_never_follows_a_redirect_inside(dvr_mode, media, tmp_path):
    async with Server() as own, Server() as private:
        pages(own, private, media)

        def config(path, **extra):
            return BroadcastConfig(
                network_id="n",
                stream_url=own.url + path,
                dvr_mode=dvr_mode,
                duration_seconds=2,
                private_origins=[own.url],
                **extra,
            )

        async def record(config):
            process = NetworkBroadcastProcess(config, str(tmp_path))
            try:
                assert await process.start()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(process.process.wait(), 10)
                return any(Path(process.hls_dir).glob("*.ts"))
            finally:
                await process.stop(graceful=False)

        assert not await record(config("/redirect.ts"))
        await record(config("/a.ts", subtitle_url=f"{private.url}/s.vtt"))
        assert private.connections == 0
        assert await record(config("/a.ts"))


@pytest.mark.asyncio
@pytest.mark.parametrize("resolver", [None, "ytdlp", "streamlink"])
async def test_a_transcode_never_follows_a_redirect_inside(
    resolver, media, monkeypatch
):
    monkeypatch.setenv("PATH", str(BIN), prepend=":")
    async with Server() as own, Server() as private:
        pages(own, private, media)
        process = SharedTranscodingProcess(
            "s",
            f"{own.url}/redirect.ts",
            "custom",
            ["-i", f"{own.url}/redirect.ts", "-c", "copy", "-f", "mpegts", "pipe:1"],
            resolver_type=resolver,
            private_origins=[own.url],
        )
        try:
            assert await process.start_process()
            await asyncio.wait_for(process.process.wait(), 30)
        finally:
            await process.cleanup()
        assert own.connections
        assert private.connections == 0


def test_a_restricted_stream_never_joins_an_unrestricted_one():
    manager = PooledStreamManager(enable_sharing=False)
    key = manager._generate_stream_key("http://p.example/1", "custom", ["-i", "x"])
    restricted = manager._generate_stream_key(
        "http://p.example/1", "custom", ["-i", "x"], private_origins=[]
    )
    assert key != restricted
