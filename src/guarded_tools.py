"""Runs FFmpeg, yt-dlp and Streamlink held to a stream's private-address rule.

The tools follow redirects and playlists on their own, out of reach of the hooks in
network_guard. For a restricted stream each one is started behind its own small HTTP proxy
on loopback, which resolves every host it asks for, refuses the private ones, and connects to
the very address it checked. The proxy lives as long as the tool does.
"""

import asyncio
import base64
import logging
import os
import re
import socket
import ssl
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies, proxy_bypass

from network_guard import PrivateAddressError, public_addresses, url_origins

logger = logging.getLogger(__name__)

# What a restricted FFmpeg input may open: HTTP, which the proxy sees, and what it's built on.
# RTSP, RTMP, UDP and the like would go around the proxy; `file` would read the host's files.
FFMPEG_PROTOCOLS = "http,https,httpproxy,tcp,tls,crypto,data,pipe,fd"

_HEAD_LIMIT = 256 * 1024
_HEAD_TIMEOUT = 30.0
_CONNECT_TIMEOUT = 15.0
_CHUNK = 64 * 1024

# A profile's own network options. They'd bypass the guard or stop the tool reaching it on
# loopback, so the guard applies them instead.
_PROXY_OPTIONS = {
    "yt-dlp": ("--proxy", "--geo-verification-proxy"),
    "streamlink": ("--http-proxy", "--https-proxy"),
    "ffmpeg": ("-http_proxy",),
}
_SOURCE_OPTIONS = ("--source-address", "--interface")
_FAMILY_FLAGS = {
    "-4": socket.AF_INET,
    "--force-ipv4": socket.AF_INET,
    "--ipv4": socket.AF_INET,
    "-6": socket.AF_INET6,
    "--force-ipv6": socket.AF_INET6,
    "--ipv6": socket.AF_INET6,
}
_PROXY_VARIABLES = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}

_running: Set["asyncio.Task[None]"] = set()


class RefusedError(Exception):
    """The guard won't make this connection."""


@dataclass
class Route:
    """How the guard itself reaches the network."""

    # The profile's own proxy, and whether its author may name one on a private address
    proxy: Optional[str] = None
    trusted: bool = True
    family: int = socket.AF_UNSPEC
    source: Optional[str] = None


