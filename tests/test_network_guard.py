"""Streams whose owner may not reach private addresses."""

import asyncio
import re
import socket
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

import api
import network_guard
from network_guard import EXTENSION, event_hooks, ip_is_private
from stream_manager import StreamManager

EDITOR = "http://192.168.1.5:36400"
PUBLIC = "93.184.216.34"
ADDRESSES = {
    "provider.example": PUBLIC,
    "cdn.example": PUBLIC,
    "inside.example": "192.168.1.20",
}


@pytest.fixture(autouse=True)
def names():
    async def getaddrinfo(self, host, port, **_):
        address = ADDRESSES.get(host, host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    with patch("asyncio.base_events.BaseEventLoop.getaddrinfo", getaddrinfo):
        yield


def guarded(handler):
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        event_hooks=event_hooks(),
    )


@pytest.mark.parametrize(
    "address,private",
    [
        ("10.0.0.1", True),
        ("127.0.0.1", True),
        ("169.254.169.254", True),
        ("172.31.0.1", True),
        ("172.32.0.1", False),
        ("192.168.0.1", True),
        ("0.0.0.0", True),
        ("255.255.255.255", True),
        ("100.64.0.1", False),
        (PUBLIC, False),
        ("::1", True),
        ("fe80::1%en0", True),
        ("fd00::1", True),
        ("::ffff:10.0.0.1", True),
        ("2606:4700::1111", False),
    ],
)
def test_private_ranges(address, private):
    assert ip_is_private(address) is private


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    ["http://192.168.1.20/admin", "http://inside.example/", "http://[::1]/"],
)
async def test_a_redirect_to_a_private_address_is_refused_unsent(target):
    seen = []

    def handler(request):
        seen.append(request.url.host)
        return httpx.Response(302, headers={"Location": target})

    async with guarded(handler) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("http://provider.example/1.ts", extensions={EXTENSION: []})
    assert seen == ["provider.example"]


@pytest.mark.asyncio
async def test_only_the_named_origins_are_reached_on_private_addresses():
    async with guarded(lambda request: httpx.Response(200)) as client:
        options = {"extensions": {EXTENSION: [EDITOR]}}
        assert (await client.get(f"{EDITOR}/dvr/1.ts", **options)).status_code == 200
        with pytest.raises(httpx.ConnectError):
            await client.get("http://192.168.1.5:8080/", **options)
        assert (await client.get("http://192.168.1.5:8080/")).status_code == 200


@pytest.mark.asyncio
async def test_a_name_that_connects_somewhere_private_is_refused():
    class Stream:
        def get_extra_info(self, name):
            return ("10.0.0.9", 80)

    def handler(request):
        return httpx.Response(200, extensions={"network_stream": Stream()})

    with patch.object(network_guard, "getproxies", return_value={}):
        async with guarded(handler) as client:
            with pytest.raises(httpx.ConnectError):
                await client.get("http://provider.example/", extensions={EXTENSION: []})


@pytest.mark.asyncio
async def test_variants_inherit_the_restriction_and_never_share_an_unrestricted_stream():
    manager = StreamManager(enable_pooling=False)
    master = "http://provider.example/master.m3u8"
    variant = "http://cdn.example/720.m3u8"
    try:
        free = await manager.get_or_create_stream(master)
        held = await manager.get_or_create_stream(master, private_origins=[EDITOR])
        assert free != held
        free_variant = await manager.get_or_create_stream(
            variant, parent_stream_id=free
        )
        held_variant = await manager.get_or_create_stream(
            variant, parent_stream_id=held
        )
        assert free_variant != held_variant
        assert manager.streams[free_variant].private_origins is None
        assert manager.streams[held_variant].private_origins == [EDITOR]
    finally:
        await manager.http_client.aclose()
        await manager.live_stream_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("restricted", [True, False])
async def test_playlists_segments_and_keys_are_held_to_it(restricted):
    manager = StreamManager(enable_pooling=False)
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, content=b"0123456789abcdef")

    manager.http_client = guarded(handler)
    inside = "http://192.168.1.20/a"
    try:
        stream_id = await manager.get_or_create_stream(
            f"{inside}.m3u8", private_origins=[] if restricted else None
        )
        assert await manager._health_check_stream(stream_id) is not restricted
        try:
            await manager.proxy_hls_key(stream_id, "client", f"{inside}.key")
        except api.HTTPException as e:
            assert restricted and e.status_code == 502
        try:
            response = await manager.proxy_hls_segment(
                stream_id, "client", f"{inside}.ts"
            )
            async for _ in response.body_iterator:
                pass
        except (httpx.HTTPError, api.HTTPException):
            assert restricted
        assert bool(seen) is not restricted
        if not restricted:
            assert len(seen) == 3
    finally:
        await manager.http_client.aclose()
        await manager.live_stream_client.aclose()


