"""
Stream Manager with Separate Proxy Paths
This version implements efficient per-client proxying for continuous streams
while maintaining the shared buffer approach for HLS segments.
"""

import hashlib
import m3u8
import asyncio
import base64
import httpx
import logging
import os
import re
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from collections import deque
from contextlib import aclosing
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Set
from urllib.parse import urlparse, urljoin, quote
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass, field
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

from copy import copy
from config import settings
from live_stall import probe_primary
from network_guard import event_hooks, fetch_options, link_guard
from redis_config import shares_listener_with_workers
from ts_overlap import OverlapTrimmer, TRIM_MATCHED, TRIM_NO_MATCH
from ts_canonicalizer import TSCanonicalizer, TSCanonicalizationError
from url_signing import (
    ROLE_DASH_BASE,
    ROLE_DASH_FILE,
    ROLE_HLS_KEY,
    ROLE_HLS_SEGMENT,
    hls_playlist_role,
    sign_url,
    verify_url,
)

logger = logging.getLogger(__name__)

# Allow bursty live inputs to recover before asking for a backup.
_PRIMARY_STALL_DELAY = 5.5
_PRIMARY_LOOKUP_BUDGET = 1.0


class _DirectGenerationEnded(Exception):
    """Internal control flow: stale readers must run ordinary final cleanup."""


@dataclass
class _DirectInputRequest:
    """State shared only by raw generators within one owned input response."""

    max_attempts: int
    closing_for_recovery: bool = False
    attempts: int = 0
    client: Optional["ClientInfo"] = None
    connection_id: Optional[str] = None
    cancel_event: Optional[asyncio.Event] = None

    def is_active(self, clients, client_id) -> bool:
        return self.connection_id is None or (
            self.client is not None
            and clients.get(client_id) is self.client
            and self.client.active_connection_id == self.connection_id
            and self.cancel_event is not None
            and not self.cancel_event.is_set()
        )

    def reserve_failover(self) -> bool:
        if self.attempts >= self.max_attempts:
            return False
        self.attempts += 1
        return True


@dataclass
class ClientInfo:
    client_id: str
    created_at: datetime
    last_access: datetime
    user_agent: Optional[str] = None
    ip_address: Optional[str] = None
    # Username for tracking auth (from m3u-editor)
    username: Optional[str] = None
    stream_id: Optional[str] = None
    bytes_served: int = 0
    segments_served: int = 0
    is_connected: bool = True
    # Connection idle tracking - for monitoring long-held connections
    last_data_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    # Alert flag to prevent duplicate warnings
    idle_warning_logged: bool = False
    idle_error_logged: bool = False
    # Active connection ID - tracks the currently active streaming connection
    # Used to prevent race conditions when multiple concurrent connections share the same client_id
    active_connection_id: Optional[str] = None


@dataclass
class StreamInfo:
    stream_id: str
    original_url: str
    created_at: datetime
    last_access: datetime
    client_count: int = 0
    total_bytes_served: int = 0
    total_segments_served: int = 0
    error_count: int = 0
    is_active: bool = True
    failover_urls: List[str] = field(default_factory=list)
    failover_resolver_url: Optional[str] = None
    current_failover_index: int = -1
    current_url: Optional[str] = None
    final_playlist_url: Optional[str] = None
    user_agent: str = settings.DEFAULT_USER_AGENT
    # Track connected clients for stats
    connected_clients: Set[str] = field(default_factory=set)
    # Failover management
    failover_attempts: int = 0
    last_failover_time: Optional[datetime] = None
    connection_timeout: float = settings.DEFAULT_CONNECTION_TIMEOUT
    read_timeout: float = settings.DEFAULT_READ_TIMEOUT
    max_retries: int = settings.DEFAULT_MAX_RETRIES
    backoff_factor: float = settings.DEFAULT_BACKOFF_FACTOR
    health_check_interval: float = settings.DEFAULT_HEALTH_CHECK_INTERVAL
    last_health_check: Optional[datetime] = None
    # Failover event - signals all clients to reconnect
    failover_event: asyncio.Event = field(default_factory=asyncio.Event)
    # Stream type detection
    is_hls: bool = False
    is_dash: bool = False
    is_vod: bool = False
    is_live_continuous: bool = False
    # DASH DRM detection - set once the manifest has been fetched and parsed;
    # used to refuse FFmpeg transcoding of DRM-protected DASH content
    is_encrypted: bool = False
    # HLS variant tracking - for variant playlists that are part of a master playlist
    parent_stream_id: Optional[str] = None
    is_variant_stream: bool = False
    # Custom metadata - arbitrary key/value pairs for external identification
    metadata: Dict[str, str] = field(default_factory=dict)
    # Metadata the failover resolver returned with its URL, merged into metadata once the
    # switch to that URL takes effect (see _apply_failover_metadata)
    pending_failover_metadata: Optional[Dict[str, Any]] = None
    # The live URL the resolver last switched to: the entry a failed sticky redirect
    # reverts to, since it need not be in the static list (see _revert_stale_sticky_origin)
    resolved_entry_url: Optional[str] = field(default=None, repr=False)
    headers: Dict[str, str] = field(default_factory=dict)
    # Origins reachable on private addresses; None = no restriction (see network_guard)
    private_origins: Optional[List[str]] = None
    # Transcoding configuration
    is_transcoded: bool = False
    # Server-assigned ownership, never hydrated from request metadata.
    normalization_parent_id: Optional[str] = None
    normalization_input_id: Optional[str] = None
    transcode_profile: Optional[str] = None
    transcode_ffmpeg_args: List[str] = field(default_factory=list)
    transcode_process: Optional[asyncio.subprocess.Process] = None
    # Key used by the pooled manager to identify shared transcoding processes
    transcode_stream_key: Optional[str] = None
    # Resolver backend (streamlink / ytdlp) - when set, bypasses FFmpeg
    resolver_type: Optional[str] = None
    resolver_args: Optional[str] = None
    resolver_cookies_path: Optional[str] = (
        None  # Absolute path to Netscape-format cookies.txt on proxy host
    )
    # Strict Live TS Mode - improved handling for live MPEG-TS streams
    strict_live_ts: bool = False
    # Circuit breaker - track bad upstream endpoints temporarily
    upstream_marked_bad_until: Optional[datetime] = None
    # Track whether STREAM_STOPPED has been emitted to prevent duplicates
    stream_stopped_emitted: bool = False
    # Sticky Session Handler - lock to specific backend origin after redirects
    # Prevents playback loops from load balancers bouncing between origins
    use_sticky_session: bool = False
    # Silence detection - per-stream config overrides (None = fall back to global settings/ENV vars)
    # NOTE: Runtime monitoring state (byte windows, counters, buffers) is intentionally
    # NOT stored here. It lives in local variables inside each client's generate()
    # coroutine to prevent corruption when multiple clients share one StreamInfo.
    enable_silence_detection: Optional[bool] = None
    silence_threshold_db: Optional[float] = None
    silence_duration: Optional[float] = None
    silence_check_interval: Optional[float] = None
    silence_failover_threshold: Optional[int] = None
    silence_monitoring_grace_period: Optional[float] = None
    # Same-URL retry window on a live silent close (None = use global ENV default)
    silent_close_retry_window: Optional[float] = None
    # Effective direct-live policies, resolved once from nullable API overrides.
    end_session_on_reconnect: bool = False
    single_recovery_per_exit: bool = False
    direct_generation: int = 0
    direct_recovery_revision: int = 0
    direct_recovery_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    stall_switch_pending: bool = False
    stall_notification: Optional[asyncio.Task] = field(default=None, repr=False)
    # Last HTTP error status code from upstream - passed to failover resolver
    last_error_status_code: Optional[int] = None


@dataclass
class ProxyStats:
    total_streams: int = 0
    active_streams: int = 0
    total_clients: int = 0
    active_clients: int = 0
    total_bytes_served: int = 0
    total_segments_served: int = 0
    uptime_start: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    connection_pool_stats: Dict = field(default_factory=dict)
    failover_stats: Dict = field(default_factory=dict)


# Upper bound for a relayed HLS key response (an AES-128 key is 16 bytes)
MAX_HLS_KEY_BYTES = 64 * 1024


class M3U8Processor:
    def __init__(
        self,
        base_url: str,
        client_id: str,
        user_agent: Optional[str] = None,
        original_url: Optional[str] = None,
        parent_stream_id: Optional[str] = None,
        stream_id: str = "",
        private_origins: Optional[List[str]] = None,
    ):
        self.base_url = base_url
        self.client_id = client_id
        self.user_agent = user_agent or settings.DEFAULT_USER_AGENT
        self.original_url = original_url or base_url
        self.parent_stream_id = parent_stream_id
        # The stream whose route serves the rewritten links; signatures are bound to it
        self.stream_id = stream_id
        # The stream's restriction, which every link carries
        self.private_origins = private_origins

    def process_playlist(
        self, content: str, base_proxy_url: str, original_base_url: Optional[str] = None
    ) -> str:
        """Process M3U8 content and rewrite segment URLs using the m3u8 library."""
        try:
            playlist = m3u8.loads(content, uri=original_base_url or self.original_url)

            # Each URI is routed by the tag it came from, not by its file
            # extension: a variant named "variant?channel=1" is still a playlist,
            # and a key or I-frame playlist URI is never a media segment.
            if playlist.is_variant:
                for variant in playlist.playlists:
                    variant.uri = self._playlist_url(
                        variant.absolute_uri, base_proxy_url
                    )
                for media in playlist.media:
                    if media.uri:
                        media.uri = self._playlist_url(
                            media.absolute_uri, base_proxy_url
                        )
                for iframe in playlist.iframe_playlists:
                    if iframe.uri:
                        iframe.uri = self._playlist_url(
                            iframe.absolute_uri, base_proxy_url
                        )
                self._rewrite_keys(playlist.session_keys, base_proxy_url)
            else:
                # Track init_section objects we've already rewritten. The same
                # Initialization object is shared across all segments that follow
                # an EXT-X-MAP declaration, so we must rewrite each one only once.
                seen_init_sections = set()
                for segment in playlist.segments:
                    # Kept from the extension-based rewrite: some providers list
                    # child .m3u8 playlists as media entries, and those only play
                    # when proxied as playlists.
                    if segment.absolute_uri.split("?", 1)[0].lower().endswith(".m3u8"):
                        segment.uri = self._playlist_url(
                            segment.absolute_uri, base_proxy_url
                        )
                        continue
                    segment.uri = self._segment_url(
                        segment.absolute_uri, base_proxy_url
                    )
                    init_section = getattr(segment, "init_section", None)
                    if (
                        init_section
                        and getattr(init_section, "uri", None)
                        and id(init_section) not in seen_init_sections
                    ):
                        init_section.uri = self._segment_url(
                            init_section.absolute_uri, base_proxy_url
                        )
                        seen_init_sections.add(id(init_section))

                # Handle playlist-level segment_map (some m3u8 lib versions expose
                # the EXT-X-MAP entries here as a list). Skip objects already
                # visited via segment.init_section above.
                segment_maps = (
                    playlist.segment_map
                    if isinstance(playlist.segment_map, list)
                    else ([playlist.segment_map] if playlist.segment_map else [])
                )
                for seg_map in segment_maps:
                    if (
                        getattr(seg_map, "uri", None)
                        and id(seg_map) not in seen_init_sections
                    ):
                        seg_map.uri = self._segment_url(
                            seg_map.absolute_uri, base_proxy_url
                        )
                        seen_init_sections.add(id(seg_map))

                # Segments share these Key objects, so each is rewritten once here.
                self._rewrite_keys(playlist.keys, base_proxy_url)

            return playlist.dumps()
        except Exception as e:
            logger.error(f"Error processing M3U8 playlist: {e}")
            return content

    @staticmethod
    def _segment_kind(url: str) -> str:
        """Classify an HLS segment URL by its file extension.

        Returns the routing extension used in proxy URLs ("ts", "m4s", or "mp4").
        Defaults to "ts" for unknown extensions to preserve existing behavior.
        """
        path = url.split("?", 1)[0].lower()
        if path.endswith((".m4s", ".cmfv", ".cmfa", ".cmft")):
            return "m4s"
        if path.endswith(".mp4"):
            return "mp4"
        return "ts"

    def _rewrite_keys(self, keys, base_proxy_url: str) -> None:
        """Route EXT-X-KEY / EXT-X-SESSION-KEY URIs through the signed key route.

        Only http(s) keys are fetched by the player itself. Others, such as
        FairPlay's skd:// or a data: URI, are left for the player's own handling.
        """
        for key in keys:
            if not key or not key.uri:
                continue
            absolute = key.absolute_uri
            if urlparse(absolute).scheme.lower() not in ("http", "https"):
                continue
            key.uri = self._signed_url(f"{base_proxy_url}/key", absolute, ROLE_HLS_KEY)

    def _playlist_url(self, original_url: str, base_proxy_url: str) -> str:
        """Proxy URL for a child playlist (variant, rendition or I-frame)."""
        # The signature covers `parent` through the role.
        return self._signed_url(
            f"{base_proxy_url}/playlist.m3u8",
            original_url,
            hls_playlist_role(self.parent_stream_id),
            extra=f"&parent={self.parent_stream_id}" if self.parent_stream_id else "",
        )

    def _segment_url(self, original_url: str, base_proxy_url: str) -> str:
        """Proxy URL for a media segment or EXT-X-MAP initialization section."""
        kind = self._segment_kind(original_url)
        return self._signed_url(
            f"{base_proxy_url}/segment.{kind}", original_url, ROLE_HLS_SEGMENT
        )

    def _signed_url(
        self, route: str, original_url: str, role: str, extra: str = ""
    ) -> str:
        encoded_url = quote(original_url, safe="")
        guard = link_guard(original_url, self.private_origins)
        if guard:
            extra += f"&guard={guard}"
        signature = sign_url(
            original_url, stream_id=self.stream_id, role=role, guard=guard
        )
        return f"{route}?url={encoded_url}&client_id={self.client_id}{extra}&sig={signature}"


class DashProcessor:
    """Rewrites a DASH (MPD) manifest so segment requests route back through the proxy.

    Unlike HLS, SegmentTemplate/SegmentList entries in a DASH manifest are
    frequently URL *templates* (containing $Number$/$Time$/$RepresentationID$
    placeholders) rather than fully-resolved URLs, so they can't be rewritten
    into an opaque `?url=` query param the way HLS segments are. Instead this
    rewrites every BaseURL, at each MPD/Period/AdaptationSet/Representation
    level, to a proxy "directory" route for its fully resolved upstream URL
    (and gives the MPD one if it has none). Per RFC 3986 relative-reference
    resolution, DASH clients resolve every relative SegmentTemplate/SegmentList
    path against that BaseURL, so they end up requesting the proxy directly.
    Only references that would not resolve into the proxy (absolute,
    root-relative or "../" ones) are rewritten individually.
    """

    def __init__(
        self,
        base_url: str,
        client_id: str,
        user_agent: Optional[str] = None,
        original_url: Optional[str] = None,
        stream_id: str = "",
        private_origins: Optional[List[str]] = None,
    ):
        self.base_url = base_url
        self.client_id = client_id
        self.user_agent = user_agent or settings.DEFAULT_USER_AGENT
        self.original_url = original_url or base_url
        self.is_encrypted = False
        # The stream whose route serves the rewritten links; signatures are bound to it
        self.stream_id = stream_id
        # The stream's restriction, which every link carries
        self.private_origins = private_origins

    @staticmethod
    def encode_base(absolute_base_url: str) -> str:
        """Encode an absolute upstream directory URL into a single URL-safe path segment."""
        return base64.urlsafe_b64encode(absolute_base_url.encode()).decode().rstrip("=")

    @staticmethod
    def decode_base(token: str) -> str:
        """Reverse of encode_base."""
        padded = token + "=" * (-len(token) % 4)
        return base64.urlsafe_b64decode(padded.encode()).decode()

    @staticmethod
    def sign_base(
        absolute_base_url: str, stream_id: str, guard: Optional[str] = None
    ) -> str:
        """Encode an upstream directory URL plus its signature, and its guard if it has
        one, as one path segment (`{encoded}.{signature}[.{guard}]`; '.' never appears
        in URL-safe base64)."""
        encoded = DashProcessor.encode_base(absolute_base_url)
        signature = sign_url(
            absolute_base_url, stream_id=stream_id, role=ROLE_DASH_BASE, guard=guard
        )
        return ".".join(filter(None, (encoded, signature, guard)))

    @staticmethod
    def base_guard(token: str) -> Optional[str]:
        """The guard in a token, which verify_base has to accept first."""
        return ".".join(token.split(".")[2:]) or None

    @staticmethod
    def verify_base(token: str, stream_id: str) -> Optional[str]:
        """Reverse of sign_base. Returns the upstream base URL, or None when the
        token is malformed or its signature does not match."""
        encoded, _, rest = token.partition(".")
        signature = rest.partition(".")[0]
        try:
            absolute_base_url = DashProcessor.decode_base(encoded)
        except ValueError:
            return None
        if not verify_url(
            absolute_base_url,
            signature,
            stream_id=stream_id,
            role=ROLE_DASH_BASE,
            guard=DashProcessor.base_guard(token),
        ):
            return None
        return absolute_base_url

    def _rewrite_absolute_url(self, absolute_url: str, base_proxy_url: str) -> str:
        # Fully-qualified SegmentList <SegmentURL> entries are explicit URIs the
        # player fetches verbatim - exactly like an HLS segment line - so this
        # is byte-for-byte the HLS rewrite (M3U8Processor._signed_url):
        # ?url=<encoded>&client_id=<id>[&guard=<guard>]&sig=<signature>.
        encoded_url = quote(absolute_url, safe="")
        guard = link_guard(absolute_url, self.private_origins)
        extra = f"&guard={guard}" if guard else ""
        signature = sign_url(
            absolute_url, stream_id=self.stream_id, role=ROLE_DASH_FILE, guard=guard
        )
        return f"{base_proxy_url}/file?url={encoded_url}&client_id={self.client_id}{extra}&sig={signature}"

    def _rewrite_base(self, absolute_base_url: str, base_proxy_url: str) -> str:
        # The ONE place DASH cannot match HLS: SegmentTemplate entries are
        # placeholders ($Number$/$Time$/...) the player resolves against this
        # BaseURL per RFC 3986, and that resolution discards the BaseURL's query
        # string - so client_id cannot ride in the query the way it does on an
        # HLS segment line. It goes in the path instead (a path segment is
        # always preserved), so every resolved segment URL still carries it.
        token = self.sign_base(
            absolute_base_url,
            self.stream_id,
            link_guard(absolute_base_url, self.private_origins),
        )
        return f"{base_proxy_url}/segment/{quote(self.client_id, safe='')}/{token}/"

    def process_manifest(
        self, content: str, base_proxy_url: str, original_base_url: Optional[str] = None
    ) -> str:
        """Parse MPD XML and rewrite BaseURL and segment references."""
        try:
            manifest_base = original_base_url or self.original_url
            root = ET.fromstring(content)

            ns_uri = None
            if root.tag.startswith("{"):
                ns_uri = root.tag[1:].split("}", 1)[0]
                ET.register_namespace("", ns_uri)

            def qn(tag: str) -> str:
                return f"{{{ns_uri}}}{tag}" if ns_uri else tag

            # DRM detection - do not log scheme/KID/PSSH contents, just the fact.
            if root.find(f".//{qn('ContentProtection')}") is not None:
                self.is_encrypted = True

            # Elements without a BaseURL of their own resolve against the MPD's.
            # Without one that would be the proxy's manifest URL, so give the MPD
            # one for the manifest's own location.
            if not any(child.tag == qn("BaseURL") for child in root):
                new_base = ET.Element(qn("BaseURL"))
                new_base.text = manifest_base
                root.insert(0, new_base)

            self._rewrite_level(root, [(manifest_base, None)], base_proxy_url, qn)

            xml_bytes = ET.tostring(root, encoding="unicode")
            return f'<?xml version="1.0" encoding="UTF-8"?>\n{xml_bytes}'
        except ET.ParseError as e:
            logger.error(f"Error processing DASH manifest: {e}")
            return content

    # Levels that can carry their own BaseURL below the MPD, outermost first.
    _BASE_LEVELS = ("Period", "AdaptationSet", "Representation")
    _TEMPLATE_ATTRS = ("media", "initialization", "index", "bitstreamSwitching")

    def _rewrite_level(
        self,
        elem: ET.Element,
        parent_bases: List[tuple],
        base_proxy_url: str,
        qn: Callable[[str], str],
    ) -> None:
        """Rewrite one level's BaseURLs and segment references, then its children.

        `parent_bases` are the upstream (url, serviceLocation) alternatives in
        effect for this element. A relative BaseURL resolves against each of
        them, so the proxy writes one absolute BaseURL per resulting choice and
        no level depends on the player resolving against a proxy path.
        """
        bases = parent_bases
        # An empty BaseURL is a relative reference to the parent's base, so it
        # is rewritten like any other rather than left to resolve against the
        # proxy's manifest URL.
        own = [child for child in elem if child.tag == qn("BaseURL")]
        if own:
            bases = []
            for base_elem in own:
                text = (base_elem.text or "").strip()
                location = base_elem.get("serviceLocation")
                if urlparse(text).scheme:
                    resolved = [(text, location)]
                else:
                    # With several parent hosts, the parent's location is what
                    # tells the resulting choices apart.
                    several = len(parent_bases) > 1
                    resolved = [
                        (
                            urljoin(parent_url, text),
                            (parent_location or location)
                            if several
                            else (location or parent_location),
                        )
                        for parent_url, parent_location in parent_bases
                    ]
                index = list(elem).index(base_elem)
                elem.remove(base_elem)
                for offset, (url, resolved_location) in enumerate(resolved):
                    copy = ET.Element(base_elem.tag, dict(base_elem.attrib))
                    if resolved_location and len(resolved) > 1:
                        copy.set("serviceLocation", resolved_location)
                    copy.text = self._rewrite_base(url, base_proxy_url)
                    copy.tail = base_elem.tail
                    elem.insert(index + offset, copy)
                bases.extend(resolved)

        self._rewrite_segment_refs(elem, bases[0][0], base_proxy_url, qn)

        levels = {qn(tag) for tag in self._BASE_LEVELS}
        for child in elem:
            if child.tag in levels:
                self._rewrite_level(child, bases, base_proxy_url, qn)

    def _rewrite_segment_refs(
        self,
        elem: ET.Element,
        upstream_base: str,
        base_proxy_url: str,
        qn: Callable[[str], str],
    ) -> None:
        """Route this level's segment references through the proxy where needed.

        A plain relative reference already resolves against the rewritten
        BaseURL and is left alone. An absolute one would send the player straight
        to the provider. A root-relative or "../" one would resolve out of the
        signed proxy path; it is rewritten when no deeper level sets its own
        BaseURL, since those change what the player resolves it against.
        """
        # Empty BaseURLs don't change the base, so they don't count here either.
        levels = {qn(tag) for tag in self._BASE_LEVELS}
        nested_base = any(
            descendant.tag == qn("BaseURL") and (descendant.text or "").strip()
            for child in elem
            if child.tag in levels
            for descendant in child.iter()
        )

        def target(value: Optional[str]) -> Optional[str]:
            if not value:
                return None
            if value.lower().startswith(("http://", "https://")):
                return value
            path = value.split("?", 1)[0]
            if not nested_base and (path.startswith("/") or ".." in path.split("/")):
                return urljoin(upstream_base, value)
            return None

        for template in elem.findall(qn("SegmentTemplate")):
            for attr in self._TEMPLATE_ATTRS:
                absolute = target(template.get(attr))
                if absolute:
                    template.set(attr, self._rewrite_template(absolute, base_proxy_url))

        files = [
            (child, attr)
            for container in ("SegmentTemplate", "SegmentList", "SegmentBase")
            for parent in elem.findall(qn(container))
            for child in parent
            for tag, attrs in (
                ("Initialization", ("sourceURL",)),
                ("RepresentationIndex", ("sourceURL",)),
                ("SegmentURL", ("media", "index")),
            )
            if child.tag == qn(tag)
            for attr in attrs
        ]
        for child, attr in files:
            absolute = target(child.get(attr))
            if absolute:
                child.set(attr, self._rewrite_absolute_url(absolute, base_proxy_url))

    def _rewrite_template(self, absolute_template: str, base_proxy_url: str) -> str:
        """Rewrite an absolute SegmentTemplate URL onto a signed proxy base.

        The player must still expand $Number$/$Time$/... and keep the query, so
        only the directory before the first placeholder or query moves into the
        signed base and the rest stays literal after it.
        """
        cut = len(absolute_template)
        for marker in ("$", "?"):
            position = absolute_template.find(marker)
            if position != -1:
                cut = min(cut, position)
        parts = urlparse(absolute_template[:cut])
        origin_length = len(f"{parts.scheme}://{parts.netloc}")
        split = max(absolute_template.rfind("/", 0, cut) + 1, origin_length)
        directory = absolute_template[:split]
        if not directory.endswith("/"):
            directory += "/"
        return self._rewrite_base(directory, base_proxy_url) + absolute_template[split:]


# Chunks (32 KB each) kept for a client of a shared direct stream that is reading
# slower than the stream arrives. The oldest are dropped beyond this.
DIRECT_QUEUE_CHUNKS = 512


class PrimaryOutput:
    """Relays a primary reader's chunks to its client, and can outrun that client.

    The primary reads upstream only when its client asks for the next chunk, so a
    client that stops reading (a paused player) would starve every subscriber.
    ``drain()`` then advances the reader on the client's behalf - which is what
    broadcasts to subscribers - keeping the newest chunks for when it resumes.
    While the client keeps up, chunks pass straight through.
    """

    def __init__(self, source: AsyncGenerator[bytes, None], max_chunks: int) -> None:
        self._source = source
        self._pending: deque[bytes] = deque(maxlen=max_chunks)
        self._read_lock = asyncio.Lock()
        self._waiting_since: Optional[float] = None
        self._drain_task: Optional[asyncio.Task] = None

    def prepend(self, chunk: bytes) -> None:
        """Queue a chunk that was read from the source before relaying started."""
        self._pending.append(chunk)

    def stalled_for(self) -> float:
        """Seconds the client has had a chunk without asking for the next one."""
        if self._waiting_since is None:
            return 0.0
        return time.monotonic() - self._waiting_since

    @property
    def draining(self) -> bool:
        return self._drain_task is not None and not self._drain_task.done()

    def start_drain(self, should_continue: Callable[[], bool]) -> None:
        self._drain_task = asyncio.create_task(self._drain(should_continue))

    async def _drain(self, should_continue: Callable[[], bool]) -> None:
        try:
            while self._waiting_since is not None and should_continue():
                async with self._read_lock:
                    if self._waiting_since is None:
                        return
                    self._pending.append(await self._source.__anext__())
        except StopAsyncIteration:
            pass
        except Exception as e:
            logger.warning(f"Primary reader failed while its client was stalled: {e}")

    async def _next_chunk(self) -> bytes:
        # A drain may be mid-read: the source can only be advanced by one reader.
        if not self._pending:
            async with self._read_lock:
                if not self._pending:
                    return await self._source.__anext__()
        return self._pending.popleft()

    async def relay(self) -> AsyncGenerator[bytes, None]:
        try:
            while True:
                try:
                    chunk = await self._next_chunk()
                except StopAsyncIteration:
                    return
                self._waiting_since = time.monotonic()
                yield chunk
                self._waiting_since = None
        finally:
            # Stop the drain first: a generator that is being read can't be closed.
            self._waiting_since = None
            if self.draining:
                self._drain_task.cancel()
                await asyncio.gather(self._drain_task, return_exceptions=True)
            await self._source.aclose()


class ShieldedUpstreamReader:
    """Async iterator over upstream chunks whose in-flight read survives cancellation.

    When a live client disconnects, Starlette cancels the task that is streaming
    to it — usually while it is awaiting the next upstream chunk. Cancelling a
    read on httpx's ``aiter_bytes()`` closes the underlying provider connection,
    so the connection could never be handed off to a promoted subscriber. Reads
    here run in their own task behind ``asyncio.shield``: cancelling (or timing
    out) the caller leaves the read running, and the next ``__anext__`` — from
    whoever inherits this reader — picks up its result without losing data.
    """

    def __init__(self, iterator) -> None:
        self._iterator = iterator
        self._pending: Optional[asyncio.Future] = None

    def __aiter__(self) -> "ShieldedUpstreamReader":
        return self

    async def _read(self) -> bytes:
        return await self._iterator.__anext__()

    @staticmethod
    def _consume_result(future: asyncio.Future) -> None:
        # Retrieve the outcome of an abandoned read so asyncio doesn't log
        # "exception was never retrieved" once the connection is closed.
        if not future.cancelled():
            future.exception()

    def pending_read(self):
        if self._pending is None:
            self._pending = asyncio.ensure_future(self._read())
            self._pending.add_done_callback(self._consume_result)
        return self._pending

    async def __anext__(self) -> bytes:
        pending = self.pending_read()
        try:
            return await asyncio.shield(pending)
        finally:
            # Keep the read pending only if this caller was cancelled or timed
            # out before it finished; otherwise the next call starts a new one.
            if pending.done() and self._pending is pending:
                self._pending = None


def build_source_headers(stream_info: StreamInfo, url: str) -> httpx.Headers:
    """Build the provider request headers for a direct stream.

    Configured source headers override the defaults case-insensitively.
    """
    parsed_url = urlparse(url)
    origin = f"{parsed_url.scheme}://{parsed_url.netloc}"
    headers = httpx.Headers(
        {
            "User-Agent": stream_info.user_agent or settings.DEFAULT_USER_AGENT,
            "Referer": f"{origin}/",
            "Origin": origin,
            "Accept": "*/*",
            "Connection": "keep-alive",
        }
    )
    headers.update(stream_info.headers)
    return headers


