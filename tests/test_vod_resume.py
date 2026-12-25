"""A reconnect must continue the same VOD response at the next unread byte."""

import asyncio

import httpx
import pytest
import pytest_asyncio

from config import settings
from stream_manager import StreamManager

CHUNKS = [bytes([n]) * 32768 for n in range(4)]
BODY = b"".join(CHUNKS)
MOVIE = "https://provider.test/movie/u/p/42.mp4"
SERIES = "https://provider.test/series/u/p/42.mkv"
CATCHUP = "https://provider.test/timeshift/u/p/60/2026-12-24:23-00/42.ts"


class InterruptedBody(httpx.AsyncByteStream):
    def __init__(self, chunk, failure):
        self.chunk = chunk
        self.failure = failure
        self.closed = False

    async def __aiter__(self):
        yield self.chunk
        if self.failure == "timeout":
            await asyncio.Event().wait()
        else:
            raise self.failure("upstream interrupted")

    async def aclose(self):
        self.closed = True


@pytest_asyncio.fixture
async def manager(monkeypatch):
    monkeypatch.setattr(settings, "STREAM_RETRY_DELAY", 0)
    monkeypatch.setattr(settings, "VOD_CHUNK_TIMEOUT_SECONDS", 0.05)
    manager = StreamManager(enable_pooling=False)
    await manager.http_client.aclose()
    await manager.live_stream_client.aclose()
    yield manager
    await manager.stop()


def set_provider(manager, provider):
    transport = httpx.MockTransport(provider)
    manager.http_client = httpx.AsyncClient(transport=transport)
    manager.live_stream_client = httpx.AsyncClient(transport=transport)


@pytest.mark.parametrize("url", [MOVIE, CATCHUP])
@pytest.mark.parametrize(
    "failure", [httpx.ReadError, httpx.RemoteProtocolError, "timeout"]
)
async def test_reconnect_without_an_initial_range_continues_at_the_next_byte(
    manager, url, failure
):
    requests = []
    interrupted = InterruptedBody(CHUNKS[0], failure)

    def provider(request):
        requests.append(request.headers.get("range"))
        if len(requests) == 1:
            return httpx.Response(
                200, stream=interrupted, headers={"Content-Length": str(len(BODY))}
            )
        return httpx.Response(
            206,
            content=b"".join(CHUNKS[1:]),
            headers={"Content-Range": f"bytes 32768-{len(BODY) - 1}/{len(BODY)}"},
        )

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(url)
    response = await manager.stream_continuous_direct(sid, "player")
    assert b"".join([chunk async for chunk in response.body_iterator]) == BODY
    assert requests == [None, f"bytes=32768-{len(BODY) - 1}"]
    assert response.status_code == 200
    assert int(response.headers["content-length"]) == len(BODY)
    assert interrupted.closed


@pytest.mark.parametrize("initial_range", [None, "bytes=32768-131071"])
async def test_repeated_reconnects_keep_the_absolute_offset_and_original_end(
    manager, initial_range
):
    requests = []
    start = 32768 if initial_range else 0
    end = len(BODY) - 1
    size = end - start + 1

    def provider(request):
        requests.append(request.headers.get("range"))
        offset = start + (len(requests) - 1) * 32768
        headers = {"Content-Range": f"bytes {offset}-{end}/{len(BODY)}"}
        if len(requests) < 3:
            headers["Content-Length"] = str(end - offset + 1)
            return httpx.Response(
                206 if initial_range or len(requests) > 1 else 200,
                stream=InterruptedBody(BODY[offset : offset + 32768], httpx.ReadError),
                headers=headers,
            )
        return httpx.Response(206, content=BODY[offset : end + 1], headers=headers)

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(CATCHUP)
    response = await manager.stream_continuous_direct(
        sid, "player", range_header=initial_range
    )
    assert (
        b"".join([chunk async for chunk in response.body_iterator])
        == BODY[start : end + 1]
    )
    assert requests == [
        initial_range,
        f"bytes={start + 32768}-{end}",
        f"bytes={start + 65536}-{end}",
    ]
    assert int(response.headers["content-length"]) == size