@pytest.mark.parametrize(
    "path,extra",
    [("/streams", {}), ("/transcode", {"profile": "default"})],
)
def test_the_api_takes_the_origins(path, extra):
    client = TestClient(api.app)
    api.app.dependency_overrides[api.verify_token] = lambda: None
    try:
        response = client.post(
            path,
            json={
                "url": "http://provider.example/guard.ts",
                "private_origins": [EDITOR],
                **extra,
            },
        )
        assert response.status_code == 200, response.text
        stream = api.stream_manager.streams[response.json()["stream_id"]]
        assert stream.private_origins == [EDITOR]
    finally:
        api.app.dependency_overrides.clear()


INSIDE = "http://192.168.1.20"
MASTER = f"""#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1
{INSIDE}/variant.m3u8
"""
MEDIA = f"""#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-KEY:METHOD=AES-128,URI="{INSIDE}/a.key"
#EXTINF:6,
{INSIDE}/a.ts
#EXTINF:6,
{EDITOR}/own.ts
"""
MPD = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet>
<Representation id="1"><BaseURL>{INSIDE}/dash/</BaseURL>
<SegmentTemplate media="$Number$.m4s"/></Representation>
<Representation id="2"><SegmentList><SegmentURL media="{INSIDE}/b.m4s"/></SegmentList>
</Representation></AdaptationSet></Period></MPD>"""


@pytest.fixture
def upstream():
    """The app on a mock provider: the client, and what reached a private address."""
    reached = []

    def handler(request):
        if request.url.host.startswith("192.168."):
            reached.append(str(request.url))
        for path, body in (
            ("/master.m3u8", MASTER),
            ("/media.m3u8", MEDIA),
            ("/m.mpd", MPD),
        ):
            if request.url.path == path:
                return httpx.Response(200, text=body)
        return httpx.Response(200, content=b"0123456789abcdef")

    manager = api.stream_manager
    before, manager.http_client = manager.http_client, guarded(handler)
    api.app.dependency_overrides[api.verify_token] = lambda: None
    try:
        yield TestClient(api.app, raise_server_exceptions=False), reached
    finally:
        api.app.dependency_overrides.clear()
        manager.http_client = before
        manager.streams.clear()
        manager.clients.clear()


def links_of(client, url, origins):
    kind, name = ("dash", "manifest.mpd") if ".mpd" in url else ("hls", "playlist.m3u8")
    body = {"url": url}
    if origins is not None:
        body["private_origins"] = origins
    stream_id = client.post("/streams", json=body).json()["stream_id"]
    text = client.get(f"/{kind}/{stream_id}/{name}").text
    found = re.findall(rf"/{kind}/{stream_id}/[^\s\"<]+", text)
    links = [link.replace("&amp;", "&") for link in found]
    assert links, text
    return [f"{link}1.m4s" if link.endswith("/") else link for link in links]


def expire():
    """Everyone left long ago, and the periodic cleanup ran."""
    manager = api.stream_manager
    past = datetime.now(timezone.utc) - timedelta(days=1)
    for client in manager.clients.values():
        client.last_access = client.last_data_time = past
    for stream in manager.streams.values():
        stream.created_at = stream.last_access = past

    async def clean():
        await manager._cleanup_inactive_clients()
        await manager._cleanup_inactive_streams()

    asyncio.run(clean())
    assert not manager.streams and not manager.clients


def fetch(client, link):
    try:
        return client.get(link).content
    except httpx.HTTPError:
        return b""


@pytest.mark.parametrize("gone", [False, True])
@pytest.mark.parametrize("path", ["media.m3u8", "master.m3u8", "m.mpd"])
def test_a_link_stays_held_once_its_stream_is_gone(upstream, path, gone):
    client, reached = upstream
    links = links_of(client, f"http://provider.example/{path}", [EDITOR])
    if gone:
        expire()
    for link in links:
        fetch(client, link)
    # The editor's own address stays reachable, from the link alone too
    assert reached == ([f"{EDITOR}/own.ts"] if path == "media.m3u8" else [])
    assert not any("192.168.1.5" in link.split("url=")[0] for link in links)


@pytest.mark.parametrize("path", ["media.m3u8", "master.m3u8", "m.mpd"])
def test_a_links_guard_cannot_be_removed_or_changed(upstream, path):
    client, reached = upstream
    with patch.object(api.settings, "API_TOKEN", api.settings.API_TOKEN or "secret"):
        # Signed under the key of the moment
        api.app.dependency_overrides[api.verify_token] = lambda: None
        links = links_of(client, f"http://provider.example/{path}", [EDITOR])
        api.app.dependency_overrides.clear()
        expire()
        for link in links:
            for swap in ("", "origin"):
                if ".public/" in link:
                    forged = link.replace(".public/", f".{swap}/" if swap else "/")
                elif "&guard=public" in link:
                    forged = link.replace(
                        "&guard=public", f"&guard={swap}" if swap else ""
                    )
                else:
                    continue
                assert client.get(forged).status_code in (401, 403), forged
    assert reached == []


def test_an_unrestricted_streams_links_are_unchanged(upstream):
    client, reached = upstream
    links = links_of(client, "http://provider.example/media.m3u8", None)
    assert not any("guard" in link for link in links)
    expire()
    for link in links:
        assert fetch(client, link)
    assert len(reached) == 3