class GuardProxy:
    """An HTTP proxy on loopback for one tool, open only to what its stream may reach."""

    def __init__(self, origins: List[str], route: Optional[Route] = None):
        self._origins = url_origins(origins)
        self._route = route or Route()
        self._server: Optional[asyncio.AbstractServer] = None
        self._connections: Set["asyncio.Task[Any]"] = set()

    async def start(self) -> str:
        self._server = await asyncio.start_server(
            self._serve, "127.0.0.1", 0, limit=_HEAD_LIMIT
        )
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        connections = list(self._connections)
        for connection in connections:
            connection.cancel()
        await asyncio.gather(*connections, return_exceptions=True)

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        try:
            await self._handle(reader, writer)
        except asyncio.CancelledError:
            pass  # The tool is gone
        except (PrivateAddressError, RefusedError) as e:
            logger.warning(f"Refused a restricted stream's request: {e}")
            await self._answer(writer, "403 Forbidden")
        except (OSError, EOFError, asyncio.TimeoutError, ValueError) as e:
            logger.debug(f"A restricted stream's request failed: {e!r}")
            await self._answer(writer, "502 Bad Gateway")
        finally:
            self._connections.discard(task)
            writer.close()

    @staticmethod
    async def _answer(writer: asyncio.StreamWriter, status: str) -> None:
        try:
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
            )
            await writer.drain()
        except OSError:
            pass

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = await _read_head(reader)
        request, *headers = head[:-4].split(b"\r\n")
        method, target, version = request.decode("latin-1").split(" ")

        if method == "CONNECT":
            host, port = _host_and_port(target, 443)
            remote = await self._connect("https", host, port, tunnel=True)
            greeting = b""
            reply = b"HTTP/1.1 200 Connection established\r\n\r\n"
        else:
            match = re.fullmatch(r"(?i:http)://([^/?#]+)([^#]*).*", target)
            if match is None:
                raise RefusedError("not an http(s) request")
            host, port = _host_and_port(match[1].rpartition("@")[2], 80)
            remote = await self._connect("http", host, port, tunnel=False)
            path = match[2] if match[2].startswith("/") else f"/{match[2]}"
            # One request per connection: a client reuses one to a proxy for other hosts too
            dropped = (b"connection", b"proxy-connection", b"proxy-authorization")
            kept = [
                line
                for line in headers
                if line.split(b":", 1)[0].strip().lower() not in dropped
            ]
            if remote.proxy_auth:
                kept.append(remote.proxy_auth)
            line = f"{method} {target if remote.via_proxy else path} {version}"
            greeting = b"\r\n".join(
                [line.encode("latin-1"), *kept, b"Connection: close", b"", b""]
            )
            reply = None

        try:
            if greeting:
                remote.writer.write(greeting)
                await remote.writer.drain()
            if reply is not None:
                writer.write(reply)
                await writer.drain()
            await _first_done(
                _copy(reader, remote.writer),
                _copy(remote.reader, writer, response=reply is None),
            )
        finally:
            remote.writer.close()

    async def _connect(
        self, scheme: str, host: str, port: int, tunnel: bool
    ) -> "_Remote":
        own = (scheme, host.lower(), port) in self._origins
        family = self._route.family
        # Checked even when a proxy will resolve the name again itself
        addresses = await public_addresses(host, allow_private=own, family=family)

        proxy, trusted = self._route.proxy, self._route.trusted
        if proxy is None and not proxy_bypass(f"{host}:{port}"):
            # The server's own, set by whoever runs it
            proxy, trusted = getproxies().get(scheme), True
        if not proxy:
            return _Remote(*await self._open(addresses, port))

        parsed = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise RefusedError(
                f"a stream kept from private addresses can't use a {parsed.scheme} proxy, "
                "only an HTTP one"
            )
        secure = parsed.scheme == "https"
        reader, writer = await self._open(
            await public_addresses(parsed.hostname, allow_private=trusted),
            parsed.port or (443 if secure else 80),
            parsed.hostname if secure else None,
        )
        auth = b""
        if parsed.username is not None:
            login = f"{unquote(parsed.username)}:{unquote(parsed.password or '')}"
            auth = b"Proxy-Authorization: Basic " + base64.b64encode(login.encode())
        if tunnel:
            try:
                name = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
                lines = [f"CONNECT {name} HTTP/1.1".encode(), f"Host: {name}".encode()]
                writer.write(
                    b"\r\n".join([*lines, *([auth] if auth else []), b"", b""])
                )
                await writer.drain()
                status = (await _read_head(reader)).split(b" ", 2)[1]
                if status != b"200":
                    raise OSError(f"the upstream proxy answered {status!r}")
            except BaseException:
                writer.close()
                raise
        return _Remote(reader, writer, via_proxy=not tunnel, proxy_auth=auth)

    async def _open(
        self, addresses: List[str], port: int, tls_name: Optional[str] = None
    ) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to the first address that answers."""
        failure: Exception = OSError("no address to connect to")
        source = self._route.source
        for address in addresses:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(
                        address,
                        port,
                        limit=_HEAD_LIMIT,
                        ssl=ssl.create_default_context() if tls_name else None,
                        server_hostname=tls_name,
                        local_addr=(source, 0) if source else None,
                    ),
                    _CONNECT_TIMEOUT,
                )
            except (OSError, asyncio.TimeoutError) as e:
                failure = e
        raise failure


@dataclass
class _Remote:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    via_proxy: bool = False
    proxy_auth: bytes = b""


async def _read_head(reader: asyncio.StreamReader) -> bytes:
    try:
        return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _HEAD_TIMEOUT)
    except asyncio.LimitOverrunError as e:
        raise ValueError("headers too long") from e


def _host_and_port(authority: str, default: int) -> Tuple[str, int]:
    match = re.fullmatch(r"(?:\[([^\]]+)\]|([^:\[\]]+))(?::(\d*))?", authority)
    if match is None:
        raise ValueError("not a host and port")
    return match[1] or match[2], int(match[3] or default)


async def _copy(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, response: bool = False
) -> None:
    """Relay until the end. A response is marked as the connection's last."""
    if response:
        head = await _response_head(reader)
        if head.startswith(b"HTTP/") and head.endswith(b"\r\n\r\n"):
            status, *headers = head[:-4].split(b"\r\n")
            headers = [
                line
                for line in headers
                if line.split(b":", 1)[0].strip().lower()
                not in (b"connection", b"keep-alive", b"proxy-connection")
            ]
            head = b"\r\n".join([status, *headers, b"Connection: close", b"", b""])
        writer.write(head)
        await writer.drain()
    while chunk := await reader.read(_CHUNK):
        writer.write(chunk)
        await writer.drain()


