"""Direct VOD GET must not misrepresent unsolicited partial content as a file."""

import asyncio

import anyio
import httpx
import pytest
import pytest_asyncio

import api
from config import settings
from stream_manager import StreamManager

FULL_BODY = b"abcdefgh"
FULL_RANGE = ("Content-Range", "bytes 0-7/8")
FULL_LENGTH = ("Content-Length", "8")
PARTIAL_BODY = b"efgh"
PARTIAL_RANGE = ("Content-Range", "bytes 4-7/8")
PARTIAL_LENGTH = ("Content-Length", "4")
MULTIPART = (
    b"--fixture\r\nContent-Range: bytes 0-7/8\r\n\r\nabcdefgh\r\n--fixture--\r\n"
)


class OriginBody(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data


@pytest_asyncio.fixture
async def vod_get(monkeypatch):
    monkeypatch.setattr(settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(settings, "API_TOKEN", None)
    monkeypatch.setattr(settings, "DISABLE_ASGI_DISCONNECT_MONITOR", True)
    manager = StreamManager(enable_pooling=False)
    monkeypatch.setattr(api, "stream_manager", manager)
    await manager.http_client.aclose()
    await manager.live_stream_client.aclose()

    async def get(
        headers, body, *, requested_range=None, source_range=None, app=api.app
    ):
        stream_id = await manager.get_or_create_stream(
            "https://origin.test/movie.mp4",
            headers={"Range": source_range} if source_range else None,
        )
        requests = []

        def origin(request):
            requests.append((request.method, request.headers.get_list("range")))
            # stream= preserves missing or duplicate framing fields as supplied.
            stream = (
                body if isinstance(body, httpx.AsyncByteStream) else OriginBody(body)
            )
            return httpx.Response(206, headers=headers, stream=stream)

        manager.http_client = httpx.AsyncClient(transport=httpx.MockTransport(origin))
        client_headers = {} if requested_range is None else {"Range": requested_range}
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://proxy.test"
            ) as client:
                return await client.get(f"/stream/{stream_id}", headers=client_headers)
        finally:
            upstream_range = requested_range or source_range
            expected_range = [] if upstream_range is None else [upstream_range]
            assert requests == [("GET", expected_range)]

    try:
        yield get
    finally:
        await manager.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "encoding", [[], [("Content-Encoding", "identity")]], ids=["absent", "identity"]
)
async def test_complete_unsolicited_206_is_returned_as_200(vod_get, encoding):
    response = await vod_get([FULL_RANGE, FULL_LENGTH, *encoding], FULL_BODY)

    assert response.status_code == 200
    assert response.headers.get_list("content-length") == ["8"]
    assert "content-range" not in response.headers
    # ASGITransport returns only after the app sends the final body message.
    assert response.content == b"abcdefgh"


@pytest.mark.asyncio
async def test_source_range_does_not_make_a_client_request_partial(vod_get):
    response = await vod_get(
        [PARTIAL_RANGE, PARTIAL_LENGTH], PARTIAL_BODY, source_range="bytes=4-7"
    )
    assert response.status_code == 502
    assert PARTIAL_BODY not in response.content


@pytest.mark.asyncio
async def test_requested_vod_range_keeps_206(vod_get):
    response = await vod_get(
        [PARTIAL_RANGE, PARTIAL_LENGTH], PARTIAL_BODY, requested_range="bytes=4-7"
    )

    assert response.status_code == 206
    assert response.headers.get_list("content-range") == ["bytes 4-7/8"]
    assert response.headers.get_list("content-length") == ["4"]
    assert response.content == b"efgh"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "body"),
    [
        pytest.param(
            [PARTIAL_RANGE, PARTIAL_LENGTH], PARTIAL_BODY, id="actual-partial"
        ),
        pytest.param(
            [("Content-Range", "bytes 0-3/8"), PARTIAL_LENGTH], b"abcd", id="prefix"
        ),
        pytest.param(
            [("Content-Range", "bytes 0-7/*"), FULL_LENGTH],
            FULL_BODY,
            id="unknown-total",
        ),
        pytest.param([FULL_RANGE], FULL_BODY, id="missing-length"),
        pytest.param([FULL_LENGTH], FULL_BODY, id="missing-content-range"),
        pytest.param(
            [FULL_RANGE, PARTIAL_LENGTH], PARTIAL_BODY, id="conflicting-length"
        ),
        pytest.param(
            [FULL_RANGE, FULL_RANGE, FULL_LENGTH], FULL_BODY, id="duplicate-range"
        ),
        pytest.param(
            [FULL_RANGE, FULL_LENGTH, FULL_LENGTH], FULL_BODY, id="duplicate-length"
        ),
        pytest.param(
            # Keep bytes and length coherent; only Content-Encoding is disallowed.
            [FULL_RANGE, FULL_LENGTH, ("Content-Encoding", "fixture")],
            FULL_BODY,
            id="non-identity",
        ),
        pytest.param(
            [FULL_RANGE, FULL_LENGTH, ("Transfer-Encoding", "chunked")],
            FULL_BODY,
            id="transfer-encoding",
        ),
        pytest.param(
            [
                ("Content-Range", f"bytes 0-{len(MULTIPART) - 1}/{len(MULTIPART)}"),
                ("Content-Length", str(len(MULTIPART))),
                ("Content-Type", "multipart/byteranges; boundary=fixture"),
            ],
            MULTIPART,
            id="multipart",
        ),
    ],
)
async def test_unproven_unsolicited_206_is_not_returned_as_200(vod_get, headers, body):
    response = await vod_get(headers, body)

    assert response.status_code != 200, (
        f"Unsolicited 206 became 200 with {response.content!r} and "
        f"Content-Range {response.headers.get('content-range')!r}"
    )