@pytest.mark.parametrize(
    "status, headers",
    [
        (200, {"Content-Range": "bytes 0-32767/131072"}),
        (206, {"Content-Range": "bytes 0-32767/131072"}),
        (206, {"Content-Range": "bytes 65536-98303/131072"}),
        (206, {}),
        (206, {"Content-Range": "not a byte range"}),
        (206, {"Content-Range": "bytes 32768-0/131072"}),
        (206, {"Content-Range": "bytes 32768-131071/131071"}),
        (206, {"Content-Range": "bytes 32768-196607/196608"}),
        (206, {"Content-Range": "bytes 32768-131071/131072", "Content-Length": "10"}),
        (416, {"Content-Range": "bytes */131072"}),
    ],
)
async def test_an_incorrect_resume_is_closed_without_reading_or_forwarding_it(
    manager, status, headers
):
    requests = []

    class WrongBody(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            pytest.fail("An invalid resume body must not reach the player")
            yield b"unreachable"

        async def aclose(self):
            self.closed = True

    wrong = WrongBody()

    def provider(request):
        requests.append(request.headers.get("range"))
        if len(requests) == 1:
            return httpx.Response(
                200,
                stream=InterruptedBody(CHUNKS[0], httpx.RemoteProtocolError),
                headers={"Content-Length": str(len(BODY))},
            )
        return httpx.Response(status, stream=wrong, headers=headers)

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(MOVIE)
    response = await manager.stream_continuous_direct(sid, "player")
    assert b"".join([chunk async for chunk in response.body_iterator]) == CHUNKS[0]
    assert requests == [None, f"bytes=32768-{len(BODY) - 1}"]
    assert wrong.closed
    assert "player" not in manager.clients


@pytest.mark.parametrize("length_header", [True, False])
@pytest.mark.parametrize("with_etags", [True, False])
async def test_a_growing_catchup_file_can_resume_without_replaying_or_extending_the_response(
    manager, length_header, with_etags
):
    requests = []

    def provider(request):
        requests.append((request.headers.get("range"), request.headers.get("if-range")))
        if len(requests) == 1:
            headers = {"Content-Length": str(len(BODY))} if length_header else {}
            if with_etags:
                headers["ETag"] = '"v1"'
            return httpx.Response(
                200,
                stream=InterruptedBody(CHUNKS[0], httpx.ReadError),
                headers=headers,
            )
        headers = {"Content-Range": f"bytes 32768-{len(BODY) - 1}/{len(BODY) + 32768}"}
        if with_etags:
            headers["ETag"] = '"v2"'
        return httpx.Response(
            206,
            content=b"".join(CHUNKS[1:]),
            headers=headers,
        )

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(CATCHUP)
    response = await manager.stream_continuous_direct(sid, "player")
    assert b"".join([chunk async for chunk in response.body_iterator]) == BODY
    assert requests == [
        (None, None),
        (f"bytes=32768-{len(BODY) - 1}" if length_header else "bytes=32768-", None),
    ]


@pytest.mark.parametrize("url", [MOVIE, SERIES])
@pytest.mark.parametrize(
    "initial_range, initial_status",
    [(None, 200), (None, 206), ("bytes=32768-131071", 206)],
)
@pytest.mark.parametrize("resumed_etag", ['"v1"', None])
async def test_fixed_vod_resumes_with_its_initial_strong_etag(
    manager, url, initial_range, initial_status, resumed_etag
):
    requests = []
    start = 32768 if initial_range else 0
    end = len(BODY) - 1

    def provider(request):
        requests.append((request.headers.get("range"), request.headers.get("if-range")))
        if len(requests) == 1:
            return httpx.Response(
                initial_status,
                stream=InterruptedBody(BODY[start : start + 32768], httpx.ReadError),
                headers={
                    "Content-Length": str(end - start + 1),
                    "Content-Range": f"bytes {start}-{end}/{len(BODY)}",
                    "ETag": '"v1"',
                },
            )
        headers = {"Content-Range": f"bytes {start + 32768}-{end}/{len(BODY)}"}
        if resumed_etag is not None:
            headers["ETag"] = resumed_etag
        return httpx.Response(206, content=BODY[start + 32768 :], headers=headers)

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(url)
    response = await manager.stream_continuous_direct(
        sid, "player", range_header=initial_range
    )
    assert b"".join([chunk async for chunk in response.body_iterator]) == BODY[start:]
    assert requests == [(initial_range, None), (f"bytes={start + 32768}-{end}", '"v1"')]


@pytest.mark.parametrize("initial_status", [200, 206])
@pytest.mark.parametrize("resumed_etag", ['"v2"', 'W/"v1"', '"V1"', ""])
async def test_conflicting_vod_etag_is_rejected_before_reading_the_resume(
    manager, monkeypatch, initial_status, resumed_etag
):
    requests = []
    events = []
    size = 524288
    partial = b"A" * 131089

    class ReplacementBody(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            pytest.fail("A conflicting representation must not be read")
            yield b"B" * size

        async def aclose(self):
            self.closed = True

    replacement = ReplacementBody()

    async def record_event(event_type, stream_id, data):
        events.append((event_type, data))

    monkeypatch.setattr(manager, "_emit_event", record_event)

    def provider(request):
        requests.append((request.headers.get("range"), request.headers.get("if-range")))
        if len(requests) == 1:
            return httpx.Response(
                initial_status,
                stream=InterruptedBody(partial, httpx.ReadError),
                headers={
                    "Content-Range": f"bytes 0-{size - 1}/{size}",
                    "Content-Length": str(size),
                    "ETag": '"v1"',
                },
            )
        return httpx.Response(
            206,
            stream=replacement,
            headers={
                "Content-Range": f"bytes 131072-{size - 1}/{size}",
                "Content-Length": str(size - 131072),
                "ETag": resumed_etag,
            },
        )

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(MOVIE)
    response = await manager.stream_continuous_direct(sid, "player")
    assert (
        b"".join([chunk async for chunk in response.body_iterator]) == partial[:131072]
    )
    assert requests == [(None, None), (f"bytes=131072-{size - 1}", '"v1"')]
    assert replacement.closed
    assert any(
        kind == "STREAM_FAILED" and data.get("reason") == "invalid_vod_resume"
        for kind, data in events
    )
    assert "player" not in manager.clients


@pytest.mark.parametrize(
    "initial_etag", [None, 'W/"v1"', "v1", '"bad tag"', '"v1", "v2"']
)
async def test_missing_weak_or_malformed_etag_is_not_used_for_if_range(
    manager, initial_etag
):
    requests = []

    def provider(request):
        requests.append((request.headers.get("range"), request.headers.get("if-range")))
        if len(requests) == 1:
            headers = {"Content-Length": str(len(BODY))}
            if initial_etag is not None:
                headers["ETag"] = initial_etag
            return httpx.Response(
                200, stream=InterruptedBody(CHUNKS[0], httpx.ReadError), headers=headers
            )
        return httpx.Response(
            206,
            content=b"".join(CHUNKS[1:]),
            headers={
                "Content-Range": f"bytes 32768-{len(BODY) - 1}/{len(BODY)}",
                "ETag": '"v2"',
            },
        )

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(MOVIE)
    response = await manager.stream_continuous_direct(sid, "player")
    assert b"".join([chunk async for chunk in response.body_iterator]) == BODY
    assert requests == [(None, None), (f"bytes=32768-{len(BODY) - 1}", None)]


async def test_repeated_vod_recovery_retains_the_original_validator(manager):
    requests = []

    def provider(request):
        requests.append((request.headers.get("range"), request.headers.get("if-range")))
        start = (len(requests) - 1) * 32768
        headers = {"Content-Range": f"bytes {start}-{len(BODY) - 1}/{len(BODY)}"}
        if len(requests) == 1:
            headers["ETag"] = '"v1"'
        if len(requests) < 3:
            headers["Content-Length"] = str(len(BODY) - start)
            return httpx.Response(
                200 if len(requests) == 1 else 206,
                stream=InterruptedBody(BODY[start : start + 32768], httpx.ReadError),
                headers=headers,
            )
        headers["ETag"] = '"v2"'
        return httpx.Response(206, content=BODY[start:], headers=headers)

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(MOVIE)
    response = await manager.stream_continuous_direct(sid, "player")
    assert b"".join([chunk async for chunk in response.body_iterator]) == b"".join(
        CHUNKS[:2]
    )
    assert requests == [
        (None, None),
        ("bytes=32768-131071", '"v1"'),
        ("bytes=65536-131071", '"v1"'),
    ]


async def test_a_new_seek_captures_its_own_validator(manager):
    requests = []
    versions = iter(['"v1"', '"v2"'])

    def provider(request):
        range_header = request.headers.get("range")
        validator = request.headers.get("if-range")
        requests.append((range_header, validator))
        start = int(range_header.split("=")[1].split("-")[0]) if range_header else 0
        headers = {"Content-Range": f"bytes {start}-{len(BODY) - 1}/{len(BODY)}"}
        if validator is None:
            headers.update(
                {"ETag": next(versions), "Content-Length": str(len(BODY) - start)}
            )
            return httpx.Response(
                206 if range_header else 200,
                stream=InterruptedBody(BODY[start : start + 32768], httpx.ReadError),
                headers=headers,
            )
        headers["ETag"] = validator
        return httpx.Response(206, content=BODY[start:], headers=headers)

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(MOVIE)
    for initial_range, start in [(None, 0), ("bytes=65536-131071", 65536)]:
        response = await manager.stream_continuous_direct(
            sid, "player", range_header=initial_range
        )
        assert (
            b"".join([chunk async for chunk in response.body_iterator]) == BODY[start:]
        )
    assert requests == [
        (None, None),
        ("bytes=32768-131071", '"v1"'),
        ("bytes=65536-131071", None),
        ("bytes=98304-131071", '"v2"'),
    ]


@pytest.mark.parametrize(
    "initial_etag, resumed_etag",
    [
        (b'""', b'""'),
        (b'"\xe9"', b'"\xe9"'),
        (b'"\xc3\xa9"', b'"\xc3\xa9"'),
        (b'"\xc3\xa9"', b'"\xe9"'),
        (b'"\xe9"', b'"\xc3\xa9"'),
    ],
)
async def test_entity_tags_are_preserved_and_compared_as_opaque_bytes(
    manager, initial_etag, resumed_etag
):
    requests = []

    def provider(request):
        requests.append(
            [
                value
                for name, value in request.headers.raw
                if name.lower() == b"if-range"
            ]
        )
        if len(requests) == 1:
            return httpx.Response(
                200,
                stream=InterruptedBody(CHUNKS[0], httpx.ReadError),
                headers=[
                    (b"ETag", initial_etag),
                    (b"Content-Length", str(len(BODY)).encode()),
                ],
            )
        return httpx.Response(
            206,
            content=b"".join(CHUNKS[1:]),
            headers=[
                (b"ETag", resumed_etag),
                (b"Content-Range", f"bytes 32768-{len(BODY) - 1}/{len(BODY)}".encode()),
            ],
        )

    set_provider(manager, provider)
    sid = await manager.get_or_create_stream(MOVIE)
    response = await manager.stream_continuous_direct(sid, "player")
    expected = BODY if initial_etag == resumed_etag else CHUNKS[0]
    assert b"".join([chunk async for chunk in response.body_iterator]) == expected
    assert requests == [[], [initial_etag]]
