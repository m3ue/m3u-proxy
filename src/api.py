from fastapi import FastAPI, HTTPException, Query, Response, Request, Depends, Header
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send
from contextlib import asynccontextmanager
import asyncio
import json
import logging
import hashlib
import re
import subprocess
import uuid
from urllib.parse import quote, unquote, urlparse, urljoin
from typing import Callable, Optional, List, Dict, Literal
from pydantic import BaseModel, field_validator
from datetime import datetime, timezone
import os
import platform

import httpx

from stream_manager import StreamManager, DashProcessor, build_source_headers
from events import EventManager
from models import StreamEvent, EventType, WebhookConfig
from config import settings, VERSION
from transcoding import get_profile_manager
from redis_config import get_redis_config, should_use_pooling
from guarded_tools import start_tool
from hwaccel import hw_accel
from network_guard import fetch_options, link_origins
from profile_guard import (
    UnsafeProfileError,
    check_ffmpeg_arguments,
    resolver_arguments,
)
from broadcast_manager import BroadcastManager, BroadcastConfig
from url_signing import (
    ROLE_DASH_FILE,
    ROLE_HLS_KEY,
    ROLE_HLS_SEGMENT,
    hls_playlist_role,
    verify_url,
)

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _read_ffmpeg_version() -> Optional[str]:
    """Run `ffmpeg -version` and return its first line (blocking)"""
    try:
        result = subprocess.run(
            ["ffmpeg", "-version"], capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            # Extract the version from first line (e.g., "ffmpeg version 4.4.2")
            first_line = result.stdout.split("\n")[0]
            return first_line.strip()
        return None
    except (subprocess.TimeoutExpired, FileNotFoundError, Exception) as e:
        logger.warning(f"Failed to get ffmpeg version: {e}")
        return None


def _read_resolver_version(binary: str) -> Optional[str]:
    """Run `<binary> --version` for streamlink or yt-dlp (blocking)"""
    try:
        result = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            return result.stdout.strip().split("\n")[0]
        return None
    except (subprocess.TimeoutExpired, FileNotFoundError, Exception):
        return None


# Binary versions cannot change while the process runs, so each one is read
# once. The subprocess runs in a worker thread: streamlink and yt-dlp are
# Python programs that can take seconds to start on a loaded container, and
# running them on the event loop stalls every active stream until they exit.
# Only successful lookups are cached so a missing binary is re-checked.
_binary_versions: Dict[str, str] = {}


async def _cached_binary_version(binary: str, reader) -> Optional[str]:
    cached = _binary_versions.get(binary)
    if cached is not None:
        return cached
    version = await asyncio.to_thread(reader)
    if version is not None:
        _binary_versions[binary] = version
    return version


async def get_ffmpeg_version() -> Optional[str]:
    """Get the ffmpeg version string"""
    return await _cached_binary_version("ffmpeg", _read_ffmpeg_version)


async def get_resolver_version(binary: str) -> Optional[str]:
    """Get the version string for a resolver binary (streamlink or yt-dlp)"""
    return await _cached_binary_version(binary, lambda: _read_resolver_version(binary))


async def warm_binary_versions() -> None:
    """Read binary versions in the background at startup so /info is instant"""
    lookups = [get_ffmpeg_version()]
    if settings.STREAMLINK_ENABLED:
        lookups.append(get_resolver_version("streamlink"))
    if settings.YTDLP_ENABLED:
        lookups.append(get_resolver_version("yt-dlp"))
    await asyncio.gather(*lookups, return_exceptions=True)


def get_content_type(url: str) -> str:
    """Determine content type based on URL extension"""
    # Split off query string before checking extension
    path = str(url).split("?")[0].lower()
    if path.endswith(".ts") or str(url).lower().endswith("?profile=pass"):
        return "video/mp2t"
    elif path.endswith(".m3u8"):
        return "application/vnd.apple.mpegurl"
    elif path.endswith(".mpd"):
        return "application/dash+xml"
    elif path.endswith(".mp4"):
        return "video/mp4"
    elif path.endswith(".mkv"):
        return "video/x-matroska"
    elif path.endswith(".webm"):
        return "video/webm"
    elif path.endswith(".avi"):
        return "video/x-msvideo"
    else:
        return "application/octet-stream"


def is_dash_stream(url: str) -> bool:
    """Check if URL is a DASH (MPD) manifest"""
    path = str(url).split("?", 1)[0].lower()
    return path.endswith(".mpd")


def is_direct_stream(url: str) -> bool:
    """Check if URL is a direct stream (not HLS playlist, not DASH manifest)"""
    # Split off query string before checking extension
    path = str(url).split("?")[0].lower()
    # M3U8 and MPD URLs are always routed to their own handlers, even if
    # /live/ appears in the path
    if path.endswith(".m3u8") or path.endswith(".mpd"):
        return False
    return (
        path.endswith((".ts", ".mp4", ".mkv", ".webm", ".avi"))
        or str(url).lower().endswith("?profile=pass")
        or "/live/" in str(url)
    )


def detect_https_from_headers(request: Request) -> bool:
    """
    Universal HTTPS detection from reverse proxy headers.

    Works with all major reverse proxies:
    - NGINX, Caddy, Traefik, Apache (X-Forwarded-Proto)
    - Cloudflare, AWS ELB (X-Forwarded-Ssl)
    - Microsoft IIS, Azure (Front-End-Https)
    - RFC 7239 compliant proxies (Forwarded header)
    - NGINX Proxy Manager, Tailscale, Headscale, Netbird, etc.

    Returns True if HTTPS is detected, False otherwise.

    IMPORTANT: Only trusts forwarded headers if the request came through a reverse proxy.
    If the client connects directly (no X-Forwarded-For), use the actual request scheme.
    """
    # Debug logging (disabled by default - enable if needed for troubleshooting)
    # logger.debug("=" * 80)
    # logger.debug("🔍 DEBUG: ALL HEADERS RECEIVED BY m3u proxy:")
    # for header_name, header_value in request.headers.items():
    #     logger.debug(f"  {header_name}: {header_value}")
    # logger.debug("=" * 80)

    # First check: Is this a direct connection or through a reverse proxy?
    # If X-Forwarded-For is NOT present, the client connected directly to us
    has_forwarded_for = request.headers.get("x-forwarded-for") is not None

    if not has_forwarded_for:
        # Direct connection - use the actual request scheme, ignore forwarded headers
        # These headers might be set by a previous layer but don't represent THIS connection
        actual_scheme = request.url.scheme
        is_https = actual_scheme == "https"
        logger.debug(
            f"🔌 Direct connection detected (no X-Forwarded-For) - using actual scheme: {actual_scheme}"
        )
        return is_https

    # Request came through a reverse proxy - trust the forwarded headers

    # Check X-Forwarded-Proto (most common - NGINX, Caddy, Traefik, NPM)
    forwarded_proto = request.headers.get("x-forwarded-proto")
    if forwarded_proto and forwarded_proto.lower() == "https":
        logger.debug("✅ Detected HTTPS via X-Forwarded-Proto: https")
        return True

    # Check X-Forwarded-Scheme (NGINX Proxy Manager, some reverse proxies)
    # NPM sets this correctly even when X-Forwarded-Proto is wrong
    forwarded_scheme = request.headers.get("x-forwarded-scheme")
    if forwarded_scheme and forwarded_scheme.lower() == "https":
        logger.debug("✅ Detected HTTPS via X-Forwarded-Scheme: https")
        return True

    # Check X-Forwarded-Ssl (Cloudflare, some load balancers)
    forwarded_ssl = request.headers.get("x-forwarded-ssl")
    if forwarded_ssl == "on":
        logger.debug("✅ Detected HTTPS via X-Forwarded-Ssl: on")
        return True

    # Check Front-End-Https (Microsoft IIS, Azure)
    frontend_https = request.headers.get("front-end-https")
    if frontend_https == "on":
        logger.debug("✅ Detected HTTPS via Front-End-Https: on")
        return True

    # Check Forwarded header (RFC 7239 standard)
    forwarded = request.headers.get("forwarded")
    if forwarded and "proto=https" in forwarded.lower():
        logger.debug("✅ Detected HTTPS via Forwarded header (RFC 7239)")
        return True

    # Check X-Forwarded-Port (if 443, assume HTTPS)
    forwarded_port = request.headers.get("x-forwarded-port")
    if forwarded_port == "443":
        logger.debug("✅ Detected HTTPS via X-Forwarded-Port: 443")
        return True

    # No HTTPS detected
    logger.debug("No HTTPS headers detected - using HTTP")
    return False


def detect_reverse_proxy(request: Request) -> bool:
    """
    Detect if request is coming through a reverse proxy (HTTP or HTTPS).

    Returns True if any reverse proxy headers are present, False otherwise.
    This is used to determine whether to include the internal port in URLs.

    When a reverse proxy is detected, we should NOT include the internal port
    (e.g., :8085) in generated URLs because the reverse proxy handles the
    external port mapping (e.g., :80 or :443).
    """
    # Check for any common reverse proxy headers
    proxy_headers = [
        "x-forwarded-for",
        "x-forwarded-proto",
        "x-forwarded-scheme",
        "x-forwarded-host",
        "x-forwarded-port",
        "x-forwarded-ssl",
        "x-real-ip",
        "forwarded",
        "front-end-https",
        "cf-connecting-ip",  # Cloudflare
        "true-client-ip",  # Cloudflare Enterprise
        "x-original-forwarded-for",  # AWS ELB
    ]

    for header in proxy_headers:
        if request.headers.get(header):
            logger.debug(f"🔍 Reverse proxy detected via header: {header}")
            return True

    logger.debug("🔍 No reverse proxy headers detected - direct access")
    return False


def validate_url(url: str) -> str:
    """Validate URL format and security"""
    if not url or not url.strip():
        raise ValueError("URL cannot be empty")

    # Basic URL parsing validation
    try:
        parsed = urlparse(url)
    except Exception:
        raise ValueError("Invalid URL format")

    # Ensure scheme is http or https
    if parsed.scheme.lower() not in ["http", "https"]:
        raise ValueError("URL must use HTTP or HTTPS protocol")

    # Ensure there's a valid netloc (domain)
    if not parsed.netloc:
        raise ValueError("URL must have a valid domain")

    # Security checks
    if url.lower().startswith("javascript:"):
        raise ValueError("JavaScript URLs are not allowed")

    if url.lower().startswith("file:"):
        raise ValueError("File URLs are not allowed")

    # Additional security check for malicious URLs
    dangerous_patterns = ["<script", "javascript:", "data:", "vbscript:"]
    url_lower = url.lower()
    for pattern in dangerous_patterns:
        if pattern in url_lower:
            raise ValueError(f"URL contains dangerous pattern: {pattern}")

    return url


# Request models
class StreamCreateRequest(BaseModel):
    url: str
    failover_urls: Optional[List[str]] = None
    failover_resolver_url: Optional[str] = None
    user_agent: Optional[str] = None
    metadata: Optional[dict] = None
    headers: Optional[Dict[str, str]] = None
    # Origins reachable on private addresses, all others being refused, redirects and
    # playlists included (None = no restriction)
    private_origins: Optional[List[str]] = None
    # Enable Strict Live TS Mode for this stream
    strict_live_ts: Optional[bool] = None
    # Enable Sticky Session Handler for this stream
    use_sticky_session: Optional[bool] = None
    # Silence detection overrides (None = use global ENV var defaults)
    enable_silence_detection: Optional[bool] = None
    silence_threshold_db: Optional[float] = None
    silence_duration: Optional[float] = None
    silence_check_interval: Optional[float] = None
    silence_failover_threshold: Optional[int] = None
    silence_monitoring_grace_period: Optional[float] = None
    # Seconds to retry the same URL before failover on a live silent close
    # (None = use the LIVE_SILENT_CLOSE_RETRY_WINDOW_SECONDS ENV default, 0 = off)
    silent_close_retry_window: Optional[float] = None
    end_session_on_reconnect: Optional[bool] = None
    single_recovery_per_exit: Optional[bool] = None
    normalize_live_output: Optional[bool] = None
    normalization_encoder: Literal["cpu", "vaapi", "qsv"] = "cpu"

    @field_validator("url")
    @classmethod
    def validate_primary_url(cls, v):
        return validate_url(v)

    @field_validator("failover_urls")
    @classmethod
    def validate_failover_urls(cls, v):
        if v is not None:
            return [validate_url(url) for url in v]
        return v

    @field_validator("failover_resolver_url")
    @classmethod
    def validate_failover_resolver_url(cls, v):
        if v is not None:
            return validate_url(v)
        return v

    @field_validator("metadata")
    @classmethod
    def validate_metadata(cls, v):
        if v is not None:
            # Ensure all keys and values are strings
            if not isinstance(v, dict):
                raise ValueError("metadata must be a dictionary")
            for key, value in v.items():
                if not isinstance(key, str):
                    raise ValueError(f"metadata key must be string, got {type(key)}")
                if not isinstance(value, (str, int, float, bool)):
                    raise ValueError(
                        f"metadata value for '{key}' must be string, int, float, or bool"
                    )
            # Convert all values to strings for consistency
            return {str(k): str(v) for k, v in v.items()}
        return v


class TranscodeCreateRequest(BaseModel):
    url: str
    failover_urls: Optional[List[str]] = None
    failover_resolver_url: Optional[str] = None
    user_agent: Optional[str] = None
    metadata: Optional[dict] = None
    # As on StreamCreateRequest
    private_origins: Optional[List[str]] = None
    # Enable Strict Live TS Mode for this stream
    strict_live_ts: Optional[bool] = None
    # Enable Sticky Session Handler for this stream
    use_sticky_session: Optional[bool] = None
    # Silence detection overrides (None = use global ENV var defaults)
    enable_silence_detection: Optional[bool] = None
    silence_threshold_db: Optional[float] = None
    silence_duration: Optional[float] = None
    silence_check_interval: Optional[float] = None
    silence_failover_threshold: Optional[int] = None
    silence_monitoring_grace_period: Optional[float] = None
    profile: Optional[str] = None  # Profile name or custom template
    profile_variables: Optional[Dict[str, str]] = None
    # The profile's author isn't trusted with the proxy's host: hold its FFmpeg arguments to
    # the stream, and refuse any that read or write a file
    restrict_profile: bool = False
    output_format: Optional[str] = None  # mp4, mkv, ts, etc.
    # Stream resolver backend - when set, bypasses FFmpeg and uses the specified tool
    resolver: Optional[Literal["streamlink", "ytdlp"]] = None
    resolver_args: Optional[str] = (
        # Quality/format + optional flags (e.g. "best", "bestvideo+bestaudio")
        None
    )
    cookies_path: Optional[str] = (
        None  # Absolute path to a Netscape-format cookies.txt file on the proxy host
    )

    @field_validator("url")
    @classmethod
    def validate_primary_url(cls, v):
        return validate_url(v)

    @field_validator("failover_urls")
    @classmethod
    def validate_failover_urls(cls, v):
        if v is not None:
            return [validate_url(url) for url in v]
        return v

    @field_validator("failover_resolver_url")
    @classmethod
    def validate_failover_resolver_url(cls, v):
        if v is not None:
            return validate_url(v)
        return v

    @field_validator("metadata")
    @classmethod
    def validate_metadata(cls, v):
        if v is not None:
            # Ensure all keys and values are strings
            if not isinstance(v, dict):
                raise ValueError("metadata must be a dictionary")
            for key, value in v.items():
                if not isinstance(key, str):
                    raise ValueError(f"metadata key must be string, got {type(key)}")
                if not isinstance(value, (str, int, float, bool)):
                    raise ValueError(
                        f"metadata value for '{key}' must be string, int, float, or bool"
                    )
            # Convert all values to strings for consistency
            return {str(k): str(v) for k, v in v.items()}
        return v

    @field_validator("profile_variables")
    @classmethod
    def validate_profile_variables(cls, v):
        if v is not None:
            if not isinstance(v, dict):
                raise ValueError("profile_variables must be a dictionary")
            # Ensure all keys and values are strings
            return {str(k): str(val) for k, val in v.items()}
        return v


# Global stream manager and event manager
redis_config = get_redis_config()
enable_pooling = should_use_pooling()
redis_url = (
    redis_config.get("redis_url") if settings.REDIS_ENABLED and enable_pooling else None
)

stream_manager = StreamManager(redis_url=redis_url, enable_pooling=enable_pooling)
event_manager = EventManager()
broadcast_manager = BroadcastManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup and shutdown events"""
    # Startup
    logger.info("⚡️ m3u proxy starting up...")
    await event_manager.start()

    # Connect event manager to stream manager
    stream_manager.set_event_manager(event_manager)

    await stream_manager.start()
    await broadcast_manager.start()

    # Read ffmpeg/resolver versions off the request path. Keep a reference so
    # the task is not garbage-collected before it finishes.
    app.state.binary_versions_task = asyncio.create_task(warm_binary_versions())

    # Set up custom event handlers
    def log_event_handler(event: StreamEvent):
        """Simple event handler that logs all events"""
        logger.info(
            f"Event: {event.event_type} for stream {event.stream_id} at {event.timestamp}"
        )

    # Add the handler to the event manager
    event_manager.add_handler(log_event_handler)

    yield

    # Shutdown
    logger.info("m3u proxy shutting down...")
    await broadcast_manager.shutdown()
    await stream_manager.stop()
    await event_manager.stop()


class RootPathMiddleware:
    """Set the ASGI root_path so routes match with or without the prefix.

    Replaces FastAPI's deprecated root_path parameter. uvicorn's root_path is
    not equivalent: it prepends the prefix to every request path, so a reverse
    proxy that forwards /m3u-proxy/... without stripping the prefix gets a 404.
    """

    def __init__(self, app: ASGIApp, root_path: str) -> None:
        self.app = app
        self.root_path = root_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.root_path:
            scope["root_path"] = self.root_path
        await self.app(scope, receive, send)


app = FastAPI(
    title="m3u proxy",
    version=VERSION,
    description="Advanced IPTV streaming proxy with client management, stats, and failover support",
    lifespan=lifespan,
    docs_url=None,  # We'll create a minimal custom docs with logo/favicon
    # docs_url=settings.DOCS_URL if hasattr(settings, 'DOCS_URL') else "/docs",
    redoc_url=settings.REDOC_URL if hasattr(settings, "REDOC_URL") else "/redoc",
    openapi_url=settings.OPENAPI_URL
    if hasattr(settings, "OPENAPI_URL")
    else "/openapi.json",
)

# Mount static files for logo and favicon
# Get the parent directory of src/ to access root-level static files
static_path = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static"
)
# If static directory doesn't exist in the expected location, try the actual root
if not os.path.exists(static_path):
    # Fallback to /app/static for Docker or current working directory
    static_path = os.path.join(os.getcwd(), "static")
    if not os.path.exists(static_path):
        # Last resort: try parent directory
        static_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Verify static path exists and log it
if os.path.exists(static_path):
    try:
        static_files = os.listdir(static_path)
        logger.info("Static files directory found")
    except Exception as e:
        logger.warning(f"❌ Could not list static directory: {e}")
else:
    logger.error(f"❌ Static files directory NOT found at: {static_path}")
    logger.error(f"Current working directory: {os.getcwd()}")
    logger.error(f"Script directory: {os.path.dirname(os.path.abspath(__file__))}")

# Configure CORS to allow all origins for streaming compatibility
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allow all origins for maximum compatibility
    allow_credentials=True,
    allow_methods=["*"],  # Allow all methods (GET, POST, HEAD, OPTIONS, etc.)
    allow_headers=["*"],  # Allow all headers
    expose_headers=["*"],  # Expose all headers to the client
)
app.add_middleware(RootPathMiddleware, root_path=settings.ROOT_PATH)


# Minimal custom Swagger UI with logo and favicon
@app.get("/docs", include_in_schema=False)
async def custom_swagger_ui_html():
    """Minimal custom Swagger UI with logo and favicon"""
    return HTMLResponse(f"""
<!DOCTYPE html>
<html>
<head>
    <title>{app.title}</title>
    <link rel="icon" type="image/svg+xml" href="{settings.ROOT_PATH}/static/favicon.svg">
    <link rel="icon" type="image/png" href="{settings.ROOT_PATH}/static/favicon.png">
    <link rel="shortcut icon" href="{settings.ROOT_PATH}/static/favicon.ico">
    <link rel="stylesheet" type="text/css" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css">
    <style>
        .topbar {{ display: none; }}
        .swagger-ui .info .title {{ display: flex; align-items: center; gap: 15px; }}
        .custom-logo {{ height: 45px; width: auto; }}
    </style>
</head>
<body>
    <div id="swagger-ui"></div>
    <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
    <script>
    const ui = SwaggerUIBundle({{
        url: '{settings.ROOT_PATH}{app.openapi_url}',
        dom_id: '#swagger-ui',
        deepLinking: true,
        showExtensions: true,
        showCommonExtensions: true,
        presets: [
            SwaggerUIBundle.presets.apis,
            SwaggerUIBundle.SwaggerUIStandalonePreset
        ],
        layout: "BaseLayout",
        onComplete: function() {{
            const title = document.querySelector('.info .title');
            if (title && !document.querySelector('.custom-logo')) {{
                const logo = document.createElement('img');
                logo.src = '{settings.ROOT_PATH}/static/logo.svg';
                logo.alt = '{app.title}';
                logo.className = 'custom-logo';
                title.insertBefore(logo, title.firstChild);
            }}
        }}
    }});
    </script>
</body>
</html>
    """)


# Serve static files explicitly (works with root_path)
@app.get("/static/{filename:path}", include_in_schema=False)
async def serve_static_file(filename: str):
    """Serve static files like logo and favicon"""
    static_root = os.path.realpath(static_path)
    file_path = os.path.realpath(os.path.join(static_path, filename))
    if not file_path.startswith(static_root + os.sep):
        raise HTTPException(status_code=403, detail="Access denied")
    if os.path.exists(file_path) and os.path.isfile(file_path):
        # Determine media type based on extension
        if filename.endswith(".svg"):
            media_type = "image/svg+xml"
        elif filename.endswith(".png"):
            media_type = "image/png"
        elif filename.endswith(".ico"):
            media_type = "image/x-icon"
        else:
            media_type = None
        return FileResponse(file_path, media_type=media_type)
    raise HTTPException(status_code=404, detail=f"Static file not found: {filename}")


# Serve favicon directly at root for browsers
@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Serve favicon for browsers"""
    favicon_path = os.path.join(static_path, "favicon.ico")
    if os.path.exists(favicon_path):
        return FileResponse(favicon_path)
    # Fallback to SVG if ICO doesn't exist
    favicon_svg = os.path.join(static_path, "favicon.svg")
    if os.path.exists(favicon_svg):
        return FileResponse(favicon_svg, media_type="image/svg+xml")
    raise HTTPException(status_code=404, detail="Favicon not found")


def get_client_info(request: Request):
    """Extract client information from request"""
    # Try to get IP from X-Forwarded-For header first (for proxied requests)
    # X-Forwarded-For can contain multiple IPs: "client, proxy1, proxy2"
    # We want the first one (the original client IP)
    ip_address = "unknown"
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        # Take the first IP in the chain (original client)
        ip_address = forwarded_for.split(",")[0].strip()
    elif request.client:
        # Fallback to direct connection IP
        ip_address = request.client.host

    # Get username from X-Username header (set by m3u-editor for auth tracking)
    username = request.headers.get("x-username")

    # Fallback: IPTV clients won't forward custom headers across redirects (302/301).
    # Allow passing username via querystring to preserve traceability.
    if not username:
        qp = request.query_params
        username = qp.get("username") or qp.get("user") or qp.get("u")

    # Optional debug trace
    if username and settings.APP_DEBUG:
        logger.debug(
            f"Resolved username={username} ip={ip_address} ua={request.headers.get('user-agent')}"
        )

    return {
        "user_agent": request.headers.get("user-agent") or "unknown",
        "ip_address": ip_address,
        "username": username,
    }


async def verify_token(
    x_api_token: Optional[str] = Header(None, alias="X-API-Token"),
    api_token: Optional[str] = Query(
        None, description="API token (alternative to X-API-Token header)"
    ),
):
    """
    Verify API token if API_TOKEN is configured.
    Token can be provided via:
    - X-API-Token header (recommended)
    - api_token query parameter (for browser access or when headers are difficult)

    If API_TOKEN is not set in environment, authentication is disabled.
    """
    # If no API token is configured, skip authentication
    if not settings.API_TOKEN:
        return True

    # Check for token in either header or query parameter
    provided_token = x_api_token or api_token

    # If API token is configured, require it in the header or query
    if not provided_token:
        raise HTTPException(
            status_code=401,
            detail="API token required. Provide token via X-API-Token header or api_token query parameter.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Verify the token matches
    if provided_token != settings.API_TOKEN:
        raise HTTPException(
            status_code=403,
            detail="Invalid API token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return True


@app.get("/", dependencies=[Depends(verify_token)])
async def root():
    stats = stream_manager.get_stats()
    proxy_stats = stats["proxy_stats"]
    return {
        "status": "running",
        "message": "m3u proxy is running",
        "version": VERSION,
        "uptime": proxy_stats["uptime_seconds"],
        "stats": proxy_stats,
    }


@app.get("/info", dependencies=[Depends(verify_token)])
async def get_info():
    """
    Get comprehensive information about the m3u proxy server configuration and capabilities.
    Includes hardware acceleration status, Redis pooling, transcoding profiles, and other details.
    """
    redis_config = get_redis_config()
    use_pooling = should_use_pooling() and settings.REDIS_ENABLED
    profile_manager = get_profile_manager()

    # Build the info response
    info = {
        "version": VERSION,
        "python_version": platform.python_version(),
        "ffmpeg_version": await get_ffmpeg_version(),
        "streamlink_version": await get_resolver_version("streamlink")
        if settings.STREAMLINK_ENABLED
        else None,
        "ytdlp_version": await get_resolver_version("yt-dlp")
        if settings.YTDLP_ENABLED
        else None,
        "hardware_acceleration": {
            "enabled": hw_accel.is_available(),
            "type": hw_accel.get_type(),
            "device": hw_accel.config.device if hw_accel.is_available() else None,
            "ffmpeg_args": hw_accel.config.ffmpeg_args
            if hw_accel.is_available()
            else [],
        },
        "redis": {
            "enabled": settings.REDIS_ENABLED,
            "pooling_enabled": use_pooling,
            "host": redis_config.get("host") if settings.REDIS_ENABLED else None,
            "port": redis_config.get("port") if settings.REDIS_ENABLED else None,
            "db": redis_config.get("db") if settings.REDIS_ENABLED else None,
            "max_clients_per_stream": settings.MAX_CLIENTS_PER_SHARED_STREAM
            if use_pooling
            else None,
            "stream_timeout": settings.SHARED_STREAM_TIMEOUT if use_pooling else None,
            "sharing_strategy": settings.STREAM_SHARING_STRATEGY
            if use_pooling
            else None,
        },
        "transcoding": {"enabled": True, "profiles": profile_manager.list_profiles()},
        "configuration": {
            "default_user_agent": settings.DEFAULT_USER_AGENT,
            "client_timeout": settings.CLIENT_TIMEOUT,
            "stream_timeout": settings.STREAM_TIMEOUT,
            "cleanup_interval": settings.CLEANUP_INTERVAL,
            "max_retries": settings.DEFAULT_MAX_RETRIES,
        },
        "worker": {
            "worker_id": settings.WORKER_ID if settings.WORKER_ID else "single",
            "heartbeat_interval": settings.HEARTBEAT_INTERVAL,
            "multi_worker_mode": bool(settings.WORKER_ID),
        },
    }

    return info


async def resolve_stream_id(
    stream_id: str,
    url: Optional[str] = Query(
        None, description="Stream URL (for direct access, overrides stream_id in path)"
    ),
    parent: Optional[str] = Query(
        None, description="Parent stream ID (for variant playlists)"
    ),
    sig: Optional[str] = Query(
        None, description="Signature the proxy adds to rewritten variant playlist URLs"
    ),
    guard: Optional[str] = Query(
        None, description="Restriction the proxy adds with the signature"
    ),
    x_api_token: Optional[str] = Header(None, alias="X-API-Token"),
    api_token: Optional[str] = Query(None),
) -> str:
    """
    Dependency to get a stream_id. If a URL is provided in the query,
    it will be used to create/retrieve a stream, overriding the path stream_id.
    Also validates that the stream exists.

    A URL is only accepted when it carries the signature the proxy added while
    rewriting a variant playlist for this route's stream and `parent`, or when
    the request passes verify_token.
    Otherwise this would be an unauthenticated fetch of any URL.

    If parent is provided, the created stream will be marked as a variant of the parent.
    """
    if url:
        signed = verify_url(
            url, sig, stream_id=stream_id, role=hls_playlist_role(parent), guard=guard
        )
        if not signed:
            await verify_token(x_api_token, api_token)
        try:
            # A signed URL is exactly what the rewriter signed (FastAPI decoded the
            # query once); only token-authenticated callers get the legacy decode.
            decoded_url = url if signed else unquote(url)
            validate_url(decoded_url)
            # If parent is provided, this is a variant stream
            parent_id = parent if parent else None
            return await stream_manager.get_or_create_stream(
                decoded_url,
                parent_stream_id=parent_id,
                private_origins=link_origins(decoded_url, guard),
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"Invalid URL provided: {e}")
        except Exception as e:
            logger.error(f"Error creating stream from URL parameter: {e}")
            raise HTTPException(
                status_code=500, detail="Failed to process stream from URL"
            )

    if stream_id not in stream_manager.streams:
        raise HTTPException(status_code=404, detail="Stream not found")

    return stream_id


@app.post("/streams", dependencies=[Depends(verify_token)])
async def create_stream(request: StreamCreateRequest, http_request: Request = None):
    """Create a new stream with optional failover URLs, custom user agent, and metadata"""
    try:
        normalize = (
            settings.LIVE_NORMALIZE_OUTPUT
            if request.normalize_live_output is None
            else request.normalize_live_output
        )
        if normalize:
            from live_normalization import create_normalized_stream

            stream_id = await create_normalized_stream(
                stream_manager, request, http_request
            )
        else:
            stream_id = await stream_manager.get_or_create_stream(
                request.url,
                request.failover_urls,
                request.failover_resolver_url,
                request.user_agent,
                metadata=request.metadata,
                headers=request.headers,
                strict_live_ts=request.strict_live_ts,
                use_sticky_session=request.use_sticky_session,
                private_origins=request.private_origins,
                enable_silence_detection=request.enable_silence_detection,
                silence_threshold_db=request.silence_threshold_db,
                silence_duration=request.silence_duration,
                silence_check_interval=request.silence_check_interval,
                silence_failover_threshold=request.silence_failover_threshold,
                silence_monitoring_grace_period=request.silence_monitoring_grace_period,
                silent_close_retry_window=request.silent_close_retry_window,
                end_session_on_reconnect=request.end_session_on_reconnect,
                single_recovery_per_exit=request.single_recovery_per_exit,
            )

        # Determine the appropriate endpoint based on stream type
        if is_dash_stream(request.url):
            stream_endpoint = f"/dash/{stream_id}/manifest.mpd"
            stream_type = "dash"
        elif normalize or is_direct_stream(request.url):
            stream_endpoint = f"/stream/{stream_id}"
            stream_type = "direct"
        else:
            stream_endpoint = f"/hls/{stream_id}/playlist.m3u8"
            stream_type = "hls"

        # Emit stream started event
        event = StreamEvent(
            event_type=EventType.STREAM_STARTED,
            stream_id=stream_id,
            data={
                "primary_url": request.url,
                "failover_urls": request.failover_urls or [],
                "user_agent": request.user_agent,
                "stream_type": stream_type,
                "metadata": request.metadata or {},
            },
        )
        await event_manager.emit_event(event)

        response = {
            "stream_id": stream_id,
            "primary_url": request.url,
            "failover_urls": request.failover_urls or [],
            "user_agent": request.user_agent
            or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
            "stream_type": stream_type,
            "stream_endpoint": stream_endpoint,
            "playlist_url": stream_endpoint,  # For test compatibility
            # For test compatibility
            "direct_url": f"/stream/{stream_id}"
            if stream_type == "direct"
            else stream_endpoint,
            "message": f"Stream created successfully ({stream_type})",
        }

        # Include metadata in response if provided
        if normalize:
            response["metadata"] = stream_manager.streams[stream_id].metadata
        elif request.metadata:
            response["metadata"] = request.metadata

        return response
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating stream: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/transcode", dependencies=[Depends(verify_token)])
async def create_transcode_stream(request: TranscodeCreateRequest):
    """Create a new transcoded stream with optional failover URLs and custom profile"""
    try:
        # DASH sources are proxied for client-side playback only. We cannot
        # know whether a manifest is DRM-protected without fetching it first,
        # and FFmpeg cannot decrypt DRM-protected DASH content anyway, so
        # transcoding of any DASH (.mpd) source is rejected outright rather
        # than risk a confusing FFmpeg failure or, worse, a decryption-bypass
        # attempt via ffmpeg decryption flags.
        if is_dash_stream(request.url):
            raise HTTPException(
                status_code=400,
                detail="Transcoding DASH (.mpd) sources is not supported; DASH streams are proxied for client-side playback only.",
            )

        # --- Resolver path (streamlink / yt-dlp) ---
        if request.resolver:
            resolver_name = request.resolver  # "streamlink" or "ytdlp"
            resolver_binary = "yt-dlp" if resolver_name == "ytdlp" else "streamlink"

            # Check that the resolver is enabled in config
            if resolver_name == "streamlink" and not settings.STREAMLINK_ENABLED:
                raise HTTPException(
                    status_code=400,
                    detail="Streamlink resolver is disabled (STREAMLINK_ENABLED=false)",
                )
            if resolver_name == "ytdlp" and not settings.YTDLP_ENABLED:
                raise HTTPException(
                    status_code=400,
                    detail="yt-dlp resolver is disabled (YTDLP_ENABLED=false)",
                )

            # Verify the binary is available
            if not await get_resolver_version(resolver_binary):
                raise HTTPException(
                    status_code=503,
                    detail=f"{resolver_binary} is not installed or not accessible",
                )

            resolver_args = request.resolver_args or (
                "best" if resolver_name == "streamlink" else "bestvideo+bestaudio/best"
            )

            try:
                resolver_arguments(resolver_name, resolver_args)
            except UnsafeProfileError as e:
                raise HTTPException(status_code=400, detail=str(e))

            transcoding_metadata = {
                "transcoding": "true",
                "resolver": resolver_name,
                "resolver_args": resolver_args,
            }
            if request.metadata:
                transcoding_metadata.update(request.metadata)

            stream_id = await stream_manager.get_or_create_stream(
                request.url,
                request.failover_urls,
                request.failover_resolver_url,
                request.user_agent,
                metadata=transcoding_metadata,
                is_transcoded=True,
                transcode_profile=resolver_name,
                transcode_ffmpeg_args=[],
                resolver_type=resolver_name,
                resolver_args=resolver_args,
                resolver_cookies_path=request.cookies_path,
                strict_live_ts=request.strict_live_ts,
                use_sticky_session=request.use_sticky_session,
                private_origins=request.private_origins,
                restrict_profile=request.restrict_profile,
            )

            stream_endpoint = f"/stream/{stream_id}"
            event = StreamEvent(
                event_type=EventType.STREAM_STARTED,
                stream_id=stream_id,
                data={
                    "primary_url": request.url,
                    "failover_urls": request.failover_urls or [],
                    "stream_type": "resolver",
                    "resolver": resolver_name,
                    "resolver_args": resolver_args,
                    "metadata": request.metadata or {},
                },
            )
            await event_manager.emit_event(event)

            response = {
                "stream_id": stream_id,
                "primary_url": request.url,
                "failover_urls": request.failover_urls or [],
                "stream_type": "resolver",
                "stream_endpoint": stream_endpoint,
                "playlist_url": None,
                "direct_url": stream_endpoint,
                "format": "mpegts",
                "resolver": resolver_name,
                "resolver_args": resolver_args,
                "message": f"Resolver stream created successfully ({resolver_binary})",
            }
            if request.metadata:
                response["metadata"] = request.metadata
            return response

        # --- FFmpeg transcoding path ---
        profile_manager = get_profile_manager()

        # Determine if profile is a predefined name or custom template
        profile_identifier = request.profile or "default"
        profile = None
        profile_name = profile_identifier

        # Check if it looks like custom FFmpeg args (starts with -)
        if profile_identifier.strip().startswith("-"):
            logger.info(f"Using custom profile template: {profile_identifier[:50]}...")
            profile = profile_manager.create_profile_from_template(
                name="custom",
                parameters=profile_identifier,
                description="Custom FFmpeg profile from API",
            )
            profile_name = "custom"
        else:
            # Try to get as predefined profile
            profile = profile_manager.get_profile(profile_identifier)

            # If not found, error with available profiles
            if not profile:
                available_profiles = ", ".join(profile_manager.list_profiles().keys())
                raise HTTPException(
                    status_code=400,
                    detail=f"Profile '{profile_identifier}' not found. Available profiles: {available_profiles}",
                )

        # Prepare template variables by merging required vars with user's custom variables
        # The template is split on spaces once filled in, so a raw space or quote in the URL
        # would end it and leave the rest as FFmpeg options
        input_url = re.sub(r"[\s\"']", lambda match: quote(match.group(0)), request.url)
        template_vars = {
            "input_url": input_url,
            "output_args": "pipe:1",  # Output to stdout for streaming
            "format": request.output_format
            or "mpegts",  # Default to MPEGTS for streaming
        }
        # Merge with user-provided variables (user vars take precedence for overrides)
        if request.profile_variables:
            template_vars.update(request.profile_variables)

        # Generate FFmpeg args from profile and variables
        ffmpeg_args = profile.render(template_vars)
        if request.restrict_profile:
            try:
                check_ffmpeg_arguments(ffmpeg_args, input_url)
            except UnsafeProfileError as e:
                raise HTTPException(status_code=400, detail=str(e))

        # Prepare comprehensive metadata including transcoding info
        transcoding_metadata = {
            "transcoding": "true",
            "profile": profile_name,
            "profile_variables": str(request.profile_variables or {}),
            "ffmpeg_args": " ".join(ffmpeg_args),
        }
        if request.metadata:
            transcoding_metadata.update(request.metadata)

        # Create the stream with transcoding parameters and complete metadata
        stream_id = await stream_manager.get_or_create_stream(
            request.url,
            request.failover_urls,
            request.failover_resolver_url,
            request.user_agent,
            metadata=transcoding_metadata,
            is_transcoded=True,
            transcode_profile=profile_name,
            transcode_ffmpeg_args=ffmpeg_args,
            strict_live_ts=request.strict_live_ts,
            use_sticky_session=request.use_sticky_session,
            private_origins=request.private_origins,
            restrict_profile=request.restrict_profile,
            enable_silence_detection=request.enable_silence_detection,
            silence_threshold_db=request.silence_threshold_db,
            silence_duration=request.silence_duration,
            silence_check_interval=request.silence_check_interval,
            silence_failover_threshold=request.silence_failover_threshold,
            silence_monitoring_grace_period=request.silence_monitoring_grace_period,
        )

        # Emit stream started event with transcoding info
        event = StreamEvent(
            event_type=EventType.STREAM_STARTED,
            stream_id=stream_id,
            data={
                "primary_url": request.url,
                "failover_urls": request.failover_urls or [],
                "user_agent": request.user_agent,
                "stream_type": "transcoded",
                "profile": profile_name,
                "profile_variables": request.profile_variables or {},
                "ffmpeg_args": ffmpeg_args,
                "metadata": request.metadata or {},
            },
        )
        await event_manager.emit_event(event)

        # Determine whether this transcoded profile produces HLS output
        def _detect_hls_from_args(args: List[str]) -> bool:
            try:
                lowered = [str(a).lower() for a in (args or [])]
                for i, a in enumerate(lowered):
                    if a == "-f" and i + 1 < len(lowered) and lowered[i + 1] == "hls":
                        return True
                    if a.startswith("-f") and "hls" in a:
                        return True
                    if a.startswith("-hls_time") or "hls_time" in a:
                        return True
                    if a.endswith(".m3u8"):
                        return True
                # also check joined string as fallback
                if " -f hls" in " ".join(lowered) or "-hls_time" in " ".join(lowered):
                    return True
            except Exception:
                pass
            return False

        is_hls_output = _detect_hls_from_args(ffmpeg_args)

        # Choose endpoint based on output type
        if is_hls_output:
            stream_endpoint = f"/hls/{stream_id}/playlist.m3u8"
            direct_url = stream_endpoint
            out_format = "hls"
            message = "Transcoded stream created successfully (HLS output)"
        else:
            stream_endpoint = f"/stream/{stream_id}"
            direct_url = stream_endpoint
            out_format = template_vars.get("format", "mpegts")
            message = "Transcoded stream created successfully (direct MPEGTS pipe)"

        response = {
            "stream_id": stream_id,
            "primary_url": request.url,
            "failover_urls": request.failover_urls or [],
            "user_agent": request.user_agent
            or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
            "stream_type": "transcoded",
            "stream_endpoint": stream_endpoint,
            "playlist_url": stream_endpoint if is_hls_output else None,
            "direct_url": direct_url,
            "format": out_format,
            "profile": profile.name,
            "profile_variables": template_vars,  # Show the actual variables used
            "ffmpeg_args": ffmpeg_args,
            "message": message,
        }

        # Include metadata in response if provided
        if request.metadata:
            response["metadata"] = request.metadata

        return response
    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error creating transcoded stream: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/transcode/profiles", dependencies=[Depends(verify_token)])
async def list_transcode_profiles():
    """List available transcoding profiles"""
    try:
        profile_manager = get_profile_manager()
        profiles_dict = profile_manager.list_profiles()

        # Get individual profile objects for more details
        profile_details = []
        for name in profiles_dict.keys():
            profile = profile_manager.get_profile(name)
            if profile:
                profile_details.append(
                    {
                        "name": profile.name,
                        "description": profile.description or profile.name,
                        "parameters": profile.parameters,
                    }
                )

        # Check hardware acceleration availability
        from hwaccel import HardwareAccelDetector, is_hwaccel_available

        hw_detector = HardwareAccelDetector()
        hw_available = is_hwaccel_available()
        hw_type = hw_detector.config.type if hw_detector.config else None

        return {
            "profiles": profile_details,
            "hardware_acceleration": {"available": hw_available, "type": hw_type},
            "default_variables": profile_manager.get_default_variables(),
        }
    except Exception as e:
        logger.error(f"Error listing transcoding profiles: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/hls/{stream_id}/playlist.m3u8")
async def get_hls_playlist(
    request: Request,
    stream_id: str = Depends(resolve_stream_id),
    client_id: Optional[str] = Query(
        None, description="Client ID (auto-generated if not provided)"
    ),
):
    """Get HLS playlist for a stream (supports both direct proxy and transcoded HLS streams)"""
    try:
        # Generate or reuse client ID based on request characteristics.
        # The deterministic hash lets the same device reconnect to the same
        # client record.  However, two devices behind the same NAT with the
        # same User-Agent produce an identical hash.  If the existing client
        # record still has an active connection (different device), we must
        # create a unique client ID — otherwise cleanup_client for one device
        # deletes the shared record and kills the other device's stream.
        if not client_id:
            client_info_data = get_client_info(request)
            username_part = client_info_data.get("username") or ""
            client_hash = hashlib.sha256(
                f"{client_info_data['ip_address']}-{client_info_data['user_agent']}-{stream_id}-{username_part}".encode()
            ).hexdigest()[:16]
            client_id = f"client_{client_hash}"

            # Collision check: if this client_id already has an active
            # connection on the same stream, this is a different device.
            if (
                client_id in stream_manager.clients
                and stream_manager.clients[client_id].stream_id == stream_id
                and stream_manager.clients[client_id].active_connection_id
                and stream_manager.clients[client_id].active_connection_id
                in stream_manager.connection_cancel_events
                and not stream_manager.connection_cancel_events[
                    stream_manager.clients[client_id].active_connection_id
                ].is_set()
            ):
                # Active connection exists — make this client unique
                unique_suffix = uuid.uuid4().hex[:8]
                client_id = f"client_{client_hash}_{unique_suffix}"
                logger.info(
                    f"Client ID collision detected for stream {stream_id}, "
                    f"assigning unique ID: {client_id}"
                )

        # Only register client if not already registered for this stream
        if (
            client_id not in stream_manager.clients
            or stream_manager.clients[client_id].stream_id != stream_id
        ):
            client_info_data = get_client_info(request)
            await stream_manager.register_client(
                client_id,
                stream_id,
                user_agent=client_info_data["user_agent"],
                ip_address=client_info_data["ip_address"],
                username=client_info_data.get("username"),
            )

            # Emit client connected event
            stream_info = stream_manager.streams.get(stream_id)
            event = StreamEvent(
                event_type=EventType.CLIENT_CONNECTED,
                stream_id=stream_id,
                data={
                    "client_id": client_id,
                    "user_agent": client_info_data["user_agent"],
                    "ip_address": client_info_data["ip_address"],
                    "username": client_info_data.get("username"),
                    "metadata": stream_info.metadata if stream_info else {},
                },
            )
            await event_manager.emit_event(event)
        else:
            logger.debug(f"Reusing existing client {client_id} for stream {stream_id}")

        # Build base URL for playlist rewriting using RELATIVE URLs
        # This eliminates the need for PUBLIC_URL and works with ANY reverse proxy setup.
        # The client's browser will automatically resolve relative URLs using the same
        # host/scheme they used to access this endpoint.
        #
        # For example:
        #   - User accesses: https://example.com/m3u-proxy/hls/stream_id/playlist.m3u8
        #   - Relative URL: /m3u-proxy/hls/stream_id/segment?url=...
        #   - Browser resolves to: https://example.com/m3u-proxy/hls/stream_id/segment?url=...
        #
        # This works for:
        #   - Direct access (http://localhost:8085/...)
        #   - NGINX reverse proxy (https://example.com/m3u-proxy/...)
        #   - Any reverse proxy (Caddy, Traefik, AWS ELB, etc.)
        #   - VPN/Tailscale access (https://host.vpn.ts.net/m3u-proxy/...)
        root_path = getattr(settings, "ROOT_PATH", "")

        # Use relative URLs (just the path, no scheme/host)
        # This automatically works with whatever host/scheme the client used
        base_proxy_url = f"{root_path}/hls/{stream_id}"

        # Get processed playlist content (works for both direct HLS and transcoded HLS)
        content = await stream_manager.get_playlist_content(
            stream_id, client_id, base_proxy_url
        )

        if content is None:
            raise HTTPException(status_code=503, detail="Playlist not available")

        # Check if this is a transcoded stream for logging purposes
        stream_info = stream_manager.streams.get(stream_id)
        stream_type = (
            "transcoded HLS"
            if stream_info and stream_info.is_transcoded
            else "direct HLS"
        )

        logger.info(
            f"Serving {stream_type} playlist to client {client_id} for stream {stream_id}"
        )

        response = Response(content=content, media_type="application/vnd.apple.mpegurl")
        # Add client ID to response headers for tracking
        response.headers["X-Client-ID"] = client_id
        response.headers["X-Stream-ID"] = stream_id
        # Add CORS headers
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, HEAD, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "*"
        response.headers["Access-Control-Expose-Headers"] = "*"
        return response

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error serving playlist: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/hls/{stream_id}/segment")
async def get_hls_segment(
    stream_id: str,
    request: Request,
    client_id: str = Query(..., description="Client ID"),
    url: str = Query(..., description="The segment URL to proxy"),
    sig: Optional[str] = Query(
        None, description="Signature from the rewritten playlist"
    ),
    guard: Optional[str] = Query(
        None, description="Restriction the proxy adds with the signature"
    ),
):
    """Proxy HLS segment for a client"""
    # Only segment URLs this proxy wrote into this stream's playlist may be
    # fetched; the route's stream decides which upstream headers are sent.
    if not verify_url(
        url, sig, stream_id=stream_id, role=ROLE_HLS_SEGMENT, guard=guard
    ):
        raise HTTPException(status_code=403, detail="Invalid segment signature")

    try:
        # FastAPI already decoded the query parameter once; that is the exact
        # URL the signature covers. Decoding again would change %2F/%26 etc.
        segment_url = url

        # Get range header if present
        range_header = request.headers.get("range")

        # Extract additional headers from query parameters (h_ prefixed)
        additional_headers = {}
        for key, value in request.query_params.items():
            if key.startswith("h_"):
                header_name = key[2:].replace("_", "-").lower()
                # Special handling for common headers
                if header_name == "user-agent":
                    header_name = "User-Agent"
                elif header_name == "referer":
                    header_name = "Referer"
                elif header_name == "origin":
                    header_name = "Origin"
                elif header_name == "accept":
                    header_name = "Accept"
                elif header_name == "accept-encoding":
                    header_name = "Accept-Encoding"
                elif header_name == "accept-language":
                    header_name = "Accept-Language"

                additional_headers[header_name] = value
                logger.info(f"Extracted header from query param: {header_name}={value}")

        # For HLS segments, we don't create separate streams for each segment URL
        # Instead, we use the parent HLS stream_id and handle segment fetching directly
        # This prevents creating many individual streams for each .ts segment

        logger.info(
            f"HLS segment request - Stream: {stream_id}, Client: {client_id}, URL: {segment_url}"
        )

        # Register client for the parent HLS stream (not the segment)
        client_info_data = get_client_info(request)
        await stream_manager.register_client(
            client_id,
            stream_id,  # Use the parent HLS stream ID
            user_agent=client_info_data["user_agent"],
            ip_address=client_info_data["ip_address"],
            username=client_info_data.get("username"),
        )

        # For HLS segments, we need to fetch the segment directly without creating a separate stream
        # Use a special segment proxy function that doesn't create a new stream
        try:
            response = await stream_manager.proxy_hls_segment(
                stream_id,  # Parent HLS stream
                client_id,
                segment_url,  # The actual segment URL to fetch
                range_header,
                guard=guard,
            )
            return response
        except HTTPException:
            raise
        except Exception as stream_error:
            logger.error(f"Stream response error: {stream_error}")
            # Fall back to error response
            return Response(
                content=b"Stream unavailable",
                status_code=503,
                headers={"Content-Type": "text/plain"},
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error serving segment: {e}")
        logger.error(f"Exception type: {type(e)}")
        logger.error(f"Exception args: {e.args}")
        # Ensure we have a string representation
        error_detail = str(e) if e else "Unknown error"
        raise HTTPException(status_code=500, detail=error_detail)


@app.get("/hls/{stream_id}/segment.ts")
async def get_hls_segment_ts(
    stream_id: str,
    request: Request,
    client_id: str = Query(..., description="Client ID"),
    url: str = Query(..., description="The segment URL to proxy"),
    sig: Optional[str] = Query(
        None, description="Signature from the rewritten playlist"
    ),
    guard: Optional[str] = Query(
        None, description="Restriction the proxy adds with the signature"
    ),
):
    """Proxy HLS segment with .ts extension for better ffplay compatibility"""
    return await get_hls_segment(stream_id, request, client_id, url, sig, guard)


@app.get("/hls/{stream_id}/segment.m4s")
async def get_hls_segment_m4s(
    stream_id: str,
    request: Request,
    client_id: str = Query(..., description="Client ID"),
    url: str = Query(..., description="The segment URL to proxy"),
    sig: Optional[str] = Query(
        None, description="Signature from the rewritten playlist"
    ),
    guard: Optional[str] = Query(
        None, description="Restriction the proxy adds with the signature"
    ),
):
    """Proxy fMP4/CMAF HLS segment (used for HEVC and Apple AVKit playback)."""
    return await get_hls_segment(stream_id, request, client_id, url, sig, guard)


@app.get("/hls/{stream_id}/segment.mp4")
async def get_hls_segment_mp4(
    stream_id: str,
    request: Request,
    client_id: str = Query(..., description="Client ID"),
    url: str = Query(..., description="The segment URL to proxy"),
    sig: Optional[str] = Query(
        None, description="Signature from the rewritten playlist"
    ),
    guard: Optional[str] = Query(
        None, description="Restriction the proxy adds with the signature"
    ),
):
    """Proxy fMP4 HLS init segment (EXT-X-MAP) or .mp4 segment file."""
    return await get_hls_segment(stream_id, request, client_id, url, sig, guard)


@app.get("/hls/{stream_id}/key")
async def get_hls_key(
    stream_id: str,
    client_id: str = Query(..., description="Client ID"),
    url: str = Query(..., description="The key URL to proxy"),
    sig: Optional[str] = Query(
        None, description="Signature from the rewritten playlist"
    ),
    guard: Optional[str] = Query(
        None, description="Restriction the proxy adds with the signature"
    ),
):
    """Proxy an HLS content key (EXT-X-KEY / EXT-X-SESSION-KEY URI)."""
    # Key links carry their own signature role, so a segment or playlist
    # signature can't be replayed here (or a key link on those routes).
    if not verify_url(url, sig, stream_id=stream_id, role=ROLE_HLS_KEY, guard=guard):
        raise HTTPException(status_code=403, detail="Invalid key signature")
    return await stream_manager.proxy_hls_key(stream_id, client_id, url, guard=guard)


@app.get("/dash/{stream_id}/manifest.mpd")
async def get_dash_manifest(
    request: Request,
    stream_id: str = Depends(resolve_stream_id),
    client_id: Optional[str] = Query(
        None, description="Client ID (auto-generated if not provided)"
    ),
):
    """Get DASH (MPD) manifest for a stream, with BaseURL rewritten through the proxy.

    Client identification mirrors the HLS playlist route exactly (same hash,
    same collision fork, same guarded register + CLIENT_CONNECTED event). The
    resolved client_id is then baked into every rewritten segment/file URL by
    DashProcessor so segments attribute to it - the DASH analogue of the
    `&client_id=` M3U8Processor stamps on each HLS segment line.
    """
    try:
        # Generate or reuse client ID based on request characteristics.
        # The deterministic hash lets the same device reconnect to the same
        # client record.  However, two devices behind the same NAT with the
        # same User-Agent produce an identical hash.  If the existing client
        # record still has an active connection (different device), we must
        # create a unique client ID — otherwise cleanup_client for one device
        # deletes the shared record and kills the other device's stream.
        if not client_id:
            client_info_data = get_client_info(request)
            username_part = client_info_data.get("username") or ""
            client_hash = hashlib.sha256(
                f"{client_info_data['ip_address']}-{client_info_data['user_agent']}-{stream_id}-{username_part}".encode()
            ).hexdigest()[:16]
            client_id = f"client_{client_hash}"

            # Collision check: if this client_id already has an active
            # connection on the same stream, this is a different device.
            if (
                client_id in stream_manager.clients
                and stream_manager.clients[client_id].stream_id == stream_id
                and stream_manager.clients[client_id].active_connection_id
                and stream_manager.clients[client_id].active_connection_id
                in stream_manager.connection_cancel_events
                and not stream_manager.connection_cancel_events[
                    stream_manager.clients[client_id].active_connection_id
                ].is_set()
            ):
                # Active connection exists — make this client unique
                unique_suffix = uuid.uuid4().hex[:8]
                client_id = f"client_{client_hash}_{unique_suffix}"
                logger.info(
                    f"Client ID collision detected for stream {stream_id}, "
                    f"assigning unique ID: {client_id}"
                )

        # Only register client if not already registered for this stream
        if (
            client_id not in stream_manager.clients
            or stream_manager.clients[client_id].stream_id != stream_id
        ):
            client_info_data = get_client_info(request)
            await stream_manager.register_client(
                client_id,
                stream_id,
                user_agent=client_info_data["user_agent"],
                ip_address=client_info_data["ip_address"],
                username=client_info_data.get("username"),
            )

            # Emit client connected event
            stream_info = stream_manager.streams.get(stream_id)
            event = StreamEvent(
                event_type=EventType.CLIENT_CONNECTED,
                stream_id=stream_id,
                data={
                    "client_id": client_id,
                    "user_agent": client_info_data["user_agent"],
                    "ip_address": client_info_data["ip_address"],
                    "username": client_info_data.get("username"),
                    "metadata": stream_info.metadata if stream_info else {},
                },
            )
            await event_manager.emit_event(event)
        else:
            logger.debug(f"Reusing existing client {client_id} for stream {stream_id}")

        # Relative base URL so this works behind any reverse proxy, same
        # approach as the HLS playlist route above.
        root_path = getattr(settings, "ROOT_PATH", "")
        base_proxy_url = f"{root_path}/dash/{stream_id}"

        content = await stream_manager.get_dash_manifest_content(
            stream_id, client_id, base_proxy_url
        )

        if content is None:
            raise HTTPException(status_code=503, detail="Manifest not available")

        logger.info(
            f"Serving DASH manifest to client {client_id} for stream {stream_id}"
        )

        response = Response(content=content, media_type="application/dash+xml")
        response.headers["X-Client-ID"] = client_id
        response.headers["X-Stream-ID"] = stream_id
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, HEAD, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "*"
        response.headers["Access-Control-Expose-Headers"] = "*"
        return response

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error serving DASH manifest: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/dash/{stream_id}/segment/{client_seg}/{encoded_base}/{path:path}")
async def get_dash_segment_by_base(
    stream_id: str,
    client_seg: str,
    encoded_base: str,
    path: str,
    request: Request,
):
    """Proxy a DASH segment. Mirrors the HLS segment route (get_hls_segment):
    take the client_id from the request, register it against the parent stream,
    hand off to proxy_dash_segment.

    The only structural difference from HLS is where client_id lives: an HLS
    segment line carries it as `&client_id=`, but a DASH SegmentTemplate is
    resolved against the rewritten <BaseURL> and RFC 3986 drops that query, so
    DashProcessor puts it in the path (`.../segment/{client_seg}/{base}/`).
    `path` is the exact relative reference the player resolved.

    `encoded_base` carries the signature DashProcessor added, and the resolved
    URL must stay on the signed base's scheme and host - a `path` such as
    `//other-host/x` would otherwise replace the host during urljoin.
    """
    base_url = DashProcessor.verify_base(encoded_base, stream_id)
    if base_url is None:
        raise HTTPException(status_code=403, detail="Invalid segment signature")
    segment_url = urljoin(base_url, path)
    # A query on the SegmentTemplate (e.g. ?token=$Number$) arrives as this
    # request's query; the proxy puts nothing of its own here, so pass it on.
    if request.url.query:
        segment_url = f"{segment_url}?{request.url.query}"
    parsed_base, parsed_segment = urlparse(base_url), urlparse(segment_url)
    if (parsed_segment.scheme, parsed_segment.netloc) != (
        parsed_base.scheme,
        parsed_base.netloc,
    ):
        raise HTTPException(status_code=403, detail="Segment not allowed")

    try:
        client_id = unquote(client_seg)
        range_header = request.headers.get("range")

        client_info_data = get_client_info(request)
        await stream_manager.register_client(
            client_id,
            stream_id,
            user_agent=client_info_data["user_agent"],
            ip_address=client_info_data["ip_address"],
            username=client_info_data.get("username"),
        )

        return await stream_manager.proxy_dash_segment(
            stream_id,
            client_id,
            segment_url,
            range_header,
            guard=DashProcessor.base_guard(encoded_base),
        )
    except Exception as e:
        logger.error(f"Error serving DASH segment: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/dash/{stream_id}/file")
async def get_dash_file(
    stream_id: str,
    request: Request,
    client_id: str = Query(..., description="Client ID"),
    url: str = Query(..., description="The segment URL to proxy"),
    sig: Optional[str] = Query(
        None, description="Signature from the rewritten manifest"
    ),
    guard: Optional[str] = Query(
        None, description="Restriction the proxy adds with the signature"
    ),
):
    """Proxy a fully-qualified DASH segment/init URL (SegmentList). This route is
    the direct DASH counterpart of the HLS segment route - identical signature
    (`client_id` + `url` required query params), identical body."""
    if not verify_url(url, sig, stream_id=stream_id, role=ROLE_DASH_FILE, guard=guard):
        raise HTTPException(status_code=403, detail="Invalid segment signature")

    try:
        # Already decoded once by FastAPI - the signed value (see get_hls_segment).
        segment_url = url
        range_header = request.headers.get("range")

        client_info_data = get_client_info(request)
        await stream_manager.register_client(
            client_id,
            stream_id,
            user_agent=client_info_data["user_agent"],
            ip_address=client_info_data["ip_address"],
            username=client_info_data.get("username"),
        )

        return await stream_manager.proxy_dash_segment(
            stream_id, client_id, segment_url, range_header, guard=guard
        )
    except Exception as e:
        logger.error(f"Error serving DASH segment: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _start_disconnect_monitor(
    request: Request,
    client_id: str,
    sm: StreamManager,
    *,
    cancel_open: Optional[Callable[[], bool]] = None,
) -> Optional[asyncio.Task]:
    """Start a background task that detects ASGI client disconnect and sets cancel_event.

    When a client disconnects, the ASGI receive channel delivers an
    ``http.disconnect`` message.  We set the connection's cancel_event,
    directly signal broadcast subscribers, AND directly call cleanup_client().
    We cannot rely on the streaming generator to reach post-loop cleanup
    because Starlette stops iterating the generator once the client is gone —
    the generator stays suspended at ``yield`` and only its ``finally``
    blocks run during GC. Without the direct cleanup_client() call here, the
    client record lingers (still counted as connected) until the periodic
    sweep evicts it — up to CLIENT_TIMEOUT + the sweep interval later (tens
    of seconds), which is especially visible on VOD where the read loop can
    go a while between chunks and rarely gets a chance to notice cancel_event
    itself.

    Set DISABLE_ASGI_DISCONNECT_MONITOR=true to skip this and rely solely on
    the periodic cleanup / chunk-timeout paths (useful for testing that path
    without a real reverse proxy in front).
    """
    if settings.DISABLE_ASGI_DISCONNECT_MONITOR:
        return

    client_info = sm.clients.get(client_id)
    if not client_info or not client_info.active_connection_id:
        return

    conn_id = client_info.active_connection_id
    stream_id = client_info.stream_id
    cancel_event = sm.connection_cancel_events.get(conn_id)
    if not cancel_event:
        return

    async def _monitor() -> None:
        try:
            while not cancel_event.is_set():
                message = await request.receive()
                if message.get("type") == "http.disconnect":
                    if not cancel_event.is_set():
                        logger.info(
                            f"ASGI disconnect detected for client {client_id} "
                            f"(connection {conn_id}), setting cancel event"
                        )
                        cancel_event.set()

                    if cancel_open is not None and cancel_open():
                        # The interrupted first read owns cleanup for this connection.
                        return

                    # If this client was the primary reader for a broadcast
                    # stream, signal subscribers immediately so they can
                    # promote without waiting for the generator's post-loop
                    # cleanup (which may never run — see docstring).
                    if (
                        stream_id
                        and stream_id in sm._direct_broadcast_primary
                        and sm._direct_broadcast_primary[stream_id] == conn_id
                    ):
                        logger.info(
                            f"ASGI disconnect: signaling subscribers for "
                            f"stream {stream_id} (primary was {client_id})"
                        )
                        sm._signal_subscribers_end(stream_id, conn_id)

                    # Remove the client immediately instead of waiting for the
                    # generator to unwind (it may never resume) or the periodic
                    # sweep (up to CLIENT_TIMEOUT + ~30s later). Safe to call
                    # even if the generator's own cleanup also runs afterward —
                    # cleanup_client() is a no-op once the client is already gone.
                    try:
                        await sm.cleanup_client(client_id, conn_id)
                    except Exception:
                        logger.exception(
                            f"Error cleaning up client {client_id} after ASGI disconnect"
                        )

                    return
        except Exception:
            # Connection already closed or error reading — set cancel to be safe
            if not cancel_event.is_set():
                cancel_event.set()

    return asyncio.create_task(_monitor())


@app.get("/stream/{stream_id}")
async def get_direct_stream(
    request: Request,
    stream_id: str = Depends(resolve_stream_id),
    client_id: Optional[str] = Query(
        None, description="Client ID (auto-generated if not provided)"
    ),
):
    """Serve direct streams (.ts, .mp4, .mkv, etc.) for IPTV"""
    try:
        # The stream_id is now validated by the resolve_stream_id dependency
        stream_info = stream_manager.streams[stream_id]
        stream_url = stream_info.current_url or stream_info.original_url

        # Generate or reuse client ID based on request characteristics.
        # The deterministic hash lets the same device reconnect to the same
        # client record.  However, two devices behind the same NAT with the
        # same User-Agent produce an identical hash.  If the existing client
        # record still has an active connection (different device), we must
        # create a unique client ID — otherwise cleanup_client for one device
        # deletes the shared record and kills the other device's stream.
        if not client_id:
            client_info_data = get_client_info(request)
            username_part = client_info_data.get("username") or ""
            client_hash = hashlib.sha256(
                f"{client_info_data['ip_address']}-{client_info_data['user_agent']}-{stream_id}-{username_part}".encode()
            ).hexdigest()[:16]
            client_id = f"client_{client_hash}"

            # Collision check: if this client_id already has an active
            # connection on the same stream, decide whether to reuse or fork.
            #
            # A zombie connection (client dropped behind a reverse proxy where
            # http.disconnect never arrives) has a non-set cancel event but
            # stale last_data_time — it looks "active" but is dead.  Forking a
            # unique suffix for a zombie causes client IDs to accumulate and
            # holds a provider connection slot open indefinitely.
            #
            # Strategy:
            #   - data stale > chunk_timeout → zombie; evict old, reuse ID
            #   - data fresh                → genuinely concurrent device; fork
            existing = stream_manager.clients.get(client_id)
            if (
                existing is not None
                and existing.stream_id == stream_id
                and existing.active_connection_id
                and existing.active_connection_id
                in stream_manager.connection_cancel_events
                and not stream_manager.connection_cancel_events[
                    existing.active_connection_id
                ].is_set()
            ):
                chunk_timeout = getattr(settings, "LIVE_CHUNK_TIMEOUT_SECONDS", 15.0)
                data_elapsed = (
                    datetime.now(timezone.utc) - existing.last_data_time
                ).total_seconds()
                if data_elapsed > chunk_timeout:
                    # Zombie connection — evict it so this new request cleanly
                    # takes over the same client record.
                    logger.info(
                        f"Evicting zombie connection for client {client_id} "
                        f"(no data for {data_elapsed:.1f}s, chunk_timeout={chunk_timeout}s) "
                        f"on stream {stream_id}"
                    )
                    await stream_manager.cleanup_client(client_id)
                else:
                    # Genuinely active — a different device is likely sharing
                    # the same IP/UA hash.  Fork to a unique ID so the two
                    # connections stay independent.
                    unique_suffix = uuid.uuid4().hex[:8]
                    client_id = f"client_{client_hash}_{unique_suffix}"
                    logger.info(
                        f"Client ID collision detected for stream {stream_id}, "
                        f"assigning unique ID: {client_id}"
                    )

        # Only register client if not already registered for this stream
        if (
            client_id not in stream_manager.clients
            or stream_manager.clients[client_id].stream_id != stream_id
        ):
            client_info_data = get_client_info(request)
            await stream_manager.register_client(
                client_id,
                stream_id,
                user_agent=client_info_data["user_agent"],
                ip_address=client_info_data["ip_address"],
                username=client_info_data.get("username"),
            )
            logger.info(
                f"Registered client {client_id} for stream {stream_id}"
                + (
                    f" (username: {client_info_data.get('username')})"
                    if client_info_data.get("username")
                    else ""
                )
            )
        else:
            # Reusing an existing client record (e.g. a subsequent VOD Range
            # request from a player doing sequential chunked GETs). Natural
            # completion of a prior VOD range marks is_connected=False so
            # capacity checks don't count it as active — but register_client()
            # is skipped here, so nothing else would ever flip it back. Without
            # this, client_count/is_active read 0 for the whole session after
            # the first chunk, even though the player is still actively
            # streaming and total_bytes_served keeps climbing.
            reused_client = stream_manager.clients[client_id]
            reused_client.is_connected = True
            reused_client.last_access = datetime.now(timezone.utc)
            logger.debug(f"Reusing existing client {client_id} for stream {stream_id}")

        # Determine content type
        content_type = get_content_type(stream_url)

        # Get range header if present
        range_header = request.headers.get("range")

        logger.info(
            f"Serving direct stream to client {client_id} for stream {stream_id}"
        )
        logger.info(f"Stream URL: {stream_url}")
        logger.info(f"Content-Type: {content_type}")
        if range_header:
            logger.info(f"Range request: {range_header}")

        # Check if this is a transcoded stream
        if stream_info.is_transcoded:
            logger.info(
                f"Using transcoded stream for {stream_id} with profile: {stream_info.transcode_profile}"
            )

            # For transcoded streams outputting to pipe:1 or other non-HLS formats,
            # use streamed transcoding path
            response = await stream_manager.stream_transcoded(
                stream_id, client_id, range_header=range_header
            )

            # Start ASGI disconnect monitor so the generator exits promptly
            # when the client disconnects.  GeneratorExit is not reliably
            # delivered with uvloop, so we poll the ASGI receive channel.
            _start_disconnect_monitor(request, client_id, stream_manager)

            return response
        else:
            if (
                stream_info.is_vod
                and not stream_info.is_live_continuous
                and not stream_manager._is_qsv_owned_input(stream_info)
                and not settings.DISABLE_ASGI_DISCONNECT_MONITOR
            ):
                # Bind the monitor before the first read. A seek may replace the
                # active connection while this request is waiting for headers.
                watcher = None
                disconnected = False

                def monitor():
                    nonlocal watcher
                    setup = asyncio.current_task()

                    def cancel_open():
                        nonlocal disconnected
                        disconnected = setup is not None and setup.cancel()
                        return disconnected

                    watcher = _start_disconnect_monitor(
                        request, client_id, stream_manager, cancel_open=cancel_open
                    )

                opening = asyncio.create_task(
                    stream_manager.stream_continuous_direct(
                        stream_id,
                        client_id,
                        range_header=range_header,
                        on_prefetch=monitor,
                    )
                )
                try:
                    return await opening
                except asyncio.CancelledError:
                    caller = asyncio.current_task()
                    if not disconnected or (caller is not None and caller.cancelling()):
                        raise
                    return Response(status_code=499)
                finally:
                    if watcher is not None and (
                        opening.cancelled() or opening.exception() is not None
                    ):
                        watcher.cancel()
                        await asyncio.gather(watcher, return_exceptions=True)

            # Use direct proxy for continuous streams
            # This provides true byte-for-byte proxying with per-client connections
            response = await stream_manager.stream_continuous_direct(
                stream_id, client_id, range_header=range_header
            )

            # Start ASGI disconnect monitor so the generator exits promptly
            # when the client disconnects.  Without this, the primary generator
            # stays stuck in reconnect/failover loops because GeneratorExit is
            # not reliably delivered with uvloop.
            _start_disconnect_monitor(request, client_id, stream_manager)

            return response

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error serving direct stream: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.head("/stream/{stream_id}")
async def head_direct_stream(
    request: Request,
    stream_id: str = Depends(resolve_stream_id),
    client_id: Optional[str] = Query(
        None, description="Client ID (auto-generated if not provided)"
    ),
):
    """Handle HEAD requests for direct streams (needed for MP4 duration/seeking)

    In Strict Live TS Mode, this returns quickly without upstream hits for live TS streams.
    """
    try:
        # The stream_id is now validated by the resolve_stream_id dependency
        stream_info = stream_manager.streams[stream_id]
        stream_url = stream_info.current_url or stream_info.original_url

        # Determine content type
        content_type = get_content_type(stream_url)

        # Check for Range header
        range_header = request.headers.get("range")

        # Determine if strict mode is enabled (global or per-stream)
        strict_mode_enabled = settings.STRICT_LIVE_TS or stream_info.strict_live_ts

        # STRICT MODE OPTIMIZATION: For live TS streams in strict mode, return immediately
        # without hitting upstream to prevent redundant requests and connection issues
        if strict_mode_enabled and stream_info.is_live_continuous:
            logger.info(
                f"STRICT MODE: HEAD request for live TS stream {stream_id} - returning quick response without upstream hit"
            )

            response_headers = {
                "Content-Type": content_type,
                "Accept-Ranges": "none",  # Live streams don't support ranges
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "*",
                "Access-Control-Expose-Headers": "*",
                "Connection": "keep-alive",
            }

            # Do NOT include Content-Length for live streams
            return Response(
                content=None,
                status_code=200,  # Always 200 for live streams, never 206
                headers=response_headers,
            )

        # For HEAD requests, we need to make a HEAD request to the origin server
        # to get metadata like Content-Length for MP4 files
        headers = build_source_headers(stream_info, stream_url)

        # If this is a range request, add the Range header. Like GET, never send
        # one for live continuous streams.
        if range_header and not stream_info.is_live_continuous:
            headers["Range"] = range_header
            logger.info(
                f"HEAD range request for stream {stream_id}: {stream_url}, Range: {range_header}"
            )
        else:
            logger.info(f"HEAD request for stream {stream_id}: {stream_url}")

        try:
            async with stream_manager.http_client.stream(
                "HEAD",
                stream_url,
                headers=headers,
                follow_redirects=True,
                **fetch_options(stream_info),
            ) as response:
                response.raise_for_status()

                # Build response headers based on origin server response
                response_headers = {
                    "Content-Type": content_type,
                    "Accept-Ranges": "bytes",
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                    "Access-Control-Allow-Headers": "*",
                    "Access-Control-Expose-Headers": "*",
                }

                # Determine status code
                status_code = 200
                if range_header and response.status_code == 206:
                    status_code = 206
                    # Forward range-related headers
                    if "content-range" in response.headers:
                        response_headers["Content-Range"] = response.headers[
                            "content-range"
                        ]

                # Forward important headers from origin
                if "content-length" in response.headers:
                    response_headers["Content-Length"] = response.headers[
                        "content-length"
                    ]
                    logger.info(
                        f"Content-Length for {stream_id}: {response.headers['content-length']}"
                    )

                if "last-modified" in response.headers:
                    response_headers["Last-Modified"] = response.headers[
                        "last-modified"
                    ]

                result = Response(
                    content=None, status_code=status_code, headers=response_headers
                )
                # Starlette infers zero from the empty HEAD body, not the media.
                if stream_info.is_vod and "content-length" not in response.headers:
                    del result.headers["content-length"]
                return result

        except Exception as e:
            upstream_status = (
                e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
            )
            logger.warning(
                f"HEAD request failed for stream {stream_id}: {type(e).__name__}"
                + (f" {upstream_status}" if upstream_status is not None else "")
            )
            # Some live providers reject HEAD even when GET works.
            status_code = 200
            content_range = None
            if stream_info.is_vod:
                if upstream_status is not None:
                    if upstream_status == 416:
                        content_range = e.response.headers.get("content-range")
                    if upstream_status not in (405, 501):
                        status_code = upstream_status if upstream_status >= 400 else 502
                else:
                    # Connection failures and anything unexpected: a bad gateway,
                    # never the exception text.
                    status_code = 502

            result = Response(
                content=None,
                status_code=status_code,
                headers={
                    "Content-Type": content_type,
                    "Accept-Ranges": "bytes",
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                    "Access-Control-Allow-Headers": "*",
                    "Access-Control-Expose-Headers": "*",
                },
            )
            if stream_info.is_vod:
                del result.headers["content-length"]
                if content_range:
                    result.headers["Content-Range"] = content_range
            return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error handling HEAD request: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete(
    "/hls/{stream_id}/clients/{client_id}", dependencies=[Depends(verify_token)]
)
async def disconnect_client(stream_id: str, client_id: str):
    """Disconnect a specific client"""
    try:
        await stream_manager.cleanup_client(client_id)
        return {"message": f"Client {client_id} disconnected"}
    except Exception as e:
        logger.error(f"Error disconnecting client {client_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/stats", dependencies=[Depends(verify_token)])
async def get_stats():
    """Get comprehensive proxy statistics"""
    try:
        stats = stream_manager.get_stats()
        # Flatten the response for test compatibility
        result = stats["proxy_stats"].copy()
        result["streams"] = stats["streams"]
        result["clients"] = stats["clients"]
        return result
    except Exception as e:
        logger.error(f"Error getting stats: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/stats/detailed", dependencies=[Depends(verify_token)])
async def get_detailed_stats():
    """Get detailed statistics including performance and monitoring metrics"""
    try:
        stats = stream_manager.get_stats()
        return {
            "proxy_stats": stats["proxy_stats"],
            "connection_pool_stats": stats["proxy_stats"].get(
                "connection_pool_stats", {}
            ),
            "failover_stats": stats["proxy_stats"].get("failover_stats", {}),
            "performance_metrics": stats["proxy_stats"].get("performance_metrics", {}),
            "error_stats": stats["proxy_stats"].get("error_stats", {}),
            "stream_count": len(stats["streams"]),
            "client_count": len(stats["clients"]),
        }
    except Exception as e:
        logger.error(f"Error getting detailed stats: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/stats/performance", dependencies=[Depends(verify_token)])
async def get_performance_stats():
    """Get performance-specific statistics"""
    try:
        stats = stream_manager.get_stats()
        proxy_stats = stats["proxy_stats"]
        return {
            "connection_pool": proxy_stats.get("connection_pool_stats", {}),
            "performance_metrics": proxy_stats.get("performance_metrics", {}),
            "failover_stats": proxy_stats.get("failover_stats", {}),
            "error_stats": proxy_stats.get("error_stats", {}),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        logger.error(f"Error getting performance stats: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/stats/streams", dependencies=[Depends(verify_token)])
async def get_stream_stats():
    """Get stream-specific statistics"""
    try:
        stats = stream_manager.get_stats()
        return {"total_streams": len(stats["streams"]), "streams": stats["streams"]}
    except Exception as e:
        logger.error(f"Error getting stream stats: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/stats/clients", dependencies=[Depends(verify_token)])
async def get_client_stats():
    """Get client-specific statistics"""
    try:
        stats = stream_manager.get_stats()
        return {"total_clients": len(stats["clients"]), "clients": stats["clients"]}
    except Exception as e:
        logger.error(f"Error getting client stats: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/clients", dependencies=[Depends(verify_token)])
async def list_clients():
    """List all active clients (alias for /stats/clients)"""
    return await get_client_stats()


@app.get("/streams", dependencies=[Depends(verify_token)])
async def list_streams():
    """List all active streams"""
    try:
        stats = stream_manager.get_stats()
        return {"streams": stats["streams"], "total": len(stats["streams"])}
    except Exception as e:
        logger.error(f"Error listing streams: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/streams/by-metadata", dependencies=[Depends(verify_token)])
async def get_streams_by_metadata(
    field: str = Query(..., description="Metadata field to filter by"),
    value: str = Query(..., description="Value to match"),
    active_only: bool = Query(
        True, description="Only return streams with active clients"
    ),
):
    """Get active streams filtered by any metadata field with real-time status"""
    matching_streams = []

    for stream_id, stream_info in stream_manager.streams.items():
        # Skip variant streams - they don't have independent client counts
        if stream_info.is_variant_stream or stream_info.normalization_parent_id:
            continue

        # Check metadata field match (compare as strings to avoid type
        # mismatch — query params are always str, metadata values may be int/bool)
        if str(stream_info.metadata.get(field, "")) != str(value):
            continue

        # Count only ACTIVE clients, not all clients in the set
        active_client_count = 0
        if stream_id in stream_manager.stream_clients:
            for client_id in stream_manager.stream_clients[stream_id]:
                if (
                    client_id in stream_manager.clients
                    and stream_manager.clients[client_id].is_connected
                ):
                    active_client_count += 1

        # Check if stream has active clients (if requested)
        if active_only and active_client_count == 0:
            continue

        # Check if stream is still considered active
        if not stream_info.is_active:
            continue

        matching_streams.append(
            {
                "stream_id": stream_id,
                "client_count": active_client_count,  # Use active count, not total count
                "metadata": stream_info.metadata,
                "last_access": stream_info.last_access.isoformat(),
                "is_active": stream_info.is_active,
                "url": stream_manager.normalization_source(stream_info).current_url
                or stream_info.original_url,
                "stream_type": "Transcoding"
                if stream_info.metadata.get("transcoding")
                else (
                    "HLS"
                    if stream_info.is_hls
                    else ("VOD" if stream_info.is_vod else "Live Continuous")
                ),
                **stream_manager.normalization_stats(stream_info),
            }
        )

    return {
        "filter": {"field": field, "value": value},
        "active_only": active_only,
        "matching_streams": matching_streams,
        "total_matching": len(matching_streams),
        "total_clients": sum(stream["client_count"] for stream in matching_streams),
    }


@app.get("/streams/counts-by-metadata", dependencies=[Depends(verify_token)])
async def get_streams_counts_by_metadata(
    field: str = Query(..., description="Metadata field to group by"),
    values: str = Query(..., description="Comma-separated values to count"),
    active_only: bool = Query(
        True, description="Only count streams with active clients"
    ),
):
    """
    Return a stream count per metadata value in a single request.

    Instead of calling /streams/by-metadata once per value (e.g. once per
    provider profile), callers can pass all values at once and get a
    {value: count} map back, iterating stream_manager.streams only once.
    """
    requested = [v.strip() for v in values.split(",") if v.strip()]
    counts = {v: 0 for v in requested}

    for stream_id, stream_info in stream_manager.streams.items():
        if stream_info.is_variant_stream or stream_info.normalization_parent_id:
            continue

        if not stream_info.is_active:
            continue

        field_value = str(stream_info.metadata.get(field, ""))
        if field_value not in counts:
            continue

        if active_only:
            active_client_count = 0
            if stream_id in stream_manager.stream_clients:
                for client_id in stream_manager.stream_clients[stream_id]:
                    if (
                        client_id in stream_manager.clients
                        and stream_manager.clients[client_id].is_connected
                    ):
                        active_client_count += 1
            if active_client_count == 0:
                continue

        counts[field_value] += 1

    return {"field": field, "counts": counts}


@app.get("/streams/{stream_id}", dependencies=[Depends(verify_token)])
async def get_stream_info(stream_id: str):
    """Get information about a specific stream"""
    try:
        if stream_id not in stream_manager.streams:
            raise HTTPException(status_code=404, detail="Stream not found")

        stats = stream_manager.get_stats()
        stream_stats = next(
            (s for s in stats["streams"] if s["stream_id"] == stream_id), None
        )

        if not stream_stats:
            raise HTTPException(status_code=404, detail="Stream not found")

        # Get only ACTIVE clients for this stream
        active_stream_clients = []
        if stream_id in stream_manager.stream_clients:
            for client_id in stream_manager.stream_clients[stream_id]:
                if (
                    client_id in stream_manager.clients
                    and stream_manager.clients[client_id].is_connected
                ):
                    # Find the client in stats
                    client_stats = next(
                        (c for c in stats["clients"] if c["client_id"] == client_id),
                        None,
                    )
                    if client_stats:
                        active_stream_clients.append(client_stats)

        return {
            "stream": stream_stats,
            "clients": active_stream_clients,
            "client_count": len(active_stream_clients),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting stream info: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# IMPORTANT: Routes with literal paths must come BEFORE parameterized routes
# Otherwise FastAPI will match /streams/oldest-by-metadata as /streams/{stream_id}
@app.delete("/streams/oldest-by-metadata", dependencies=[Depends(verify_token)])
async def delete_oldest_stream_by_metadata(
    field: str = Query(..., description="Metadata field to filter by"),
    value: str = Query(..., description="Value to match"),
    exclude_channel_id: Optional[str] = Query(
        None, description="Channel ID to exclude from deletion (keep this stream)"
    ),
):
    """
    Delete the OLDEST stream matching a specific metadata field/value.

    This is useful for connection limit management with "latest wins" behavior:
    - When a playlist reaches its connection limit, stop the oldest stream to make room
    - This allows instant channel switching for single-connection providers

    Only deletes ONE stream (the oldest), unlike /streams/by-metadata which deletes all matches.
    """
    try:
        oldest_stream_id = None
        oldest_created_at = None

        # Find the oldest stream that matches the metadata criteria
        for stream_id, stream_info in stream_manager.streams.items():
            if stream_info.normalization_parent_id:
                continue
            metadata = stream_info.metadata or {}

            # Check if this stream matches the filter criteria
            if field in metadata and str(metadata[field]) == str(value):
                # Check if this stream should be excluded
                if exclude_channel_id and str(metadata.get("id")) == str(
                    exclude_channel_id
                ):
                    continue

                # Track the oldest stream
                if (
                    oldest_created_at is None
                    or stream_info.created_at < oldest_created_at
                ):
                    oldest_stream_id = stream_id
                    oldest_created_at = stream_info.created_at

        # If no matching stream found
        if oldest_stream_id is None:
            return {
                "message": f"No streams found matching {field}={value}",
                "deleted_stream": None,
                "deleted_count": 0,
            }

        # Delete the oldest stream
        stream_info = stream_manager.streams[oldest_stream_id]
        logger.info(
            f"Deleting oldest stream {oldest_stream_id} (created at {oldest_created_at}) matching {field}={value}"
        )

        # For transcoded streams, force stop the FFmpeg process immediately
        if stream_info.is_transcoded and stream_manager.pooled_manager:
            try:
                stream_key = stream_manager.pooled_manager._generate_stream_key(
                    stream_info.current_url or stream_info.original_url,
                    stream_info.transcode_profile or "default",
                    ffmpeg_args=stream_info.transcode_ffmpeg_args,
                    metadata=stream_info.metadata,
                    resolver_type=stream_info.resolver_type,
                    resolver_args=stream_info.resolver_args,
                )
                if (
                    stream_info.normalization_input_id
                    and stream_info.transcode_stream_key
                ):
                    stream_key = stream_info.transcode_stream_key
                await stream_manager.pooled_manager.force_stop_stream(stream_key)
            except Exception as e:
                logger.warning(
                    f"Error stopping transcoding for stream {oldest_stream_id}: {e}"
                )

        # Clean up all clients for this stream
        if oldest_stream_id in stream_manager.stream_clients:
            client_ids = list(stream_manager.stream_clients[oldest_stream_id])
            for client_id in client_ids:
                await stream_manager.cleanup_client(client_id)

        # Emit stream_stopped event (skip if already emitted during client cleanup)
        if not stream_info.stream_stopped_emitted:
            stream_info.stream_stopped_emitted = True
            await stream_manager._emit_event(
                "STREAM_STOPPED",
                oldest_stream_id,
                {
                    "reason": "oldest_stream_deletion",
                    "filter_field": field,
                    "filter_value": value,
                    "was_transcoded": stream_info.is_transcoded,
                    "stream_age_seconds": (
                        datetime.now(timezone.utc) - oldest_created_at
                    ).total_seconds()
                    if oldest_created_at
                    else None,
                    "metadata": stream_info.metadata,
                },
            )

        if stream_info.normalization_input_id:
            await stream_manager.cleanup_normalization_input(stream_info)

        # Remove stream
        if oldest_stream_id in stream_manager.streams:
            del stream_manager.streams[oldest_stream_id]
        if oldest_stream_id in stream_manager.stream_clients:
            del stream_manager.stream_clients[oldest_stream_id]

        stream_manager._stats.active_streams -= 1

        return {
            "message": f"Deleted oldest stream matching {field}={value}",
            "deleted_stream": oldest_stream_id,
            "stream_age_seconds": (
                datetime.now(timezone.utc) - oldest_created_at
            ).total_seconds()
            if oldest_created_at
            else None,
            "deleted_count": 1,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting oldest stream by metadata: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/streams/by-metadata", dependencies=[Depends(verify_token)])
async def delete_streams_by_metadata(
    field: str = Query(..., description="Metadata field to filter by"),
    value: str = Query(..., description="Value to match"),
    exclude_channel_id: Optional[str] = Query(
        None, description="Channel ID to exclude from deletion (keep this stream)"
    ),
    force: bool = Query(
        True,
        description="Force stop even if clients are still connected. "
        "Set to false to skip streams that still have active clients (e.g. when "
        "closing an in-app player that may be shared with external clients). "
        "Defaults to true for backwards compatibility.",
    ),
    client_id: Optional[str] = Query(
        None,
        max_length=128,
        description="ID of the client that is disconnecting. When force=False, "
        "this client is removed from stream_clients immediately before evaluating "
        "whether other clients remain, so the stream is stopped only when the "
        "requesting client was the last viewer.",
    ),
):
    """
    Delete all streams matching a specific metadata field/value.

    This is useful for connection limit management:
    - When switching channels on a limited connection playlist, stop the old stream first
    - Pass exclude_channel_id to keep the new stream you're about to create

    Common use cases:
    - Stop all streams for a playlist: field=playlist_uuid, value=<uuid>
    - Stop all streams for a specific type: field=type, value=channel|episode
    """
    try:
        deleted_streams = []
        skipped_streams = []

        # Find all streams that match the metadata criteria
        for stream_id, stream_info in list(stream_manager.streams.items()):
            if stream_info.normalization_parent_id:
                continue
            metadata = stream_info.metadata or {}

            # Check if this stream matches the filter criteria
            if field in metadata and str(metadata[field]) == str(value):
                # Check if this stream should be excluded (e.g., keeping the new channel)
                if exclude_channel_id and metadata.get("id") == str(exclude_channel_id):
                    skipped_streams.append(
                        {"stream_id": stream_id, "reason": "excluded_by_channel_id"}
                    )
                    continue

                # When force=False, the requesting client should be removed
                # immediately and the stream stopped only if no other clients remain.
                if not force:
                    # Pre-emptively remove the disconnecting client so the remaining
                    # count reflects reality before we decide whether to stop the stream.
                    # Update connected_clients first so any concurrent reader of that
                    # field sees the client gone before stream_clients (the authoritative
                    # count) is updated. No await between the two discards, so this is
                    # atomic within the asyncio event loop.
                    if client_id:
                        if stream_id in stream_manager.streams:
                            stream_manager.streams[stream_id].connected_clients.discard(
                                client_id
                            )
                        if stream_id in stream_manager.stream_clients:
                            stream_manager.stream_clients[stream_id].discard(client_id)

                    remaining_clients = len(
                        stream_manager.stream_clients.get(stream_id, set())
                    )
                    if remaining_clients > 0:
                        skipped_streams.append(
                            {
                                "stream_id": stream_id,
                                "reason": "has_active_clients",
                                "active_clients": remaining_clients,
                            }
                        )
                        logger.info(
                            f"Skipping stream {stream_id} deletion: {remaining_clients} active client(s) still connected (force=False)"
                        )
                        continue

                # Delete this stream
                logger.info(f"Deleting stream {stream_id} matching {field}={value}")

                # For transcoded streams, force stop the FFmpeg process immediately
                if stream_info.is_transcoded and stream_manager.pooled_manager:
                    try:
                        stream_key = stream_manager.pooled_manager._generate_stream_key(
                            stream_info.current_url or stream_info.original_url,
                            stream_info.transcode_profile or "default",
                            ffmpeg_args=stream_info.transcode_ffmpeg_args,
                            metadata=stream_info.metadata,
                            resolver_type=stream_info.resolver_type,
                            resolver_args=stream_info.resolver_args,
                        )
                        await stream_manager.pooled_manager.force_stop_stream(
                            stream_info.transcode_stream_key
                            if stream_info.normalization_input_id
                            and stream_info.transcode_stream_key
                            else stream_key
                        )
                    except Exception as e:
                        logger.warning(
                            f"Error stopping transcoding for stream {stream_id}: {e}"
                        )

                # Clean up all clients for this stream
                if stream_id in stream_manager.stream_clients:
                    client_ids = list(stream_manager.stream_clients[stream_id])
                    for client_id in client_ids:
                        await stream_manager.cleanup_client(client_id)

                # Emit stream_stopped event (skip if already emitted during client cleanup)
                if not stream_info.stream_stopped_emitted:
                    stream_info.stream_stopped_emitted = True
                    await stream_manager._emit_event(
                        "STREAM_STOPPED",
                        stream_id,
                        {
                            "reason": "metadata_filter_deletion",
                            "filter_field": field,
                            "filter_value": value,
                            "was_transcoded": stream_info.is_transcoded,
                            "metadata": stream_info.metadata,
                        },
                    )

                if stream_info.normalization_input_id:
                    await stream_manager.cleanup_normalization_input(stream_info)

                # Remove stream
                if stream_id in stream_manager.streams:
                    del stream_manager.streams[stream_id]
                if stream_id in stream_manager.stream_clients:
                    del stream_manager.stream_clients[stream_id]

                stream_manager._stats.active_streams -= 1
                deleted_streams.append(stream_id)

        return {
            "message": f"Deleted {len(deleted_streams)} stream(s) matching {field}={value}",
            "deleted_streams": deleted_streams,
            "skipped_streams": skipped_streams,
            "deleted_count": len(deleted_streams),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting streams by metadata: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/streams/{stream_id}", dependencies=[Depends(verify_token)])
async def delete_stream(stream_id: str):
    """Delete a stream and disconnect all its clients"""
    try:
        if stream_id not in stream_manager.streams:
            raise HTTPException(status_code=404, detail="Stream not found")

        stream_info = stream_manager.streams[stream_id]
        if stream_info.normalization_parent_id:
            raise HTTPException(
                status_code=409,
                detail="Owned normalization input cannot be deleted directly; delete its parent stream",
            )

        # For transcoded streams, force stop the FFmpeg process immediately
        if stream_info.is_transcoded and stream_manager.pooled_manager:
            logger.info(f"Force stopping transcoded stream {stream_id}")
            # Get the stream key used by pooled manager
            # This is typically based on URL and profile
            stream_key = stream_manager.pooled_manager._generate_stream_key(
                stream_info.current_url or stream_info.original_url,
                stream_info.transcode_profile or "default",
                ffmpeg_args=stream_info.transcode_ffmpeg_args,
                metadata=stream_info.metadata,
                resolver_type=stream_info.resolver_type,
                resolver_args=stream_info.resolver_args,
            )
            if stream_info.normalization_input_id and stream_info.transcode_stream_key:
                stream_key = stream_info.transcode_stream_key
            await stream_manager.pooled_manager.force_stop_stream(stream_key)

        # Get all clients for this stream and clean them up
        if stream_id in stream_manager.stream_clients:
            client_ids = list(stream_manager.stream_clients[stream_id])
            for client_id in client_ids:
                await stream_manager.cleanup_client(client_id)

        # Emit stream_stopped event before removing the stream (skip if already emitted during client cleanup)
        if not stream_info.stream_stopped_emitted:
            stream_info.stream_stopped_emitted = True
            await stream_manager._emit_event(
                "STREAM_STOPPED",
                stream_id,
                {
                    "reason": "manual_deletion",
                    "was_transcoded": stream_info.is_transcoded,
                    "metadata": stream_info.metadata,
                },
            )

        if stream_info.normalization_input_id:
            await stream_manager.cleanup_normalization_input(stream_info)

        # Remove stream
        if stream_id in stream_manager.streams:
            del stream_manager.streams[stream_id]
        if stream_id in stream_manager.stream_clients:
            del stream_manager.stream_clients[stream_id]

        stream_manager._stats.active_streams -= 1

        return {"message": f"Stream {stream_id} deleted"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting stream: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/streams/{stream_id}/failover", dependencies=[Depends(verify_token)])
async def trigger_failover(stream_id: str):
    """Manually trigger failover for a stream - will seamlessly switch all active clients to the next failover URL"""
    try:
        if stream_id not in stream_manager.streams:
            raise HTTPException(status_code=404, detail="Stream not found")

        stream_info = stream_manager.normalization_source(
            stream_manager.streams[stream_id]
        )

        # Check if any failover mechanism is available
        has_failovers = bool(
            stream_info.failover_resolver_url or stream_info.failover_urls
        )
        if not has_failovers:
            raise HTTPException(
                status_code=400,
                detail="No failover mechanism configured for this stream (neither failover_urls nor failover_resolver_url)",
            )

        # Trigger failover which will:
        # 1. Update current_url to next failover URL (via resolver or array)
        # 2. Signal all active clients via failover_event
        # 3. For transcoded streams, restart FFmpeg with new URL
        # 4. Emit FAILOVER_TRIGGERED event
        success = await stream_manager._try_update_failover_url(
            stream_info.stream_id, "manual"
        )

        if success:
            return {
                "message": "Failover triggered successfully - all clients will seamlessly reconnect",
                "new_url": stream_info.current_url,
                "failover_index": stream_info.current_failover_index,
                "failover_attempts": stream_info.failover_attempts,
                "active_clients": len(
                    stream_manager.streams[stream_id].connected_clients
                ),
                "stream_type": "Transcoded"
                if stream_info.is_transcoded
                else (
                    "HLS"
                    if stream_info.is_hls
                    else ("VOD" if stream_info.is_vod else "Live Continuous")
                ),
            }
        else:
            raise HTTPException(
                status_code=500,
                detail="Failover failed - no working failover URLs available",
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error triggering failover: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/validate-cookies-file", dependencies=[Depends(verify_token)])
async def validate_cookies_file(
    path: str = Query(
        ..., description="Absolute path to the cookies file on the proxy host"
    ),
):
    """Check that a cookies file path exists and is readable on the proxy host.

    Used by the editor to verify a user-supplied path before saving the stream profile.
    Returns a JSON object with `valid` (bool) and `message` (str).
    """
    if not path or not path.strip():
        return {"valid": False, "message": "Path is empty."}

    try:
        if not os.path.isfile(path):
            return {"valid": False, "message": f"File not found: {path}"}
        if not os.access(path, os.R_OK):
            return {"valid": False, "message": f"File is not readable: {path}"}
        return {"valid": True, "message": "File exists and is readable."}
    except Exception as e:
        logger.warning(f"cookies file validation error for path {path!r}: {e}")
        return {"valid": False, "message": "Unexpected error validating path"}


class YtDlpMetadataRequest(BaseModel):
    """Request body for the /ytdlp/metadata endpoint."""

    url: str
    cookies_path: Optional[str] = (
        None  # Absolute path to a Netscape-format cookies.txt file on the proxy host
    )
    # yt-dlp format selector (e.g. 'best', 'bestvideo+bestaudio/best')
    format: Optional[str] = None
    # Use --flat-playlist (returns list of entries instead of single JSON)
    flat_playlist: bool = False

    @field_validator("url")
    @classmethod
    def validate_url_field(cls, v):
        return validate_url(v)

    @field_validator("cookies_path")
    @classmethod
    def validate_cookies_path_field(cls, v):
        if v is not None:
            v = v.strip()
            if not v:
                return None
            if not os.path.isabs(v):
                raise ValueError("cookies_path must be an absolute path")
        return v


@app.post("/ytdlp/metadata", dependencies=[Depends(verify_token)])
async def ytdlp_metadata(request: YtDlpMetadataRequest):
    """
    Run yt-dlp on a URL and return the metadata JSON.

    When `flat_playlist=true`, runs with --flat-playlist and returns
    `{"entries": [...]}` (one object per playlist entry).
    Otherwise returns the single JSON object for the URL.

    Primarily used by the YouTubearr plugin to check live-stream status
    and fetch channel/video metadata without requiring yt-dlp to be
    installed on the editor host.
    """
    if not settings.YTDLP_ENABLED:
        raise HTTPException(
            status_code=400,
            detail="yt-dlp resolver is disabled (YTDLP_ENABLED=false)",
        )

    if not await get_resolver_version("yt-dlp"):
        raise HTTPException(
            status_code=503,
            detail="yt-dlp is not installed or not accessible on this proxy host",
        )

    cookies_path = request.cookies_path
    if cookies_path:
        if not os.path.isfile(cookies_path):
            raise HTTPException(
                status_code=400,
                detail=f"Cookies file not found on proxy host: {cookies_path}",
            )
        if not os.access(cookies_path, os.R_OK):
            raise HTTPException(
                status_code=400,
                detail=f"Cookies file is not readable on proxy host: {cookies_path}",
            )

    cmd = ["yt-dlp", "--dump-json", "--no-download", "--no-warnings"]

    if request.flat_playlist:
        cmd.append("--flat-playlist")

    if request.format:
        cmd.extend(["--format", request.format])

    if cookies_path:
        cmd.extend(["--cookies", cookies_path])

    cmd.append(request.url)

    try:
        # Videos sites publish, so never one on the local network
        proc = await start_tool(
            cmd,
            [],
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60.0)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="yt-dlp timed out")
        finally:
            # Covers the timeout and request cancellation alike: never leave the
            # child running after this handler stops waiting on it.
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await asyncio.shield(proc.wait())

        stdout_text = stdout.decode("utf-8", errors="replace").strip()
        stderr_text = stderr.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0 or not stdout_text:
            raise HTTPException(
                status_code=422,
                detail=f"yt-dlp exited with code {proc.returncode}: {stderr_text[:500]}",
            )

        if request.flat_playlist:
            entries = []
            for line in stdout_text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            return {"entries": entries}

        try:
            return json.loads(stdout_text)
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=422,
                detail="Failed to parse yt-dlp output as JSON",
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"yt-dlp metadata error for {request.url!r}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/health", dependencies=[Depends(verify_token)])
async def health_check():
    """Health check endpoint with detailed status"""
    try:
        stats = stream_manager.get_stats()
        proxy_stats = stats["proxy_stats"]
        # Note: PUBLIC_URL is now deprecated in favor of relative URLs.
        # The proxy returns null if not configured (which is now the norm).

        # Get the host accessing this endpoint from request headers and use as the public URL

        return {
            "status": "healthy",
            "root_path": getattr(settings, "ROOT_PATH", "/m3u-proxy"),
            "version": VERSION,
            "uptime_seconds": proxy_stats["uptime_seconds"],
            "active_streams": proxy_stats["active_streams"],
            "active_clients": proxy_stats["active_clients"],
            "total_bytes_served": proxy_stats["total_bytes_served"],
            "stats": proxy_stats,
        }
    except Exception:
        # Log the full traceback server-side; never echo exception text to the
        # caller (CodeQL py/stack-trace-exposure).
        logger.exception("Error in health check")
        return JSONResponse(
            status_code=500,
            content={"status": "error", "error": "Health check failed"},
        )


@app.get("/health/live")
async def liveness_check():
    """Unauthenticated liveness probe for container healthchecks.

    Reports only that the process is serving requests; detailed status stays
    behind /health so it never needs a token in the probe command.
    """
    return {"status": "ok"}


class TestConnectionRequest(BaseModel):
    """Request model for testing connectivity to an external URL"""

    url: str


@app.post("/test-connection", dependencies=[Depends(verify_token)])
async def test_url_connectivity(request: TestConnectionRequest):
    """
    Test connectivity to an external URL by calling it from the proxy to verify connectivity.
    This is used to verify the proxy can reach external services for failover resolution.
    """
    import httpx

    # Ensure URL doesn't have trailing slash
    test_url = request.url.rstrip("/")

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(test_url)

            if response.status_code == 200:
                return {
                    "success": True,
                    "message": f"Successfully connected to {test_url}",
                    "status_code": response.status_code,
                    "url_tested": test_url,
                }
            else:
                return {
                    "success": False,
                    "message": "URL returned non-200 status code",
                    "status_code": response.status_code,
                    "url_tested": test_url,
                }
    except httpx.ConnectError as e:
        logger.warning(f"Connection error testing URL {test_url}: {e}")
        return {
            "success": False,
            "message": f"Connection failed: Unable to connect to {request.url}",
            "error": str(e),
            "url_tested": test_url,
        }
    except httpx.TimeoutException as e:
        logger.warning(f"Timeout testing URL {test_url}: {e}")
        return {
            "success": False,
            "message": "Connection timed out after 10 seconds",
            "error": str(e),
            "url_tested": test_url,
        }
    except Exception as e:
        logger.error(f"Error testing URL {test_url}: {e}")
        return {
            "success": False,
            "message": "An unexpected error occurred while testing the connection",
            "url_tested": test_url,
        }


# Webhook Management Endpoints


@app.post("/webhooks", dependencies=[Depends(verify_token)])
async def add_webhook(webhook: WebhookConfig):
    """Add a new webhook configuration"""
    try:
        event_manager.add_webhook(webhook)
        return {
            "message": "Webhook added successfully",
            "webhook_url": str(webhook.url),
            "events": [event.value for event in webhook.events],
        }
    except Exception as e:
        logger.error(f"Error adding webhook: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/webhooks", dependencies=[Depends(verify_token)])
async def list_webhooks():
    """List all configured webhooks"""
    try:
        webhooks = [
            {
                "url": str(wh.url),
                "events": [event.value for event in wh.events],
                "timeout": wh.timeout,
                "retry_attempts": wh.retry_attempts,
            }
            for wh in event_manager.webhooks
        ]
        return {"webhooks": webhooks}
    except Exception as e:
        logger.error(f"Error listing webhooks: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/webhooks", dependencies=[Depends(verify_token)])
async def remove_webhook(
    webhook_url: str = Query(..., description="Webhook URL to remove"),
):
    """Remove a webhook configuration"""
    try:
        removed = event_manager.remove_webhook(webhook_url)
        if removed:
            return {"message": f"Webhook {webhook_url} removed successfully"}
        else:
            raise HTTPException(status_code=404, detail="Webhook not found")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing webhook: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/webhooks/test", dependencies=[Depends(verify_token)])
async def test_webhook(
    webhook_url: str = Query(..., description="Webhook URL to test"),
):
    """Send a test event to a webhook"""
    try:
        # Create test event
        test_event = StreamEvent(
            event_type=EventType.STREAM_STARTED,
            stream_id="test_stream_123",
            data={
                "test": True,
                "message": "This is a test webhook event",
                "primary_url": "http://example.com/test.m3u8",
            },
        )

        # Find webhook and send test
        webhook = next(
            (w for w in event_manager.webhooks if str(w.url) == webhook_url), None
        )
        if webhook is None:
            raise HTTPException(status_code=404, detail="Webhook not found")

        if not await event_manager._send_webhook(webhook, test_event):
            raise HTTPException(
                status_code=502,
                detail=f"Test event delivery failed after {webhook.retry_attempts + 1} attempt(s)",
            )

        return {
            "message": f"Test event sent to {webhook_url}",
            "event_id": test_event.event_id,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error testing webhook: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# Network Broadcast Endpoints
# ============================================================================


class BroadcastStartRequest(BaseModel):
    """Request model for starting a network broadcast."""

    stream_url: str
    seek_seconds: int = 0
    duration_seconds: int = 0  # 0 = unlimited
    segment_start_number: int = 0
    add_discontinuity: bool = False
    segment_duration: int = 6
    hls_list_size: int = 20
    transcode: bool = False
    video_bitrate: Optional[str] = None
    audio_bitrate: int = 192
    video_resolution: Optional[str] = None
    # Deinterlace (yadif) before encoding. Only applies when transcode=True;
    # needed for interlaced MPEG-2 sources such as ATSC OTA / HDHomeRun.
    deinterlace: bool = False
    # Optional codec/preset/hwaccel to pass to the broadcast process
    video_codec: Optional[str] = None
    audio_codec: Optional[str] = None
    preset: Optional[str] = None
    hwaccel: Optional[str] = None
    callback_url: Optional[str] = None
    headers: Optional[Dict[str, str]] = None
    # DVR mode: preserve all HLS segments for post-processing concat
    dvr_mode: bool = False
    metadata: Optional[dict] = None
    # Preferred audio language (ISO 639 code, e.g. "eng", "jpn") for FFmpeg
    # to select via -map 0:a:m:language:XX?. When None, defaults to first audio.
    preferred_audio_language: Optional[str] = None
    # Whether the proxy should detect and expose embedded subtitle tracks.
    # When True, FFmpeg maps 0:s? so subtitle streams reach the HLS output.
    subtitles_enabled: bool = False
    # External subtitle URL (e.g. Emby /Subtitles/{i}/{ticks}/Stream.{fmt}).
    # When present, the proxy adds it as a second FFmpeg input and maps it
    # into the HLS output. Takes precedence over the embedded 0:s? map.
    subtitle_url: Optional[str] = None
    # Language tag for the external subtitle (informational; passed to FFmpeg
    # as metadata so the HLS variant carries it).
    subtitle_language: Optional[str] = None
    # Seek offset the proxy must apply to the external subtitle input.
    # 0 = already rebased server-side (Emby's startPositionTicks path segment);
    # positive = full-file subtitle that the proxy must -ss locally to align
    # with the video's timeline.
    subtitle_seek_seconds: float = 0.0
    # Origins (scheme, host and port) this broadcast may reach on private addresses, all
    # others being refused, redirects and playlists included. None = no restriction.
    private_origins: Optional[List[str]] = None

    @field_validator("stream_url")
    @classmethod
    def validate_stream_url(cls, v):
        return validate_url(v)

    @field_validator("callback_url")
    @classmethod
    def validate_callback_url(cls, v):
        if v is not None:
            return validate_url(v)
        return v

    @field_validator("subtitle_url")
    @classmethod
    def validate_subtitle_url(cls, v):
        if v is not None:
            return validate_url(v)
        return v

    @field_validator("headers")
    @classmethod
    def validate_headers(cls, v):
        """Ensure headers is a dictionary of string keys and values; trim whitespace."""
        if v is None:
            return v
        if not isinstance(v, dict):
            raise ValueError("headers must be an object/dict of header name -> value")
        cleaned = {}
        for k, val in v.items():
            if not isinstance(k, str):
                raise ValueError("header names must be strings")
            if not isinstance(val, (str, int, float, bool)):
                raise ValueError(
                    "header values must be strings or convertible to strings"
                )
            cleaned[str(k).strip()] = str(val).strip()
        return cleaned


class BroadcastStatusResponse(BaseModel):
    """Response model for broadcast status."""

    network_id: str
    status: str
    current_segment_number: int
    started_at: Optional[str]
    stream_url: str
    hls_dir: Optional[str] = None
    ffmpeg_pid: Optional[int] = None
    error_message: Optional[str] = None
    bytes_written: int = 0


@app.post("/broadcast/{network_id}/start", dependencies=[Depends(verify_token)])
async def start_broadcast(
    network_id: str, request: BroadcastStartRequest
) -> BroadcastStatusResponse:
    """
    Start or transition a network broadcast.

    If a broadcast is already running for this network, it will be stopped
    gracefully and the new broadcast will continue with proper segment numbering.

    The FFmpeg process will run with a duration limit (-t flag) to stop at
    the programme boundary. When FFmpeg exits, a webhook callback is sent
    to the callback_url if provided.
    """
    try:
        config = BroadcastConfig(
            network_id=network_id,
            stream_url=request.stream_url,
            seek_seconds=request.seek_seconds,
            duration_seconds=request.duration_seconds,
            segment_start_number=request.segment_start_number,
            add_discontinuity=request.add_discontinuity,
            segment_duration=request.segment_duration,
            hls_list_size=request.hls_list_size,
            transcode=request.transcode,
            video_bitrate=request.video_bitrate,
            audio_bitrate=request.audio_bitrate,
            video_resolution=request.video_resolution,
            deinterlace=request.deinterlace,
            video_codec=request.video_codec,
            audio_codec=request.audio_codec,
            preset=request.preset,
            hwaccel=request.hwaccel,
            callback_url=request.callback_url,
            headers=request.headers,
            dvr_mode=request.dvr_mode,
            metadata=request.metadata,
            preferred_audio_language=request.preferred_audio_language,
            subtitles_enabled=request.subtitles_enabled,
            subtitle_url=request.subtitle_url,
            subtitle_language=request.subtitle_language,
            subtitle_seek_seconds=request.subtitle_seek_seconds,
            private_origins=request.private_origins,
        )
        status = await broadcast_manager.start_broadcast(config)
        return BroadcastStatusResponse(
            network_id=status.network_id,
            status=status.status,
            current_segment_number=status.current_segment_number,
            started_at=status.started_at,
            stream_url=status.stream_url,
            ffmpeg_pid=status.ffmpeg_pid,
            error_message=status.error_message,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        logger.error(f"Error starting broadcast {network_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/broadcast/{network_id}/stop", dependencies=[Depends(verify_token)])
async def stop_broadcast(network_id: str) -> dict:
    """
    Stop a network broadcast.

    Gracefully terminates the FFmpeg process and returns the final segment number
    for use in subsequent broadcasts.
    """
    try:
        status = await broadcast_manager.stop_broadcast(network_id)
        if status is None:
            raise HTTPException(status_code=404, detail="Broadcast not found")
        return {
            "message": "Broadcast stopped",
            "network_id": network_id,
            "final_segment_number": status.current_segment_number,
            "status": status.status,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error stopping broadcast {network_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/broadcast/{network_id}/live.m3u8")
async def get_broadcast_playlist(network_id: str) -> Response:
    """
    Serve the HLS playlist for a network broadcast.

    Returns the live.m3u8 playlist file with appropriate headers for
    HLS streaming compatibility.
    """
    content = await broadcast_manager.read_playlist(network_id)
    if content is None:
        raise HTTPException(status_code=404, detail="Playlist not available")
    return Response(
        content=content,
        media_type="application/vnd.apple.mpegurl",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
            "Access-Control-Allow-Origin": "*",
        },
    )


@app.get("/broadcast/{network_id}/segment/{filename}")
async def get_broadcast_segment(network_id: str, filename: str) -> FileResponse:
    """
    Serve a segment or sub-playlist file for a network broadcast.

    .ts/.vtt segments are immutable once written, so they're cached aggressively.
    .m3u8 sub-playlists (the video/subtitle variants the editor's hls-variant route
    fetches through this same endpoint) are live — FFmpeg keeps rewriting them as
    new segments land — so they must never be cached, same as the top-level
    live.m3u8 endpoint; caching them would freeze a player on a stale segment list.
    """
    segment_path = broadcast_manager.get_segment_path(network_id, filename)
    if segment_path is None or not os.path.exists(segment_path):
        raise HTTPException(status_code=404, detail="Segment not found")

    if filename.endswith(".m3u8"):
        media_type = "application/vnd.apple.mpegurl"
        cache_control = "no-cache, no-store, must-revalidate"
    elif filename.endswith(".vtt"):
        media_type = "text/vtt"
        cache_control = "max-age=86400"
    else:
        media_type = "video/MP2T"
        cache_control = "max-age=86400"

    return FileResponse(
        segment_path,
        media_type=media_type,
        headers={
            "Cache-Control": cache_control,
            "Access-Control-Allow-Origin": "*",
        },
    )


@app.get("/broadcast/{network_id}/status", dependencies=[Depends(verify_token)])
async def get_broadcast_status(network_id: str) -> BroadcastStatusResponse:
    """
    Get current broadcast status for a network.

    Returns information about the running FFmpeg process including
    PID, current segment number, and any error messages.
    """
    status = broadcast_manager.get_status(network_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    return BroadcastStatusResponse(
        network_id=status.network_id,
        status=status.status,
        current_segment_number=status.current_segment_number,
        started_at=status.started_at,
        stream_url=status.stream_url,
        hls_dir=status.hls_dir,
        ffmpeg_pid=status.ffmpeg_pid,
        error_message=status.error_message,
    )


@app.get("/broadcast", dependencies=[Depends(verify_token)])
async def list_broadcasts() -> dict:
    """
    List all active broadcasts with their current status.
    """
    statuses = broadcast_manager.get_all_statuses()
    return {
        "broadcasts": [
            {
                "network_id": status.network_id,
                "status": status.status,
                "current_segment_number": status.current_segment_number,
                "started_at": status.started_at,
                "stream_url": status.stream_url,
                "ffmpeg_pid": status.ffmpeg_pid,
                "metadata": status.metadata or {},
                "bytes_written": status.bytes_written,
            }
            for status in statuses.values()
        ],
        "count": len(statuses),
    }


@app.delete("/broadcast/{network_id}", dependencies=[Depends(verify_token)])
async def cleanup_broadcast(network_id: str) -> dict:
    """
    Stop broadcast and clean up all files for a network.

    This removes the broadcast directory and all segment files.
    Use this when a network is deleted or when you want a fresh start.
    """
    try:
        success = await broadcast_manager.cleanup_broadcast(network_id)
        if success:
            return {"message": f"Broadcast {network_id} cleaned up successfully"}
        else:
            raise HTTPException(status_code=500, detail="Failed to clean up broadcast")
    except Exception as e:
        logger.error(f"Error cleaning up broadcast {network_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Event Handler Examples
# Custom event handlers are now set up in the lifespan context manager above