@pytest.mark.asyncio
async def test_short_unsolicited_206_does_not_finish_as_200(vod_get):
    status = None
    finished = False

    async def observe_eof(scope, receive, send):
        async def record(message):
            nonlocal status, finished
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and not message.get(
                "more_body"
            ):
                finished = True
            await send(message)

        await api.app(scope, receive, record)

    try:
        await vod_get(
            [("Content-Range", "bytes 0-65535/65536"), ("Content-Length", "65536")],
            b"x" * 32768,
            app=observe_eof,
        )
    except AssertionError:
        raise
    except Exception:
        # Aborting an already-started response is valid if it sends no clean EOF.
        if status != 200 or finished:
            raise

    assert status != 200 or not finished, "Truncated VOD completed an ASGI 200 response"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra_byte", [True, False], ids=["overlong", "late-read-error"]
)
async def test_unsolicited_206_holds_back_full_length_until_clean_eof(
    vod_get, extra_byte
):
    class LateOriginFailure(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * 32768
            yield b"y" * 32768
            if extra_byte:
                yield b"z"
            else:
                raise ConnectionResetError("Origin failed after the advertised bytes")

    status = None
    finished = False
    sent = 0

    async def observe_eof(scope, receive, send):
        async def record(message):
            nonlocal status, finished, sent
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                sent += len(message.get("body", b""))
                finished = not message.get("more_body", False)
            await send(message)

        await api.app(scope, receive, record)

    try:
        await vod_get(
            [("Content-Range", "bytes 0-65535/65536"), ("Content-Length", "65536")],
            LateOriginFailure(),
            app=observe_eof,
        )
    except AssertionError:
        raise
    except Exception:
        if status != 200 or finished:
            raise

    assert status == 200, "The first chunk should stream before the origin ends"
    assert 0 < sent < 65536, "Unverified VOD reached the advertised length"
    assert not finished, "Unverified VOD completed an ASGI 200 response"


@pytest.mark.asyncio
@pytest.mark.parametrize("at_close", [False, True], ids=["prefetch", "header-close"])
async def test_cancelled_unsolicited_206_releases_origin_and_client(vod_get, at_close):
    suspended = asyncio.Event()
    release_close = asyncio.Event()
    closed = asyncio.Event()
    sent = []

    class PausedOrigin(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * 32768
            suspended.set()
            await anyio.sleep_forever()

        async def aclose(self):
            if at_close:
                suspended.set()
                await release_close.wait()
            await anyio.lowlevel.checkpoint()
            closed.set()

    async def observe_response(scope, receive, send):
        async def record(message):
            sent.append(message)
            await send(message)

        await api.app(scope, receive, record)

    headers = (
        [PARTIAL_RANGE, PARTIAL_LENGTH]
        if at_close
        else [("Content-Range", "bytes 0-32767/32768"), ("Content-Length", "32768")]
    )
    request_scope = anyio.CancelScope()

    async def get():
        with request_scope:
            await vod_get(headers, PausedOrigin(), app=observe_response)

    task = asyncio.create_task(get())
    try:
        await asyncio.wait_for(suspended.wait(), timeout=2)
        manager = api.stream_manager
        (client_id,) = manager.clients
        connection_id = manager.clients[client_id].active_connection_id
        stream_id = manager.clients[client_id].stream_id
        assert connection_id in manager.connection_cancel_events
        assert client_id in manager.stream_clients[stream_id]
        assert not sent, "Cancellation must occur before response start"

        request_scope.cancel()
        release_close.set()
        await asyncio.wait_for(task, timeout=2)

        assert client_id not in manager.clients, (
            "Cancelled request left a tracked client"
        )
        assert connection_id not in manager.connection_cancel_events
        assert client_id not in manager.stream_clients.get(stream_id, ())
        assert client_id not in manager.streams[stream_id].connected_clients
        assert manager.streams[stream_id].client_count == 0
        assert closed.is_set(), "Cancelled request did not close the origin response"
        if at_close:
            assert all(
                msg["type"] != "http.response.start" or msg["status"] == 502
                for msg in sent
            ), "Rejected origin response must not start a successful response"
        else:
            assert not sent, "Cancellation while prefetching must not start a response"
    finally:
        if not task.done():
            release_close.set()
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