class StreamManager:
    def __init__(self, redis_url: Optional[str] = None, enable_pooling: bool = True):
        self.streams: Dict[str, StreamInfo] = {}
        self._normalization_lock = asyncio.Lock()
        self.clients: Dict[str, ClientInfo] = {}
        self.stream_clients: Dict[str, Set[str]] = {}
        self.client_timeout = settings.CLIENT_TIMEOUT
        self.stream_timeout = settings.STREAM_TIMEOUT

        # Track cancellation flags for active streaming generators
        # Key: connection_id (unique per streaming request), Value: asyncio.Event that gets set when stream should stop
        # Changed from client_id to connection_id to fix race condition when clients make concurrent connections
        self.connection_cancel_events: Dict[str, asyncio.Event] = {}
        # A seek can replace a paused range while it still has a write pending.
        self._vod_writes: Dict[str, datetime] = {}  # connection_id -> write start

        # Direct stream broadcasting — shares one upstream connection across multiple clients.
        # For non-transcoded live streams, the first client ("primary") reads from the provider
        # and broadcasts chunks to subscriber queues. Additional clients read from those queues
        # instead of opening duplicate upstream connections (which waste provider connection
        # slots and may cause the provider to kill the original connection).
        self._direct_broadcast_queues: Dict[
            str, Dict[str, asyncio.Queue]
        ] = {}  # stream_id -> {connection_id: queue}
        self._direct_broadcast_primary: Dict[
            str, str
        ] = {}  # stream_id -> primary connection_id
        # Upstream connection handoff for seamless subscriber promotion.
        # When a primary disconnects, we hand off its existing upstream
        # connection so the promoted subscriber can continue without opening
        # a new TCP connection (which would cause a ~250ms gap/skip).
        self._handoff_upstream: Dict[
            str, tuple
        ] = {}  # stream_id -> (stream_context, response, stream_iterator)
        # Set once the departing primary's cleanup has decided whether to hand
        # off its upstream connection, so the promoted subscriber can wait for
        # the handoff instead of racing it and opening a second connection.
        self._handoff_settled: Dict[str, asyncio.Event] = {}

        # The current primaries' outputs, and a watcher per shared stream that keeps
        # subscribers fed when the primary's own client stops reading.
        self._primary_outputs: Dict[str, PrimaryOutput] = {}  # by connection_id
        self._primary_stall_watchers: Dict[str, asyncio.Task] = {}  # by stream_id

        # Pooling configuration
        self.enable_pooling = enable_pooling
        self._redis_requested = bool(redis_url)
        # Will be PooledStreamManager if available
        self.pooled_manager: Optional[Any] = None

        # Redis configuration
        if redis_url and enable_pooling:
            try:
                from pooled_stream_manager import PooledStreamManager

                self.pooled_manager = PooledStreamManager(redis_url=redis_url)
                # Set parent stream manager reference for event coordination
                self.pooled_manager.set_parent_stream_manager(self)
                logger.info("Redis pooling enabled")
            except ImportError:
                logger.warning(
                    "Redis pooling requested but pooled_stream_manager not available"
                )
            except Exception as e:
                logger.warning(f"Failed to initialize Redis pooling: {e}")
        elif enable_pooling:
            logger.info("Pooling enabled in single-worker mode (no Redis)")
            try:
                from pooled_stream_manager import PooledStreamManager

                self.pooled_manager = PooledStreamManager(enable_sharing=False)
            except ImportError:
                logger.warning("pooled_stream_manager not available")
        else:
            logger.info("Connection pooling disabled")

        # Optimized HTTP clients with connection pooling
        # VOD Client: Handles Video On Demand streams with extended timeouts
        # - read: Tolerates upstream CDN stalls and re-buffering up to 5 minutes
        # - write: Timeout for sending requests to the provider
        # - pool: Standard pool timeout to prevent connection exhaustion
        self.http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=settings.DEFAULT_CONNECTION_TIMEOUT,  # Fail fast if upstream is down
                read=settings.VOD_READ_TIMEOUT,  # Allow upstream stalls/CDN delays
                write=settings.VOD_WRITE_TIMEOUT,
                pool=10.0,  # Standard pool timeout
            ),
            follow_redirects=True,
            max_redirects=10,
            event_hooks=event_hooks(),
            limits=httpx.Limits(
                max_keepalive_connections=20, max_connections=100, keepalive_expiry=30.0
            ),
        )

        # Live TV Client: Handles live continuous streams with client backpressure tolerance
        # - connect: Default (fail fast on upstream unavailability)
        # - read: Default (upstream should be live, data constantly flowing)
        # - write: Extended timeout to handle client buffer fills without dropping connection
        #          Clients may pause reading when their buffer is full; we wait up to 30 minutes
        #          for them to drain, balancing against resource exhaustion (vs infinite timeout)
        # - pool: Standard pool timeout to prevent connection exhaustion
        self.live_stream_client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=settings.DEFAULT_CONNECTION_TIMEOUT,  # Fail fast if upstream is down
                read=settings.DEFAULT_READ_TIMEOUT,  # Live data should flow continuously
                write=settings.LIVE_TV_WRITE_TIMEOUT,  # Support client backpressure/buffering
                pool=10.0,  # Standard pool timeout
            ),
            follow_redirects=True,
            max_redirects=10,
            event_hooks=event_hooks(),
            limits=httpx.Limits(
                max_keepalive_connections=10, max_connections=50, keepalive_expiry=30.0
            ),
        )

        self._stats = ProxyStats()
        self._cleanup_task: Optional[asyncio.Task] = None
        self._health_check_task: Optional[asyncio.Task] = None
        self._running = False
        self.event_manager = None

    def set_event_manager(self, event_manager):
        """Set the event manager for emitting events"""
        self.event_manager = event_manager
        # Also set it on the pooled manager if available
        if self.pooled_manager:
            self.pooled_manager.set_event_manager(event_manager)

    async def _emit_event(self, event_type: str, stream_id: str, data: dict):
        """Helper method to emit events if event manager is available"""
        stream = self.streams.get(stream_id)
        if stream and stream.normalization_parent_id:
            if event_type != "FAILOVER_TRIGGERED":
                return
            stream_id = stream.normalization_parent_id
        if self.event_manager:
            try:
                from models import StreamEvent, EventType

                resolved_type = getattr(EventType, event_type, None)
                if resolved_type is None:
                    logger.error(f"Unknown event type: {event_type}")
                    return

                event = StreamEvent(
                    event_type=resolved_type,
                    stream_id=stream_id,
                    data=data,
                )
                await self.event_manager.emit_event(event)
            except Exception as e:
                logger.error(f"Error emitting event: {e}")

    async def _analyze_audio_silence(
        self,
        audio_data: bytes,
        stream_id: str,
        threshold_db: Optional[float] = None,
        duration: Optional[float] = None,
    ) -> bool:
        """
        Analyze audio data for silence using ffmpeg's silencedetect filter.

        Spawns a short-lived ffmpeg process that reads raw stream data from stdin,
        applies the silencedetect audio filter, and checks stderr for silence markers.

        Returns True if silence was detected in the audio data, False otherwise.
        """
        if not audio_data:
            return False

        eff_threshold_db = (
            threshold_db if threshold_db is not None else settings.SILENCE_THRESHOLD_DB
        )
        eff_duration = duration if duration is not None else settings.SILENCE_DURATION

        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-hide_banner",
                "-nostats",
                "-i",
                "pipe:0",
                "-vn",
                "-af",
                f"silencedetect=noise={eff_threshold_db}dB:d={eff_duration}",
                "-f",
                "null",
                "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )

            _, stderr_data = await asyncio.wait_for(
                process.communicate(input=audio_data),
                timeout=15.0,
            )

            stderr_text = stderr_data.decode("utf-8", errors="replace")
            silence_detected = "silence_start" in stderr_text

            if silence_detected:
                logger.debug(f"Silence detected in stream {stream_id} audio analysis")

            return silence_detected

        except asyncio.TimeoutError:
            try:
                process.kill()
                await process.wait()
            except Exception:
                pass
            logger.warning(
                f"Silence analysis timed out for stream {stream_id}, skipping check"
            )
            return False
        except FileNotFoundError:
            logger.error(
                "ffmpeg not found — silence detection requires ffmpeg to be installed"
            )
            return False
        except Exception as e:
            logger.debug(f"Silence analysis failed for stream {stream_id}: {e}")
            return False

    async def start(self):
        """Start the stream manager"""
        self._running = True

        # Start pooled manager if available
        if self.pooled_manager:
            await self.pooled_manager.start()

        self._cleanup_task = asyncio.create_task(self._periodic_cleanup())

        # Disable health checks for now until we can come up with a better approach
        # Using get/head requests can interfere with live streams, or 502 errors
        # Need to instead check the health during actual streaming requests
        # self._health_check_task = asyncio.create_task(
        #     self._periodic_health_check())

        mode = (
            "with Redis pooling"
            if (self.pooled_manager and self.pooled_manager.enable_sharing)
            else "single-worker"
        )
        logger.info(f"Stream manager started {mode} and optimized connection pooling")

    async def stop(self):
        """Stop the stream manager"""
        self._running = False

        # Stop pooled manager
        if self.pooled_manager:
            await self.pooled_manager.stop()

        if self._cleanup_task:
            self._cleanup_task.cancel()
        if self._health_check_task:
            self._health_check_task.cancel()
        await self.http_client.aclose()
        await self.live_stream_client.aclose()
        logger.info("Stream manager stopped")

    def _detect_stream_type(self, url: str) -> tuple[bool, bool, bool]:
        """Detect stream type: (is_hls, is_vod, is_live_continuous)"""
        url_lower = url.lower()
        # Strip query string before checking extension
        path = url.split("?")[0].lower()

        # HLS detection — check path only, not the full URL, to handle query params like ?location=ABC123
        if path.endswith(".m3u8"):
            return (True, False, False)

        # VOD/Timeshift detection - these should NOT use strict mode
        if (
            path.endswith((".mp4", ".mkv", ".webm", ".avi"))
            or "/timeshift/" in url_lower
            or "/movie/" in url_lower
            or "/series/" in url_lower
        ):
            return (False, True, False)

        # Live continuous stream (.ts or live path)
        if path.endswith(".ts") or "/live/" in url_lower:
            return (False, False, True)

        # Default: treat as live continuous
        return (False, False, True)

    @staticmethod
    def _detect_output_mode(
        ffmpeg_args: Optional[List[str]] = None,
    ) -> str:
        """Detect whether FFmpeg will produce HLS or direct (stdout) output.

        Used to differentiate stream IDs and pooling keys so that two
        transcoded streams for the same source URL but different output
        formats (e.g. MPEGTS pipe vs HLS segments) never collide.
        """
        if ffmpeg_args:
            joined = " ".join(str(a).lower() for a in ffmpeg_args)
            if (
                "-hls_time" in joined
                or "-hls_list_size" in joined
                or "-f hls" in joined
            ):
                return "hls"

        return "direct"

    @staticmethod
    def _ffmpeg_args_fingerprint(ffmpeg_args: Optional[List[str]] = None) -> str:
        """Fingerprint rendered FFmpeg args for stream IDs and pooling keys.

        The profile name cannot identify the output on its own. Every
        user-provided template resolves to "custom", and a predefined profile
        renders differently per profile_variables and output_format. Without
        this, two different encodes of one source URL share a stream ID and
        pooling key, and the second request is handed the first stream's
        process. Streams without FFmpeg args (e.g. resolvers) get no fingerprint.
        """
        if not ffmpeg_args:
            return ""
        joined = "\x1f".join(str(a) for a in ffmpeg_args)
        return "|" + hashlib.sha256(joined.encode()).hexdigest()[:12]

    async def get_or_create_stream(
        self,
        stream_url: str,
        failover_urls: Optional[List[str]] = None,
        failover_resolver_url: Optional[str] = None,
        user_agent: Optional[str] = None,
        parent_stream_id: Optional[str] = None,
        metadata: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
        is_transcoded: bool = False,
        transcode_profile: Optional[str] = None,
        transcode_ffmpeg_args: Optional[List[str]] = None,
        resolver_type: Optional[str] = None,
        resolver_args: Optional[str] = None,
        resolver_cookies_path: Optional[str] = None,
        strict_live_ts: Optional[bool] = None,
        use_sticky_session: Optional[bool] = None,
        enable_silence_detection: Optional[bool] = None,
        silence_threshold_db: Optional[float] = None,
        silence_duration: Optional[float] = None,
        silence_check_interval: Optional[float] = None,
        silence_failover_threshold: Optional[int] = None,
        silence_monitoring_grace_period: Optional[float] = None,
        silent_close_retry_window: Optional[float] = None,
        end_session_on_reconnect: Optional[bool] = None,
        single_recovery_per_exit: Optional[bool] = None,
        identity_salt: Optional[str] = None,
        private_origins: Optional[List[str]] = None,
    ) -> str:
        """Get or create a stream and return its ID

        Args:
            stream_url: The URL of the stream
            failover_urls: Optional list of failover URLs (legacy)
            failover_resolver_url: Optional callback URL for smart failover (preferred)
            user_agent: Optional user agent string
            parent_stream_id: Optional parent stream ID for variant playlists
            metadata: Optional custom key/value pairs for external identification
            headers: Optional dictionary of custom headers
            is_transcoded: Whether this stream should be transcoded
            transcode_profile: Name of the transcoding profile to use
            transcode_ffmpeg_args: FFmpeg arguments for transcoding
            strict_live_ts: Enable Strict Live TS Mode for this stream
            use_sticky_session: Enable Sticky Session Handler for this stream (defaults to config setting)
            enable_silence_detection: Override global silence detection enable flag for this stream
            silence_threshold_db: Override silence threshold in dB for this stream
            silence_duration: Override minimum silence duration (s) for this stream
            silence_check_interval: Override silence check window (s) for this stream
            silence_failover_threshold: Override consecutive silence count before failover for this stream
            silence_monitoring_grace_period: Override grace period (s) before monitoring starts for this stream
            silent_close_retry_window: Override the same-URL retry window (s) on a live silent close (0 = off)
            end_session_on_reconnect: End direct-live HTTP bodies before replacing the upstream (None = ENV)
            single_recovery_per_exit: Skip post-loop reclassification of handled exits (None = ENV)
            private_origins: Origins reachable on private addresses, all others being refused
                (None = no restriction)
        """
        # Resolve nullable overrides once. Never change a running stream's policy.
        live_direct = (
            not is_transcoded
            and not urlparse(stream_url).path.lower().endswith(".mpd")
            and self._detect_stream_type(stream_url)[2]
        )
        end_session = live_direct and (
            settings.LIVE_END_SESSION_ON_RECONNECT
            if end_session_on_reconnect is None
            else end_session_on_reconnect
        )
        single_recovery = live_direct and (
            settings.LIVE_SINGLE_RECOVERY_PER_EXIT
            if single_recovery_per_exit is None
            else single_recovery_per_exit
        )
        # Direct streams and their recovery state never leave this process (Redis only
        # coordinates transcoders), so Redis and separate WORKER_ID instances are fine.
        # Sibling workers on the same port are not: a request can reach the wrong one.
        if (end_session or single_recovery) and shares_listener_with_workers():
            raise HTTPException(
                status_code=400,
                detail="Live recovery policies require one server process per proxy instance",
            )

        # Include transcoding info in the stream ID so that a direct stream and
        # a transcoded stream (or two differently-transcoded streams) for the
        # same source URL get distinct IDs.  Without this, the second request
        # silently reuses the first StreamInfo — which has wrong is_transcoded /
        # transcode_profile / transcode_ffmpeg_args — causing the client to
        # receive the wrong output format.
        if is_transcoded:
            if resolver_type:
                key_data = (
                    f"{stream_url}|resolver|{resolver_type}|{resolver_args or ''}"
                )
            else:
                output_mode = self._detect_output_mode(transcode_ffmpeg_args)
                key_data = (
                    f"{stream_url}|transcoded|{transcode_profile or 'default'}|{output_mode}"
                    f"{self._ffmpeg_args_fingerprint(transcode_ffmpeg_args)}"
                )
            stream_id = hashlib.md5(key_data.encode()).hexdigest()
        else:
            stream_id = hashlib.md5(stream_url.encode()).hexdigest()

        # Preserve historical IDs when both policies are disabled.
        if end_session or single_recovery:
            stream_id = hashlib.md5(
                f"{stream_id}|live-recovery|{int(end_session)}|{int(single_recovery)}".encode()
            ).hexdigest()

        parent = self.streams.get(parent_stream_id) if parent_stream_id else None
        # A parent that is gone leaves the restriction its variant's link carried
        if parent is not None and parent.private_origins is not None:
            private_origins = parent.private_origins
        # Never shared with an owner who may reach private addresses
        if private_origins is not None:
            stream_id = hashlib.md5(f"{stream_id}|public-only".encode()).hexdigest()

        # Private composition identities must never expose the raw input.
        if identity_salt:
            stream_id = hashlib.md5(f"{stream_id}|{identity_salt}".encode()).hexdigest()

        existing = self.streams.get(stream_id)
        if existing and (
            existing.normalization_input_id or existing.normalization_parent_id
        ):
            existing.last_access = datetime.now(timezone.utc)
            return stream_id

        # If the stream exists but has no active clients, it's orphaned from a
        # previous session.  Delete it so we get a fresh StreamInfo below —
        # stale fields (failover state, error counts, circuit-breaker markers)
        # from the old session can prevent the new connection from succeeding.
        # Preserve cumulative stats so the stream monitor shows accurate totals
        # (variant streams always have 0 clients since clients register with
        # the parent, so they get recycled on every playlist refresh).
        was_recycled = False
        recycled_bytes = 0
        recycled_segments = 0
        recycled_created_at = None
        if stream_id in self.streams:
            active_clients = len(self.stream_clients.get(stream_id, set()))
            if active_clients == 0:
                old_stream = self.streams[stream_id]
                # Retain selected source across deliberate downstream resets.
                if old_stream.end_session_on_reconnect:
                    old_stream.last_access = datetime.now(timezone.utc)
                    return stream_id
                was_recycled = True
                recycled_bytes = old_stream.total_bytes_served
                recycled_segments = old_stream.total_segments_served
                recycled_created_at = old_stream.created_at
                logger.info(
                    f"Recycling orphaned stream {stream_id} (0 clients) — "
                    f"creating fresh state for new session "
                    f"(preserving {recycled_bytes} bytes, {recycled_segments} segments)"
                )
                del self.streams[stream_id]
                self.stream_clients.pop(stream_id, None)
                self._direct_broadcast_primary.pop(stream_id, None)
                self._direct_broadcast_queues.pop(stream_id, None)
                self._handoff_settled.pop(stream_id, None)
                self._stats.active_streams = max(0, self._stats.active_streams - 1)

        if stream_id not in self.streams:
            now = datetime.now(timezone.utc)
            if user_agent is None:
                user_agent = settings.DEFAULT_USER_AGENT

            # Detect stream type
            is_hls, is_vod, is_live_continuous = self._detect_stream_type(stream_url)

            # If this is a variant stream, inherit user agent and source headers
            # from the parent - an authenticated master needs them on its variants.
            is_variant = parent_stream_id is not None
            if is_variant and parent_stream_id in self.streams:
                user_agent = self.streams[parent_stream_id].user_agent
                if not headers:
                    headers = dict(self.streams[parent_stream_id].headers)

            # Determine use_sticky_session: use parameter if provided, otherwise use global config
            effective_use_sticky_session = (
                use_sticky_session
                if use_sticky_session is not None
                else settings.USE_STICKY_SESSION
            )

            self.streams[stream_id] = StreamInfo(
                stream_id=stream_id,
                original_url=stream_url,
                current_url=stream_url,
                created_at=now,
                last_access=now,
                failover_urls=failover_urls or [],
                failover_resolver_url=failover_resolver_url,
                user_agent=user_agent,
                is_hls=is_hls,
                is_vod=is_vod,
                is_live_continuous=is_live_continuous,
                parent_stream_id=parent_stream_id,
                is_variant_stream=is_variant,
                metadata=metadata or {},
                headers=headers or {},
                private_origins=private_origins,
                is_transcoded=is_transcoded,
                transcode_profile=transcode_profile,
                transcode_ffmpeg_args=transcode_ffmpeg_args or [],
                resolver_type=resolver_type,
                resolver_args=resolver_args,
                resolver_cookies_path=resolver_cookies_path,
                strict_live_ts=strict_live_ts or False,
                use_sticky_session=effective_use_sticky_session,
                enable_silence_detection=enable_silence_detection,
                silence_threshold_db=silence_threshold_db,
                silence_duration=silence_duration,
                silence_check_interval=silence_check_interval,
                silence_failover_threshold=silence_failover_threshold,
                silence_monitoring_grace_period=silence_monitoring_grace_period,
                silent_close_retry_window=silent_close_retry_window,
                end_session_on_reconnect=end_session,
                single_recovery_per_exit=single_recovery,
            )
            self.stream_clients[stream_id] = set()

            # Restore cumulative stats from recycled stream
            if was_recycled:
                assert (
                    recycled_created_at is not None
                )  # always set when was_recycled is True
                self.streams[stream_id].total_bytes_served = recycled_bytes
                self.streams[stream_id].total_segments_served = recycled_segments
                self.streams[stream_id].created_at = recycled_created_at

            # Only count non-variant streams in stats
            if not is_variant:
                self._stats.total_streams += 1
                self._stats.active_streams += 1

            stream_type = (
                "Transcoding"
                if is_transcoded
                else ("HLS" if is_hls else ("VOD" if is_vod else "Live Continuous"))
            )
            variant_info = f" (variant of {parent_stream_id})" if is_variant else ""
            logger.info(
                f"Created new stream: {stream_id} ({stream_type}){variant_info} with user agent: {user_agent}"
            )

        self.streams[stream_id].last_access = datetime.now(timezone.utc)
        return stream_id

    async def register_client(
        self,
        client_id: str,
        stream_id: str,
        user_agent: Optional[str] = None,
        ip_address: Optional[str] = None,
        username: Optional[str] = None,
    ) -> ClientInfo:
        """Register a client for a stream

        If the stream is a variant, the client is registered with the parent stream instead.
        """
        now = datetime.now(timezone.utc)

        # If this is a variant stream, register client with the parent instead
        effective_stream_id = stream_id
        if stream_id in self.streams:
            stream = self.streams[stream_id]
            if stream.is_variant_stream and stream.parent_stream_id:
                effective_stream_id = stream.parent_stream_id
                logger.debug(
                    f"Redirecting client registration from variant {stream_id} to parent {effective_stream_id}"
                )

        if client_id not in self.clients:
            self.clients[client_id] = ClientInfo(
                client_id=client_id,
                created_at=now,
                last_access=now,
                user_agent=user_agent,
                ip_address=ip_address,
                username=username,
                stream_id=effective_stream_id,
            )
            self._stats.total_clients += 1
            self._stats.active_clients += 1
            logger.info(
                f"Registered new client: {client_id}"
                + (f" (username: {username})" if username else "")
            )

        if effective_stream_id in self.stream_clients:
            self.stream_clients[effective_stream_id].add(client_id)
            self.streams[effective_stream_id].client_count = len(
                self.stream_clients[effective_stream_id]
            )
            self.streams[effective_stream_id].connected_clients.add(client_id)
            # Reset the STREAM_STOPPED guard so the event can fire again when this
            # client (or the last of multiple clients) eventually disconnects.
            self.streams[effective_stream_id].stream_stopped_emitted = False

        client_info = self.clients[client_id]
        client_info.last_access = now
        client_info.stream_id = effective_stream_id
        client_info.is_connected = True
        # Update username if provided (may be set on subsequent requests)
        if username:
            client_info.username = username

        await self._emit_event(
            "CLIENT_CONNECTED",
            effective_stream_id,
            {
                "client_id": client_id,
                "user_agent": user_agent,
                "ip_address": ip_address,
                "username": username,
                "stream_client_count": len(self.stream_clients[effective_stream_id])
                if effective_stream_id in self.stream_clients
                else 0,
                "metadata": self.streams[effective_stream_id].metadata
                if effective_stream_id in self.streams
                else {},
            },
        )

        return client_info

    async def cleanup_client(self, client_id: str, connection_id: Optional[str] = None):
        """Clean up a client and signal its streaming generator to stop

        Args:
            client_id: The client identifier
            connection_id: Optional connection identifier. If provided, only cleanup if it matches
                          the active connection. This prevents race conditions when clients make
                          concurrent connections.
        """
        if client_id in self.clients:
            client_info = self.clients[client_id]
            stream_id = client_info.stream_id

            effective_conn_id = connection_id or client_info.active_connection_id
            self._vod_writes.pop(effective_conn_id, None)

            # Check if this cleanup request is for the current active connection
            # If connection_id is provided but doesn't match, skip cleanup to prevent
            # race condition where an old connection cleans up a new one
            if connection_id and client_info.active_connection_id != connection_id:
                logger.debug(
                    f"Skipping cleanup for client {client_id}: connection {connection_id} is not active "
                    f"(active: {client_info.active_connection_id})"
                )
                # Still clean up the cancel event for this specific connection
                if connection_id in self.connection_cancel_events:
                    del self.connection_cancel_events[connection_id]
                return

            # Signal the streaming generator to stop
            if connection_id and connection_id in self.connection_cancel_events:
                self.connection_cancel_events[connection_id].set()
                logger.info(
                    f"Signaled streaming generator to stop for client: {client_id}, connection: {connection_id}"
                )
            elif (
                client_info.active_connection_id
                and client_info.active_connection_id in self.connection_cancel_events
            ):
                # Fallback: if no connection_id provided, use the active one from client_info
                self.connection_cancel_events[client_info.active_connection_id].set()
                logger.info(
                    f"Signaled streaming generator to stop for client: {client_id}, active connection: {client_info.active_connection_id}"
                )

            # If this client was the primary reader for a broadcast stream,
            # signal all subscribers so they can promote to primary.
            # This is critical because the primary generator may exit via
            # multiple paths (return, break, GeneratorExit, etc.) and not
            # all of them reach _signal_subscribers_end() in the post-loop code.
            if (
                stream_id
                and stream_id in self._direct_broadcast_primary
                and self._direct_broadcast_primary[stream_id] == effective_conn_id
            ):
                logger.info(
                    f"Primary reader {client_id} disconnecting from broadcast stream {stream_id}, "
                    f"signaling subscribers to promote"
                )
                self._signal_subscribers_end(stream_id, effective_conn_id)

            if stream_id and stream_id in self.stream_clients:
                self.stream_clients[stream_id].discard(client_id)
                if stream_id in self.streams:
                    self.streams[stream_id].client_count = len(
                        self.stream_clients[stream_id]
                    )
                    self.streams[stream_id].connected_clients.discard(client_id)

            stream_metadata = (
                self.streams[stream_id].metadata
                if stream_id and stream_id in self.streams
                else {}
            )

            await self._emit_event(
                "CLIENT_DISCONNECTED",
                stream_id or "unknown",
                {
                    "client_id": client_id,
                    "connection_id": connection_id,
                    "bytes_served": client_info.bytes_served,
                    "segments_served": client_info.segments_served,
                    "metadata": stream_metadata,
                },
            )

            # If this was the last client on the stream, emit STREAM_STOPPED immediately
            # so the backend can decrement profile connection counts without waiting
            # for the periodic inactive stream cleanup task.
            if stream_id and stream_id in self.stream_clients:
                remaining_clients = len(self.stream_clients[stream_id])
                if (
                    remaining_clients == 0
                    and stream_id in self.streams
                    and not self.streams[stream_id].stream_stopped_emitted
                ):
                    logger.info(
                        f"Last client disconnected from stream {stream_id}, emitting STREAM_STOPPED"
                    )
                    self.streams[stream_id].stream_stopped_emitted = True
                    await self._emit_event(
                        "STREAM_STOPPED",
                        stream_id,
                        {
                            "reason": "last_client_disconnected",
                            "client_id": client_id,
                            "bytes_served": client_info.bytes_served,
                            "metadata": stream_metadata,
                        },
                    )

            # Notify pooled manager (if any) that this client is gone so shared
            # transcoding processes can be cleaned up when no clients remain.
            if self.pooled_manager:
                try:
                    await self.pooled_manager.remove_client_from_stream(client_id)
                except Exception as e:
                    logger.error(
                        f"Error notifying pooled manager about client {client_id} removal: {e}"
                    )

            del self.clients[client_id]
            self._stats.active_clients -= 1

            # Clean up cancel event for this connection
            if connection_id and connection_id in self.connection_cancel_events:
                del self.connection_cancel_events[connection_id]
            elif (
                client_info.active_connection_id
                and client_info.active_connection_id in self.connection_cancel_events
            ):
                del self.connection_cancel_events[client_info.active_connection_id]

            logger.info(f"Cleaned up client: {client_id}")

    # ============================================================================
    # DIRECT PROXY FOR CONTINUOUS STREAMS (New Architecture)
    # ============================================================================

    @staticmethod
    def _inject_ts_discontinuity(chunk: bytes) -> bytes:
        """Set the discontinuity_indicator at the start of each PID in chunk.

        Called once on the first chunk after a splice (silent reconnect or failover)
        so downstream players and recorders (ChannelsDVR, VLC, etc.) know to
        reinitialise at that point. Per PID, the flag goes on the first packet that
        has an adaptation field, plus the first one carrying a PCR if that comes
        later, as the spec requires for the new timebase. Flagging every packet in
        the chunk instead would make players treat each PCR in it (a held trim
        buffer can be tens of MB) as a fresh discontinuity. Only packets that
        already carry an adaptation field with a flags byte are touched, so packet
        layout never changes.
        """
        PACKET_SIZE = 188
        if len(chunk) < PACKET_SIZE:
            return chunk

        result = bytearray(chunk)
        flagged_pids: set[int] = set()
        pcr_flagged_pids: set[int] = set()
        i = 0
        # Sync to first valid 0x47 sync byte.
        while i < len(result) - PACKET_SIZE and result[i] != 0x47:
            i += 1

        while i + PACKET_SIZE <= len(result):
            if result[i] != 0x47:
                i += 1
                continue
            afc = (result[i + 3] >> 4) & 0x3
            # afc 2 = adaptation only, 3 = adaptation + payload; both have AF at byte i+4
            if afc in (2, 3) and result[i + 4] >= 1:
                pid = ((result[i + 1] & 0x1F) << 8) | result[i + 2]
                has_pcr = result[i + 4] >= 7 and bool(result[i + 5] & 0x10)
                if pid not in flagged_pids or (has_pcr and pid not in pcr_flagged_pids):
                    result[i + 5] |= 0x80  # discontinuity_indicator
                    flagged_pids.add(pid)
                    if has_pcr:
                        pcr_flagged_pids.add(pid)
            i += PACKET_SIZE

        return bytes(result)

    def _splice_chunk(
        self,
        chunk: bytes,
        overlap_trimmer: Optional[OverlapTrimmer],
        stream_id: str,
    ) -> bytes:
        """Prepare the first chunk after an untrimmed splice for the client.

        Flags the discontinuity and, when the old connection ended partway through
        a TS packet, completes that packet with stuffing so the new data stays
        packet-aligned (a misaligned splice makes recorders drop packets while
        they resync).
        """
        chunk = self._inject_ts_discontinuity(chunk)
        if overlap_trimmer is not None:
            padding = overlap_trimmer.completion_padding()
            if padding:
                logger.info(
                    f"Completed a TS packet cut short by the previous upstream connection "
                    f"for stream {stream_id} ({len(padding)} stuffing bytes)"
                )
                chunk = padding + chunk
        return chunk

    @staticmethod
    def _describe_trim(overlap_trimmer: OverlapTrimmer) -> str:
        """Rewind and hold details of the last overlap search, for logs."""
        details = []
        if overlap_trimmer.last_rewind_seconds is not None:
            details.append(
                f"new connection started {overlap_trimmer.last_rewind_seconds:.1f}s behind"
            )
        details.append(f"held {overlap_trimmer.last_hold_seconds:.1f}s")
        return ", ".join(details)

    def _broadcast_chunk_to_subscribers(self, stream_id: str, chunk: bytes) -> None:
        """Broadcast a chunk from the primary reader to all subscriber queues."""
        queues = self._direct_broadcast_queues.get(stream_id)
        if not queues:
            return
        for conn_id, queue in list(queues.items()):
            try:
                queue.put_nowait(chunk)
            except asyncio.QueueFull:
                # Drop oldest chunk to make room (subscriber is slow)
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    queue.put_nowait(chunk)
                except asyncio.QueueFull:
                    pass

    async def _relay_primary(
        self,
        connection_id: str,
        source: AsyncGenerator[bytes, None],
        first_chunk: Optional[bytes] = None,
    ) -> AsyncGenerator[bytes, None]:
        """Relay a primary reader's chunks to its client (see PrimaryOutput)."""
        output = PrimaryOutput(source, DIRECT_QUEUE_CHUNKS)
        if first_chunk is not None:
            output.prepend(first_chunk)
        self._primary_outputs[connection_id] = output
        try:
            async with aclosing(output.relay()) as chunks:
                async for chunk in chunks:
                    yield chunk
        finally:
            if self._primary_outputs.get(connection_id) is output:
                del self._primary_outputs[connection_id]

    def _watch_primary_stalls(self, stream_id: str) -> None:
        """Keep a shared stream moving while its primary's client isn't reading."""
        if settings.PRIMARY_STALL_SECONDS <= 0:
            return
        watcher = self._primary_stall_watchers.get(stream_id)
        if watcher is None or watcher.done():
            self._primary_stall_watchers[stream_id] = asyncio.create_task(
                self._run_primary_stall_watcher(stream_id)
            )

    async def _run_primary_stall_watcher(self, stream_id: str) -> None:
        try:
            while self._direct_broadcast_queues.get(stream_id):
                await asyncio.sleep(min(0.5, settings.PRIMARY_STALL_SECONDS))
                primary = self._direct_broadcast_primary.get(stream_id)
                output = self._primary_outputs.get(primary)
                if (
                    output is None
                    or output.draining
                    or output.stalled_for() < settings.PRIMARY_STALL_SECONDS
                    or not self._direct_broadcast_queues.get(stream_id)
                ):
                    continue
                logger.info(
                    f"Primary client of stream {stream_id} stopped reading, "
                    f"continuing upstream reads for its subscribers"
                )
                output.start_drain(
                    lambda primary=primary: (
                        self._direct_broadcast_primary.get(stream_id) == primary
                        and bool(self._direct_broadcast_queues.get(stream_id))
                    )
                )
        finally:
            if self._primary_stall_watchers.get(stream_id) is asyncio.current_task():
                del self._primary_stall_watchers[stream_id]

    async def _end_direct_generation(self, stream_id: str, connection_id: str) -> None:
        """End bodies rather than promote; retain current_url for a new request."""
        # Let any in-flight source selection settle before exposing the next
        # generation. This matters when the primary disconnects during a resolver
        # request and a subscriber is already waiting for its handoff.
        async with self.streams[stream_id].direct_recovery_lock:
            await self._detach_direct_generation(stream_id, connection_id)

    async def _detach_direct_generation(
        self, stream_id: str, connection_id: str
    ) -> None:
        if self._direct_broadcast_primary.get(stream_id) != connection_id:
            return
        # Remove ownership and wake queues atomically before awaiting I/O.
        self.streams[stream_id].direct_generation += 1
        self._direct_broadcast_primary.pop(stream_id, None)
        queues = self._direct_broadcast_queues.pop(stream_id, {})
        for queue in queues.values():
            while not queue.empty():
                queue.get_nowait()
            # False is distinct from legacy None (= promotion).
            queue.put_nowait(False)
        self._settle_handoff(stream_id)
        self._handoff_settled.pop(stream_id, None)
        handoff = self._handoff_upstream.pop(stream_id, None)
        if handoff is not None:
            try:
                await handoff[0].__aexit__(None, None, None)
            except Exception:
                logger.warning("Could not close ended generation handoff")

    def _signal_subscribers_end(
        self, stream_id: str, primary_connection_id: str
    ) -> None:
        """Hand a broadcast stream over to one subscriber after its primary stops.

        Only the current primary can trigger this, so the repeated safety-net
        calls from the departing primary's cleanup paths are no-ops once a
        subscriber has taken over. The chosen subscriber is registered as primary
        immediately (before its generator resumes), which keeps new clients
        subscribing rather than opening their own upstream. Every other
        subscriber stays attached and receives chunks from the new primary.
        """
        if self._direct_broadcast_primary.get(stream_id) != primary_connection_id:
            return

        queues = self._direct_broadcast_queues.get(stream_id)
        # Drop subscribers whose own client already disconnected: their queue
        # lingers until their generator is finalized, and promoting one would
        # leave the stream with a primary that never reads.
        for conn_id in list(queues or {}):
            cancel = self.connection_cancel_events.get(conn_id)
            if cancel is None or cancel.is_set():
                queues.pop(conn_id, None)
        if not queues:
            self._direct_broadcast_primary.pop(stream_id, None)
            self._direct_broadcast_queues.pop(stream_id, None)
            self._handoff_settled.pop(stream_id, None)
            return

        # The departing primary only hands off its upstream connection when it
        # left because its client disconnected, so only then is it worth waiting.
        departing_cancel = self.connection_cancel_events.get(primary_connection_id)
        stream_info = self.streams.get(stream_id)
        if (
            departing_cancel is not None
            and departing_cancel.is_set()
            and stream_info is not None
            and not stream_info.is_vod
        ):
            self._handoff_settled[stream_id] = asyncio.Event()
        else:
            self._handoff_settled.pop(stream_id, None)

        next_connection_id = next(iter(queues))
        next_queue = queues.pop(next_connection_id)
        self._direct_broadcast_primary[stream_id] = next_connection_id

        try:
            next_queue.put_nowait(None)  # None sentinel = promote to primary
        except asyncio.QueueFull:
            try:
                next_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            next_queue.put_nowait(None)

    @staticmethod
    def _promotion_overlap_trimmer(
        stream_info: "StreamInfo",
    ) -> Optional[OverlapTrimmer]:
        """Overlap trimmer for a subscriber that may be promoted to primary.

        Only live TS can be spliced this way. Not tied to Strict Live TS mode:
        a promotion fallback is a reconnect the client never asked for, so the
        replay it causes is always unwanted.
        """
        if (
            not stream_info.is_live_continuous
            or not settings.STRICT_LIVE_TS_OVERLAP_TRIM
        ):
            return None
        return OverlapTrimmer(
            settings.STRICT_LIVE_TS_OVERLAP_SIGNATURE_SIZE,
            settings.STRICT_LIVE_TS_OVERLAP_MAX_SEARCH_SIZE,
            settings.STRICT_LIVE_TS_OVERLAP_MAX_WAIT,
        )

    def _settle_handoff(self, stream_id: str) -> None:
        """Wake a promoted subscriber waiting on this stream's upstream handoff."""
        settled = self._handoff_settled.get(stream_id)
        if settled is not None:
            settled.set()

    def _can_hand_off_upstream(
        self, stream_id: str, client_id: str, cancel_event: asyncio.Event
    ) -> bool:
        """Whether a departing primary should park its upstream for a subscriber.

        Only when its own client disconnected (the upstream is still healthy),
        the stream is live, and other clients are still watching.
        """
        stream_info = self.streams.get(stream_id)
        return (
            cancel_event.is_set()
            and stream_info is not None
            and not stream_info.is_vod
            and len(self.stream_clients.get(stream_id, set()) - {client_id}) > 0
        )

    def _offer_upstream_handoff(
        self, stream_id: str, client_id: str, handoff_entry: tuple
    ) -> None:
        """Park a departing primary's upstream connection for the promoted subscriber.

        Reusing the connection avoids opening a second one (which could exceed
        provider limits and makes the provider replay its buffer). The entry is
        closed if nobody claims it within 5 seconds.
        """
        self._handoff_upstream[stream_id] = handoff_entry
        logger.info(
            f"Upstream connection handed off for stream {stream_id} "
            f"(client {client_id} disconnected, subscriber will inherit)"
        )

        async def _cleanup_handoff() -> None:
            await asyncio.sleep(5)
            # Only close this entry — a newer handoff for the same stream may
            # have replaced it in the meantime.
            if self._handoff_upstream.get(stream_id) is not handoff_entry:
                return
            self._handoff_upstream.pop(stream_id, None)
            try:
                await handoff_entry[0].__aexit__(None, None, None)
            except Exception:
                pass
            logger.info(f"Closed unclaimed handoff upstream for stream {stream_id}")

        asyncio.ensure_future(_cleanup_handoff())

    async def _claim_handoff(self, stream_id: str) -> Optional[tuple]:
        """Take the departing primary's upstream connection, if it offers one.

        The departing primary stores the handoff from its generator's finally
        block, which can run after this subscriber has already been promoted.
        When a handoff is expected, wait up to PRIMARY_HANDOFF_WAIT_SECONDS for
        it rather than opening a new connection straight away.
        """
        handoff = self._handoff_upstream.pop(stream_id, None)
        if handoff is not None:
            return handoff

        settled = self._handoff_settled.get(stream_id)
        if settled is None:
            return None

        try:
            await asyncio.wait_for(
                settled.wait(), timeout=settings.PRIMARY_HANDOFF_WAIT_SECONDS
            )
        except asyncio.TimeoutError:
            logger.info(
                f"No upstream handoff for stream {stream_id} within "
                f"{settings.PRIMARY_HANDOFF_WAIT_SECONDS}s"
            )
        finally:
            if self._handoff_settled.get(stream_id) is settled:
                self._handoff_settled.pop(stream_id, None)

        return self._handoff_upstream.pop(stream_id, None)

    async def _serve_subscriber_stream(
        self,
        stream_id: str,
        client_id: str,
        connection_id: str,
        cancel_event: asyncio.Event,
    ) -> StreamingResponse:
        """Return a StreamingResponse that reads from a broadcast queue instead of upstream."""
        stream_info = self.streams[stream_id]
        queue: asyncio.Queue = asyncio.Queue(maxsize=DIRECT_QUEUE_CHUNKS)
        generation = stream_info.direct_generation

        if stream_id not in self._direct_broadcast_queues:
            self._direct_broadcast_queues[stream_id] = {}
        self._direct_broadcast_queues[stream_id][connection_id] = queue
        self._watch_primary_stalls(stream_id)

        logger.info(
            f"Client {client_id} subscribing to existing direct stream {stream_id} "
            f"(avoiding duplicate upstream connection)"
        )

        async def subscriber_generate():
            bytes_served = 0
            consecutive_timeouts = 0
            queue_timeout = 10.0
            # Remembers the tail of what this client received, so that if it is
            # promoted and has to open a fresh upstream, the provider's replayed
            # buffer can be trimmed instead of jumping the viewer back.
            overlap_trimmer = self._promotion_overlap_trimmer(stream_info)
            try:
                while True:
                    if generation != stream_info.direct_generation:
                        return
                    try:
                        chunk = await asyncio.wait_for(
                            queue.get(), timeout=queue_timeout
                        )
                    except asyncio.TimeoutError:
                        consecutive_timeouts += 1
                        if generation != stream_info.direct_generation:
                            return
                        if cancel_event.is_set():
                            return
                        # Check if stream still exists
                        if stream_id not in self.streams:
                            return
                        # Determine if the primary reader is gone.
                        # Check: primary entry removed, primary's cancel_event
                        # set/missing, OR consecutive timeouts with no data.
                        # For live IPTV, even a single 3s gap with no data is
                        # highly abnormal, so we promote quickly.
                        primary_conn_id = self._direct_broadcast_primary.get(stream_id)
                        primary_gone = primary_conn_id is None
                        if not primary_gone and primary_conn_id:
                            primary_cancel = self.connection_cancel_events.get(
                                primary_conn_id
                            )
                            if primary_cancel is None or primary_cancel.is_set():
                                primary_gone = True
                        if not primary_gone and consecutive_timeouts >= 2:
                            if stream_info.end_session_on_reconnect:
                                # The primary owns upstream recovery. A slow
                                # resolver must not start competing selectors.
                                continue
                            # 2 × 10s = 20 seconds with zero data from primary
                            logger.info(
                                f"Subscriber {client_id} has had {consecutive_timeouts} "
                                f"consecutive timeouts ({consecutive_timeouts * queue_timeout:.0f}s) "
                                f"with no data from primary — treating as dead"
                            )
                            # Clear stale primary entry so we can promote.
                            # Do NOT call _signal_subscribers_end here — that
                            # would send None to other subscribers' queues,
                            # causing them all to try promoting simultaneously.
                            # Instead, just remove the stale primary entry;
                            # _promoted_primary_generate will register us as the
                            # new primary and broadcast to remaining subscribers.
                            self._direct_broadcast_primary.pop(stream_id, None)
                            primary_gone = True
                        if primary_gone:
                            logger.info(
                                f"Subscriber {client_id} detected primary gone "
                                f"(timeout path), promoting to primary"
                            )
                            async with aclosing(
                                self._relay_promoted_primary(
                                    stream_id,
                                    client_id,
                                    connection_id,
                                    cancel_event,
                                    overlap_trimmer,
                                )
                            ) as promoted:
                                async for promoted_chunk in promoted:
                                    yield promoted_chunk
                                    bytes_served += len(promoted_chunk)
                            return
                        continue

                    if chunk is False or generation != stream_info.direct_generation:
                        return
                    if chunk is None:
                        # Primary reader stopped — promote this subscriber
                        # to primary so the stream continues without interruption.
                        logger.info(
                            f"Subscriber {client_id} promoting to primary for stream {stream_id} "
                            f"(previous primary disconnected), bytes_served so far: {bytes_served}"
                        )
                        # aclosing() finalizes the promoted generator as soon as
                        # this one exits, so its finally (upstream handoff) runs
                        # immediately rather than whenever it is garbage collected.
                        async with aclosing(
                            self._relay_promoted_primary(
                                stream_id,
                                client_id,
                                connection_id,
                                cancel_event,
                                overlap_trimmer,
                            )
                        ) as promoted:
                            async for promoted_chunk in promoted:
                                yield promoted_chunk
                                bytes_served += len(promoted_chunk)
                        return

                    if cancel_event.is_set():
                        return

                    consecutive_timeouts = 0  # Reset on successful data
                    yield chunk
                    if overlap_trimmer is not None:
                        overlap_trimmer.record(chunk)
                    bytes_served += len(chunk)

                    # Update client stats
                    if client_id in self.clients:
                        self.clients[client_id].bytes_served += len(chunk)
                        self.clients[client_id].last_access = datetime.now(timezone.utc)
                        self.clients[client_id].last_data_time = datetime.now(
                            timezone.utc
                        )

            finally:
                # Remove this subscriber's queue
                if stream_id in self._direct_broadcast_queues:
                    self._direct_broadcast_queues[stream_id].pop(connection_id, None)
                # Clean up connection and client
                self.connection_cancel_events.pop(connection_id, None)
                await self.cleanup_client(client_id, connection_id)

        # Determine content type from stream URL
        current_url = stream_info.current_url or stream_info.original_url
        if current_url.endswith((".ts", "?profile=pass")) or "/live/" in current_url:
            content_type = "video/mp2t"
        elif current_url.endswith(".mp4"):
            content_type = "video/mp4"
        elif current_url.endswith(".mkv"):
            content_type = "video/x-matroska"
        else:
            content_type = "application/octet-stream"

        headers = {
            "Content-Type": content_type,
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
            "Access-Control-Allow-Headers": "*",
            "Access-Control-Expose-Headers": "*",
            "Accept-Ranges": "none",
            "Connection": "keep-alive",
        }

        return StreamingResponse(
            subscriber_generate(),
            status_code=200,
            media_type=content_type,
            headers=headers,
        )

    def _relay_promoted_primary(
        self,
        stream_id: str,
        client_id: str,
        connection_id: str,
        cancel_event: asyncio.Event,
        overlap_trimmer: Optional[OverlapTrimmer] = None,
    ) -> AsyncGenerator[bytes, None]:
        source = self._promoted_primary_generate(
            stream_id, client_id, connection_id, cancel_event, overlap_trimmer
        )
        stream_info = self.streams.get(stream_id)
        if stream_info is None or self._is_qsv_owned_input(stream_info):
            return source
        return self._relay_primary(connection_id, source)

    async def _promoted_primary_generate(
        self,
        stream_id: str,
        client_id: str,
        connection_id: str,
        cancel_event: asyncio.Event,
        overlap_trimmer: Optional[OverlapTrimmer] = None,
    ):
        """Async generator for a subscriber that has been promoted to primary.

        Inherits the departing primary's upstream connection when it was handed
        off (falling back to a fresh connection) and streams chunks to the client
        while broadcasting to any remaining subscribers. On the fresh-connection
        fallback, ``overlap_trimmer`` (fed by the subscriber with what its client
        already received) drops the provider's replayed buffer, and the splice is
        marked with a TS discontinuity when no overlap is found. This is a simplified
        version of the full generate() inside stream_continuous_direct —
        it handles the common case (upstream works, stream until client or
        upstream disconnects) but does NOT include retry / failover logic.
        If the upstream fails, the promoted primary exits and the media
        player will reconnect normally.
        """
        if stream_id not in self.streams:
            return

        stream_info = self.streams[stream_id]

        # Register as the new primary reader for this stream.
        generation = stream_info.direct_generation
        self._direct_broadcast_primary[stream_id] = connection_id
        if stream_id not in self._direct_broadcast_queues:
            self._direct_broadcast_queues[stream_id] = {}
        # Remove our own subscriber queue so we don't broadcast to ourselves
        self._direct_broadcast_queues[stream_id].pop(connection_id, None)

        active_url = stream_info.current_url or stream_info.original_url
        headers = build_source_headers(stream_info, active_url)

        client_to_use = (
            self.live_stream_client
            if stream_info.is_live_continuous
            else self.http_client
        )

        async def _open_fresh_upstream():
            nonlocal generation
            logger.info(
                f"Promoted subscriber {client_id} opening new upstream connection "
                f"for stream {stream_id} to {active_url}"
            )
            ctx = client_to_use.stream(
                "GET",
                active_url,
                headers=headers,
                follow_redirects=True,
                **fetch_options(stream_info),
            )
            if asyncio.iscoroutine(ctx):
                ctx = await ctx
            resp = await ctx.__aenter__()
            try:
                resp.raise_for_status()
            except Exception:
                await ctx.__aexit__(None, None, None)
                raise
            if self._is_qsv_owned_input(stream_info):
                stream_info.direct_generation += 1
                generation = stream_info.direct_generation
            logger.info(
                f"Promoted primary connected: {resp.status_code} for stream {stream_id}"
            )
            return ctx, resp

        chunk_timeout = (
            settings.LIVE_CHUNK_TIMEOUT_SECONDS
            if hasattr(settings, "LIVE_CHUNK_TIMEOUT_SECONDS")
            else 5.0
        )

        async def _next_chunk(iterator):
            if chunk_timeout and chunk_timeout > 0:
                return await asyncio.wait_for(
                    iterator.__anext__(), timeout=chunk_timeout
                )
            return await iterator.__anext__()

        stream_context = None
        mark_discontinuity = False
        try:
            # Prefer the departing primary's upstream connection (stored by its
            # finally block when it exited due to client disconnect). Reusing the
            # SAME TCP connection continues from exactly where the old primary
            # left off; a fresh connection makes the provider replay its buffer
            # and costs an extra provider connection slot.
            handoff = await self._claim_handoff(stream_id)
            first_chunk = None
            stream_iterator = None
            if handoff:
                stream_context, response, stream_iterator = handoff
                logger.info(
                    f"Promoted subscriber {client_id} inherited upstream "
                    f"connection for stream {stream_id} (seamless handoff)"
                )
                try:
                    first_chunk = await _next_chunk(stream_iterator)
                except Exception as e:
                    logger.warning(
                        f"Inherited upstream for stream {stream_id} is unusable "
                        f"({type(e).__name__}), ending or reconnecting upstream"
                    )
                    try:
                        await stream_context.__aexit__(None, None, None)
                    except Exception:
                        pass
                    stream_context = None
                    stream_iterator = None

            if stream_iterator is None:
                if stream_info.end_session_on_reconnect:
                    # Let finally select failover before ending this generation;
                    # resetting here would make its stale-generation guard skip it.
                    return
                stream_context, response = await _open_fresh_upstream()
                stream_iterator = ShieldedUpstreamReader(
                    response.aiter_bytes(chunk_size=32768)
                )
                # A fresh connection usually starts from the provider's rolling
                # buffer, behind what viewers already have. Trim the replayed
                # overlap when possible, otherwise flag the splice to the players.
                if stream_info.is_live_continuous:
                    mark_discontinuity = True
                    if overlap_trimmer is not None:
                        overlap_trimmer.arm()

            while True:
                try:
                    if first_chunk is not None:
                        chunk, first_chunk = first_chunk, None
                    else:
                        chunk = await _next_chunk(stream_iterator)
                except asyncio.TimeoutError:
                    logger.warning(
                        f"Promoted primary chunk timeout for stream {stream_id}, "
                        f"client {client_id} - exiting"
                    )
                    break
                except StopAsyncIteration:
                    break

                if generation != stream_info.direct_generation:
                    return
                if overlap_trimmer is not None and overlap_trimmer.pending:
                    chunk, trim_result = overlap_trimmer.feed(
                        chunk, asyncio.get_event_loop().time()
                    )
                    if trim_result == TRIM_MATCHED:
                        # Exact byte continuation of what viewers already have,
                        # so there is no splice point to signal.
                        mark_discontinuity = False
                        logger.info(
                            f"Promoted primary trimmed {overlap_trimmer.last_trimmed_bytes} "
                            f"bytes of replayed overlap for stream {stream_id} "
                            f"({self._describe_trim(overlap_trimmer)})"
                        )
                    elif trim_result == TRIM_NO_MATCH:
                        logger.info(
                            f"Promoted primary found no overlap for stream {stream_id} "
                            f"({overlap_trimmer.last_reason}; {self._describe_trim(overlap_trimmer)}), "
                            f"forwarding {len(chunk)} held bytes unchanged"
                        )
                    if not chunk:
                        continue

                if mark_discontinuity:
                    chunk = self._splice_chunk(chunk, overlap_trimmer, stream_id)
                    mark_discontinuity = False

                if cancel_event.is_set():
                    # This client is leaving, but the chunk is already read from
                    # the upstream - pass it on so the next primary resumes from
                    # the following byte without a gap.
                    self._broadcast_chunk_to_subscribers(stream_id, chunk)
                    break

                # Broadcast before yielding: if this client disconnects while
                # suspended at the yield, subscribers still get the chunk and the
                # handed-off upstream continues seamlessly from the next one.
                self._broadcast_chunk_to_subscribers(stream_id, chunk)
                yield chunk

                # Update stats
                if client_id in self.clients:
                    self.clients[client_id].bytes_served += len(chunk)
                    self.clients[client_id].last_access = datetime.now(timezone.utc)
                    self.clients[client_id].last_data_time = datetime.now(timezone.utc)
                if stream_id in self.streams:
                    self.streams[stream_id].total_bytes_served += len(chunk)
                    self.streams[stream_id].last_access = datetime.now(timezone.utc)

        except (GeneratorExit, asyncio.CancelledError):
            # This client disconnected (generator closed, or the response task
            # cancelled mid-read). Mark it so the finally hands the upstream on
            # to the next subscriber rather than closing it.
            cancel_event.set()
            raise
        except Exception as e:
            logger.error(f"Error in promoted primary for stream {stream_id}: {e}")
        finally:
            if stream_context is not None:
                if (
                    generation == stream_info.direct_generation
                    and self._can_hand_off_upstream(stream_id, client_id, cancel_event)
                ):
                    self._offer_upstream_handoff(
                        stream_id,
                        client_id,
                        (stream_context, response, stream_iterator),
                    )
                else:
                    try:
                        await stream_context.__aexit__(None, None, None)
                    except Exception:
                        pass
            self._settle_handoff(stream_id)
            # Hand the stream to the next subscriber, if any remain.
            if (
                stream_info.end_session_on_reconnect
                and not cancel_event.is_set()
                and generation == stream_info.direct_generation
            ):
                if stream_info.failover_resolver_url or stream_info.failover_urls:
                    await self._try_update_failover_url(
                        stream_id, "promoted_upstream_ended"
                    )
                await self._end_direct_generation(stream_id, connection_id)
            self._signal_subscribers_end(stream_id, connection_id)

    def _is_qsv_owned_input(self, stream_info: StreamInfo) -> bool:
        """Only the reciprocal, server-created private input can opt in."""
        outer = self.streams.get(stream_info.normalization_parent_id)
        return bool(
            outer is not None
            and outer.normalization_input_id == stream_info.stream_id
            and outer.metadata.get("normalization_encoder") == "qsv"
        )

    async def stream_continuous_direct(
        self, stream_id: str, client_id: str, range_header: Optional[str] = None
    ) -> StreamingResponse:
        info = self.streams.get(stream_id)
        if info is None or not self._is_qsv_owned_input(info):
            return await self._stream_continuous_direct_original(
                stream_id, client_id, range_header
            )
        configured_max = settings.MAX_FAILOVER_ATTEMPTS
        request = _DirectInputRequest(
            configured_max
            if configured_max > 0
            else (len(info.failover_urls) if info.failover_urls else 999)
        )
        response = await self._stream_continuous_direct_original(
            stream_id, client_id, range_header, _input_request=request
        )

        # Wrap the response, not just the primary generator: subscriber queues,
        # promoted readers and seamless upstream handoffs all pass this boundary.
        original = response.body_iterator
        initial_epoch = info.direct_generation
        initial_client = self.clients.get(client_id)
        initial_connection_id = (
            initial_client.active_connection_id if initial_client else None
        )

        async def canonicalized():
            source = original
            epoch = initial_epoch
            connection_id = initial_connection_id

            def request_is_active():
                return request.is_active(self.clients, client_id)

            output_started = False
            while True:
                adapter = TSCanonicalizer()
                try:
                    async with aclosing(source):
                        try:
                            if not request_is_active():
                                return
                            async for chunk in source:
                                if self.streams.get(stream_id) is not info:
                                    return
                                current_epoch = info.direct_generation
                                if current_epoch != epoch:
                                    adapter.start_generation()
                                    epoch = current_epoch
                                # Source generators fence stale reads before yielding.
                                data = adapter.feed(chunk)
                                if data:
                                    output_started = True
                                    yield data
                            tail = adapter.finish()
                            if tail:
                                yield tail
                            return
                        except TSCanonicalizationError:
                            # This error lives outside the raw source generator and
                            # must be recovered here, on the owned input (not FFmpeg's
                            # outer stream). Never feed rejected bytes to the decoder.
                            async with info.direct_recovery_lock:
                                if (
                                    not request_is_active()
                                    or self.streams.get(stream_id) is not info
                                    or not self._is_qsv_owned_input(info)
                                    or epoch != info.direct_generation
                                    or self._direct_broadcast_primary.get(stream_id)
                                    not in (None, connection_id)
                                ):
                                    raise
                                recovered = False
                                # A failed adapter cannot be reused. Replacing it
                                # after output would reset CC/codec ABI mid-encoder;
                                # late errors therefore end this input cleanly.
                                if (
                                    not output_started
                                    and (
                                        info.failover_resolver_url or info.failover_urls
                                    )
                                    and request.reserve_failover()
                                ):
                                    recovered = await self._update_failover_url(
                                        stream_id,
                                        "normalization_input_error",
                                        expected_generation=epoch,
                                    )
                                if (
                                    not request_is_active()
                                    or self.streams.get(stream_id) is not info
                                    or epoch != info.direct_generation
                                    or not self._is_qsv_owned_input(info)
                                ):
                                    raise
                                # Invalidate the rejected source before aclose can
                                # promote subscribers or offer its upstream handoff.
                                next_epoch = epoch + 1
                                if (
                                    connection_id is not None
                                    and self._direct_broadcast_primary.get(stream_id)
                                    == connection_id
                                ):
                                    await self._detach_direct_generation(
                                        stream_id, connection_id
                                    )
                                else:
                                    info.direct_generation += 1
                                if not recovered:
                                    raise
                                epoch = next_epoch
                                if (
                                    not request_is_active()
                                    or self.streams.get(stream_id) is not info
                                    or epoch != info.direct_generation
                                    or not self._is_qsv_owned_input(info)
                                    or self._direct_broadcast_primary.get(stream_id)
                                    not in (None, connection_id)
                                ):
                                    raise
                                # Closing this raw reader is a source replacement,
                                # not a disconnect of the owning HTTP request.
                                request.closing_for_recovery = True
                finally:
                    reopening = request.closing_for_recovery
                    request.closing_for_recovery = False
                    if not reopening and connection_id is not None:
                        await self.cleanup_client(client_id, connection_id)
                # The old upstream is closed before opening the selected candidate.
                # Keep this HTTP response open and reset all adapter discovery state.
                if (
                    not request_is_active()
                    or self.streams.get(stream_id) is not info
                    or epoch != info.direct_generation
                    or not self._is_qsv_owned_input(info)
                    or self._direct_broadcast_primary.get(stream_id)
                    not in (None, connection_id)
                ):
                    if connection_id is not None:
                        await self.cleanup_client(client_id, connection_id)
                    return
                if connection_id is not None:
                    self.connection_cancel_events.pop(connection_id, None)
                next_response = await self._stream_continuous_direct_original(
                    stream_id, client_id, range_header, _input_request=request
                )
                source = next_response.body_iterator
                epoch = info.direct_generation
                connection_id = request.connection_id

        response.body_iterator = canonicalized()
        return response

    async def _stream_continuous_direct_original(
        self,
        stream_id: str,
        client_id: str,
        range_header: Optional[str] = None,
        *,
        _input_request: Optional[_DirectInputRequest] = None,
    ) -> StreamingResponse:
        """
        Direct byte-for-byte proxy for continuous streams (.ts, .mp4, .mkv).
        Provider connection is truly ephemeral and only open while streaming.

        For live (non-VOD) streams, the first client becomes the "primary" reader
        that opens the upstream connection and broadcasts chunks to any subsequent
        clients via asyncio queues. This prevents duplicate upstream connections
        that would waste provider connection slots (and may cause the provider to
        kill the original connection).

        When Strict Live TS Mode is enabled (globally via STRICT_LIVE_TS=true or per-stream):
        - Strips Range headers completely for live TS streams
        - Pre-buffers 256-512 KB before sending to client for smoother playback
        - Implements circuit breaker to detect and avoid stalled upstream endpoints
        - Returns HTTP 200 (never 206) with no Content-Length for live streams
        """
        if stream_id not in self.streams:
            raise HTTPException(status_code=404, detail="Stream not found")

        stream_info = self.streams[stream_id]
        current_url = stream_info.current_url or stream_info.original_url

        # Register this client
        generation = stream_info.direct_generation
        if client_id not in self.clients:
            await self.register_client(client_id, stream_id)

        # Generate a unique connection ID for this streaming request
        # This prevents race conditions when the same client makes concurrent connections (e.g., Kodi seeking)
        connection_id = str(uuid.uuid4())

        # Create cancellation event for this specific connection
        cancel_event = asyncio.Event()
        self.connection_cancel_events[connection_id] = cancel_event

        # Update the client's active connection ID
        if client_id in self.clients:
            self.clients[client_id].active_connection_id = connection_id
            logger.debug(
                f"Client {client_id} now has active connection: {connection_id}"
            )

        request_client = self.clients.get(client_id)
        if _input_request is not None:
            _input_request.client = request_client
            _input_request.connection_id = connection_id
            _input_request.cancel_event = cancel_event

        def input_request_is_active():
            return (
                self.streams.get(stream_id) is stream_info
                and generation == stream_info.direct_generation
                and self._is_qsv_owned_input(stream_info)
                and request_client is not None
                and self.clients.get(client_id) is request_client
                and request_client.active_connection_id == connection_id
                and not cancel_event.is_set()
            )

        async def select_failover(selected_stream_id, reason):
            if _input_request is None:
                return await self._try_update_failover_url(selected_stream_id, reason)
            # Transport and adapter selectors spend the same response budget.
            # Recheck after lock acquisition; stale readers must not select again.
            async with stream_info.direct_recovery_lock:
                if (
                    not input_request_is_active()
                    or not _input_request.reserve_failover()
                ):
                    return False
                recovered = await self._update_failover_url(
                    selected_stream_id, reason, expected_generation=generation
                )
                return recovered and input_request_is_active()

        # --- Direct stream broadcasting (connection sharing) ---
        # For live (non-VOD) streams, if another client is already reading from upstream
        # for this stream_id, subscribe to its broadcast instead of opening a duplicate
        # upstream connection. Duplicate connections waste provider connection slots and
        # may cause the provider to kill the original connection after a few seconds.
        # VOD is excluded because each client needs independent Range request support.
        if not stream_info.is_vod and stream_id in self._direct_broadcast_primary:
            return await self._serve_subscriber_stream(
                stream_id, client_id, connection_id, cancel_event
            )

        # This client becomes the primary reader for this stream.
        # Register BEFORE entering generate() so that any client arriving between now
        # and the first yielded chunk will see the primary and subscribe.
        self._direct_broadcast_primary[stream_id] = connection_id
        # Keep any subscribers still attached from a previous primary.
        self._direct_broadcast_queues.setdefault(stream_id, {})

        # Determine if strict mode is enabled (global or per-stream)
        # NEVER apply strict mode to VOD/timeshift content - it needs more time to start
        strict_mode_enabled = (
            settings.STRICT_LIVE_TS or stream_info.strict_live_ts
        ) and not stream_info.is_vod

        # Check circuit breaker - if upstream marked as bad, try failover immediately
        # Skip for VOD/timeshift since it's provider-specific
        if (
            strict_mode_enabled
            and stream_info.upstream_marked_bad_until
            and not stream_info.is_vod
        ):
            if datetime.now(timezone.utc) < stream_info.upstream_marked_bad_until:
                logger.warning(
                    f"Stream {stream_id} upstream marked as bad until {stream_info.upstream_marked_bad_until}, attempting immediate failover"
                )
                has_failover = bool(
                    stream_info.failover_resolver_url or stream_info.failover_urls
                )
                if has_failover:
                    await select_failover(stream_id, "circuit_breaker_bad_upstream")
                    current_url = stream_info.current_url or stream_info.original_url
                    # Clear the bad marker since we switched to a new upstream
                    stream_info.upstream_marked_bad_until = None
            else:
                # Cooldown expired, clear the marker
                logger.info(
                    f"Stream {stream_id} circuit breaker cooldown expired, clearing bad upstream marker"
                )
                stream_info.upstream_marked_bad_until = None

        if strict_mode_enabled and stream_info.is_live_continuous:
            logger.info(
                f"Starting direct proxy with STRICT LIVE TS MODE for client {client_id}, stream {stream_id}"
            )
        else:
            logger.info(
                f"Starting direct proxy for client {client_id}, stream {stream_id}"
            )

        # Variables to capture from the generator for response headers
        provider_status_code = None
        provider_content_range = None
        provider_content_length = None

        # Parse Range start byte (needed for VOD upstream reconnection)
        range_start = 0
        if range_header:
            m = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
            if m:
                range_start = int(m.group(1))

        async def generate():
            """Generator that directly proxies bytes from provider to client with failover support"""
            nonlocal generation
            nonlocal \
                provider_status_code, \
                provider_content_range, \
                provider_content_length

            bytes_served = 0
            resume_from_byte = None
            chunk_count = 0
            response = None
            stream_context = None
            stream_iterator = None
            last_stats_update = 0  # Track bytes at last stats update
            vod_reconnects = 0
            failover_count = 0
            silent_reconnect_count = 0
            # Loop time of the last same-URL retry, per URL (a resolver can rotate back
            # to a URL it already used, so only remembering the last one is not enough)
            last_same_url_retry_times: dict[str, float] = {}
            skip_prebuffer = False
            mark_discontinuity = False
            chunk_count_at_last_reconnect = 0
            # Trims the provider's replayed rolling-buffer overlap after a silent
            # reconnect so the client doesn't jump back (Strict Live TS only).
            overlap_trimmer = (
                OverlapTrimmer(
                    settings.STRICT_LIVE_TS_OVERLAP_SIGNATURE_SIZE,
                    settings.STRICT_LIVE_TS_OVERLAP_MAX_SEARCH_SIZE,
                    settings.STRICT_LIVE_TS_OVERLAP_MAX_WAIT,
                )
                if strict_mode_enabled
                and stream_info.is_live_continuous
                and settings.STRICT_LIVE_TS_OVERLAP_TRIM
                else None
            )
            # What armed the pending trim, for the log line, and the failover
            # count at the last connection (a pass with the same count is a retry).
            overlap_trim_cause = "silent reconnect"
            last_failover_count = 0
            broke_for_failover = (
                False  # True when inner loop broke due to failover_event detection
            )
            # Use configured max or fall back to total available failovers (0 = unlimited)
            configured_max = settings.MAX_FAILOVER_ATTEMPTS
            if configured_max > 0:
                max_failovers = configured_max
            elif stream_info.failover_urls:
                max_failovers = len(stream_info.failover_urls)
            elif stream_info.failover_resolver_url:
                max_failovers = (
                    999  # Resolver-based: let the resolver decide when to stop
                )
            else:
                max_failovers = 3  # No failovers configured, keep original default
            max_vod_reconnects = 5
            # Flag: upstream finished serving this range naturally (not a client disconnect/error)
            # Used to skip immediate client removal for VOD, since clients may seek again
            natural_vod_completion = False

            # Retry tracking variables for handling temporary connection issues
            retry_count = 0
            max_retries = settings.STREAM_RETRY_ATTEMPTS
            retry_delay = settings.STREAM_RETRY_DELAY
            total_timeout_start = asyncio.get_event_loop().time()
            total_timeout = settings.STREAM_TOTAL_TIMEOUT

            # Per-client monitoring state — MUST be local, not on the shared stream_info.
            # Multiple clients each run their own generate() coroutine but share one
            # StreamInfo object. If these lived on stream_info, concurrent generators
            # would corrupt each other's byte windows / counters, producing false
            # low-bitrate or silence detections and spurious failovers.
            bitrate_check_start_time: Optional[float] = None
            bitrate_bytes_window: int = 0
            low_bitrate_count: int = 0
            bitrate_monitoring_started: bool = False
            silence_check_start_time: Optional[float] = None
            silence_audio_buffer: bytes = b""
            silence_count: int = 0
            silence_monitoring_started: bool = False

            # Outer try/finally guarantees _signal_subscribers_end() runs
            # even when the generator is GC'd without resuming (Starlette
            # stops iterating after client disconnect, so post-loop code
            # after the while is unreachable).  The call is idempotent.
            try:

                class PrimarySwitched(Exception):
                    pass

                async def timed_live_chunk():
                    try:
                        return await asyncio.wait_for(
                            next_live_chunk(), timeout=chunk_timeout
                        )
                    except asyncio.TimeoutError:
                        # A committed switch owns the boundary even when the old
                        # read is being retired exactly at the chunk deadline.
                        if (
                            stream_info.stall_switch_pending
                            and stream_info.failover_event.is_set()
                        ):
                            if (
                                generation != stream_info.direct_generation
                                or cancel_event.is_set()
                                or self.streams.get(stream_id) is not stream_info
                                or request_client is None
                                or self.clients.get(client_id) is not request_client
                                or request_client.active_connection_id != connection_id
                                or self._direct_broadcast_primary.get(stream_id)
                                != connection_id
                            ):
                                raise _DirectGenerationEnded
                            raise PrimarySwitched
                        raise

                async def next_live_chunk():
                    assert stream_iterator is not None
                    # A manual switch can commit while the consumer holds a yielded chunk.
                    if (
                        stream_info.failover_event.is_set()
                        and stream_info.stall_switch_pending
                    ):
                        raise PrimarySwitched
                    if (
                        chunk_count > connection_start_chunks
                        and not failover_count
                        and not retry_count
                        and chunk_timeout
                        > _PRIMARY_STALL_DELAY + _PRIMARY_LOOKUP_BUDGET
                    ):
                        parent = self._probe_parent(stream_info)
                        if parent is not None:

                            def owns_read():
                                return (
                                    not cancel_event.is_set()
                                    and self.streams.get(stream_id) is stream_info
                                    and self.streams.get(
                                        stream_info.normalization_parent_id
                                    )
                                    is parent
                                    and parent.normalization_input_id == stream_id
                                    and request_client is not None
                                    and self.clients.get(client_id) is request_client
                                    and request_client.active_connection_id
                                    == connection_id
                                    and self._direct_broadcast_primary.get(stream_id)
                                    == connection_id
                                    and generation == stream_info.direct_generation
                                )

                            read = stream_iterator.pending_read()
                            switched = await self._probe_live_primary(
                                stream_info, read, cancel_event, owns_read
                            )
                            if not switched and not read.done():
                                # A manual switch can still arrive after the probe budget.
                                signal = asyncio.create_task(
                                    stream_info.failover_event.wait()
                                )
                                stopped = asyncio.create_task(cancel_event.wait())
                                try:
                                    await asyncio.wait(
                                        {read, signal, stopped},
                                        return_when=asyncio.FIRST_COMPLETED,
                                    )
                                finally:
                                    signal.cancel()
                                    stopped.cancel()
                                if not owns_read():
                                    raise _DirectGenerationEnded
                                switched = stream_info.failover_event.is_set()
                            if switched:
                                # Retire the old read only after committing its replacement.
                                read.cancel()
                                await asyncio.sleep(0)
                                if not owns_read():
                                    raise _DirectGenerationEnded
                                raise PrimarySwitched
                    return await stream_iterator.__anext__()

                # Main streaming loop with automatic reconnection on failover
                attempted_generation = False
                while failover_count <= max_failovers:
                    if generation != stream_info.direct_generation:
                        break
                    if attempted_generation and stream_info.end_session_on_reconnect:
                        await self._end_direct_generation(stream_id, connection_id)
                        break
                    attempted_generation = True
                    # Check cancel_event at the top of each iteration so we
                    # exit promptly when the ASGI disconnect monitor fires
                    # instead of starting another connection attempt.
                    if cancel_event.is_set():
                        logger.info(
                            f"Cancel event set before connection attempt for client {client_id}, exiting"
                        )
                        break

                    # Clear any stale failover_event from a previous iteration so it
                    # can't be mistaken for a new signal on this connection attempt.
                    # Generators that detect the event clear it themselves; this is
                    # only a safety net for the cases where they don't (e.g. the
                    # client disconnected before the next chunk arrived).
                    stream_info.failover_event.clear()

                    # Any upstream switch — failover or silent reconnect — produces a splice
                    # point in the TS byte stream. Signal discontinuity so downstream decoders
                    # (ChannelsDVR, VLC, etc.) reinitialise at the boundary rather than trying
                    # to decode the new stream as a continuation of the old one.
                    # silent reconnects set this flag themselves (before their continue), so
                    # this only triggers for failovers (failover_count > 0).
                    if failover_count > 0:
                        mark_discontinuity = True
                    # Every new connection gets a fresh search. Bytes still held
                    # from a connection that died mid-search would otherwise be
                    # spliced to the next one inside the search buffer, out of
                    # packet alignment, with its time counting against MAX_WAIT;
                    # the next connection replays them anyway. A replacement
                    # account (or a retry of one) often replays what the client
                    # already has, so failovers are searched too when enabled.
                    if overlap_trimmer is not None:
                        rearm_failover = (
                            settings.STRICT_LIVE_TS_FAILOVER_OVERLAP_TRIM
                            and failover_count > 0
                        )
                        if (
                            rearm_failover or overlap_trimmer.pending
                        ) and overlap_trimmer.arm():
                            if failover_count > last_failover_count:
                                overlap_trim_cause = "failover"
                        last_failover_count = failover_count

                    try:
                        # Get current URL (may have changed due to failover)
                        active_url = stream_info.current_url or stream_info.original_url

                        # Emit stream started event (or resumed after failover)
                        if failover_count == 0:
                            await self._emit_event(
                                "STREAM_STARTED",
                                stream_id,
                                {
                                    "url": active_url,
                                    "client_id": client_id,
                                    "mode": "direct_proxy",
                                    "metadata": stream_info.metadata,
                                },
                            )
                        else:
                            logger.info(
                                f"Reconnecting client {client_id} to failover URL: {active_url}"
                            )

                        # Prepare headers
                        headers = build_source_headers(stream_info, active_url)

                        # IMPORTANT: Do NOT send Range headers for live continuous streams
                        # Live IPTV streams (.ts) are infinite and don't support range requests
                        # Range requests can cause providers to immediately close the connection
                        # In strict mode, we are even more aggressive about stripping Range headers
                        if range_header:
                            if stream_info.is_live_continuous:
                                # Never send Range for live streams
                                if strict_mode_enabled:
                                    logger.info(
                                        f"STRICT MODE: Completely stripping Range header for live TS stream: {range_header}"
                                    )
                                else:
                                    logger.info(
                                        "Ignoring Range header for live stream (not supported)"
                                    )
                            elif not strict_mode_enabled:
                                # VOD stream, not in strict mode - honor range request
                                if resume_from_byte is not None:
                                    headers["Range"] = f"bytes={resume_from_byte}-"
                                    logger.info(
                                        f"Resuming VOD upstream from byte {resume_from_byte}"
                                    )
                                else:
                                    headers["Range"] = range_header
                                    logger.info(
                                        f"Including Range header for VOD stream: {range_header}"
                                    )

                        # Select appropriate HTTP client
                        client_to_use = (
                            self.live_stream_client
                            if stream_info.is_live_continuous
                            else self.http_client
                        )

                        # OPEN provider connection - happens ONLY when client starts consuming
                        logger.info(
                            f"Opening provider connection for {stream_id} to {active_url}"
                        )

                        # Get the stream context manager
                        stream_context = client_to_use.stream(
                            "GET",
                            active_url,
                            headers=headers,
                            follow_redirects=True,
                            **fetch_options(stream_info),
                        )
                        # If the client returned a coroutine (test stub), await it to get the context manager
                        if asyncio.iscoroutine(stream_context):
                            stream_context = await stream_context
                        # Enter the context to get the response object
                        response = await stream_context.__aenter__()

                        # 416 means the requested range starts at/after EOF - players
                        # probing the end of a VOD/catchup file (e.g. mpv/ffmpeg) do this
                        # routinely. It's a definitive answer for that exact range, not a
                        # transient upstream fault, so retrying only stalls the client
                        # (several seconds per request). Hand it straight back instead.
                        if stream_info.is_vod and response.status_code == 416:
                            provider_status_code = response.status_code
                            provider_content_range = response.headers.get(
                                "content-range"
                            )
                            natural_vod_completion = True
                            logger.info(
                                f"Provider returned 416 for range {range_header} on stream {stream_id}, "
                                f"passing it through to client {client_id}"
                            )
                            break

                        # Now we can call methods on the actual response object
                        response.raise_for_status()

                        # QSV's private normalizer keeps one HTTP input across
                        # source failures. A new successful upstream response is
                        # a new TS identity epoch (not each output chunk).
                        if generation != stream_info.direct_generation:
                            raise _DirectGenerationEnded()
                        if self._is_qsv_owned_input(stream_info):
                            stream_info.direct_generation += 1
                            generation = stream_info.direct_generation

                        # Capture provider response details for proper HTTP 206 handling
                        provider_status_code = response.status_code
                        provider_content_range = response.headers.get("content-range")
                        provider_content_length = response.headers.get("content-length")

                        logger.info(
                            f"Provider connected: {response.status_code}, Content-Type: {response.headers.get('content-type')}"
                        )
                        if provider_content_range:
                            logger.info(
                                f"Provider Content-Range: {provider_content_range}"
                            )

                        # Reset retry counter on successful connection
                        # This gives us fresh retries for any issues during streaming
                        if retry_count > 0:
                            logger.info(
                                f"Connection successful after {retry_count} retries, resetting retry counter"
                            )
                            retry_count = 0
                        # Clear any previous error status code on successful connection
                        stream_info.last_error_status_code = None

                        connection_start_chunks = chunk_count
                        # Create a single iterator for the response stream
                        # IMPORTANT: Async iterators can only be consumed once! We must use the same
                        # iterator for both pre-buffering and main streaming. The pre-buffer phase yields
                        # chunks directly (no storage), then breaks to let the main loop continue seamlessly.
                        stream_iterator = ShieldedUpstreamReader(
                            response.aiter_bytes(chunk_size=32768)
                        )

                        # Initialize last_chunk_time for circuit breaker tracking
                        last_chunk_time = asyncio.get_event_loop().time()

                        # Pre-buffering for Strict Live TS Mode
                        # Skip pre-buffer on silent reconnects to avoid replaying upstream
                        # rolling-buffer data that was already sent to the client.
                        # Also skipped while an overlap trim is pending: pre-buffered
                        # chunks go straight to the client, past the trimmer, and the
                        # trimmer already holds data until it knows where to resume.
                        target_prebuffer = (
                            settings.STRICT_LIVE_TS_PREBUFFER_SIZE
                            if strict_mode_enabled
                            and stream_info.is_live_continuous
                            and not skip_prebuffer
                            and not (
                                overlap_trimmer is not None and overlap_trimmer.pending
                            )
                            else 0
                        )
                        skip_prebuffer = False

                        if target_prebuffer > 0:
                            logger.info(
                                f"STRICT MODE: Pre-buffering {target_prebuffer} bytes (~0.5-1s) before streaming to client {client_id}"
                            )
                            prebuffer_start = asyncio.get_event_loop().time()
                            prebuffer_timeout = (
                                settings.STRICT_LIVE_TS_PREBUFFER_TIMEOUT
                            )
                            prebuffer_size = 0
                            prebuffer_chunks = 0
                            # Use per-chunk timeout to avoid blocking indefinitely when upstream stalls
                            chunk_timeout = (
                                settings.LIVE_CHUNK_TIMEOUT_SECONDS
                                if hasattr(settings, "LIVE_CHUNK_TIMEOUT_SECONDS")
                                else 5.0
                            )

                            # Pre-buffer by reading from the iterator until we reach target
                            while True:
                                try:
                                    if chunk_timeout and chunk_timeout > 0:
                                        chunk = await timed_live_chunk()
                                    else:
                                        chunk = await stream_iterator.__anext__()

                                    # Yield immediately - no separate storage needed
                                    if generation != stream_info.direct_generation:
                                        raise _DirectGenerationEnded
                                    # Inject discontinuity on the very first pre-buffer chunk
                                    # after a failover so the player reinitialises decoders
                                    # before it sees any post-splice data.
                                    if mark_discontinuity:
                                        chunk = self._splice_chunk(
                                            chunk, overlap_trimmer, stream_id
                                        )
                                        mark_discontinuity = False
                                    # Broadcast before yielding (see _promoted_primary_generate).
                                    self._broadcast_chunk_to_subscribers(
                                        stream_id, chunk
                                    )
                                    yield chunk
                                    if overlap_trimmer is not None:
                                        overlap_trimmer.record(chunk)
                                    bytes_served += len(chunk)
                                    chunk_count += 1
                                    prebuffer_size += len(chunk)
                                    prebuffer_chunks += 1

                                    # Update last chunk time for circuit breaker
                                    last_chunk_time = asyncio.get_event_loop().time()

                                    # Check timeout for prebuffer overall
                                    if (
                                        asyncio.get_event_loop().time()
                                        - prebuffer_start
                                        > prebuffer_timeout
                                    ):
                                        logger.warning(
                                            f"STRICT MODE: Pre-buffer timeout after {prebuffer_timeout}s, proceeding with {prebuffer_size} bytes"
                                        )
                                        break

                                    # Reached target - break and continue with normal streaming
                                    if prebuffer_size >= target_prebuffer:
                                        logger.info(
                                            f"STRICT MODE: Pre-buffer complete: {prebuffer_size} bytes in {prebuffer_chunks} chunks"
                                        )
                                        break

                                except asyncio.TimeoutError:
                                    logger.warning(
                                        f"STRICT MODE: Pre-buffer chunk timeout ({chunk_timeout}s), proceeding with {prebuffer_size} bytes"
                                    )
                                    break
                                except StopAsyncIteration:
                                    # Upstream closed during pre-buffer; exit prebuffer loop
                                    logger.info(
                                        "STRICT MODE: Upstream closed during pre-buffer"
                                    )
                                    break

                            logger.info(
                                f"STRICT MODE: Emitted pre-buffer, now streaming live for client {client_id}"
                            )

                        # Direct byte-for-byte proxy - Continue with the SAME iterator
                        # Track time of last received chunk for circuit breaker
                        circuit_breaker_timeout = (
                            settings.STRICT_LIVE_TS_CIRCUIT_BREAKER_TIMEOUT
                            if strict_mode_enabled
                            else 0
                        )

                        # Continue streaming from where pre-buffer left off (or from start if no pre-buffer)
                        broke_for_failover = False
                        exit_reason = "eof"
                        while True:
                            try:
                                # Read next chunk with a per-chunk timeout to detect silent stalls.
                                # VOD gets a shorter timeout so a stalled upstream (e.g. re-seeking
                                # after a Range request) reconnects before the client gives up.
                                if stream_info.is_vod:
                                    chunk_timeout = getattr(
                                        settings, "VOD_CHUNK_TIMEOUT_SECONDS", 5.0
                                    )
                                else:
                                    chunk_timeout = (
                                        settings.LIVE_CHUNK_TIMEOUT_SECONDS
                                        if hasattr(
                                            settings, "LIVE_CHUNK_TIMEOUT_SECONDS"
                                        )
                                        else 5.0
                                    )
                                if chunk_timeout and chunk_timeout > 0:
                                    try:
                                        chunk = await timed_live_chunk()
                                    except asyncio.TimeoutError:
                                        # No data received within chunk timeout
                                        if generation != stream_info.direct_generation:
                                            raise _DirectGenerationEnded
                                        exit_reason = "timeout"
                                        logger.warning(
                                            f"No data received for {chunk_timeout}s from upstream for stream {stream_id}, client {client_id}"
                                        )

                                        # Check if we've exceeded total timeout across all retries
                                        elapsed_total = (
                                            asyncio.get_event_loop().time()
                                            - total_timeout_start
                                        )
                                        total_timeout_exceeded = (
                                            total_timeout > 0
                                            and elapsed_total > total_timeout
                                        )

                                        # Try retrying the current URL first before failover
                                        allow_initial_retry = (
                                            not stream_info.is_vod
                                        ) or bytes_served == 0
                                        if (
                                            retry_count < max_retries
                                            and not total_timeout_exceeded
                                            and allow_initial_retry
                                        ):
                                            retry_count += 1
                                            current_delay = (
                                                retry_delay * (1.5 ** (retry_count - 1))
                                                if settings.STREAM_RETRY_EXPONENTIAL_BACKOFF
                                                else retry_delay
                                            )
                                            logger.info(
                                                f"Retrying connection for stream {stream_id}, client {client_id} "
                                                f"(attempt {retry_count}/{max_retries}, delay: {current_delay}s)"
                                            )

                                            # Clean up current connection
                                            if stream_context is not None:
                                                try:
                                                    await stream_context.__aexit__(
                                                        None, None, None
                                                    )
                                                except Exception:
                                                    pass
                                            stream_context = None
                                            response = None

                                            # Wait before retrying (cancel-aware)
                                            try:
                                                await asyncio.wait_for(
                                                    cancel_event.wait(),
                                                    timeout=current_delay,
                                                )
                                                # cancel_event fired during wait
                                                break
                                            except asyncio.TimeoutError:
                                                pass

                                            # Break to reconnect with same URL
                                            break

                                        # Retries exhausted or total timeout exceeded, try failover
                                        has_failover = bool(
                                            stream_info.failover_resolver_url
                                            or stream_info.failover_urls
                                        )
                                        if (
                                            has_failover
                                            and failover_count < max_failovers
                                            and not stream_info.is_vod
                                        ):
                                            logger.info(
                                                f"Retries exhausted, attempting failover due to chunk timeout for client {client_id} "
                                                f"(failover attempt {failover_count + 1}/{max_failovers})"
                                            )
                                            failover_ok = await select_failover(
                                                stream_id,
                                                "chunk_timeout_after_retries",
                                            )
                                            failover_count += 1
                                            if not failover_ok:
                                                logger.warning(
                                                    f"Failover failed for stream {stream_id}, giving up"
                                                )
                                                break
                                            # Reset retry counter for new URL
                                            retry_count = 0
                                            if stream_context is not None:
                                                try:
                                                    await stream_context.__aexit__(
                                                        None, None, None
                                                    )
                                                except Exception:
                                                    pass
                                            stream_context = None
                                            response = None
                                            break  # Reconnect with new URL
                                        else:
                                            # Sticky-session recovery path: if we were pinned to a redirected backend,
                                            # reset to its entry URL and reconnect once before failing.
                                            if self._revert_stale_sticky_origin(
                                                stream_info
                                            ):
                                                logger.info(
                                                    f"Retrying stream {stream_id} after sticky origin recovery"
                                                )
                                                retry_count = 0
                                                if stream_context is not None:
                                                    try:
                                                        await stream_context.__aexit__(
                                                            None, None, None
                                                        )
                                                    except Exception:
                                                        pass
                                                stream_context = None
                                                response = None
                                                continue

                                            # For VOD, upstream can stall; reconnect instead of terminating client stream
                                            if (
                                                stream_info.is_vod
                                                and bytes_served > 0
                                                and vod_reconnects < max_vod_reconnects
                                            ):
                                                vod_reconnects += 1
                                                resume_from_byte = (
                                                    range_start + bytes_served
                                                )
                                                logger.warning(
                                                    f"VOD chunk timeout ({chunk_timeout}s); reconnecting from byte {resume_from_byte} "
                                                    f"(attempt {vod_reconnects}/{max_vod_reconnects})"
                                                )
                                                if stream_context is not None:
                                                    try:
                                                        await stream_context.__aexit__(
                                                            None, None, None
                                                        )
                                                    except Exception:
                                                        pass
                                                stream_context = None
                                                response = None
                                                break  # break inner loop -> reconnect outer loop
                                            else:
                                                reason = (
                                                    "total_timeout_exceeded"
                                                    if total_timeout_exceeded
                                                    else "no_failover_available"
                                                )
                                                await self._emit_event(
                                                    "STREAM_FAILED",
                                                    stream_id,
                                                    {
                                                        "client_id": client_id,
                                                        "error": f"No data received for {chunk_timeout}s",
                                                        "error_type": "chunk_timeout",
                                                        "reason": reason,
                                                        "retry_count": retry_count,
                                                        "no_failover": not has_failover,
                                                    },
                                                )
                                                # Terminate streaming — break to
                                                # post-loop cleanup so subscribers
                                                # are signaled and client is cleaned up.
                                                break

                                else:
                                    chunk = await stream_iterator.__anext__()
                            except StopAsyncIteration:
                                break
                            # Update last chunk time
                            if generation != stream_info.direct_generation:
                                raise _DirectGenerationEnded
                            last_chunk_time = asyncio.get_event_loop().time()

                            # Check if streaming should be cancelled
                            if cancel_event.is_set():
                                logger.info(
                                    f"Streaming cancelled for client {client_id} by external request"
                                )
                                break

                            # Check for failover event
                            if stream_info.failover_event.is_set():
                                stream_info.failover_event.clear()  # Clear immediately to prevent infinite loop
                                logger.info(
                                    f"Failover detected for stream {stream_id}, reconnecting client {client_id}"
                                )
                                # Reset per-client monitoring state for new connection
                                if settings.ENABLE_SILENCE_DETECTION:
                                    silence_audio_buffer = b""
                                    silence_monitoring_started = False
                                    silence_check_start_time = None
                                    silence_count = 0
                                if settings.ENABLE_BITRATE_MONITORING:
                                    bitrate_monitoring_started = False
                                    bitrate_check_start_time = None
                                    bitrate_bytes_window = 0
                                    low_bitrate_count = 0
                                # Close current connection
                                if stream_context is not None:
                                    try:
                                        await stream_context.__aexit__(None, None, None)
                                    except Exception:
                                        pass
                                stream_context = None
                                response = None
                                broke_for_failover = True
                                failover_count += 1
                                # Break inner loop to reconnect with new URL
                                break

                            if overlap_trimmer is not None and overlap_trimmer.pending:
                                chunk, trim_result = overlap_trimmer.feed(
                                    chunk, asyncio.get_event_loop().time()
                                )
                                if trim_result == TRIM_MATCHED:
                                    # Exact byte continuation of what the client already has,
                                    # so there is no splice point to signal.
                                    mark_discontinuity = False
                                    logger.info(
                                        f"STRICT MODE: Trimmed {overlap_trimmer.last_trimmed_bytes} bytes of replayed "
                                        f"overlap after {overlap_trim_cause} for stream {stream_id}, client {client_id} "
                                        f"({self._describe_trim(overlap_trimmer)})"
                                    )
                                elif trim_result == TRIM_NO_MATCH:
                                    logger.info(
                                        f"STRICT MODE: No overlap found after {overlap_trim_cause} for stream {stream_id}, "
                                        f"client {client_id} ({overlap_trimmer.last_reason}; "
                                        f"{self._describe_trim(overlap_trimmer)}), "
                                        f"forwarding {len(chunk)} held bytes unchanged"
                                    )
                                if not chunk:
                                    # Still searching (or the match consumed the whole chunk)
                                    chunk_count += 1
                                    continue

                            if mark_discontinuity:
                                chunk = self._splice_chunk(
                                    chunk, overlap_trimmer, stream_id
                                )
                                mark_discontinuity = False
                            # Broadcast before yielding (see _promoted_primary_generate).
                            self._broadcast_chunk_to_subscribers(stream_id, chunk)
                            yield chunk
                            if overlap_trimmer is not None:
                                overlap_trimmer.record(chunk)
                            bytes_served += len(chunk)
                            chunk_count += 1

                            # Bitrate monitoring - detect degraded streams
                            # State is per-client (local vars) to avoid corruption when
                            # multiple clients share the same StreamInfo.
                            if settings.ENABLE_BITRATE_MONITORING and stream_info:
                                current_time = asyncio.get_event_loop().time()

                                # Grace period - don't monitor during initial buffering
                                if not bitrate_monitoring_started:
                                    if bitrate_check_start_time is None:
                                        bitrate_check_start_time = current_time
                                    elif (
                                        current_time - bitrate_check_start_time
                                        >= settings.BITRATE_MONITORING_GRACE_PERIOD
                                    ):
                                        # Grace period over, start real monitoring
                                        bitrate_monitoring_started = True
                                        bitrate_check_start_time = current_time
                                        bitrate_bytes_window = 0
                                else:
                                    # Add bytes to current window
                                    bitrate_bytes_window += len(chunk)

                                    # Check if interval elapsed
                                    elapsed = current_time - (
                                        bitrate_check_start_time or current_time
                                    )
                                    if elapsed >= settings.BITRATE_CHECK_INTERVAL:
                                        # Calculate bitrate in bytes/second
                                        bitrate = (
                                            bitrate_bytes_window / elapsed
                                            if elapsed > 0
                                            else 0
                                        )

                                        if bitrate < settings.MIN_BITRATE_THRESHOLD:
                                            low_bitrate_count += 1
                                            logger.warning(
                                                f"Low bitrate detected for stream {stream_id}: "
                                                f"{bitrate:.0f} B/s ({bitrate * 8 / 1000:.0f} Kbps), "
                                                f"threshold: {settings.MIN_BITRATE_THRESHOLD * 8 / 1000:.0f} Kbps, "
                                                f"count: {low_bitrate_count}/{settings.BITRATE_FAILOVER_THRESHOLD}"
                                            )

                                            # Trigger failover if threshold exceeded
                                            # Skip failover for VOD/timeshift since it's provider-specific
                                            if (
                                                low_bitrate_count
                                                >= settings.BITRATE_FAILOVER_THRESHOLD
                                            ):
                                                has_failover = bool(
                                                    stream_info.failover_resolver_url
                                                    or stream_info.failover_urls
                                                )
                                                if (
                                                    has_failover
                                                    and failover_count < max_failovers
                                                    and not stream_info.is_vod
                                                ):
                                                    logger.error(
                                                        f"Bitrate consistently below threshold for stream {stream_id}, "
                                                        f"triggering failover (attempt {failover_count + 1}/{max_failovers})"
                                                    )
                                                    failover_ok = await select_failover(
                                                        stream_id, "low_bitrate"
                                                    )
                                                    # Re-arm monitoring even if we keep the current response.
                                                    low_bitrate_count = 0
                                                    bitrate_monitoring_started = False
                                                    bitrate_check_start_time = None
                                                    bitrate_bytes_window = 0
                                                    if failover_ok:
                                                        failover_count += 1
                                                        # Close current connection
                                                        if stream_context is not None:
                                                            try:
                                                                await stream_context.__aexit__(
                                                                    None, None, None
                                                                )
                                                            except Exception:
                                                                pass
                                                        stream_context = None
                                                        response = None
                                                        break  # Reconnect with new URL
                                        else:
                                            # Good bitrate - reset counter
                                            if low_bitrate_count > 0:
                                                logger.info(
                                                    f"Bitrate recovered for stream {stream_id}: "
                                                    f"{bitrate * 8 / 1000:.0f} Kbps, resetting low bitrate counter"
                                                )
                                            low_bitrate_count = 0

                                        # Reset window for next interval
                                        bitrate_check_start_time = current_time
                                        bitrate_bytes_window = 0

                            # Silence detection - detect silent audio streams
                            # Per-stream setting takes precedence over global ENV var
                            # State is per-client (local vars) to avoid corruption when
                            # multiple clients share the same StreamInfo.
                            silence_enabled = (
                                stream_info.enable_silence_detection
                                if stream_info.enable_silence_detection is not None
                                else settings.ENABLE_SILENCE_DETECTION
                            )
                            if (
                                silence_enabled
                                and stream_info
                                and not stream_info.is_vod
                            ):
                                current_time = asyncio.get_event_loop().time()
                                eff_grace = (
                                    stream_info.silence_monitoring_grace_period
                                    if stream_info.silence_monitoring_grace_period
                                    is not None
                                    else settings.SILENCE_MONITORING_GRACE_PERIOD
                                )
                                eff_interval = (
                                    stream_info.silence_check_interval
                                    if stream_info.silence_check_interval is not None
                                    else settings.SILENCE_CHECK_INTERVAL
                                )
                                eff_threshold = (
                                    stream_info.silence_failover_threshold
                                    if stream_info.silence_failover_threshold
                                    is not None
                                    else settings.SILENCE_FAILOVER_THRESHOLD
                                )

                                if not silence_monitoring_started:
                                    if silence_check_start_time is None:
                                        silence_check_start_time = current_time
                                    elif (
                                        current_time - silence_check_start_time
                                        >= eff_grace
                                    ):
                                        silence_monitoring_started = True
                                        silence_check_start_time = current_time
                                        silence_audio_buffer = b""
                                else:
                                    # Cap buffer at 5MB to bound memory usage on high-bitrate streams
                                    if len(silence_audio_buffer) < 5 * 1024 * 1024:
                                        silence_audio_buffer += chunk

                                    elapsed = current_time - (
                                        silence_check_start_time or current_time
                                    )
                                    if elapsed >= eff_interval:
                                        audio_buffer = silence_audio_buffer
                                        silence_audio_buffer = b""
                                        silence_check_start_time = current_time

                                        is_silent = await self._analyze_audio_silence(
                                            audio_buffer,
                                            stream_id,
                                            threshold_db=stream_info.silence_threshold_db,
                                            duration=stream_info.silence_duration,
                                        )

                                        if is_silent:
                                            silence_count += 1
                                            logger.warning(
                                                f"Silence detected for stream {stream_id}, "
                                                f"count: {silence_count}/{eff_threshold}"
                                            )

                                            if silence_count >= eff_threshold:
                                                has_failover = bool(
                                                    stream_info.failover_resolver_url
                                                    or stream_info.failover_urls
                                                )
                                                if (
                                                    has_failover
                                                    and failover_count < max_failovers
                                                ):
                                                    logger.error(
                                                        f"Persistent silence detected for stream {stream_id}, "
                                                        f"triggering failover (attempt {failover_count + 1}/{max_failovers})"
                                                    )
                                                    await select_failover(
                                                        stream_id, "silence_detected"
                                                    )
                                                    silence_count = 0
                                                    silence_monitoring_started = False
                                                    silence_check_start_time = None
                                                    silence_audio_buffer = b""
                                                    failover_count += 1
                                                    if stream_context is not None:
                                                        try:
                                                            await stream_context.__aexit__(
                                                                None, None, None
                                                            )
                                                        except Exception:
                                                            pass
                                                    stream_context = None
                                                    response = None
                                                    break
                                        else:
                                            if silence_count > 0:
                                                logger.info(
                                                    f"Audio recovered for stream {stream_id}, "
                                                    f"resetting silence counter"
                                                )
                                            silence_count = 0

                            # Update idle tracking every chunk (important for idle detection accuracy)
                            # This ensures we accurately detect when data is flowing vs stuck
                            if client_id in self.clients:
                                self.clients[client_id].last_data_time = datetime.now(
                                    timezone.utc
                                )

                            # Update stats periodically (every 10 chunks = ~320KB)
                            if chunk_count % 10 == 0:
                                # Calculate delta since last update
                                bytes_delta = bytes_served - last_stats_update

                                if client_id in self.clients:
                                    self.clients[client_id].last_access = datetime.now(
                                        timezone.utc
                                    )
                                    self.clients[client_id].bytes_served += bytes_delta
                                if stream_id in self.streams:
                                    self.streams[stream_id].last_access = datetime.now(
                                        timezone.utc
                                    )
                                    self.streams[
                                        stream_id
                                    ].total_bytes_served += bytes_delta
                                self._stats.total_bytes_served += bytes_delta

                                # Update last stats checkpoint
                                last_stats_update = bytes_served

                            # Update stats (lightweight) - log more frequently to debug
                            if chunk_count == 1:
                                logger.info(
                                    f"First chunk delivered to client {client_id}: {len(chunk)} bytes"
                                )
                            elif chunk_count <= 10:
                                logger.info(
                                    f"Chunk {chunk_count} delivered to client {client_id}: {len(chunk)} bytes"
                                )
                            elif chunk_count % 100 == 0:
                                logger.info(
                                    f"Client {client_id}: {chunk_count} chunks, {bytes_served:,} bytes served"
                                )

                        # If streaming was cancelled externally, skip failover and
                        # go straight to post-loop cleanup so subscribers are
                        # signaled and the client is cleaned up promptly.
                        if (
                            cancel_event.is_set()
                            or generation != stream_info.direct_generation
                        ):
                            break

                        # Check circuit breaker after loop exits (if strict mode enabled)
                        if stream_info.single_recovery_per_exit:
                            if broke_for_failover or response is None:
                                continue
                            if exit_reason == "timeout":
                                break

                        # Legacy post-loop classification stays default-off.
                        # Skip for VOD/timeshift since failover doesn't make sense for provider-specific content
                        if (
                            strict_mode_enabled
                            and circuit_breaker_timeout > 0
                            and not stream_info.is_vod
                        ):
                            time_since_last_chunk = (
                                asyncio.get_event_loop().time() - last_chunk_time
                            )
                            if time_since_last_chunk > circuit_breaker_timeout:
                                logger.error(
                                    f"STRICT MODE: Circuit breaker triggered for stream {stream_id}, client {client_id} - "
                                    f"no data for {time_since_last_chunk:.1f}s (threshold: {circuit_breaker_timeout}s)"
                                )
                                # Mark upstream as bad
                                cooldown_seconds = (
                                    settings.STRICT_LIVE_TS_CIRCUIT_BREAKER_COOLDOWN
                                )
                                stream_info.upstream_marked_bad_until = datetime.now(
                                    timezone.utc
                                ) + timedelta(seconds=cooldown_seconds)
                                logger.warning(
                                    f"STRICT MODE: Marking upstream as bad for {cooldown_seconds}s until {stream_info.upstream_marked_bad_until}"
                                )

                                # Try failover if available (check both resolver URL and static list)
                                has_failover = bool(
                                    stream_info.failover_resolver_url
                                    or stream_info.failover_urls
                                )
                                if has_failover and failover_count < max_failovers:
                                    logger.info(
                                        "STRICT MODE: Attempting failover due to circuit breaker"
                                    )
                                    failover_ok = await select_failover(
                                        stream_id, "circuit_breaker_timeout"
                                    )
                                    failover_count += 1
                                    if not failover_ok:
                                        # The upstream was just marked bad; reconnecting straight
                                        # back to it in a loop would only hammer the provider.
                                        logger.warning(
                                            f"No failover URL available for stream {stream_id}, giving up"
                                        )
                                        break
                                    # Close current connection
                                    if stream_context is not None:
                                        try:
                                            await stream_context.__aexit__(
                                                None, None, None
                                            )
                                        except Exception:
                                            pass
                                    stream_context = None
                                    response = None
                                    continue  # Retry with failover URL

                        # If the inner loop broke because failover_event was detected, the
                        # caller already set current_url to the intended failover URL. Just
                        # continue the outer loop to reconnect — don't call
                        # _try_update_failover_url again, which would double-advance to URL #3
                        # instead of URL #2 (regression: issue #1180, resolver mode).
                        if broke_for_failover:
                            continue

                        # If we reach here, the upstream response iterator ended without error.
                        # For live continuous streams, this is unexpected — it likely means the
                        # provider silently closed the connection (e.g., connection limit reached).
                        # Treat this as a failure and attempt failover if available.
                        if (
                            stream_info.is_live_continuous
                            and not stream_info.failover_event.is_set()
                        ):
                            has_failover = bool(
                                stream_info.failover_resolver_url
                                or stream_info.failover_urls
                            )
                            chunks_this_connection = (
                                chunk_count - chunk_count_at_last_reconnect
                            )
                            min_chunks = settings.LIVE_SILENT_RECONNECT_MIN_CHUNKS
                            retry_window = (
                                stream_info.silent_close_retry_window
                                if stream_info.silent_close_retry_window is not None
                                else settings.LIVE_SILENT_CLOSE_RETRY_WINDOW_SECONDS
                            )
                            now = asyncio.get_event_loop().time()
                            active_url = (
                                stream_info.current_url or stream_info.original_url
                            )
                            # A healthy session that was dropped is retried on the same URL
                            # once before failing over, unless the previous same-URL retry of
                            # this URL was recent (it keeps closing, so it is genuinely failing).
                            # A failover feed gets its own retry, so the window is per URL.
                            retry_same_url = (
                                has_failover
                                and retry_window > 0
                                and chunks_this_connection >= min_chunks
                                and (
                                    active_url not in last_same_url_retry_times
                                    or now - last_same_url_retry_times[active_url]
                                    >= retry_window
                                )
                            )
                            if retry_same_url:
                                silent_reconnect_count += 1
                                last_same_url_retry_times[active_url] = now
                                logger.warning(
                                    f"Live stream ended unexpectedly for client {client_id} "
                                    f"({chunks_this_connection} chunks this connection, "
                                    f"{bytes_served} bytes total) — retrying same URL before "
                                    f"failover (silent reconnect #{silent_reconnect_count})"
                                )
                                if stream_context is not None:
                                    try:
                                        await stream_context.__aexit__(None, None, None)
                                    except Exception:
                                        pass
                                stream_context = None
                                response = None
                                skip_prebuffer = True
                                mark_discontinuity = True
                                if overlap_trimmer is not None:
                                    overlap_trimmer.arm()
                                    overlap_trim_cause = "silent reconnect"
                                chunk_count_at_last_reconnect = chunk_count
                                continue  # Reconnect to same URL, client stays connected
                            if has_failover and failover_count < max_failovers:
                                logger.warning(
                                    f"Live stream ended unexpectedly for client {client_id} "
                                    f"({chunks_this_connection} chunks this connection, {bytes_served} bytes total) — "
                                    f"provider may have closed connection. "
                                    f"Attempting failover (attempt {failover_count + 1}/{max_failovers})"
                                )
                                failover_ok = await select_failover(
                                    stream_id, "live_stream_silent_close"
                                )
                                failover_count += 1
                                if failover_ok:
                                    # Reset circuit breaker state for the old upstream
                                    stream_info.upstream_marked_bad_until = None

                                    # Clean up current connection before failover
                                    if stream_context is not None:
                                        try:
                                            await stream_context.__aexit__(
                                                None, None, None
                                            )
                                        except Exception:
                                            pass
                                    stream_context = None
                                    response = None
                                    # Count the failover URL's chunks on their own, so a dead
                                    # failover is not mistaken for a healthy session to retry.
                                    chunk_count_at_last_reconnect = chunk_count
                                    continue  # Retry with failover URL
                                # No failover URL to move to. Reconnecting straight back to the URL
                                # that just closed is what turned an off-air channel into hundreds
                                # of requests a minute, so fall through to the same-URL rules below:
                                # reconnect only if this connection was healthy, otherwise end the
                                # stream and let the client reconnect at its own pace.
                                logger.warning(
                                    f"No failover URL available for stream {stream_id} after a silent close; "
                                    f"not retrying failover for this connection"
                                )
                            # No failover configured, failovers exhausted, or the resolver had no
                            # URL to offer — silently reconnect to the same URL.
                            # Providers that close connections periodically (e.g. every 10-15s)
                            # require this to keep the client (e.g. Channels DVR) connected
                            # without a full disconnect/reconnect cycle on their end.
                            # Guard: only reconnect if enough chunks were delivered since the
                            # last reconnect. A stream that closes after 1-2 chunks has ended
                            # naturally; a live stream closing after thousands of chunks is a
                            # periodic provider keep-alive pattern.
                            if chunks_this_connection < min_chunks:
                                logger.info(
                                    f"Live stream ended after {chunks_this_connection} chunks "
                                    f"(min {min_chunks} required for silent reconnect), "
                                    f"treating as natural completion for client {client_id}"
                                )
                            else:
                                silent_reconnect_count += 1
                                ended_how = (
                                    "stalled (no data received)"
                                    if exit_reason == "timeout"
                                    else "closed by provider"
                                )
                                logger.info(
                                    f"Live stream {ended_how} for stream {stream_id}, client {client_id} "
                                    f"({chunks_this_connection} chunks this connection, "
                                    f"{bytes_served} bytes total) — "
                                    f"reconnecting to same URL (silent reconnect #{silent_reconnect_count})"
                                )
                                if stream_context is not None:
                                    try:
                                        await stream_context.__aexit__(None, None, None)
                                    except Exception:
                                        pass
                                stream_context = None
                                response = None
                                # Skip pre-buffer on reconnect to avoid replaying the provider's
                                # rolling live buffer and causing a jump-back on the client.
                                skip_prebuffer = True
                                mark_discontinuity = True
                                if overlap_trimmer is not None:
                                    overlap_trimmer.arm()
                                    overlap_trim_cause = "silent reconnect"
                                chunk_count_at_last_reconnect = chunk_count
                                continue  # Reconnect to same URL, client stays connected

                        # Stream completed normally (VOD, or live with failover exhausted)
                        if not stream_info.failover_event.is_set():
                            logger.info(
                                f"Stream completed for client {client_id}: {chunk_count} chunks, {bytes_served} bytes"
                            )
                            # For VOD, mark as naturally completed so we skip immediate client removal.
                            # The client may issue more Range requests (seek probes, actual seeks, etc.)
                            # and should remain registered until a real disconnect or periodic cleanup.
                            # STREAM_STOPPED is NOT emitted here for VOD — cleanup_client already
                            # emits it when the last client truly disconnects (lines 558–572), which
                            # correctly handles seeking and resume-from-position scenarios.
                            if stream_info.is_vod:
                                natural_vod_completion = True
                            else:
                                # For live/continuous streams, natural completion means the upstream
                                # ended — emit STREAM_STOPPED now.
                                if not stream_info.stream_stopped_emitted:
                                    stream_info.stream_stopped_emitted = True
                                    await self._emit_event(
                                        "STREAM_STOPPED",
                                        stream_id,
                                        {
                                            "client_id": client_id,
                                            "bytes_served": bytes_served,
                                            "chunks_served": chunk_count,
                                            "metadata": stream_info.metadata,
                                        },
                                    )
                            break  # Exit the failover loop
                        # else: failover event was set, continue to next iteration

                    except asyncio.CancelledError:
                        # Client disconnected - on ASGI spec < 2.4 servers (uvicorn
                        # reports 2.3) Starlette cancels the response task, which
                        # raises here while awaiting the next upstream chunk. Mark
                        # the connection cancelled so the inner finally hands the
                        # upstream off instead of closing it, even when the ASGI
                        # disconnect monitor hasn't set it yet (or is disabled).
                        cancel_event.set()
                        raise

                    except GeneratorExit:
                        if _input_request and _input_request.closing_for_recovery:
                            return
                        # Client disconnected — Starlette throws GeneratorExit into the
                        # async generator when the HTTP connection closes.  Without this
                        # handler, GeneratorExit (a BaseException) propagates through the
                        # inner finally and out of the while loop, so the post-loop
                        # cleanup code (_signal_subscribers_end, cleanup_client) NEVER
                        # executes.  This leaves subscribers stuck waiting for a sentinel
                        # that never arrives and stale broadcast state that blocks
                        # reconnection.
                        logger.info(
                            f"Client {client_id} disconnected (GeneratorExit), "
                            f"signaling subscribers and cleaning up "
                            f"(bytes_served: {bytes_served})"
                        )
                        # Mark the connection cancelled first so the inner finally
                        # hands the upstream off to the promoted subscriber.
                        cancel_event.set()
                        # Signal subscribers so one of them can promote to primary
                        self._signal_subscribers_end(stream_id, connection_id)
                        # Update final stats
                        bytes_remaining = bytes_served - last_stats_update
                        if bytes_remaining > 0:
                            if client_id in self.clients:
                                self.clients[client_id].bytes_served += bytes_remaining
                                self.clients[client_id].last_access = datetime.now(
                                    timezone.utc
                                )
                            if stream_id in self.streams:
                                self.streams[
                                    stream_id
                                ].total_bytes_served += bytes_remaining
                                self.streams[stream_id].last_access = datetime.now(
                                    timezone.utc
                                )
                            self._stats.total_bytes_served += bytes_remaining
                        await self._emit_event(
                            "CLIENT_DISCONNECTED",
                            stream_id,
                            {
                                "client_id": client_id,
                                "bytes_served": bytes_served,
                                "chunks_served": chunk_count,
                                "reason": "client_disconnected",
                            },
                        )
                        await self.cleanup_client(client_id, connection_id)
                        return  # Exit the generator cleanly

                    except PrimarySwitched:
                        chunk_count_at_last_reconnect = chunk_count
                        failover_count += 1
                        continue
                    except _DirectGenerationEnded:
                        break

                    except httpx.ReadError as e:
                        if generation != stream_info.direct_generation:
                            break
                        # ReadError often means client disconnected or provider closed connection
                        # This is especially common with Range requests on live streams
                        # MUST be caught before NetworkError since ReadError is a subclass
                        error_str = str(e) if str(e) else "<empty ReadError>"
                        logger.info(
                            f"ReadError for client {client_id}: {error_str} (bytes_served: {bytes_served}, chunk_count: {chunk_count})"
                        )

                        if bytes_served == 0:
                            # No data was sent - check if we can retry before failover
                            elapsed_total = (
                                asyncio.get_event_loop().time() - total_timeout_start
                            )
                            total_timeout_exceeded = (
                                total_timeout > 0 and elapsed_total > total_timeout
                            )

                            # Try retrying the current URL first
                            allow_initial_retry = (
                                not stream_info.is_vod
                            ) or bytes_served == 0
                            if (
                                retry_count < max_retries
                                and not total_timeout_exceeded
                                and allow_initial_retry
                            ):
                                retry_count += 1
                                current_delay = (
                                    retry_delay * (1.5 ** (retry_count - 1))
                                    if settings.STREAM_RETRY_EXPONENTIAL_BACKOFF
                                    else retry_delay
                                )
                                logger.info(
                                    f"Retrying connection after ReadError for stream {stream_id}, client {client_id} "
                                    f"(attempt {retry_count}/{max_retries}, delay: {current_delay}s)"
                                )

                                # Clean up current connection
                                if stream_context is not None:
                                    try:
                                        await stream_context.__aexit__(None, None, None)
                                    except Exception:
                                        pass
                                stream_context = None
                                response = None

                                # Wait before retrying (cancel-aware)
                                try:
                                    await asyncio.wait_for(
                                        cancel_event.wait(), timeout=current_delay
                                    )
                                    # cancel_event fired — exit immediately
                                    break
                                except asyncio.TimeoutError:
                                    pass

                                continue  # Retry with same URL

                            # Retries exhausted, try failover if available
                            has_failover = bool(
                                stream_info.failover_resolver_url
                                or stream_info.failover_urls
                            )
                            if self._revert_stale_sticky_origin(stream_info):
                                logger.info(
                                    f"Retrying stream {stream_id} after sticky origin recovery"
                                )
                                retry_count = 0
                                continue

                            if (
                                has_failover
                                and failover_count < max_failovers
                                and not stream_info.is_vod
                            ):
                                logger.info(
                                    f"Retries exhausted, attempting automatic failover for client {client_id} (ReadError, no data)"
                                )
                                failover_ok = await select_failover(
                                    stream_id, "connection_error_after_retries"
                                )
                                failover_count += 1
                                if not failover_ok:
                                    logger.warning(
                                        f"Failover failed for stream {stream_id}, giving up"
                                    )
                                    break
                                # Reset retry counter for new URL
                                retry_count = 0
                                # Clean up current connection
                                if stream_context is not None:
                                    try:
                                        await stream_context.__aexit__(None, None, None)
                                    except Exception:
                                        pass
                                stream_context = None
                                response = None
                                continue  # Retry with failover URL
                            else:
                                # No retries or failover available, emit failure event
                                reason = (
                                    "total_timeout_exceeded"
                                    if total_timeout_exceeded
                                    else "no_failover_available"
                                )
                                await self._emit_event(
                                    "STREAM_FAILED",
                                    stream_id,
                                    {
                                        "client_id": client_id,
                                        "error": error_str,
                                        "error_type": "ReadError",
                                        "reason": reason,
                                        "retry_count": retry_count,
                                        "no_failover": not has_failover,
                                    },
                                )
                                break
                        else:
                            # Some data was sent.
                            # For VOD, upstream can drop mid-stream; reconnect using Range instead of treating as client disconnect.
                            if (
                                stream_info.is_vod
                                and vod_reconnects < max_vod_reconnects
                            ):
                                vod_reconnects += 1
                                resume_from_byte = range_start + bytes_served
                                logger.warning(
                                    f"VOD upstream ReadError mid-stream; reconnecting from byte {resume_from_byte} "
                                    f"(attempt {vod_reconnects}/{max_vod_reconnects})"
                                )

                                # Clean up current connection
                                if stream_context is not None:
                                    try:
                                        await stream_context.__aexit__(None, None, None)
                                    except Exception:
                                        pass
                                stream_context = None
                                response = None

                                continue  # Reconnect outer loop with Range bytes=resume_from_byte-
                            elif stream_info.is_live_continuous:
                                # Upstream dropped the connection mid-stream (TCP RST or abrupt close).
                                # Some providers periodically reset connections (e.g. every 10-15s).
                                # Treat as an upstream drop, not a client disconnect: silently reconnect
                                # if enough chunks were delivered so the client stays connected.
                                chunks_this_connection = (
                                    chunk_count - chunk_count_at_last_reconnect
                                )
                                min_chunks = settings.LIVE_SILENT_RECONNECT_MIN_CHUNKS
                                if chunks_this_connection >= min_chunks:
                                    silent_reconnect_count += 1
                                    logger.info(
                                        f"Upstream ReadError mid-stream for client {client_id} "
                                        f"({chunks_this_connection} chunks, {bytes_served} bytes) — "
                                        f"silently reconnecting (#{silent_reconnect_count})"
                                    )
                                    if stream_context is not None:
                                        try:
                                            await stream_context.__aexit__(
                                                None, None, None
                                            )
                                        except Exception:
                                            pass
                                    stream_context = None
                                    response = None
                                    skip_prebuffer = True
                                    mark_discontinuity = True
                                    if overlap_trimmer is not None:
                                        overlap_trimmer.arm()
                                        overlap_trim_cause = "silent reconnect"
                                    chunk_count_at_last_reconnect = chunk_count
                                    continue  # Reconnect outer loop, client stays connected
                                else:
                                    # Too few chunks — likely a genuine stream end or bad upstream.
                                    logger.info(
                                        f"Upstream ReadError after only {chunks_this_connection} chunks "
                                        f"(min {min_chunks}), treating as stream end for client {client_id}"
                                    )
                                    break
                            else:
                                # Non-live ReadError mid-stream -> treat as client disconnect
                                logger.info(
                                    f"Client {client_id} likely disconnected during streaming"
                                )
                                await self._emit_event(
                                    "CLIENT_DISCONNECTED",
                                    stream_id,
                                    {
                                        "client_id": client_id,
                                        "bytes_served": bytes_served,
                                        "chunks_served": chunk_count,
                                        "reason": "read_error_during_stream",
                                    },
                                )
                                break

                    except (
                        httpx.TimeoutException,
                        httpx.NetworkError,
                        httpx.HTTPError,
                    ) as e:
                        if generation != stream_info.direct_generation:
                            break
                        logger.warning(
                            f"Stream error for client {client_id}: {type(e).__name__}: {e}"
                        )

                        # Capture HTTP status code for failover resolver context
                        if isinstance(e, httpx.HTTPStatusError):
                            stream_info.last_error_status_code = e.response.status_code

                        # Check if we can retry before failover
                        elapsed_total = (
                            asyncio.get_event_loop().time() - total_timeout_start
                        )
                        total_timeout_exceeded = (
                            total_timeout > 0 and elapsed_total > total_timeout
                        )

                        # Try retrying the current URL first
                        allow_initial_retry = (
                            not stream_info.is_vod
                        ) or bytes_served == 0
                        if (
                            retry_count < max_retries
                            and not total_timeout_exceeded
                            and allow_initial_retry
                        ):
                            retry_count += 1
                            current_delay = (
                                retry_delay * (1.5 ** (retry_count - 1))
                                if settings.STREAM_RETRY_EXPONENTIAL_BACKOFF
                                else retry_delay
                            )
                            logger.info(
                                f"Retrying connection after {type(e).__name__} for stream {stream_id}, client {client_id} "
                                f"(attempt {retry_count}/{max_retries}, delay: {current_delay}s)"
                            )

                            # Clean up current connection
                            if stream_context is not None:
                                try:
                                    await stream_context.__aexit__(None, None, None)
                                except Exception:
                                    pass
                            stream_context = None
                            response = None

                            # Wait before retrying (cancel-aware)
                            try:
                                await asyncio.wait_for(
                                    cancel_event.wait(), timeout=current_delay
                                )
                                # cancel_event fired — exit immediately
                                break
                            except asyncio.TimeoutError:
                                pass

                            continue  # Retry with same URL

                        # Retries exhausted, try automatic failover
                        has_failover = bool(
                            stream_info.failover_resolver_url
                            or stream_info.failover_urls
                        )
                        if self._revert_stale_sticky_origin(stream_info):
                            logger.info(
                                f"Retrying stream {stream_id} after sticky origin recovery"
                            )
                            retry_count = 0
                            continue

                        if (
                            has_failover
                            and failover_count < max_failovers
                            and not stream_info.is_vod
                        ):
                            logger.info(
                                f"Retries exhausted, attempting automatic failover for client {client_id} "
                                f"(failover attempt {failover_count + 1}/{max_failovers})"
                            )
                            failover_ok = await select_failover(
                                stream_id,
                                f"stream_error_{type(e).__name__}_after_retries",
                            )
                            failover_count += 1
                            if not failover_ok:
                                logger.warning(
                                    f"Failover failed for stream {stream_id}, giving up"
                                )
                                break
                            # Reset retry counter for new URL
                            retry_count = 0
                            # Clean up current connection
                            if stream_context is not None:
                                try:
                                    await stream_context.__aexit__(None, None, None)
                                except Exception:
                                    pass
                            stream_context = None
                            response = None
                            continue  # Retry with failover URL
                        else:
                            # For VOD, reconnect mid-stream instead of failing the client
                            if (
                                stream_info.is_vod
                                and bytes_served > 0
                                and vod_reconnects < max_vod_reconnects
                            ):
                                vod_reconnects += 1
                                resume_from_byte = range_start + bytes_served
                                logger.warning(
                                    f"VOD upstream error {type(e).__name__} mid-stream; reconnecting from byte {resume_from_byte} "
                                    f"(attempt {vod_reconnects}/{max_vod_reconnects})"
                                )
                                if stream_context is not None:
                                    try:
                                        await stream_context.__aexit__(None, None, None)
                                    except Exception:
                                        pass
                                stream_context = None
                                response = None
                                continue

                            reason = (
                                "total_timeout_exceeded"
                                if total_timeout_exceeded
                                else "no_failover_available"
                            )
                            await self._emit_event(
                                "STREAM_FAILED",
                                stream_id,
                                {
                                    "client_id": client_id,
                                    "error": str(e),
                                    "error_type": type(e).__name__,
                                    "reason": reason,
                                    "retry_count": retry_count,
                                    "no_failover": not has_failover,
                                },
                            )
                            break

                    except (
                        ConnectionResetError,
                        ConnectionError,
                        BrokenPipeError,
                    ) as e:
                        # Client disconnected - this is normal, not an error
                        logger.info(
                            f"Client {client_id} disconnected: {type(e).__name__}"
                        )
                        await self._emit_event(
                            "CLIENT_DISCONNECTED",
                            stream_id,
                            {
                                "client_id": client_id,
                                "bytes_served": bytes_served,
                                "chunks_served": chunk_count,
                                "reason": "client_disconnected",
                            },
                        )
                        break

                    except Exception as e:
                        # Log with more detail for debugging
                        if generation != stream_info.direct_generation:
                            break
                        error_str = str(e) if str(e) else f"<empty {type(e).__name__}>"
                        logger.warning(
                            f"Stream error for client {client_id}: {type(e).__name__}: {error_str}"
                        )
                        logger.warning(
                            f"Exception details - bytes_served: {bytes_served}, chunks: {chunk_count}"
                        )

                        # Check if this looks like a client disconnection (empty error message often indicates this)
                        if not str(e) and bytes_served > 0:
                            logger.info(
                                f"Likely client disconnection for {client_id} (empty error message, data was streaming)"
                            )
                            await self._emit_event(
                                "CLIENT_DISCONNECTED",
                                stream_id,
                                {
                                    "client_id": client_id,
                                    "bytes_served": bytes_served,
                                    "chunks_served": chunk_count,
                                    "reason": "possible_client_disconnection",
                                },
                            )
                            break
                        else:
                            # Check if we can retry before failover
                            elapsed_total = (
                                asyncio.get_event_loop().time() - total_timeout_start
                            )
                            total_timeout_exceeded = (
                                total_timeout > 0 and elapsed_total > total_timeout
                            )

                            # Try retrying the current URL first
                            allow_initial_retry = (
                                not stream_info.is_vod
                            ) or bytes_served == 0
                            if (
                                retry_count < max_retries
                                and not total_timeout_exceeded
                                and allow_initial_retry
                            ):
                                retry_count += 1
                                current_delay = (
                                    retry_delay * (1.5 ** (retry_count - 1))
                                    if settings.STREAM_RETRY_EXPONENTIAL_BACKOFF
                                    else retry_delay
                                )
                                logger.info(
                                    f"Retrying connection after {type(e).__name__} for stream {stream_id}, client {client_id} "
                                    f"(attempt {retry_count}/{max_retries}, delay: {current_delay}s)"
                                )

                                # Clean up current connection
                                if stream_context is not None:
                                    try:
                                        await stream_context.__aexit__(None, None, None)
                                    except Exception:
                                        pass
                                stream_context = None
                                response = None

                                # Wait before retrying (cancel-aware)
                                try:
                                    await asyncio.wait_for(
                                        cancel_event.wait(), timeout=current_delay
                                    )
                                    # cancel_event fired — exit immediately
                                    break
                                except asyncio.TimeoutError:
                                    pass

                                continue  # Retry with same URL

                            # Try failover for unknown errors too
                            has_failover = bool(
                                stream_info.failover_resolver_url
                                or stream_info.failover_urls
                            )
                            if self._revert_stale_sticky_origin(stream_info):
                                logger.info(
                                    f"Retrying stream {stream_id} after sticky origin recovery"
                                )
                                retry_count = 0
                                continue

                            if (
                                has_failover
                                and failover_count < max_failovers
                                and not stream_info.is_vod
                            ):
                                logger.info(
                                    f"Retries exhausted, attempting automatic failover for client {client_id} (unknown error)"
                                )
                                failover_ok = await select_failover(
                                    stream_id,
                                    f"unknown_error_{type(e).__name__}_after_retries",
                                )
                                failover_count += 1
                                if not failover_ok:
                                    logger.warning(
                                        f"Failover failed for stream {stream_id}, giving up"
                                    )
                                    break
                                # Reset retry counter for new URL
                                retry_count = 0
                                # Clean up current connection
                                if stream_context is not None:
                                    try:
                                        await stream_context.__aexit__(None, None, None)
                                    except Exception:
                                        pass
                                stream_context = None
                                response = None
                                continue  # Retry with failover URL
                            else:
                                reason = (
                                    "total_timeout_exceeded"
                                    if total_timeout_exceeded
                                    else "no_failover_available"
                                )
                                await self._emit_event(
                                    "STREAM_FAILED",
                                    stream_id,
                                    {
                                        "client_id": client_id,
                                        "error": error_str,
                                        "error_type": type(e).__name__,
                                        "reason": reason,
                                        "retry_count": retry_count,
                                        "bytes_served": bytes_served,
                                    },
                                )
                                break

                    finally:
                        # When the client disconnected (cancel_event set) and the
                        # stream is live, hand off the upstream connection to the
                        # promoted subscriber instead of closing it.  This avoids
                        # opening a second connection (which could exceed provider
                        # limits) and eliminates the ~250ms gap/skip.
                        if (
                            generation == stream_info.direct_generation
                            and stream_context is not None
                            and (
                                not self._is_qsv_owned_input(stream_info)
                                or bool(self._direct_broadcast_queues.get(stream_id))
                            )
                            and self._can_hand_off_upstream(
                                stream_id, client_id, cancel_event
                            )
                        ):
                            self._offer_upstream_handoff(
                                stream_id,
                                client_id,
                                (stream_context, response, stream_iterator),
                            )
                            # Prevent the outer finally from signaling again
                            stream_context = None
                        elif stream_context is not None:
                            try:
                                await stream_context.__aexit__(None, None, None)
                                logger.info(
                                    f"Provider connection closed for client {client_id}"
                                )
                            except Exception as close_error:
                                logger.warning(f"Error closing response: {close_error}")

                        # Handoff decided either way — stop the promoted subscriber waiting.
                        self._settle_handoff(stream_id)

                # Primary reader is exiting — promote one subscriber to take over.
                # The rest stay attached and receive chunks from the new primary.
                if stream_info.end_session_on_reconnect and not cancel_event.is_set():
                    await self._end_direct_generation(stream_id, connection_id)
                self._signal_subscribers_end(stream_id, connection_id)

                # Update final stats (add any remaining bytes not yet counted)
                bytes_remaining = bytes_served - last_stats_update
                if bytes_remaining > 0:
                    if client_id in self.clients:
                        self.clients[client_id].bytes_served += bytes_remaining
                        self.clients[client_id].last_access = datetime.now(timezone.utc)

                    if stream_id in self.streams:
                        self.streams[stream_id].total_bytes_served += bytes_remaining
                        self.streams[stream_id].last_access = datetime.now(timezone.utc)

                    self._stats.total_bytes_served += bytes_remaining

                # For VOD ranges that ended naturally (upstream finished serving bytes),
                # keep the client registered so subsequent seek requests from the same
                # client (Kodi file-size probe → actual seek → etc.) can reuse it without
                # re-registration gaps.  The periodic cleanup will remove truly idle clients.
                # For all other exits (client disconnect, error, cancel), do a full cleanup.
                if natural_vod_completion:
                    if connection_id in self.connection_cancel_events:
                        del self.connection_cancel_events[connection_id]
                    if (
                        client_id in self.clients
                        and self.clients[client_id].active_connection_id
                        == connection_id
                    ):
                        self.clients[client_id].active_connection_id = None
                        # Mark as not connected so capacity checks don't count this
                        # stale client as active. If the player seeks, the next request
                        # will set is_connected = True again via register_client().
                        self.clients[client_id].is_connected = False
                    logger.info(
                        f"VOD range served naturally for client {client_id} (connection {connection_id}), "
                        f"client kept registered for potential seek requests"
                    )
                else:
                    # Cleanup client - pass connection_id to prevent race conditions
                    await self.cleanup_client(client_id, connection_id)
            finally:
                # Safety net: signal subscribers no matter how the generator
                # exits (GC, GeneratorExit, exception).  This is idempotent —
                # if _signal_subscribers_end already ran via the post-loop code
                # or the ASGI disconnect monitor, it's a no-op.
                if stream_info.end_session_on_reconnect and not cancel_event.is_set():
                    await self._end_direct_generation(stream_id, connection_id)
                self._signal_subscribers_end(stream_id, connection_id)

        # Determine content type
        # Add `or current_url.endswith('?profile=pass')` to handle TVHeadend passthrough URLs
        if current_url.endswith((".ts", "?profile=pass")) or "/live/" in current_url:
            content_type = "video/mp2t"
        elif current_url.endswith(".mp4"):
            content_type = "video/mp4"
        elif current_url.endswith(".mkv"):
            content_type = "video/x-matroska"
        elif current_url.endswith(".webm"):
            content_type = "video/webm"
        else:
            content_type = "application/octet-stream"

        headers = {
            "Content-Type": content_type,
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
            "Access-Control-Allow-Headers": "*",
            "Access-Control-Expose-Headers": "*",
        }

        # For live streams, explicitly state we don't support range requests
        # In strict mode, be even more explicit
        if stream_info.is_live_continuous:
            headers["Accept-Ranges"] = "none"
            if strict_mode_enabled:
                # Remove any connection-related headers that might interfere
                headers["Connection"] = "keep-alive"
                logger.debug(
                    "STRICT MODE: Setting Accept-Ranges: none and Connection: keep-alive"
                )
        else:
            headers["Accept-Ranges"] = "bytes"

        # Create generator to start streaming
        gen = generate()

        # Consume first iteration to capture provider response headers
        # This is necessary to determine if we should return 206 or 200
        try:
            first_chunk = await gen.__anext__()
        except StopAsyncIteration:
            if provider_status_code == 416:
                if provider_content_range:
                    headers["Content-Range"] = provider_content_range
                return StreamingResponse(
                    iter([]),
                    status_code=416,
                    media_type=content_type,
                    headers=headers,
                )

            # Empty stream
            return StreamingResponse(iter([]), media_type=content_type, headers=headers)

        # Now we have provider_status_code, provider_content_range, provider_content_length
        # Determine proper response status and headers
        status_code = 200

        if range_header and provider_content_range:
            headers["Content-Range"] = provider_content_range

        if provider_content_length:
            headers["Content-Length"] = provider_content_length

        # In strict mode for live TS, NEVER return 206 or Content-Length
        if (
            strict_mode_enabled or stream_info.end_session_on_reconnect
        ) and stream_info.is_live_continuous:
            status_code = 200
            # Do NOT include Content-Length or Content-Range for live streams in strict mode
            headers.pop("Content-Length", None)
            headers.pop("Content-Range", None)
            logger.info(
                "STRICT MODE: Returning 200 OK without Content-Length or Content-Range for live TS stream"
            )
        elif range_header and provider_status_code == 206 and provider_content_range:
            # Provider returned 206, we should also return 206 (only for non-strict or VOD)
            status_code = 206
            logger.info(
                f"Returning 206 Partial Content with range: {provider_content_range} and length {provider_content_length}"
            )

        # Capture ownership before disconnect/delete can remove the outer stream.
        qsv_owned_input = self._is_qsv_owned_input(stream_info)

        # Create new generator that yields the first chunk then continues with the rest
        async def generate_with_first_chunk():
            try:
                yield first_chunk
                async for chunk in gen:
                    yield chunk
            finally:
                if qsv_owned_input:
                    # Adapter rejection can happen on the prefetched first chunk.
                    # Closing only this wrapper leaves the provider generator open.
                    await gen.aclose()

        # Only live streams are shared. QSV inputs are read by FFmpeg and fence their
        # chunks by generation, so they are never read ahead of it.
        if stream_info.is_vod or qsv_owned_input:
            body = generate_with_first_chunk()
            if stream_info.is_vod and settings.VOD_PAUSE_GRACE_SECONDS > 0:
                body = self._track_vod_pause(connection_id, body)
        else:
            body = self._relay_primary(connection_id, gen, first_chunk)

        return StreamingResponse(
            body,
            status_code=status_code,
            media_type=content_type,
            headers=headers,
        )

    async def _track_vod_pause(
        self, connection_id: str, body: AsyncGenerator[bytes, None]
    ) -> AsyncGenerator[bytes, None]:
        # A paused player or a full playback buffer leaves this suspended at yield.
        # Only that wait is recorded: a slow provider read doesn't earn the grace.
        try:
            async for chunk in body:
                self._vod_writes[connection_id] = datetime.now(timezone.utc)
                yield chunk
                self._vod_writes.pop(connection_id, None)
        finally:
            self._vod_writes.pop(connection_id, None)
            await body.aclose()

    async def stream_transcoded(
        self, stream_id: str, client_id: str, range_header: Optional[str] = None
    ) -> StreamingResponse:
        """
        Stream transcoded content using the PooledStreamManager.
        """
        if not self.pooled_manager:
            raise HTTPException(
                status_code=501, detail="Transcoding pooling is not enabled"
            )

        if stream_id not in self.streams:
            raise HTTPException(status_code=404, detail="Stream not found")

        stream_info = self.streams[stream_id]
        if not stream_info.is_transcoded:
            raise HTTPException(
                status_code=400, detail="Stream is not configured for transcoding"
            )

        # Register client
        if client_id not in self.clients:
            await self.register_client(client_id, stream_id)

        # Generate a unique connection ID for this streaming request
        # This prevents race conditions when the same client makes concurrent connections (e.g., Kodi seeking)
        connection_id = str(uuid.uuid4())

        # Create cancellation event for this specific connection
        cancel_event = asyncio.Event()
        self.connection_cancel_events[connection_id] = cancel_event

        # Update the client's active connection ID
        if client_id in self.clients:
            self.clients[client_id].active_connection_id = connection_id
            logger.debug(
                f"Client {client_id} now has active connection: {connection_id}"
            )

        logger.info(
            f"Requesting pooled transcoded stream for client {client_id}, stream {stream_id}"
        )

        async def generate():
            shared_process = None
            stream_key = None
            bytes_served = 0
            failover_count = 0
            # Use configured max or fall back to total available failovers (0 = unlimited)
            configured_max = settings.MAX_FAILOVER_ATTEMPTS
            if configured_max > 0:
                max_failovers = configured_max
            elif stream_info.failover_urls:
                max_failovers = len(stream_info.failover_urls)
            elif stream_info.failover_resolver_url:
                max_failovers = (
                    999  # Resolver-based: let the resolver decide when to stop
                )
            else:
                max_failovers = 3  # No failovers configured, keep original default
            is_failover = False  # Track if we broke due to failover

            # Wrap everything in try/finally so cleanup_client is guaranteed to
            # run regardless of how the generator exits:
            #   - return (cancel_event, end-of-stream, early FFmpeg errors)
            #   - GeneratorExit  (Starlette calls aclose() after client disconnect)
            #   - CancelledError (asyncio task cancellation)
            # Without this, every `return` inside the while loop bypasses the
            # sequential cleanup code at the bottom of the function, leaving
            # the client registered as active indefinitely.
            try:
                # Main loop with automatic reconnection on failover
                while failover_count <= max_failovers:
                    # Clear any stale failover_event from a previous iteration.
                    stream_info.failover_event.clear()
                    try:
                        # Get current URL (may have changed due to failover)
                        active_url = stream_info.current_url or stream_info.original_url

                        if failover_count > 0:
                            logger.info(
                                f"Starting failover attempt {failover_count}/{max_failovers} for client {client_id}, "
                                + f"new URL: {active_url}"
                            )

                        # Get or create a shared transcoding process
                        (
                            stream_key,
                            shared_process,
                        ) = await self.pooled_manager.get_or_create_shared_stream(
                            url=active_url,
                            profile=stream_info.transcode_profile,
                            ffmpeg_args=stream_info.transcode_ffmpeg_args,
                            client_id=client_id,
                            user_agent=stream_info.user_agent,
                            headers=stream_info.headers,
                            metadata=stream_info.metadata,
                            stream_id=stream_id,
                            # Reuse existing key if available
                            reuse_stream_key=stream_info.transcode_stream_key,
                            resolver_type=stream_info.resolver_type,
                            resolver_args=stream_info.resolver_args,
                            resolver_cookies_path=stream_info.resolver_cookies_path,
                        )

                        # Update the tracked stream key so future failovers can stop the correct process
                        stream_info.transcode_stream_key = stream_key

                        if (
                            not shared_process
                            or not shared_process.process
                            or not shared_process.process.stdout
                        ):
                            # Try failover if available
                            has_failover = bool(
                                stream_info.failover_resolver_url
                                or stream_info.failover_urls
                            )
                            if has_failover and failover_count < max_failovers:
                                logger.warning(
                                    "Failed to create transcoding process, attempting failover"
                                )
                                if not await self._try_update_failover_url(
                                    stream_id, "transcode_start_error"
                                ):
                                    # Return rather than raise: an HTTPException here would be
                                    # caught by the handler below, which asks the resolver again.
                                    logger.error(
                                        f"No failover URL available for stream {stream_id}, giving up"
                                    )
                                    return
                                failover_count += 1
                                continue
                            else:
                                raise HTTPException(
                                    status_code=500,
                                    detail="Failed to get a valid transcoding process",
                                )

                        # Wait for FFmpeg to start and stderr monitor to detect input errors
                        # Poll the status repeatedly to catch errors that occur during startup
                        # This is especially important for connection errors (DNS failures, 404s, etc.)
                        max_wait_time = 2.0  # Wait up to 2 seconds
                        check_interval = 0.1  # Check every 100ms
                        elapsed = 0.0
                        # Set when the wait loop already failed over, so the final checks below
                        # don't inspect the old, failed process and fail over a second time.
                        failed_over_during_wait = False

                        while elapsed < max_wait_time:
                            await asyncio.sleep(check_interval)
                            elapsed += check_interval

                            # Check if the process failed due to input errors (detected by stderr monitor)
                            if (
                                hasattr(shared_process, "status")
                                and shared_process.status == "input_failed"
                            ):
                                has_failover = bool(
                                    stream_info.failover_resolver_url
                                    or stream_info.failover_urls
                                )
                                if has_failover and failover_count < max_failovers:
                                    logger.warning(
                                        f"Transcoding process failed due to input error before streaming (detected after {elapsed:.1f}s), attempting failover"
                                    )
                                    # Clean up failed process
                                    if self.pooled_manager:
                                        try:
                                            await self.pooled_manager.force_stop_stream(
                                                stream_key
                                            )
                                        except Exception:
                                            pass
                                    stream_key = None
                                    if not await self._try_update_failover_url(
                                        stream_id, "transcode_input_error"
                                    ):
                                        logger.error(
                                            f"No failover URL available for stream {stream_id}, giving up"
                                        )
                                        return
                                    failover_count += 1
                                    failed_over_during_wait = True
                                    break  # Break out of wait loop to continue outer loop
                                else:
                                    # No failover available - log error and return empty stream
                                    logger.error(
                                        f"Transcoding process failed due to input error and no failover available for stream {stream_id}"
                                    )
                                    return

                            # Check if process has exited early
                            if shared_process.process.returncode is not None:
                                has_failover = bool(
                                    stream_info.failover_resolver_url
                                    or stream_info.failover_urls
                                )
                                if has_failover and failover_count < max_failovers:
                                    logger.warning(
                                        f"Transcoding process exited before streaming (detected after {elapsed:.1f}s), attempting failover"
                                    )
                                    # Clean up failed process
                                    if self.pooled_manager and stream_key:
                                        try:
                                            await self.pooled_manager.force_stop_stream(
                                                stream_key
                                            )
                                        except Exception:
                                            pass
                                    stream_key = None
                                    if not await self._try_update_failover_url(
                                        stream_id, "transcode_process_exited"
                                    ):
                                        logger.error(
                                            f"No failover URL available for stream {stream_id}, giving up"
                                        )
                                        return
                                    failover_count += 1
                                    failed_over_during_wait = True
                                    break  # Break out of wait loop to continue outer loop
                                else:
                                    logger.error(
                                        f"Transcoding process exited with code {shared_process.process.returncode} and no failover available for stream {stream_id}"
                                    )
                                    return

                            # If we have data in the queue, FFmpeg is producing output - safe to start streaming
                            client_queue = shared_process.client_queues.get(client_id)
                            if client_queue and not client_queue.empty():
                                logger.info(
                                    f"FFmpeg process producing data after {elapsed:.1f}s, starting stream"
                                )
                                break

                        if failed_over_during_wait:
                            continue  # Start the failover URL's transcoding process

                        # Check one final time after the wait loop before proceeding
                        # (in case we timed out without detecting the issue)
                        if (
                            hasattr(shared_process, "status")
                            and shared_process.status == "input_failed"
                        ):
                            has_failover = bool(
                                stream_info.failover_resolver_url
                                or stream_info.failover_urls
                            )
                            if has_failover and failover_count < max_failovers:
                                logger.warning(
                                    "Transcoding process failed due to input error (final check), attempting failover"
                                )
                                if self.pooled_manager:
                                    try:
                                        await self.pooled_manager.force_stop_stream(
                                            stream_key
                                        )
                                    except Exception:
                                        pass
                                stream_key = None
                                if not await self._try_update_failover_url(
                                    stream_id, "transcode_input_error"
                                ):
                                    logger.error(
                                        f"No failover URL available for stream {stream_id}, giving up"
                                    )
                                    return
                                failover_count += 1
                                continue
                            else:
                                logger.error(
                                    f"Transcoding process failed due to input error and no failover available for stream {stream_id}"
                                )
                                return

                        # Verify the process is actually running (final check)
                        if shared_process.process.returncode is not None:
                            has_failover = bool(
                                stream_info.failover_resolver_url
                                or stream_info.failover_urls
                            )
                            if has_failover and failover_count < max_failovers:
                                logger.warning(
                                    "Transcoding process exited before streaming, attempting failover"
                                )
                                # Clean up failed process
                                if self.pooled_manager and stream_key:
                                    try:
                                        await self.pooled_manager.force_stop_stream(
                                            stream_key
                                        )
                                    except Exception:
                                        pass
                                stream_key = None
                                if not await self._try_update_failover_url(
                                    stream_id, "transcode_process_exited"
                                ):
                                    logger.error(
                                        f"No failover URL available for stream {stream_id}, giving up"
                                    )
                                    return
                                failover_count += 1
                                continue
                            else:
                                # No failover available - log error and return empty stream
                                # Cannot raise HTTPException here as response may have already started
                                logger.error(
                                    f"Transcoding process exited with code {shared_process.process.returncode} and no failover available for stream {stream_id}"
                                )
                                return

                        logger.info(
                            f"Streaming from FFmpeg process PID {shared_process.process.pid} for client {client_id}"
                        )

                        # Get the client's queue - the broadcaster will feed chunks into it
                        client_queue = shared_process.client_queues.get(client_id)
                        if not client_queue:
                            raise HTTPException(
                                status_code=500, detail="Client queue not found"
                            )

                        # Stream data from the client's queue (fed by broadcaster)
                        while True:
                            # Check if streaming should be cancelled
                            if cancel_event.is_set():
                                logger.info(
                                    f"Transcoded streaming cancelled for client {client_id} by external request"
                                )
                                return

                            # Check if the transcoding process failed due to input error during streaming
                            if (
                                hasattr(shared_process, "status")
                                and shared_process.status == "input_failed"
                            ):
                                has_failover = bool(
                                    stream_info.failover_resolver_url
                                    or stream_info.failover_urls
                                )
                                if has_failover and failover_count < max_failovers:
                                    logger.warning(
                                        "Transcoding process encountered input error during streaming, triggering failover"
                                    )
                                    # Clean up current connection
                                    if client_id and stream_key and self.pooled_manager:
                                        try:
                                            await self.pooled_manager.remove_client_from_stream(
                                                client_id
                                            )
                                            await self.pooled_manager.force_stop_stream(
                                                stream_key
                                            )
                                        except Exception as e:
                                            logger.warning(
                                                f"Error cleaning up failed stream: {e}"
                                            )
                                    stream_key = None
                                    if not await self._try_update_failover_url(
                                        stream_id, "transcode_runtime_input_error"
                                    ):
                                        logger.error(
                                            f"No failover URL available for stream {stream_id}, giving up"
                                        )
                                        return
                                    is_failover = True  # Keep client connection alive during failover
                                    failover_count += 1
                                    break
                                else:
                                    logger.error(
                                        "Transcoding failed due to input error and no failover available"
                                    )
                                    return

                            # Check for failover event
                            if stream_info.failover_event.is_set():
                                logger.info(
                                    f"Failover detected for transcoded stream {stream_id}, will reconnect client {client_id} to new URL: {stream_info.current_url}"
                                )

                                # IMPORTANT: Clear the event immediately so other checks don't trigger
                                # This prevents infinite loop where event keeps getting detected
                                stream_info.failover_event.clear()

                                # Clean up current connection
                                if client_id and stream_key and self.pooled_manager:
                                    try:
                                        await self.pooled_manager.remove_client_from_stream(
                                            client_id
                                        )
                                        logger.info(
                                            f"Removed client {client_id} from old stream {stream_key}"
                                        )
                                    except Exception as e:
                                        logger.warning(
                                            f"Error removing client from old stream: {e}"
                                        )
                                # Clear the stream_key so we don't try to clean it up again
                                stream_key = None
                                is_failover = True  # Mark that we're doing a failover
                                failover_count += 1
                                # Break inner loop to reconnect with new URL
                                break

                            # Get chunk from queue (broadcaster puts chunks here) with timeout
                            # to allow checking cancellation event periodically
                            try:
                                chunk = await asyncio.wait_for(
                                    client_queue.get(), timeout=0.5
                                )
                            except asyncio.TimeoutError:
                                # No chunk available, loop back to check cancellation/failover
                                continue

                            if chunk is None:  # None signals end of stream
                                # The broadcaster sends None when FFmpeg stops. If _try_update_failover_url
                                # triggered that stop (it kills FFmpeg before the generator can check
                                # failover_event in the normal place), catch it here so the client
                                # stays connected and reconnects to the new URL.
                                if stream_info.failover_event.is_set():
                                    stream_info.failover_event.clear()
                                    logger.info(
                                        f"Failover detected via queue None for transcoded stream {stream_id}, "
                                        f"reconnecting client {client_id} to new URL: {stream_info.current_url}"
                                    )
                                    if client_id and stream_key and self.pooled_manager:
                                        try:
                                            await self.pooled_manager.remove_client_from_stream(
                                                client_id
                                            )
                                        except Exception as e:
                                            logger.warning(
                                                f"Error removing client from old stream during queue-None failover: {e}"
                                            )
                                    stream_key = None
                                    is_failover = True
                                    failover_count += 1
                                    break
                                logger.info(
                                    f"Transcoded streaming ended for client {client_id}"
                                )
                                return

                            yield chunk
                            bytes_served += len(chunk)

                            # Update client activity and idle tracking
                            if self.pooled_manager:
                                self.pooled_manager.update_client_activity(client_id)
                            if client_id in self.clients:
                                now = datetime.now(timezone.utc)
                                self.clients[client_id].last_access = now
                                # Track transcoded stream data flow
                                self.clients[client_id].last_data_time = now
                                self.clients[client_id].bytes_served += len(chunk)

                            # Update stream-level stats (for bandwidth tracking)
                            if stream_id in self.streams:
                                self.streams[stream_id].total_bytes_served += len(chunk)
                                self.streams[stream_id].last_access = datetime.now(
                                    timezone.utc
                                )

                            # Update global stats
                            self._stats.total_bytes_served += len(chunk)

                        # If we broke due to failover, continue to next iteration to reconnect
                        if is_failover:
                            is_failover = False  # Reset flag
                            continue
                        else:
                            # Normal completion - break outer loop
                            break

                    except (HTTPException, ConnectionError, BrokenPipeError) as e:
                        logger.error(
                            f"Error during pooled transcoding for client {client_id}: {e}"
                        )

                        # Try automatic failover (check both resolver URL and static list)
                        has_failover = bool(
                            stream_info.failover_resolver_url
                            or stream_info.failover_urls
                        )
                        if has_failover and failover_count < max_failovers:
                            logger.info(
                                f"Attempting automatic failover for transcoded stream (attempt {failover_count + 1}/{max_failovers})"
                            )
                            failover_ok = await self._try_update_failover_url(
                                stream_id, f"transcode_error_{type(e).__name__}"
                            )
                            # Clean up current connection
                            if client_id and stream_key and self.pooled_manager:
                                await self.pooled_manager.remove_client_from_stream(
                                    client_id
                                )
                            failover_count += 1
                            if not failover_ok:
                                logger.error(
                                    f"No failover URL available for stream {stream_id}, giving up"
                                )
                                raise
                            continue
                        else:
                            raise

                    except Exception as e:
                        logger.error(
                            f"Unexpected error during pooled transcoding for client {client_id}: {e}"
                        )
                        # Don't retry on unexpected exceptions
                        break

            finally:
                # Guaranteed cleanup for ALL exit paths:
                #   - return (cancel_event, end-of-stream, FFmpeg errors)
                #   - GeneratorExit (Starlette aclose() after client disconnect)
                #   - CancelledError (asyncio task cancellation)
                if client_id and stream_key and self.pooled_manager:
                    try:
                        await self.pooled_manager.remove_client_from_stream(client_id)
                    except Exception:
                        pass
                await self.cleanup_client(client_id, connection_id)
                logger.info(
                    f"Finished pooled stream for client {client_id}, served {bytes_served} bytes"
                )

        headers = {
            "Content-Type": None,
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
            "Access-Control-Allow-Origin": "*",
        }
        # Determine content type from transcode args

        def _detect_content_type_from_ffmpeg_args(ffmpeg_args: List[str]) -> str:
            # Map common ffmpeg format names/extensions to Content-Type
            fmt_map = {
                "mp4": "video/mp4",
                "mov": "video/mp4",
                "matroska": "video/x-matroska",
                "mkv": "video/x-matroska",
                "webm": "video/webm",
                "mpegts": "video/mp2t",
                "mpeg": "video/mpeg",
                "hls": "application/vnd.apple.mpegurl",
                "hls_native": "application/vnd.apple.mpegurl",
                "flv": "video/x-flv",
                "ogg": "video/ogg",
                "mp3": "audio/mpeg",
            }

            try:
                args = ffmpeg_args or []
                # Look for explicit -f <format>
                fmt = None
                for i, a in enumerate(args):
                    if a == "-f" and i + 1 < len(args):
                        fmt = args[i + 1].lower()
                        break
                    # handle combined -fmatroska (rare)
                    if a.startswith("-f") and len(a) > 2:
                        fmt = a[2:].lower()
                        break

                # If we found a format token, map it
                if fmt:
                    if fmt in fmt_map:
                        return fmt_map[fmt]
                    # Some formats may include codec lists like "mov,mp4,m4a"
                    if "," in fmt:
                        for part in fmt.split(","):
                            if part in fmt_map:
                                return fmt_map[part]

                # Fallback: inspect any output filenames in args for known extensions
                for a in args:
                    if isinstance(a, str):
                        la = a.lower()
                        if la.endswith(".mp4"):
                            return "video/mp4"
                        if la.endswith(".mkv") or la.endswith(".mk3d"):
                            return "video/x-matroska"
                        if la.endswith(".webm"):
                            return "video/webm"
                        if la.endswith(".ts"):
                            return "video/mp2t"
                        if la.endswith(".m3u8"):
                            return "application/vnd.apple.mpegurl"

                # If output is a pipe (pipe:1) and no explicit fmt, assume streaming MPEG-TS
                joined = " ".join(args).lower()
                if "pipe:1" in joined or "pipe:" in joined:
                    return "video/mp2t"

            except Exception:
                pass

            return "application/octet-stream"

        content_type = _detect_content_type_from_ffmpeg_args(
            stream_info.transcode_ffmpeg_args
        )

        # Set header content-type
        headers["Content-Type"] = content_type

        # Transcoded streams are live/progressive streams; disallow range requests to
        # avoid client players issuing range-based reconnects which can cause
        # duplicate client registrations and premature cleanup.
        headers["Accept-Ranges"] = "none"

        return StreamingResponse(generate(), media_type=content_type, headers=headers)

    async def _seamless_failover(
        self, stream_id: str, error: Exception, reason: str = "seamless_failover"
    ) -> Optional[httpx.Response]:
        """
        Attempt seamless failover to next URL.
        Returns new response object if successful, None if all failovers exhausted.
        """
        if stream_id not in self.streams:
            return None

        stream_info = self.streams[stream_id]

        # Check if any failover mechanism is available
        has_failover = bool(
            stream_info.failover_resolver_url or stream_info.failover_urls
        )
        if not has_failover:
            logger.warning(f"No failover mechanism available for stream {stream_id}")
            return None

        # Resolve next failover URL using the preferred method
        next_url = await self._resolve_next_failover_url(stream_id, reason=reason)

        if not next_url:
            logger.warning(f"No more failover URLs available for stream {stream_id}")
            return None

        logger.info(f"Attempting failover for stream {stream_id} to: {next_url}")

        try:
            headers = {
                "User-Agent": stream_info.user_agent,
                "Referer": f"{urlparse(next_url).scheme}://{urlparse(next_url).netloc}/",
                "Origin": f"{urlparse(next_url).scheme}://{urlparse(next_url).netloc}",
                "Accept": "*/*",
            }

            client_to_use = (
                self.live_stream_client
                if stream_info.is_live_continuous
                else self.http_client
            )

            # Open new connection to failover URL
            new_response = await client_to_use.stream(
                "GET",
                next_url,
                headers=headers,
                follow_redirects=True,
                **fetch_options(stream_info),
            ).__aenter__()
            new_response.raise_for_status()

            # Update stream info
            old_url = stream_info.current_url
            stream_info.current_url = next_url
            self._apply_failover_metadata(stream_info)
            # Note: current_failover_index is already incremented by _resolve_next_failover_url
            stream_info.failover_attempts += 1
            stream_info.last_failover_time = datetime.now(timezone.utc)

            logger.info(f"Seamless failover successful for stream {stream_id}")

            await self._emit_event(
                "FAILOVER_TRIGGERED",
                stream_id,
                {
                    "old_url": old_url,
                    "new_url": next_url,
                    "failover_index": stream_info.current_failover_index,
                    "attempt_number": stream_info.failover_attempts,
                    "reason": str(error),
                    "seamless": True,
                },
            )

            return new_response

        except Exception as e:
            logger.error(f"Failover attempt failed for stream {stream_id}: {e}")
            # The switch didn't happen, so the stream keeps counting where it did
            stream_info.pending_failover_metadata = None

            # Capture HTTP status code for failover resolver context
            if isinstance(e, httpx.HTTPStatusError):
                stream_info.last_error_status_code = e.response.status_code

            stream_info.failover_attempts += 1

            # Try next failover URL recursively if available
            # Calculate max attempts based on available failover mechanism
            if stream_info.failover_urls:
                max_attempts = len(stream_info.failover_urls) * stream_info.max_retries
            elif stream_info.failover_resolver_url:
                # Allow more attempts for resolver-based failover
                max_attempts = 10 * stream_info.max_retries
            else:
                max_attempts = 0

            if stream_info.failover_attempts < max_attempts:
                return await self._seamless_failover(stream_id, e, reason=reason)

            return None

    # ============================================================================
    # HLS SUPPORT (Keep existing shared approach - it works!)
    # ============================================================================

    async def get_playlist_content(
        self, stream_id: str, client_id: str, base_proxy_url: str
    ) -> Optional[str]:
        """Get and process playlist content for HLS streams"""
        if stream_id not in self.streams:
            return None

        stream_info = self.streams[stream_id]

        # IMPORTANT: Check if this is a variant stream whose parent has failed over
        # If the parent's current_url differs from its original_url, the parent has switched
        # to a different provider. This variant's URL points to the OLD provider.
        # We need to fetch the NEW master playlist and extract the corresponding variant
        if stream_info.is_variant_stream and stream_info.parent_stream_id:
            parent_info = self.streams.get(stream_info.parent_stream_id)
            # Sticky sessions also move current_url (to the redirect target), so
            # require a real failover before swapping the variant for the master.
            if (
                parent_info
                and parent_info.failover_attempts > 0
                and parent_info.current_url != parent_info.original_url
            ):
                logger.info(
                    f"Variant stream {stream_id} is stale after parent failover - "
                    f"using parent's current URL: {parent_info.current_url}"
                )
                # Use the parent's current URL as this variant's URL
                # The parent URL should be the master playlist after failover
                stream_info.current_url = parent_info.current_url
                # Also update original_url so future checks work correctly
                stream_info.original_url = parent_info.current_url

        # If this stream is a transcoded HLS, try to get playlist from the pooled manager
        if stream_info.is_transcoded and self.pooled_manager:
            try:
                # Ensure a shared transcoding process exists for this stream (this will create one if necessary)
                (
                    stream_key,
                    shared_process,
                ) = await self.pooled_manager.get_or_create_shared_stream(
                    url=stream_info.current_url or stream_info.original_url,
                    profile=stream_info.transcode_profile or "",
                    ffmpeg_args=stream_info.transcode_ffmpeg_args or [],
                    client_id=client_id,
                    user_agent=stream_info.user_agent,
                    headers=stream_info.headers,
                    metadata=stream_info.metadata,
                    stream_id=stream_id,
                    # Reuse existing key if available
                    reuse_stream_key=stream_info.transcode_stream_key,
                )
                # Record the stream key for later mapping
                stream_info.transcode_stream_key = stream_key

                # If the shared process is HLS-mode, read its playlist file directly
                if (
                    hasattr(shared_process, "mode")
                    and getattr(shared_process, "mode") == "hls"
                ):
                    # Check immediately if FFmpeg has already failed with input error
                    if (
                        hasattr(shared_process, "status")
                        and shared_process.status == "input_failed"
                    ):
                        logger.warning(
                            f"HLS FFmpeg process failed with input error for stream {stream_id}, attempting failover immediately"
                        )
                        # Clean up failed process
                        if self.pooled_manager:
                            try:
                                await self.pooled_manager.force_stop_stream(stream_key)
                            except Exception as e:
                                logger.debug(
                                    f"Error cleaning up failed stream {stream_key}: {e}"
                                )
                        # Attempt failover
                        has_failover = bool(
                            stream_info.failover_resolver_url
                            or stream_info.failover_urls
                        )
                        if has_failover:
                            logger.info(f"Attempting failover for stream {stream_id}")
                            failover_success = await self._try_update_failover_url(
                                stream_id, "hls_input_error"
                            )
                            if failover_success:
                                # Failover successful, retry the stream fetch with new URL
                                logger.info(
                                    f"HLS failover successful for stream {stream_id}, retrying with new URL"
                                )
                                return await self.get_playlist_content(
                                    stream_id, client_id, base_proxy_url
                                )
                        # No failover available or failover failed
                        logger.error(
                            f"HLS input error for stream {stream_id} and no failover available or failover failed"
                        )
                        return None

                    # Wait briefly for FFmpeg to produce the initial playlist if it's not yet present.
                    playlist_text = await shared_process.read_playlist()
                    waited = 0.0
                    poll_interval = 0.5
                    # Allow configurable wait time via settings.HLS_WAIT_TIME (seconds)
                    max_wait = float(getattr(settings, "HLS_WAIT_TIME", 10))
                    while (
                        not playlist_text
                        and waited < max_wait
                        and shared_process.process
                        and shared_process.process.returncode is None
                    ):
                        # Check if FFmpeg failed due to input error during the wait
                        if (
                            hasattr(shared_process, "status")
                            and shared_process.status == "input_failed"
                        ):
                            logger.warning(
                                f"HLS FFmpeg process detected input error during playlist generation for stream {stream_id}, attempting failover"
                            )
                            # Clean up failed process
                            if self.pooled_manager:
                                try:
                                    await self.pooled_manager.force_stop_stream(
                                        stream_key
                                    )
                                except Exception as e:
                                    logger.debug(
                                        f"Error cleaning up failed stream {stream_key}: {e}"
                                    )
                            # Attempt failover
                            has_failover = bool(
                                stream_info.failover_resolver_url
                                or stream_info.failover_urls
                            )
                            if has_failover:
                                logger.info(
                                    f"Attempting failover for stream {stream_id}"
                                )
                                failover_success = await self._try_update_failover_url(
                                    stream_id, "hls_input_error"
                                )
                                if failover_success:
                                    # Failover successful, retry the stream fetch with new URL
                                    logger.info(
                                        f"HLS failover successful for stream {stream_id}, retrying with new URL"
                                    )
                                    return await self.get_playlist_content(
                                        stream_id, client_id, base_proxy_url
                                    )
                            # No failover available or failover failed
                            logger.error(
                                f"HLS input error for stream {stream_id} and no failover available or failover failed"
                            )
                            return None

                        await asyncio.sleep(poll_interval)
                        waited += poll_interval
                        playlist_text = await shared_process.read_playlist()

                    # If playlist still not available after waiting, check if it was due to FFmpeg error
                    if not playlist_text:
                        # First, check if FFmpeg failed with an input error
                        if (
                            hasattr(shared_process, "status")
                            and shared_process.status == "input_failed"
                        ):
                            logger.warning(
                                f"HLS FFmpeg process detected input error for stream {stream_id}, attempting failover"
                            )
                            # Clean up failed process
                            if self.pooled_manager:
                                try:
                                    await self.pooled_manager.force_stop_stream(
                                        stream_key
                                    )
                                except Exception as e:
                                    logger.debug(
                                        f"Error cleaning up failed stream {stream_key}: {e}"
                                    )
                            # Attempt failover
                            has_failover = bool(
                                stream_info.failover_resolver_url
                                or stream_info.failover_urls
                            )
                            if has_failover:
                                logger.info(
                                    f"Attempting failover for stream {stream_id}"
                                )
                                failover_success = await self._try_update_failover_url(
                                    stream_id, "hls_input_error"
                                )
                                if failover_success:
                                    # Failover successful, retry the stream fetch with new URL
                                    logger.info(
                                        f"HLS failover successful for stream {stream_id}, retrying with new URL"
                                    )
                                    return await self.get_playlist_content(
                                        stream_id, client_id, base_proxy_url
                                    )
                            # No failover available or failover failed
                            logger.error(
                                f"HLS input error for stream {stream_id} and no failover available or failover failed"
                            )
                            return None

                        # No input error detected, it's just a timeout
                        logger.warning(
                            f"HLS playlist not produced within {max_wait}s for stream {stream_id}; cleaning up transcoder"
                        )
                        try:
                            # Attempt to stop and remove the shared process
                            if self.pooled_manager:
                                await self.pooled_manager.force_stop_stream(stream_key)
                        except Exception as e:
                            logger.error(
                                f"Error force-stopping failed HLS transcoder for {stream_key}: {e}"
                            )
                        # Return None so caller will treat playlist as unavailable
                        return None

                    if playlist_text:
                        # Construct pseudo-final URL based on local file path so M3U8Processor can compute bases
                        final_url = f"file://{shared_process.hls_dir}/index.m3u8"
                        stream_info.final_playlist_url = final_url

                        parsed_url = urlparse(final_url)
                        base_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
                        if parsed_url.path:
                            path_parts = parsed_url.path.rsplit("/", 1)
                            if len(path_parts) > 1:
                                base_url += path_parts[0] + "/"
                            else:
                                base_url += "/"
                        else:
                            base_url += "/"

                        parent_id = (
                            stream_id
                            if not stream_info.is_variant_stream
                            else stream_info.parent_stream_id
                        )
                        processor = M3U8Processor(
                            base_proxy_url,
                            client_id,
                            stream_info.user_agent,
                            final_url,
                            parent_stream_id=parent_id,
                            stream_id=stream_id,
                            private_origins=stream_info.private_origins,
                        )
                        processed_content = processor.process_playlist(
                            playlist_text, base_proxy_url, base_url
                        )

                        stream_info.last_access = datetime.now(timezone.utc)
                        if client_id in self.clients:
                            now = datetime.now(timezone.utc)
                            self.clients[client_id].last_access = now
                            # Playlist fetch is also data activity
                            self.clients[client_id].last_data_time = now

                        return processed_content

            except ConnectionAbortedError:
                # Stream is being managed by another worker. Fall back to fetching via HTTP from that worker if possible.
                logger.debug(
                    "Transcoded HLS is managed by another worker; falling back to HTTP fetch of playlist if available"
                )
            except Exception as e:
                logger.error(
                    f"Error retrieving transcoded playlist from pooled manager: {e}"
                )

        # Try to fetch the playlist with automatic failover support
        has_failovers = bool(
            stream_info.failover_resolver_url or stream_info.failover_urls
        )
        # For legacy failover_urls, we can count the attempts; for resolver, allow reasonable retries
        max_attempts = (
            len(stream_info.failover_urls) + 1
            if stream_info.failover_urls
            else (10 if stream_info.failover_resolver_url else 1)
        )
        attempt = 0
        last_error = None

        while attempt < max_attempts:
            try:
                # Always read current URL from stream_info to pick up manual failover changes
                current_url = stream_info.current_url or stream_info.original_url
                logger.info(
                    f"Fetching HLS playlist from: {current_url} (attempt {attempt + 1}/{max_attempts})"
                )
                headers = {"User-Agent": stream_info.user_agent}
                headers.update(stream_info.headers)
                response = await self.http_client.get(
                    current_url, headers=headers, **fetch_options(stream_info)
                )
                response.raise_for_status()

                content = response.text
                final_url = str(response.url)
                stream_info.final_playlist_url = final_url

                # STICKY SESSION HANDLER:
                # If enabled and we followed a redirect, update current_url to the final URL.
                # This ensures we stick to the specific backend origin for subsequent requests,
                # preventing playback loops caused by non-monotonic sequence numbers when
                # load balancers bounce between origins with different playlist states.
                if (
                    stream_info.use_sticky_session
                    and current_url
                    and final_url != current_url
                ):
                    stream_info.current_url = final_url
                    logger.debug(
                        f"Sticky session: Locking stream {stream_id} to origin: {final_url}"
                    )

                parsed_url = urlparse(final_url)
                base_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
                if parsed_url.path:
                    path_parts = parsed_url.path.rsplit("/", 1)
                    if len(path_parts) > 1:
                        base_url += path_parts[0] + "/"
                    else:
                        base_url += "/"
                else:
                    base_url += "/"

                # Pass stream_id as parent for variant playlists, unless this is already a variant
                parent_id = (
                    stream_id
                    if not stream_info.is_variant_stream
                    else stream_info.parent_stream_id
                )
                processor = M3U8Processor(
                    base_proxy_url,
                    client_id,
                    stream_info.user_agent,
                    final_url,
                    parent_stream_id=parent_id,
                    stream_id=stream_id,
                    private_origins=stream_info.private_origins,
                )
                processed_content = processor.process_playlist(
                    content, base_proxy_url, base_url
                )

                stream_info.last_access = datetime.now(timezone.utc)
                if client_id in self.clients:
                    now = datetime.now(timezone.utc)
                    self.clients[client_id].last_access = now
                    # Playlist fetch is also data activity
                    self.clients[client_id].last_data_time = now

                return processed_content

            except Exception as e:
                last_error = e
                logger.error(f"Error fetching playlist for stream {stream_id}: {e}")
                stream_info.error_count += 1

                # Capture HTTP status code for failover resolver context
                if isinstance(e, httpx.HTTPStatusError):
                    stream_info.last_error_status_code = e.response.status_code

                self._revert_stale_sticky_origin(stream_info)

                # Try failover if available and not the last attempt
                has_failovers = bool(
                    stream_info.failover_resolver_url or stream_info.failover_urls
                )
                if has_failovers and attempt < max_attempts - 1:
                    logger.info(
                        f"Attempting failover for playlist fetch (attempt {attempt + 1}/{max_attempts})"
                    )
                    failover_success = await self._try_update_failover_url(
                        stream_id, f"playlist_fetch_error_{type(e).__name__}"
                    )
                    if failover_success:
                        # current_url will be read from stream_info at the start of the next loop iteration
                        attempt += 1
                        continue

                # No failover available or failover failed
                attempt += 1
                if attempt >= max_attempts:
                    logger.error(
                        f"Failed to fetch playlist after {max_attempts} attempts. Last error: {last_error}"
                    )
                    return None

    async def get_dash_manifest_content(
        self, stream_id: str, client_id: str, base_proxy_url: str
    ) -> Optional[str]:
        """Fetch and rewrite a DASH (MPD) manifest, with failover support.

        DASH manifests are proxied for client-side playback only (no FFmpeg
        transcoding of the DASH output itself), so this mirrors only the
        direct-fetch-with-failover branch of get_playlist_content, not the
        pooled-transcoder branch.
        """
        if stream_id not in self.streams:
            return None

        stream_info = self.streams[stream_id]

        has_failovers = bool(
            stream_info.failover_resolver_url or stream_info.failover_urls
        )
        max_attempts = (
            len(stream_info.failover_urls) + 1
            if stream_info.failover_urls
            else (10 if stream_info.failover_resolver_url else 1)
        )
        attempt = 0
        last_error = None

        while attempt < max_attempts:
            try:
                current_url = stream_info.current_url or stream_info.original_url
                logger.info(
                    f"Fetching DASH manifest from: {current_url} (attempt {attempt + 1}/{max_attempts})"
                )
                headers = {"User-Agent": stream_info.user_agent}
                headers.update(stream_info.headers)
                response = await self.http_client.get(
                    current_url, headers=headers, **fetch_options(stream_info)
                )
                response.raise_for_status()

                content = response.text
                final_url = str(response.url)
                stream_info.final_playlist_url = final_url

                if (
                    stream_info.use_sticky_session
                    and current_url
                    and final_url != current_url
                ):
                    stream_info.current_url = final_url

                parsed_url = urlparse(final_url)
                base_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
                if parsed_url.path:
                    path_parts = parsed_url.path.rsplit("/", 1)
                    if len(path_parts) > 1:
                        base_url += path_parts[0] + "/"
                    else:
                        base_url += "/"
                else:
                    base_url += "/"

                processor = DashProcessor(
                    base_proxy_url,
                    client_id,
                    stream_info.user_agent,
                    final_url,
                    stream_id=stream_id,
                    private_origins=stream_info.private_origins,
                )
                processed_content = processor.process_manifest(
                    content, base_proxy_url, base_url
                )
                stream_info.is_encrypted = processor.is_encrypted

                stream_info.last_access = datetime.now(timezone.utc)
                if client_id in self.clients:
                    now = datetime.now(timezone.utc)
                    self.clients[client_id].last_access = now
                    self.clients[client_id].last_data_time = now

                return processed_content

            except Exception as e:
                last_error = e
                logger.error(
                    f"Error fetching DASH manifest for stream {stream_id}: {e}"
                )
                stream_info.error_count += 1

                if isinstance(e, httpx.HTTPStatusError):
                    stream_info.last_error_status_code = e.response.status_code

                if has_failovers and attempt < max_attempts - 1:
                    logger.info(
                        f"Attempting failover for DASH manifest fetch (attempt {attempt + 1}/{max_attempts})"
                    )
                    failover_success = await self._try_update_failover_url(
                        stream_id, f"dash_manifest_fetch_error_{type(e).__name__}"
                    )
                    if failover_success:
                        attempt += 1
                        continue

                attempt += 1
                if attempt >= max_attempts:
                    logger.error(
                        f"Failed to fetch DASH manifest after {max_attempts} attempts. Last error: {last_error}"
                    )
                    return None

    @staticmethod
    def _dash_file_content_type(segment_url: str) -> str:
        """Infer the response Content-Type for a DASH segment/manifest-adjacent file."""
        path = segment_url.split("?", 1)[0].lower()
        if path.endswith((".m4s", ".cmfv", ".cmfa", ".cmft")):
            return "video/iso.segment"
        if path.endswith(".mp4") or path.endswith(".m4v") or path.endswith(".m4a"):
            return "video/mp4"
        if path.endswith(".aac"):
            return "audio/aac"
        if path.endswith(".vtt"):
            return "text/vtt"
        if path.endswith(".mpd"):
            return "application/dash+xml"
        return "application/octet-stream"

    async def proxy_dash_segment(
        self,
        stream_id: str,
        client_id: str,
        segment_url: str,
        range_header: Optional[str] = None,
        guard: Optional[str] = None,
    ) -> StreamingResponse:
        """Proxy an individual DASH segment/init-section - direct pass-through with header propagation."""
        logger.info(f"Proxying DASH segment for stream {stream_id}, client {client_id}")

        async def segment_generator():
            bytes_served = 0
            retry_count = 0
            max_retries = 3

            while retry_count <= max_retries:
                try:
                    headers = {}
                    if range_header:
                        headers["Range"] = range_header

                    stream_info = None
                    if stream_id in self.streams:
                        stream_info = self.streams[stream_id]
                        headers["User-Agent"] = stream_info.user_agent
                        headers.update(stream_info.headers)

                    async with self.http_client.stream(
                        "GET",
                        segment_url,
                        headers=headers,
                        follow_redirects=True,
                        **fetch_options(stream_info, segment_url, guard),
                    ) as response:
                        response.raise_for_status()
                        async for chunk in response.aiter_bytes(chunk_size=32768):
                            yield chunk
                            bytes_served += len(chunk)

                    if client_id in self.clients:
                        now = datetime.now(timezone.utc)
                        self.clients[client_id].bytes_served += bytes_served
                        self.clients[client_id].segments_served += 1
                        self.clients[client_id].last_access = now
                        self.clients[client_id].last_data_time = now

                    if stream_id in self.streams:
                        self.streams[stream_id].total_bytes_served += bytes_served
                        self.streams[stream_id].total_segments_served += 1
                        self.streams[stream_id].last_access = datetime.now(timezone.utc)

                    self._stats.total_bytes_served += bytes_served
                    self._stats.total_segments_served += 1

                    return

                except (
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.HTTPError,
                ) as e:
                    logger.warning(
                        f"Error fetching DASH segment (attempt {retry_count + 1}/{max_retries + 1}): {e}"
                    )
                    # Bytes already sent cannot be retracted, so restarting the
                    # request would splice a second copy into this body. End the
                    # response instead and let the player re-request the segment.
                    if bytes_served > 0:
                        logger.warning(
                            f"DASH segment failed after {bytes_served} bytes for stream {stream_id}; not retrying a partially delivered segment"
                        )
                        raise
                    if isinstance(e, httpx.HTTPStatusError) and stream_info:
                        stream_info.last_error_status_code = e.response.status_code

                    if (
                        stream_info
                        and stream_info.failover_urls
                        and retry_count < max_retries
                    ):
                        logger.info(
                            f"Triggering failover due to DASH segment fetch error for stream {stream_id}"
                        )
                        await self._try_update_failover_url(
                            stream_id, "dash_segment_fetch_error"
                        )
                        retry_count += 1
                        continue
                    else:
                        logger.error(
                            f"Failed to fetch DASH segment after {retry_count + 1} attempts: {e}"
                        )
                        raise

                except Exception as e:
                    logger.error(f"Unexpected error streaming DASH segment: {e}")
                    raise

        media_type = self._dash_file_content_type(segment_url)
        return StreamingResponse(
            segment_generator(),
            media_type=media_type,
            headers={
                "Cache-Control": "no-cache",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "*",
                "Access-Control-Expose-Headers": "*",
            },
        )

    @staticmethod
    def _segment_content_type(segment_url: str) -> str:
        """Infer the response Content-Type for an HLS segment from its URL.

        Defaults to MPEG-TS so existing .ts pass-through stays bit-exact.
        fMP4/CMAF segments need their own MIME so strict players (e.g. Apple
        AVKit on tvOS) can decode HEVC content carried in fragmented MP4.
        """
        path = segment_url.split("?", 1)[0].lower()
        if path.endswith((".m4s", ".cmfv", ".cmfa", ".cmft")):
            return "video/iso.segment"
        if path.endswith(".mp4"):
            return "video/mp4"
        if path.endswith(".aac"):
            return "audio/aac"
        if path.endswith(".vtt"):
            return "text/vtt"
        return "video/mp2t"

    @staticmethod
    def _local_segment_path(segment_url: str) -> Optional[str]:
        """Resolve a local transcoder segment URL to a real path, or None when it
        falls outside every transcoder output dir (`<base>/m3u_proxy_hls_*/`).

        The base is HLS_TEMP_DIR, plus the system tempdir that
        SharedTranscodingProcess falls back to when HLS_TEMP_DIR is unusable.
        """
        path = segment_url[7:] if segment_url.startswith("file://") else segment_url
        real_path = os.path.realpath(path)
        for base_dir in {settings.HLS_TEMP_DIR, tempfile.gettempdir()}:
            if not base_dir:
                continue
            relative = os.path.relpath(real_path, os.path.realpath(base_dir))
            parts = relative.split(os.sep)
            if len(parts) >= 2 and parts[0].startswith("m3u_proxy_hls_"):
                return real_path
        return None

    async def proxy_hls_segment(
        self,
        stream_id: str,
        client_id: str,
        segment_url: str,
        range_header: Optional[str] = None,
        guard: Optional[str] = None,
    ) -> StreamingResponse:
        """Proxy individual HLS segment - direct pass-through with automatic failover"""
        logger.info(f"Proxying HLS segment for stream {stream_id}, client {client_id}")

        # Local files are only ever transcoder output; refuse anything else
        # before a response starts.
        local_path = None
        if segment_url.startswith("file://") or os.path.exists(segment_url):
            local_path = self._local_segment_path(segment_url)
            if local_path is None:
                logger.warning(
                    f"Refusing local segment outside transcoder output for stream {stream_id}"
                )
                raise HTTPException(status_code=403, detail="Segment not allowed")

        async def segment_generator():
            bytes_served = 0
            retry_count = 0
            max_retries = 3

            while retry_count <= max_retries:
                try:
                    headers = {}
                    if range_header:
                        headers["Range"] = range_header

                    # Get stream info for user agent and custom headers
                    stream_info = None
                    if stream_id in self.streams:
                        stream_info = self.streams[stream_id]
                        headers["User-Agent"] = stream_info.user_agent
                        headers.update(stream_info.headers)

                    # If the segment is a local file generated by an HLS transcoder, read from disk
                    if local_path:
                        with open(local_path, "rb") as fh:
                            while True:
                                chunk = fh.read(32768)
                                if not chunk:
                                    break
                                yield chunk
                                bytes_served += len(chunk)
                    else:
                        async with self.http_client.stream(
                            "GET",
                            segment_url,
                            headers=headers,
                            follow_redirects=True,
                            **fetch_options(stream_info, segment_url, guard),
                        ) as response:
                            response.raise_for_status()

                            async for chunk in response.aiter_bytes(chunk_size=32768):
                                yield chunk
                                bytes_served += len(chunk)

                    # Success - update stats and exit
                    if client_id in self.clients:
                        now = datetime.now(timezone.utc)
                        self.clients[client_id].bytes_served += bytes_served
                        self.clients[client_id].segments_served += 1
                        self.clients[client_id].last_access = now
                        # Track that data is actively flowing
                        self.clients[client_id].last_data_time = now

                    if stream_id in self.streams:
                        self.streams[stream_id].total_bytes_served += bytes_served
                        self.streams[stream_id].total_segments_served += 1
                        self.streams[stream_id].last_access = datetime.now(timezone.utc)

                    self._stats.total_bytes_served += bytes_served
                    self._stats.total_segments_served += 1

                    return  # Successfully fetched segment

                except (
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.HTTPError,
                ) as e:
                    logger.warning(
                        f"Error fetching HLS segment (attempt {retry_count + 1}/{max_retries + 1}): {e}"
                    )
                    # Bytes already sent cannot be retracted, so restarting the
                    # request would splice a second copy into this body. End the
                    # response instead and let the player re-request the segment.
                    if bytes_served > 0:
                        logger.warning(
                            f"HLS segment failed after {bytes_served} bytes for stream {stream_id}; not retrying a partially delivered segment"
                        )
                        raise

                    # Capture HTTP status code for failover resolver context
                    if isinstance(e, httpx.HTTPStatusError) and stream_info:
                        stream_info.last_error_status_code = e.response.status_code

                    # If we have a stream with failover URLs, try triggering failover
                    if (
                        stream_info
                        and stream_info.failover_urls
                        and retry_count < max_retries
                    ):
                        logger.info(
                            f"Triggering failover due to segment fetch error for stream {stream_id}"
                        )
                        await self._try_update_failover_url(
                            stream_id, "segment_fetch_error"
                        )
                        retry_count += 1
                        # The segment URL is absolute, so it won't automatically use the new failover
                        # But future playlist fetches will use the new URL
                        # For now, just retry the same segment URL
                        continue
                    else:
                        logger.error(
                            f"Failed to fetch HLS segment after {retry_count + 1} attempts: {e}"
                        )
                        raise

                except Exception as e:
                    logger.error(f"Unexpected error streaming HLS segment: {e}")
                    raise

        media_type = self._segment_content_type(segment_url)
        return StreamingResponse(
            segment_generator(),
            media_type=media_type,
            headers={
                "Cache-Control": "no-cache",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "*",
                "Access-Control-Expose-Headers": "*",
            },
        )

    async def proxy_hls_key(
        self,
        stream_id: str,
        client_id: str,
        key_url: str,
        guard: Optional[str] = None,
    ) -> Response:
        """Fetch an HLS content key (EXT-X-KEY / EXT-X-SESSION-KEY) for a player.

        Read whole and returned byte for byte, and never cached. Nothing here
        logs the key or its URL, which often carries a provider token; the
        httpx request log and the access log rely on LOG_ANONYMIZE for that,
        as segment URLs do.
        """
        # Like proxy_hls_segment, a stream this process doesn't hold (a sibling
        # worker on the same port created it) is fetched without its headers.
        # The signature already ties the URL to that stream, and the guard to its restriction.
        headers = {}
        stream_info = self.streams.get(stream_id)
        if stream_info is not None:
            headers["User-Agent"] = stream_info.user_agent
            headers.update(stream_info.headers)
        body = bytearray()
        try:
            async with self.http_client.stream(
                "GET",
                key_url,
                headers=headers,
                follow_redirects=True,
                **fetch_options(stream_info, key_url, guard),
            ) as response:
                if response.status_code >= 400:
                    logger.warning(
                        f"HLS key request for stream {stream_id} failed with {response.status_code}"
                    )
                    # Pass auth and not-found errors through; the player can't
                    # act on the provider's server errors.
                    status = response.status_code if response.status_code < 500 else 502
                    raise HTTPException(status_code=status, detail="Key unavailable")
                async for chunk in response.aiter_bytes():
                    body += chunk
                    # An AES-128 key is 16 bytes; refuse to relay anything large.
                    if len(body) > MAX_HLS_KEY_BYTES:
                        raise HTTPException(
                            status_code=502, detail="Key response too large"
                        )
        except httpx.HTTPError as e:
            logger.warning(
                f"HLS key request for stream {stream_id} failed: {type(e).__name__}"
            )
            raise HTTPException(status_code=502, detail="Key unavailable")

        if client_id in self.clients:
            self.clients[client_id].last_access = datetime.now(timezone.utc)

        return Response(
            content=bytes(body),
            media_type="application/octet-stream",
            headers={
                "Cache-Control": "no-store",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "*",
                "Access-Control-Expose-Headers": "*",
            },
        )

    # ============================================================================
    # HEALTH CHECKS AND CLEANUP
    # ============================================================================

    async def _periodic_health_check(self):
        """Periodic health check for streams"""
        while self._running:
            try:
                for stream_id, stream_info in list(self.streams.items()):
                    if stream_info.client_count == 0:
                        continue

                    if (
                        stream_info.last_health_check is None
                        or (
                            datetime.now(timezone.utc) - stream_info.last_health_check
                        ).total_seconds()
                        >= stream_info.health_check_interval
                    ):
                        is_healthy = await self._health_check_stream(stream_id)
                        has_failover = bool(
                            stream_info.failover_resolver_url
                            or stream_info.failover_urls
                        )

                        if not is_healthy and has_failover:
                            logger.warning(
                                f"Stream {stream_id} failed health check, triggering failover"
                            )
                            # Trigger failover which will signal all clients to reconnect
                            await self._try_update_failover_url(
                                stream_id, "health_check"
                            )

                await asyncio.sleep(60)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in periodic health check: {e}")
                await asyncio.sleep(60)

    async def _health_check_stream(self, stream_id: str) -> bool:
        """Check if stream URL is healthy"""
        if stream_id not in self.streams:
            return False

        stream_info = self.streams[stream_id]
        current_url = stream_info.current_url or stream_info.original_url

        try:
            if stream_info.is_hls:
                # Same headers as the playlist fetch in get_playlist_content
                headers = {"User-Agent": stream_info.user_agent}
                headers.update(stream_info.headers)
                response = await self.http_client.get(
                    current_url,
                    headers=headers,
                    timeout=10.0,
                    **fetch_options(stream_info),
                )
            else:
                response = await self.http_client.head(
                    current_url,
                    headers=build_source_headers(stream_info, current_url),
                    timeout=10.0,
                    **fetch_options(stream_info),
                )

            response.raise_for_status()
            stream_info.last_health_check = datetime.now(timezone.utc)
            return True
        except Exception as e:
            logger.warning(f"Health check failed for stream {stream_id}: {e}")
            return False

    async def _resolve_next_failover_url(
        self, stream_id: str, reason: str = "unknown", *, trial=None
    ) -> Optional[str]:
        """Resolve the next failover URL using either resolver callback or static list

        Prioritizes failover_resolver_url over failover_urls for maximum flexibility.

        Args:
            stream_id: The stream ID to get failover URL for
            reason: Reason for the failover (e.g. stream_error, circuit_breaker, etc.)

        Returns:
            Next failover URL or None if no more failovers available
        """
        if stream_id not in self.streams:
            return None

        stream_info = self.streams[stream_id] if trial is None else trial

        # Try resolver-based failover first (preferred method)
        if stream_info.failover_resolver_url:
            logger.info(f"Using failover resolver callback for stream {stream_id}")
            try:
                # Call the resolver endpoint with current URL and metadata
                payload = {
                    "current_url": stream_info.current_url,
                    "metadata": stream_info.metadata,
                    "current_failover_index": stream_info.current_failover_index,
                    "status_code": stream_info.last_error_status_code,
                    "reason": reason,
                }

                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.post(
                        stream_info.failover_resolver_url, json=payload
                    )

                if not response.is_success:
                    logger.warning(
                        f"Failover resolver returned {response.status_code} for stream {stream_id}"
                    )
                    return None

                data = response.json()
                next_url = data.get("next_url")

                if next_url:
                    logger.info(f"Failover resolver returned URL: {next_url}")
                    stream_info.current_failover_index += 1
                    stream_info.pending_failover_metadata = self._resolver_metadata(
                        data.get("metadata")
                    )
                    return next_url
                else:
                    logger.info(
                        f"No viable failover URL available from resolver for stream {stream_id}"
                    )
                    stream_info.pending_failover_metadata = None
                    return None

            except Exception as e:
                logger.error(
                    f"Error calling failover resolver for stream {stream_id}: {e}"
                )
                stream_info.pending_failover_metadata = None
                return None

        # Fall back to static failover URLs list
        if stream_info.failover_urls:
            next_index = stream_info.current_failover_index + 1
            if next_index >= len(stream_info.failover_urls):
                logger.info(
                    f"All static failover URLs exhausted for stream {stream_id} "
                    f"({len(stream_info.failover_urls)} URLs tried)"
                )
                return None
            next_url = stream_info.failover_urls[next_index]
            stream_info.current_failover_index = next_index
            stream_info.pending_failover_metadata = None
            logger.info(f"Using static failover URL #{next_index}: {next_url}")
            return next_url

        # No failover mechanism available
        return None

    # The metadata keys a failover resolver may change: the ones the editor's capacity
    # checks count a stream's upstream connection by. Identity keys (the stream's id, its
    # original playlist and channel) stay, so viewers keep sharing the stream and the
    # resolver keeps walking the same failover list.
    RESOLVER_METADATA_KEYS = (
        "playlist_uuid",
        "source_playlist_uuid",
        "provider_profile_id",
    )

    @classmethod
    def _resolver_metadata(cls, metadata: Any) -> Optional[Dict[str, Any]]:
        """The resolver's metadata limited to the keys it may change, or None."""
        if not isinstance(metadata, dict):
            return None
        allowed = {
            key: value
            for key, value in metadata.items()
            if key in cls.RESOLVER_METADATA_KEYS
        }
        return allowed or None

    @staticmethod
    def _revert_stale_sticky_origin(stream_info: StreamInfo) -> bool:
        """When a sticky session's pinned redirect target fails, point it back at its
        entry so the load balancer can pick another backend. A live resolver selection
        is an entry too: it need not be in the static list, and treating it as a stale
        redirect would send the stream back to the primary instead of advancing."""
        current = stream_info.current_url
        if not stream_info.use_sticky_session or not current:
            return False
        entry = None if stream_info.is_vod else stream_info.resolved_entry_url
        known_urls = [stream_info.original_url, *(stream_info.failover_urls or [])]
        if entry:
            known_urls.append(entry)
        if current in known_urls:
            return False
        logger.warning(
            f"Sticky origin {current} failed. Reverting to {entry or 'the configured entry point'}."
        )
        stream_info.current_url = entry
        return True

    @staticmethod
    def _apply_failover_metadata(stream_info: StreamInfo) -> None:
        """Merge the resolver's metadata once its URL is the stream's (a null value
        removes the key), so the stream counts against the source it now uses."""
        if stream_info.failover_resolver_url and not stream_info.is_vod:
            stream_info.resolved_entry_url = stream_info.current_url
        pending = stream_info.pending_failover_metadata
        stream_info.pending_failover_metadata = None
        if not pending:
            return
        for key, value in pending.items():
            if value is None:
                stream_info.metadata.pop(key, None)
            else:
                stream_info.metadata[key] = value

    def _probe_parent(self, info):
        if not settings.LIVE_PRIMARY_STALL_PROBE or info is None:
            return None
        if not (
            (settings.STRICT_LIVE_TS or info.strict_live_ts)
            and info.is_live_continuous
            and not info.is_vod
            and not info.is_transcoded
            and info.single_recovery_per_exit
            and not info.end_session_on_reconnect
            and info.failover_resolver_url
            and info.current_failover_index == -1
            and not info.failover_attempts
        ):
            return None
        parent = self.streams.get(info.normalization_parent_id)
        if (
            parent
            # A guarded backup or redirect can be rejected only when opened.
            # Keep the primary read until its normal deadline in that case.
            and info.private_origins is None
            and parent.private_origins is None
            and parent.normalization_input_id == info.stream_id
            and parent.metadata.get("normalization_encoder") == "vaapi"
        ):
            return parent
        return None

    async def _probe_live_primary(self, info, read, stop, owns_read):
        # The callback advances the index and stages metadata. Neither change
        # should reach a recovering reader or a different generation.
        trial = copy(info)
        trial.last_error_status_code = None

        async def resolve():
            if (
                not owns_read()
                or info.current_url != trial.current_url
                or info.failover_attempts
            ):
                return None
            return await self._resolve_next_failover_url(
                info.stream_id, "primary_stall", trial=trial
            )

        url = await probe_primary(
            read,
            stop,
            info.direct_recovery_lock,
            info.failover_event,
            resolve,
            _PRIMARY_STALL_DELAY,
            _PRIMARY_LOOKUP_BUDGET,
        )
        if not owns_read():
            raise _DirectGenerationEnded
        if info.failover_event.is_set() and info.failover_attempts:
            return True
        if info.current_url != trial.current_url:
            raise _DirectGenerationEnded
        if not url or url == info.current_url:
            return False
        if self._probe_parent(info) is None:
            return False
        # No suspension between validating and publishing the prepared result.
        return await self._update_failover_url(
            info.stream_id, "primary_stall", prepared=(trial, url)
        )

    async def _try_update_failover_url(
        self, stream_id: str, reason: str = "manual"
    ) -> bool:
        info = self.streams.get(stream_id)
        # Coalesce requests until the reader acknowledges the prepared switch.
        if (
            info is not None
            and info.failover_event.is_set()
            and info.stall_switch_pending
        ):
            return True
        parent = self._probe_parent(info)
        if info is not None and parent is not None:
            generation = info.direct_generation
            async with info.direct_recovery_lock:
                if (
                    self.streams.get(stream_id) is not info
                    or info.direct_generation != generation
                    or self.streams.get(info.normalization_parent_id) is not parent
                    or parent.normalization_input_id != stream_id
                ):
                    return False
                if info.failover_attempts:
                    return True
                trial = copy(info)
                url = await self._resolve_next_failover_url(
                    stream_id, reason, trial=trial
                )
                if (
                    not url
                    or self.streams.get(stream_id) is not info
                    or generation != info.direct_generation
                    or info.current_url != trial.current_url
                    or self._probe_parent(info) is not parent
                ):
                    return False
                return await self._update_failover_url(
                    stream_id, reason, prepared=(trial, url)
                )
        if info is not None and info.end_session_on_reconnect:
            generation = info.direct_generation
            revision = info.direct_recovery_revision
            async with info.direct_recovery_lock:
                if (
                    generation != info.direct_generation
                    or revision != info.direct_recovery_revision
                ):
                    # Another selector already handled this generation's exit.
                    return True
                try:
                    return await self._update_failover_url(stream_id, reason)
                finally:
                    info.direct_recovery_revision += 1
        return await self._update_failover_url(stream_id, reason)

    async def _update_failover_url(
        self,
        stream_id: str,
        reason: str = "manual",
        *,
        expected_generation: Optional[int] = None,
        prepared=None,
    ) -> bool:
        """Update to next failover URL and signal all clients to reconnect

        Args:
            stream_id: The stream ID to failover
            reason: Reason for failover (manual, error, health_check, etc.)

        Returns:
            True if failover successful, False otherwise
        """
        if stream_id not in self.streams:
            return False

        stream_info = self.streams[stream_id]

        # Check if any failover mechanism is available
        has_failovers = bool(
            stream_info.failover_resolver_url or stream_info.failover_urls
        )
        if not has_failovers:
            logger.warning(f"No failover mechanism available for stream {stream_id}")
            return False

        # Resolve the next failover URL using the preferred method
        old_url = stream_info.current_url
        if prepared is None:
            next_url = await self._resolve_next_failover_url(stream_id, reason=reason)
        else:
            trial, next_url = prepared
            stream_info.current_failover_index = trial.current_failover_index
            stream_info.pending_failover_metadata = trial.pending_failover_metadata

        if expected_generation is not None and (
            self.streams.get(stream_id) is not stream_info
            or stream_info.direct_generation != expected_generation
            or not self._is_qsv_owned_input(stream_info)
        ):
            stream_info.pending_failover_metadata = None
            return False

        if not next_url:
            logger.warning(f"No more failover URLs available for stream {stream_id}")
            return False

        # Update stream info
        stream_info.current_url = next_url
        self._apply_failover_metadata(stream_info)
        stream_info.failover_attempts += 1
        stream_info.last_failover_time = datetime.now(timezone.utc)

        logger.info(
            f"Failover triggered for stream {stream_id} (reason: {reason}): {old_url} -> {stream_info.current_url}"
        )

        # Signal all active clients to reconnect with new URL
        # Clear and set the event to notify waiting coroutines
        stream_info.failover_event.clear()
        stream_info.stall_switch_pending = prepared is not None
        stream_info.failover_event.set()

        # For transcoded streams, stop and restart the transcoding process.
        # Clear the stream key BEFORE awaiting force_stop_stream — otherwise a
        # client coroutine woken by failover_event can read the still-set
        # transcode_stream_key and pass it as reuse_stream_key, which creates a
        # new SharedTranscodingProcess at the same key. The tail-end
        # _cleanup_local_process inside force_stop_stream then pops whatever is
        # at that key (the brand-new process) and tears down its ffmpeg, killing
        # the failover stream a couple of seconds after it started.
        if stream_info.is_transcoded and self.pooled_manager:
            old_stream_key = stream_info.transcode_stream_key
            stream_info.transcode_stream_key = None
            if old_stream_key:
                try:
                    logger.info(
                        f"Stopping transcoding process for failover: {old_stream_key}"
                    )
                    await self.pooled_manager.force_stop_stream(old_stream_key)
                except Exception as e:
                    logger.error(
                        f"Error stopping transcoding process during failover: {e}"
                    )

        # Emit failover event
        notification = self._emit_event(
            "FAILOVER_TRIGGERED",
            stream_id,
            {
                "old_url": old_url,
                "new_url": stream_info.current_url,
                "failover_index": stream_info.current_failover_index,
                "attempt_number": stream_info.failover_attempts,
                "reason": reason,
                "client_count": len(stream_info.connected_clients),
            },
        )

        if prepared is not None and reason == "primary_stall":
            # Slow listeners must not consume the remaining chunk budget.
            task = asyncio.create_task(notification)
            stream_info.stall_notification = task
            expiry = asyncio.get_running_loop().call_later(1.0, task.cancel)
            task.add_done_callback(lambda _: expiry.cancel())
            task.add_done_callback(ShieldedUpstreamReader._consume_result)
        else:
            await notification

        # Generators clear failover_event themselves on detection (direct: line ~1850,
        # transcoded: queue-None handler). No sleep needed here — removing the timer
        # avoids blocking the API response and eliminates the stale-event window.

        return True

    async def _periodic_cleanup(self):
        """Periodic cleanup of inactive clients and streams"""
        while self._running:
            try:
                await self._cleanup_inactive_clients()
                await self._cleanup_inactive_streams()
                if settings.ENABLE_CONNECTION_IDLE_MONITORING:
                    await self._monitor_connection_idle_time()
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in periodic cleanup: {e}")
                await asyncio.sleep(30)

    async def _cleanup_inactive_clients(self):
        """Clean up clients that haven't been accessed recently"""
        current_time = datetime.now(timezone.utc)
        inactive_clients = []
        chunk_timeout = getattr(settings, "LIVE_CHUNK_TIMEOUT_SECONDS", 15.0)

        for client_id, client_info in self.clients.items():
            if (
                current_time - client_info.last_access
            ).total_seconds() <= self.client_timeout:
                continue

            # Opted in with VOD_PAUSE_GRACE_SECONDS: a VOD player still holding
            # an unread chunk is paused, not gone (see _track_vod_pause).
            started = self._vod_writes.get(client_info.active_connection_id)
            if (
                started
                and (current_time - started).total_seconds()
                < settings.VOD_PAUSE_GRACE_SECONDS
            ):
                continue

            # Client has exceeded the inactive threshold. Before evicting,
            # check last_data_time (updated on every chunk, unlike last_access
            # which is every 10 chunks). If data flowed more recently than the
            # chunk timeout, the generator is mid-stall and its own chunk
            # timeout will fire shortly — don't race it. If data is older than
            # the chunk timeout, either the chunk timeout already fired and
            # cleaned up, or the generator is genuinely stuck (e.g. client
            # dropped behind a reverse proxy and ASGI disconnect never arrived).
            # In both cases it's safe to evict here.
            data_elapsed = (current_time - client_info.last_data_time).total_seconds()
            if data_elapsed < chunk_timeout:
                logger.debug(
                    f"Skipping inactive cleanup for client {client_id}: "
                    f"data flowed {data_elapsed:.1f}s ago (chunk_timeout={chunk_timeout}s), "
                    f"letting chunk timeout handle it"
                )
                continue

            inactive_clients.append(client_id)

        for client_id in inactive_clients:
            await self.cleanup_client(client_id)

    def normalization_source(self, stream: StreamInfo) -> StreamInfo:
        inner = self.streams.get(stream.normalization_input_id)
        if inner and inner.normalization_parent_id == stream.stream_id:
            return inner
        return stream

    def normalization_stats(self, stream: StreamInfo) -> Dict:
        source = self.normalization_source(stream)
        if source is stream:
            return {}
        return {
            "original_url": source.original_url,
            "current_url": source.current_url,
            "has_failover": bool(source.failover_urls or source.failover_resolver_url),
            "failover_urls": source.failover_urls,
            "failover_resolver_url": source.failover_resolver_url,
            "current_failover_index": source.current_failover_index,
            "failover_attempts": source.failover_attempts,
            "last_failover_time": source.last_failover_time.isoformat()
            if source.last_failover_time
            else None,
            "normalization_input_stream_id": source.stream_id,
        }

    async def cleanup_normalization_input(self, outer: StreamInfo):
        """Delete only the input whose reciprocal ownership matches this outer."""
        inner = self.normalization_source(outer)
        if inner is outer:
            return
        for client_id in list(self.stream_clients.get(inner.stream_id, set())):
            await self.cleanup_client(client_id)
        handoff = self._handoff_upstream.pop(inner.stream_id, None)
        if handoff:
            await handoff[0].__aexit__(None, None, None)
        self._direct_broadcast_primary.pop(inner.stream_id, None)
        self._direct_broadcast_queues.pop(inner.stream_id, None)
        self._handoff_settled.pop(inner.stream_id, None)
        self.stream_clients.pop(inner.stream_id, None)
        self.streams.pop(inner.stream_id, None)
        self._stats.active_streams = max(0, self._stats.active_streams - 1)

    async def _cleanup_inactive_streams(self):
        """Clean up streams with no active clients"""
        current_time = datetime.now(timezone.utc)
        inactive_streams = []

        for stream_id, stream_info in self.streams.items():
            # Count only ACTIVE clients for this stream
            if stream_info.normalization_parent_id in self.streams:
                continue
            active_client_count = 0
            if stream_id in self.stream_clients:
                for client_id in self.stream_clients[stream_id]:
                    if (
                        client_id in self.clients
                        and self.clients[client_id].is_connected
                    ):
                        active_client_count += 1

            has_active_clients = active_client_count > 0
            time_diff_seconds = (current_time - stream_info.last_access).total_seconds()
            is_old = time_diff_seconds > self.stream_timeout

            if not has_active_clients and is_old:
                logger.info(
                    f"Marking stream {stream_id} for cleanup: no_active_clients={not has_active_clients}, time_diff={time_diff_seconds}s, timeout={self.stream_timeout}s"
                )
                inactive_streams.append(stream_id)
            elif has_active_clients and is_old:
                logger.debug(
                    f"Stream {stream_id} is old ({time_diff_seconds}s) but has {active_client_count} active clients - keeping alive"
                )
            elif not has_active_clients and not is_old:
                logger.debug(
                    f"Stream {stream_id} has no active clients but is recent ({time_diff_seconds}s < {self.stream_timeout}s) - keeping alive"
                )

        for stream_id in inactive_streams:
            if stream_id in self.streams:
                logger.info(f"Cleaning up inactive stream: {stream_id}")

                # Stop any transcoding processes for this stream
                stream_info = self.streams[stream_id]
                if (
                    stream_info.is_transcoded
                    and stream_info.transcode_stream_key
                    and self.pooled_manager
                ):
                    try:
                        logger.info(
                            f"Stopping transcoding process for inactive stream: {stream_info.transcode_stream_key}"
                        )
                        await self.pooled_manager.force_stop_stream(
                            stream_info.transcode_stream_key
                        )
                    except Exception as e:
                        logger.warning(
                            f"Error stopping transcoding process during cleanup: {e}"
                        )

                # Emit stream_stopped event before removing the stream
                # (skip if already emitted during client cleanup)
                if not stream_info.stream_stopped_emitted:
                    await self._emit_event(
                        "STREAM_STOPPED",
                        stream_id,
                        {
                            "reason": "inactive_timeout",
                            "timeout_seconds": self.stream_timeout,
                            "metadata": stream_info.metadata,
                        },
                    )

                # Owned input cleanup is part of the public encoder lifecycle.
                await self.cleanup_normalization_input(stream_info)

                # Clean up broadcast state (may be stale if primary's
                # finally block didn't run or _signal_subscribers_end missed).
                self._direct_broadcast_primary.pop(stream_id, None)
                self._direct_broadcast_queues.pop(stream_id, None)
                self._handoff_settled.pop(stream_id, None)

                del self.streams[stream_id]
                if stream_id in self.stream_clients:
                    del self.stream_clients[stream_id]
                self._stats.active_streams -= 1

    async def _monitor_connection_idle_time(self):
        """Monitor long-held idle connections and emit alerts for potential resource leaks.

        Tracks connections that have been idle (no data flowing) for extended periods.
        This helps detect stuck connections or resource exhaustion scenarios.
        """
        current_time = datetime.now(timezone.utc)

        for client_id, client_info in list(self.clients.items()):
            if not client_info.is_connected:
                continue

            idle_seconds = (current_time - client_info.last_data_time).total_seconds()

            # ERROR threshold: Very long idle time (30+ minutes)
            if idle_seconds > settings.CONNECTION_IDLE_ERROR_THRESHOLD:
                if not client_info.idle_error_logged:
                    logger.error(
                        f"Connection resource leak warning: client {client_id} "
                        f"(stream={client_info.stream_id}, ip={client_info.ip_address}) "
                        f"idle for {idle_seconds:.0f}s (threshold={settings.CONNECTION_IDLE_ERROR_THRESHOLD}s). "
                        f"Bytes served: {client_info.bytes_served}, "
                        f"Connection age: {(current_time - client_info.created_at).total_seconds():.0f}s"
                    )
                    client_info.idle_error_logged = True
                    # Emit event for external monitoring systems
                    await self._emit_event(
                        "CONNECTION_IDLE_ERROR",
                        client_info.stream_id or "unknown",
                        {
                            "client_id": client_id,
                            "idle_seconds": idle_seconds,
                            "threshold_seconds": settings.CONNECTION_IDLE_ERROR_THRESHOLD,
                            "ip_address": client_info.ip_address,
                            "bytes_served": client_info.bytes_served,
                        },
                    )

            # WARNING threshold: Moderately long idle time (10+ minutes)
            elif idle_seconds > settings.CONNECTION_IDLE_ALERT_THRESHOLD:
                if not client_info.idle_warning_logged:
                    logger.warning(
                        f"Connection idle warning: client {client_id} "
                        f"(stream={client_info.stream_id}, ip={client_info.ip_address}) "
                        f"idle for {idle_seconds:.0f}s (threshold={settings.CONNECTION_IDLE_ALERT_THRESHOLD}s). "
                        f"Bytes served: {client_info.bytes_served}, "
                        f"Connection age: {(current_time - client_info.created_at).total_seconds():.0f}s"
                    )
                    client_info.idle_warning_logged = True
                    # Emit event for external monitoring systems
                    await self._emit_event(
                        "CONNECTION_IDLE_WARNING",
                        client_info.stream_id or "unknown",
                        {
                            "client_id": client_id,
                            "idle_seconds": idle_seconds,
                            "threshold_seconds": settings.CONNECTION_IDLE_ALERT_THRESHOLD,
                            "ip_address": client_info.ip_address,
                            "bytes_served": client_info.bytes_served,
                        },
                    )
            else:
                # Connection is active again - reset warning flags if idle clears
                if idle_seconds < (settings.CONNECTION_IDLE_ALERT_THRESHOLD * 0.5):
                    if client_info.idle_warning_logged or client_info.idle_error_logged:
                        logger.debug(
                            f"Connection {client_id} recovered from idle state "
                            f"(idle: {idle_seconds:.0f}s)"
                        )
                    client_info.idle_warning_logged = False
                    client_info.idle_error_logged = False

    def _get_media_info(self, stream: "StreamInfo") -> Dict[str, Any]:
        """
        Look up live media info (codec/container/resolution/bitrate/fps) for a
        stream. Returns an empty dict for non-transcoded streams since live
        ffmpeg metadata only exists when ffmpeg is the active producer.
        """
        if not stream.transcode_stream_key or not self.pooled_manager:
            return {}
        process = self.pooled_manager.shared_processes.get(stream.transcode_stream_key)
        if not process:
            return {}
        return dict(getattr(process, "media_info", {}) or {})

    def _get_output_media_info(self, stream: "StreamInfo") -> Dict[str, Any]:
        """
        Look up live encoder/muxer output info for a transcoded stream — the
        codec/container/resolution ffmpeg has been told to produce, plus the
        live progress fields that describe what's being written downstream.
        Empty for non-transcoded streams (no ffmpeg process) or before ffmpeg
        emits its "Output #" line.
        """
        if not stream.transcode_stream_key or not self.pooled_manager:
            return {}
        process = self.pooled_manager.shared_processes.get(stream.transcode_stream_key)
        if not process:
            return {}
        return dict(getattr(process, "output_media_info", {}) or {})

    def get_stats(self) -> Dict:
        """Get comprehensive stats - aggregates variant stream stats into parent streams"""
        # Only count non-variant streams
        non_variant_streams = [
            s
            for s in self.streams.values()
            if not s.is_variant_stream and not s.normalization_parent_id
        ]

        # Build a map of aggregated stats for parent streams
        stream_stats_map = {}
        for stream in self.streams.values():
            # If this is a variant, aggregate its stats into the parent
            if stream.is_variant_stream and stream.parent_stream_id:
                parent_id = stream.parent_stream_id
                if parent_id not in stream_stats_map:
                    # Initialize with parent stream data if it exists
                    if parent_id in self.streams:
                        parent = self.streams[parent_id]
                        # Count only ACTIVE clients for parent stream
                        active_parent_clients = 0
                        if parent_id in self.stream_clients:
                            for client_id in self.stream_clients[parent_id]:
                                if (
                                    client_id in self.clients
                                    and self.clients[client_id].is_connected
                                ):
                                    active_parent_clients += 1

                        stream_stats_map[parent_id] = {
                            "bytes": parent.total_bytes_served,
                            "segments": parent.total_segments_served,
                            "errors": parent.error_count,
                            "clients": active_parent_clients,
                        }
                    else:
                        stream_stats_map[parent_id] = {
                            "bytes": 0,
                            "segments": 0,
                            "errors": 0,
                            "clients": 0,
                        }

                # Add variant's stats to parent
                stream_stats_map[parent_id]["bytes"] += stream.total_bytes_served
                stream_stats_map[parent_id]["segments"] += stream.total_segments_served
                stream_stats_map[parent_id]["errors"] += stream.error_count
                # Don't double-count clients - they're tracked at parent level
            elif not stream.is_variant_stream:
                # Non-variant stream - use its own stats with active client count
                stream_id = stream.stream_id
                if stream_id not in stream_stats_map:
                    # Count only ACTIVE clients for this stream
                    active_stream_clients = 0
                    if stream_id in self.stream_clients:
                        for client_id in self.stream_clients[stream_id]:
                            if (
                                client_id in self.clients
                                and self.clients[client_id].is_connected
                            ):
                                active_stream_clients += 1

                    stream_stats_map[stream_id] = {
                        "bytes": stream.total_bytes_served,
                        "segments": stream.total_segments_served,
                        "errors": stream.error_count,
                        "clients": active_stream_clients,
                    }

        # Count active streams (streams with at least one active client)
        active_stream_count = sum(
            1
            for stream in non_variant_streams
            if stream_stats_map.get(stream.stream_id, {}).get("clients", 0) > 0
            and stream.is_active
        )

        public_clients = [
            client
            for client in self.clients.values()
            if not (
                client.stream_id in self.streams
                and self.streams[client.stream_id].normalization_parent_id
            )
        ]
        # Do not count the encoder's loopback input as another viewer.
        active_client_count = sum(1 for client in public_clients if client.is_connected)

        return {
            "proxy_stats": {
                "total_streams": len(non_variant_streams),
                "active_streams": active_stream_count,
                "total_clients": len(public_clients),
                "active_clients": active_client_count,
                "total_bytes_served": self._stats.total_bytes_served,
                "total_segments_served": self._stats.total_segments_served,
                "uptime_seconds": (
                    datetime.now(timezone.utc) - self._stats.uptime_start
                ).seconds,
            },
            "streams": [
                {
                    "stream_id": stream.stream_id,
                    "original_url": stream.original_url,
                    "current_url": stream.current_url,
                    "user_agent": stream.user_agent,
                    "client_count": stream_stats_map.get(stream.stream_id, {}).get(
                        "clients", 0
                    ),
                    "total_bytes_served": stream_stats_map.get(
                        stream.stream_id, {}
                    ).get("bytes", stream.total_bytes_served),
                    "total_segments_served": stream_stats_map.get(
                        stream.stream_id, {}
                    ).get("segments", stream.total_segments_served),
                    "error_count": stream_stats_map.get(stream.stream_id, {}).get(
                        "errors", stream.error_count
                    ),
                    "is_active": stream.is_active,
                    "has_failover": len(stream.failover_urls) > 0
                    or bool(stream.failover_resolver_url),
                    "failover_urls": stream.failover_urls,
                    "failover_resolver_url": stream.failover_resolver_url,
                    "current_failover_index": stream.current_failover_index,
                    "failover_attempts": stream.failover_attempts,
                    "last_failover_time": stream.last_failover_time.isoformat()
                    if stream.last_failover_time
                    else None,
                    "stream_type": "Transcoding"
                    if stream.metadata.get("transcoding")
                    else (
                        "HLS"
                        if stream.is_hls
                        else ("VOD" if stream.is_vod else "Live Continuous")
                    ),
                    "created_at": stream.created_at.isoformat(),
                    "last_access": stream.last_access.isoformat(),
                    "metadata": stream.metadata,
                    "headers": stream.headers,
                    "media_info": self._get_media_info(stream),
                    "output_media_info": self._get_output_media_info(stream),
                    **self.normalization_stats(stream),
                }
                for stream in non_variant_streams
            ],
            "clients": [
                {
                    "client_id": client.client_id,
                    "stream_id": client.stream_id,
                    "user_agent": client.user_agent,
                    "ip_address": client.ip_address,
                    "username": client.username,
                    "bytes_served": client.bytes_served,
                    "segments_served": client.segments_served,
                    "created_at": client.created_at.isoformat(),
                    "last_access": client.last_access.isoformat(),
                    "is_connected": client.is_connected,
                }
                for client in public_clients
                if client.is_connected  # Only include connected clients
            ],
        }