async def _response_head(reader: asyncio.StreamReader) -> bytes:
    """A response's status and headers, or whatever came first when it isn't HTTP/1 (an
    Icecast server's `ICY 200 OK`). No timeout: a slow source is the tool's to give up on."""
    start = await reader.read(5)
    while start and len(start) < 5 and (more := await reader.read(5 - len(start))):
        start += more
    if start != b"HTTP/":
        return start
    try:
        return start + await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as e:
        return start + e.partial
    except asyncio.LimitOverrunError:
        return start


async def _first_done(*copies: Any) -> None:
    """Run both directions until one ends, as either side leaving ends the exchange."""
    tasks = [asyncio.ensure_future(copy) for copy in copies]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for task in done:
        error = None if task.cancelled() else task.exception()
        if error is not None:
            logger.debug(f"A restricted stream's connection ended: {error!r}")


def _tool(command: List[str]) -> str:
    return os.path.basename(command[0])


def _take_route(command: List[str], trusted: bool) -> Tuple[List[str], Route]:
    """Take a profile's network options out of the command, for the guard to apply."""
    tool = _tool(command)
    route = Route(trusted=trusted)
    proxies = _PROXY_OPTIONS[tool]
    kept = [command[0]]
    index = 1
    while index < len(command):
        token = command[index]
        index += 1
        name, equals, value = token.partition("=")
        if tool != "ffmpeg" and token in _FAMILY_FLAGS:
            route.family = _FAMILY_FLAGS[token]
            continue
        takes = name in proxies or (tool != "ffmpeg" and name in _SOURCE_OPTIONS)
        if not takes or (not equals and index >= len(command)):
            kept.append(token)
            continue
        if not equals:
            value = command[index]
            index += 1
        if name in _SOURCE_OPTIONS:
            route.source = value or None
        elif name != "--geo-verification-proxy":
            route.proxy = value
    return kept, route


def _guard_command(command: List[str], proxy: str) -> List[str]:
    """Point the tool at the guard. Its last word on an option is the one that counts."""
    tool = _tool(command)
    if tool == "yt-dlp":
        return [
            *command,
            "--proxy",
            proxy,
            "--geo-verification-proxy",
            "",
            "--downloader-args",
            f"ffmpeg_i:-protocol_whitelist {FFMPEG_PROTOCOLS}",
        ]
    if tool == "streamlink":
        # A browser some plugins start wouldn't use the proxy
        return [*command, "--http-proxy", proxy, "--webbrowser", "no"]
    guarded: List[str] = []
    for token in command:
        if token == "-i":
            guarded += ["-protocol_whitelist", FFMPEG_PROTOCOLS, "-http_proxy", proxy]
        guarded.append(token)
    return guarded


def _environment(proxy: str) -> Dict[str, str]:
    """What the tools and the programs they start read: this proxy, for every host."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if name.lower() not in _PROXY_VARIABLES
    }
    for name in ("http_proxy", "https_proxy"):
        environment[name] = environment[name.upper()] = proxy
    return environment


async def start_tool(
    command: List[str],
    origins: Optional[List[str]],
    trusted_profile: bool = True,
    **options: Any,
) -> asyncio.subprocess.Process:
    """Start FFmpeg, yt-dlp or Streamlink for a stream that may reach `origins` on private
    addresses and no others (None = no restriction).

    `trusted_profile`: whether the command's author may name a proxy on a private address.
    """
    if origins is None:
        return await asyncio.create_subprocess_exec(*command, **options)

    command, route = _take_route(command, trusted_profile)
    guard = GuardProxy(origins, route)
    try:
        proxy = await guard.start()
        process = await asyncio.create_subprocess_exec(
            *_guard_command(command, proxy), env=_environment(proxy), **options
        )
    except BaseException:
        await guard.close()
        raise

    async def close_after() -> None:
        try:
            await process.wait()
        finally:
            await guard.close()

    task = asyncio.create_task(close_after())
    _running.add(task)
    task.add_done_callback(_running.discard)
    return process
