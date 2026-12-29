"""Keeps a stream from reaching private addresses when its owner may not.

The editor checks the URLs it sends, but the proxy follows redirects and playlists on its
own, so a public URL could still lead to the local network. A request made for a restricted
stream carries the origins it may reach regardless (the editor's own), and the client hooks
here hold every hop to the rule. The tools that fetch for themselves are held to it by
guarded_tools.
"""

import asyncio
import ipaddress
import socket
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.request import getproxies

import httpx

EXTENSION = "private_origins"

# A rewritten link's guard: public addresses alone, or the link's own origin too
GUARD_PUBLIC = "public"
GUARD_OWN_ORIGIN = "origin"

_MULTICAST_AND_RESERVED = ipaddress.ip_network("224.0.0.0/3")
_PRIVATE_NETWORKS = [
    ipaddress.ip_network(network)
    for network in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
] + [_MULTICAST_AND_RESERVED]


def ip_is_private(address: str) -> bool:
    """The ranges the editor's own guard refuses. CGNAT (100.64.0.0/10) stays public."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in network for network in _PRIVATE_NETWORKS)


class PrivateAddressError(Exception):
    """A host that is, or resolves to, a private address."""


async def public_addresses(
    host: str, allow_private: bool = False, family: int = socket.AF_UNSPEC
) -> List[str]:
    """The addresses a host resolves to.

    Raises:
        PrivateAddressError: when any of them is private and `allow_private` is off.
        OSError: when it doesn't resolve.
    """
    try:
        found = await asyncio.get_running_loop().getaddrinfo(
            host, None, family=family, type=socket.SOCK_STREAM
        )
    except UnicodeError as e:
        raise OSError(f"Could not resolve {host}") from e
    addresses = [str(entry[4][0]) for entry in found]
    if not allow_private and any(ip_is_private(address) for address in addresses):
        raise PrivateAddressError(f"{host} is on a private address")
    return addresses


def fetch_options(
    stream_info: Any, url: str = "", guard: Optional[str] = None
) -> Dict[str, Any]:
    """The extra httpx arguments for a request made on behalf of a stream. A rewritten
    link's own `url` and `guard` hold it when the stream is gone."""
    origins = getattr(stream_info, "private_origins", None)
    if origins is None:
        origins = link_origins(url, guard)
    if origins is None:
        return {}
    return {"extensions": {EXTENSION: origins}}


def _origin(url: httpx.URL) -> Tuple[str, str, Optional[int]]:
    port = url.port or {"http": 80, "https": 443}.get(url.scheme)
    return url.scheme, url.host.lower(), port


def url_origins(urls: List[str]) -> Set[Tuple[str, str, Optional[int]]]:
    return {_origin(httpx.URL(url)) for url in urls}


def link_guard(url: str, origins: Optional[List[str]]) -> Optional[str]:
    """What a rewritten link says of its stream's restriction, for when it outlives the
    stream or reaches a worker that doesn't hold it. The origins themselves stay out of
    the link, which players see."""
    if origins is None:
        return None
    try:
        own = _origin(httpx.URL(url)) in url_origins(origins)
    except httpx.InvalidURL:
        own = False
    return GUARD_OWN_ORIGIN if own else GUARD_PUBLIC


def link_origins(url: str, guard: Optional[str]) -> Optional[List[str]]:
    """The origins a link's guard leaves reachable on private addresses; None = no
    restriction."""
    if not guard:
        return None
    if guard != GUARD_OWN_ORIGIN:
        return []
    parsed = httpx.URL(url)
    return [f"{parsed.scheme}://{parsed.netloc.decode('ascii')}"]


def _applies_to(request: httpx.Request) -> bool:
    origins: Optional[List[str]] = request.extensions.get(EXTENSION)
    if origins is None:
        return False
    return _origin(request.url) not in url_origins(origins)


def _refuse(request: httpx.Request) -> None:
    raise httpx.ConnectError(
        "This stream may not reach private addresses", request=request
    )


async def check_request(request: httpx.Request) -> None:
    """Request hook, run again for each redirect."""
    if not _applies_to(request):
        return
    host = request.url.host
    try:
        await public_addresses(host)
    except PrivateAddressError:
        _refuse(request)
    except OSError as e:
        raise httpx.ConnectError(f"Could not resolve {host}", request=request) from e


async def check_response(response: httpx.Response) -> None:
    """Response hook: the address connected to, in case the name resolved differently."""
    # Behind an HTTP proxy the peer is that proxy, which may well be on the local network
    if not _applies_to(response.request) or getproxies():
        return
    stream = response.extensions.get("network_stream")
    peer = stream.get_extra_info("server_addr") if stream is not None else None
    if peer and ip_is_private(str(peer[0])):
        await response.aclose()
        _refuse(response.request)


def event_hooks() -> Dict[str, List[Any]]:
    return {"request": [check_request], "response": [check_response]}
