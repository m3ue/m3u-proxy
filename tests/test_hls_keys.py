"""HLS URIs are rewritten by the tag they come from, not their extension (#79).

Keys (EXT-X-KEY, EXT-X-SESSION-KEY) go through a signed key route, and variant,
rendition and I-frame playlist URIs always go through the playlist route.
"""

import os
import sys
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import httpx
import pytest
import pytest_asyncio
from fastapi.responses import Response
from fastapi.testclient import TestClient

import api
from stream_manager import MAX_HLS_KEY_BYTES, M3U8Processor, StreamManager
from url_signing import ROLE_HLS_KEY, ROLE_HLS_SEGMENT, hls_playlist_role, verify_url

ORIGIN = "https://origin.test/live/"
KEY_BYTES = bytes(range(16))

ENCRYPTED_MEDIA = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:4
#EXT-X-KEY:METHOD=AES-128,URI="key.bin?token=a%2Fb&exp=1",IV=0x00000000000000000000000000000001
#EXTINF:4,
seg1.ts
#EXT-X-KEY:METHOD=NONE
#EXTINF:4,
seg2.ts
#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://fairplay-asset",KEYFORMAT="com.apple.streamingkeydelivery",KEYFORMATVERSIONS="1"
#EXTINF:4,
seg3.ts
#EXT-X-KEY:METHOD=AES-128,URI="https://keys.test/k2"
#EXTINF:4,
seg4.ts
"""

MASTER = """#EXTM3U
#EXT-X-SESSION-KEY:METHOD=AES-128,URI="session.key"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="en",URI="audio/en.m3u"
#EXT-X-STREAM-INF:BANDWIDTH=1000,AUDIO="a"
variant?channel=1
#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=100,URI="iframe/index"
"""


def _query(url: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


def _uri_attr(line: str) -> str:
    return line.split('URI="', 1)[1].split('"', 1)[0]


def _process(content, parent=None):
    processor = M3U8Processor(
        "/hls/s1", "client-1", parent_stream_id=parent, stream_id="s1"
    )
    return processor.process_playlist(content, "/hls/s1", ORIGIN)


class TestKeyRewrite:
    def test_keys_route_through_signed_key_route(self):
        result = _process(ENCRYPTED_MEDIA)
        keys = [line for line in result.splitlines() if "EXT-X-KEY" in line]

        relative, none, fairplay, absolute = keys
        for line, target in (
            (relative, ORIGIN + "key.bin?token=a%2Fb&exp=1"),
            (absolute, "https://keys.test/k2"),
        ):
            uri = _uri_attr(line)
            assert uri.startswith("/hls/s1/key?")
            params = _query(uri)
            # Percent-encoding and query of the source key URI survive exactly
            assert params["url"] == target
            assert verify_url(target, params["sig"], stream_id="s1", role=ROLE_HLS_KEY)
            assert not verify_url(
                target, params["sig"], stream_id="s1", role=ROLE_HLS_SEGMENT
            )

        assert "IV=0x00000000000000000000000000000001" in relative
        assert none == "#EXT-X-KEY:METHOD=NONE"
        assert 'URI="skd://fairplay-asset"' in fairplay

    def test_segments_still_use_segment_routes(self):
        result = _process(ENCRYPTED_MEDIA)
        segments = [line for line in result.splitlines() if "/segment" in line]
        assert len(segments) == 4
        assert all(line.startswith("/hls/s1/segment.ts?") for line in segments)

    def test_session_key_is_rewritten(self):
        result = _process(MASTER, parent="s1")
        line = next(line for line in result.splitlines() if "SESSION-KEY" in line)
        params = _query(_uri_attr(line))
        assert params["url"] == ORIGIN + "session.key"
        assert verify_url(
            params["url"], params["sig"], stream_id="s1", role=ROLE_HLS_KEY
        )


class TestPlaylistRoles:
    def _playlist_params(self, uri):
        assert uri.startswith("/hls/s1/playlist.m3u8?"), uri
        params = _query(uri)
        assert params["parent"] == "s1"
        assert verify_url(
            params["url"],
            params["sig"],
            stream_id="s1",
            role=hls_playlist_role("s1"),
        )
        return params

    def test_extensionless_variant_is_a_playlist(self):
        result = _process(MASTER, parent="s1")
        lines = result.splitlines()
        variant = lines[lines.index(next(x for x in lines if "STREAM-INF:" in x)) + 1]
        assert self._playlist_params(variant)["url"] == ORIGIN + "variant?channel=1"

    def test_m3u_rendition_is_a_playlist(self):
        result = _process(MASTER, parent="s1")
        line = next(line for line in result.splitlines() if "EXT-X-MEDIA" in line)
        params = self._playlist_params(_uri_attr(line))
        assert params["url"] == ORIGIN + "audio/en.m3u"

    def test_iframe_playlist_is_a_playlist(self):
        result = _process(MASTER, parent="s1")
        line = next(line for line in result.splitlines() if "I-FRAME" in line)
        params = self._playlist_params(_uri_attr(line))
        assert params["url"] == ORIGIN + "iframe/index"

    def test_m3u8_media_entry_still_routes_as_a_playlist(self):
        """Unchanged from the extension-based rewrite, for providers that list
        child playlists as media entries."""
        playlist = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nchild.m3u8?n=1\n"
        line = next(line for line in _process(playlist).splitlines() if "/hls/" in line)
        assert line.startswith("/hls/s1/playlist.m3u8?")

    def test_extensionless_media_entry_is_a_segment(self):
        playlist = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nchunk?n=1\n"
        line = next(line for line in _process(playlist).splitlines() if "/hls/" in line)
        assert line.startswith("/hls/s1/segment.ts?")


@pytest.fixture
def mocked_client():
    with patch("api.stream_manager") as sm:
        sm.proxy_hls_key = AsyncMock(
            return_value=Response(KEY_BYTES, media_type="application/octet-stream")
        )
        sm.proxy_hls_segment = AsyncMock()
        sm.register_client = AsyncMock()
        yield TestClient(api.app), sm


def _signed(url, role, stream_id="s1"):
    from url_signing import sign_url

    return sign_url(url, stream_id=stream_id, role=role)


class TestKeyRoute:
    KEY = ORIGIN + "key.bin"

    def test_signed_key_is_proxied(self, mocked_client):
        client, sm = mocked_client
        resp = client.get(
            "/hls/s1/key",
            params={
                "client_id": "c",
                "url": self.KEY,
                "sig": _signed(self.KEY, ROLE_HLS_KEY),
            },
        )
        assert resp.status_code == 200
        assert resp.content == KEY_BYTES
        assert sm.proxy_hls_key.await_args.args == ("s1", "c", self.KEY)

    @pytest.mark.parametrize(
        "sig",
        [
            None,
            _signed(KEY, ROLE_HLS_SEGMENT),
            _signed(KEY, ROLE_HLS_KEY, stream_id="other"),
            _signed(ORIGIN + "other.bin", ROLE_HLS_KEY),
        ],
        ids=["unsigned", "segment-signature", "other-stream", "other-url"],
    )
    def test_invalid_signature_is_rejected_before_any_fetch(self, mocked_client, sig):
        client, sm = mocked_client
        params = {"client_id": "c", "url": self.KEY}
        if sig:
            params["sig"] = sig
        resp = client.get("/hls/s1/key", params=params)
        assert resp.status_code == 403
        sm.proxy_hls_key.assert_not_awaited()

    def test_segment_route_rejects_key_signature(self, mocked_client):
        client, sm = mocked_client
        resp = client.get(
            "/hls/s1/segment.ts",
            params={
                "client_id": "c",
                "url": self.KEY,
                "sig": _signed(self.KEY, ROLE_HLS_KEY),
            },
        )
        assert resp.status_code == 403
        sm.proxy_hls_segment.assert_not_awaited()


class TestEndToEnd:
    """Real StreamManager and routes; only the provider is mocked."""

    @pytest_asyncio.fixture
    async def proxy(self, monkeypatch):
        monkeypatch.setattr(api.settings, "ROOT_PATH", "")
        requests = []
        routes = {}

        def upstream(request):
            requests.append(request)
            handler = routes.get(request.url.path)
            if handler is None:
                return httpx.Response(404)
            return handler(request)

        manager = StreamManager()
        await manager.http_client.aclose()
        manager.http_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        monkeypatch.setattr(api, "stream_manager", manager)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://proxy"
        )
        try:
            yield manager, client, routes, requests
        finally:
            await client.aclose()
            await manager.stop()

    @staticmethod
    def _key_link(playlist_text):
        line = next(x for x in playlist_text.splitlines() if "EXT-X-KEY" in x)
        return _uri_attr(line)

    @pytest.mark.asyncio
    async def test_key_bytes_come_back_exactly_with_stream_headers(self, proxy):
        manager, client, routes, requests = proxy
        routes["/live/index.m3u8"] = lambda r: httpx.Response(
            200,
            text=(
                "#EXTM3U\n#EXT-X-TARGETDURATION:4\n"
                '#EXT-X-KEY:METHOD=AES-128,URI="key.bin?token=a%2Fb"\n'
                "#EXTINF:4,\nseg1.ts\n"
            ),
        )
        routes["/live/key.bin"] = lambda r: httpx.Response(200, content=KEY_BYTES)
        stream_id = await manager.get_or_create_stream(
            "https://origin.test/live/index.m3u8",
            user_agent="provider-agent",
            headers={"Authorization": "Bearer synthetic"},
        )

        playlist = await client.get(f"/hls/{stream_id}/playlist.m3u8")
        resp = await client.get(self._key_link(playlist.text))

        assert resp.status_code == 200
        assert resp.content == KEY_BYTES
        assert resp.headers["cache-control"] == "no-store"
        key_request = requests[-1]
        assert key_request.url.path == "/live/key.bin"
        assert key_request.url.query == b"token=a%2Fb"
        assert key_request.headers["authorization"] == "Bearer synthetic"
        assert key_request.headers["user-agent"] == "provider-agent"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "upstream, expected",
        [
            (lambda r: httpx.Response(403), 403),
            (lambda r: httpx.Response(404), 404),
            (lambda r: httpx.Response(500), 502),
            (
                lambda r: httpx.Response(200, content=b"x" * (MAX_HLS_KEY_BYTES + 1)),
                502,
            ),
        ],
        ids=["forbidden", "not-found", "server-error", "too-large"],
    )
    async def test_key_errors(self, proxy, upstream, expected):
        manager, client, routes, _ = proxy
        routes["/live/index.m3u8"] = lambda r: httpx.Response(
            200,
            text=(
                "#EXTM3U\n#EXT-X-TARGETDURATION:4\n"
                '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n#EXTINF:4,\nseg1.ts\n'
            ),
        )
        routes["/live/key.bin"] = upstream
        stream_id = await manager.get_or_create_stream(
            "https://origin.test/live/index.m3u8"
        )

        playlist = await client.get(f"/hls/{stream_id}/playlist.m3u8")
        resp = await client.get(self._key_link(playlist.text))

        assert resp.status_code == expected

    @pytest.mark.asyncio
    async def test_extensionless_variant_returns_a_rewritten_child(self, proxy):
        manager, client, routes, _ = proxy
        routes["/live/master.m3u8"] = lambda r: httpx.Response(
            200,
            text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nvariant?channel=1\n",
        )
        routes["/live/variant"] = lambda r: httpx.Response(
            200, text="#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nseg.ts\n"
        )
        stream_id = await manager.get_or_create_stream(
            "https://origin.test/live/master.m3u8"
        )

        master = await client.get(f"/hls/{stream_id}/playlist.m3u8")
        variant_link = next(
            x for x in master.text.splitlines() if x.startswith("/hls/")
        )
        child = await client.get(variant_link)

        assert child.status_code == 200
        assert child.headers["content-type"].startswith("application/vnd.apple.mpegurl")
        assert "/segment.ts?" in child.text

    @pytest.mark.asyncio
    async def test_key_for_a_stream_held_by_another_worker(self, proxy):
        """Same as segments: fetched without stream headers, not refused, so a
        sibling worker on the same port can still serve the key."""
        _, client, routes, requests = proxy
        routes["/live/key.bin"] = lambda r: httpx.Response(200, content=KEY_BYTES)
        key = ORIGIN + "key.bin"
        params = {
            "client_id": "c",
            "url": key,
            "sig": _signed(key, ROLE_HLS_KEY, "elsewhere"),
        }

        resp = await client.get("/hls/elsewhere/key", params=params)

        assert resp.status_code == 200
        assert resp.content == KEY_BYTES
        assert "authorization" not in requests[-1].headers
