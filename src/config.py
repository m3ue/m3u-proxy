from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional

# Application version
VERSION = "0.6.0"


class Settings(BaseSettings):
    """
    Application configuration loaded from environment variables.
    Utilizes pydantic-settings for robust validation and type-casting.
    """

    # Server Configuration
    HOST: str = "0.0.0.0"
    PORT: int = 8085
    # DEPRECATED: PUBLIC_URL is no longer required. The proxy now uses relative URLs which
    # work automatically with any reverse proxy setup.
    # PUBLIC_URL: Optional[str] = None
    LOG_LEVEL: str = "error"
    LOG_ANONYMIZE: bool = True
    APP_DEBUG: bool = False
    RELOAD: bool = False
    DOCS_URL: str = "/docs"
    REDOC_URL: str = "/redoc"
    OPENAPI_URL: str = "/openapi.json"

    # Route Configuration
    ROOT_PATH: str = "/m3u-proxy"  # Default base path for integration with m3u-editor
    CLIENT_TIMEOUT: int = 10
    STREAM_TIMEOUT: int = 15
    SHARED_STREAM_TIMEOUT: int = 30
    CLEANUP_INTERVAL: int = 30
    # Grace period (seconds) to wait before cleaning up a shared FFmpeg process after
    # the last client disconnects. This helps avoid churn for brief reconnects.
    SHARED_STREAM_GRACE: int = 3
    STREAM_SHARING_STRATEGY: str = "url_profile"  # url_profile, url_only, disabled

    # Default stream properties (can be overridden per stream)
    DEFAULT_USER_AGENT: str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
    DEFAULT_CONNECTION_TIMEOUT: float = 10.0
    DEFAULT_READ_TIMEOUT: float = 30.0
    DEFAULT_MAX_RETRIES: int = 3
    DEFAULT_BACKOFF_FACTOR: float = 1.5
    DEFAULT_HEALTH_CHECK_INTERVAL: float = 300.0

    # HTTP Client Timeout Configuration for Streaming
    # VOD (Video On Demand) timeout - allows clients to pause content for extended periods
    # 5 minutes - allows upstream CDN stalls/re-buffering
    VOD_READ_TIMEOUT: float = 3600.0
    # Write timeout for requests to the VOD provider. It doesn't cover a paused
    # player: see VOD_PAUSE_GRACE_SECONDS.
    VOD_WRITE_TIMEOUT: float = 3600.0
    # Live TV timeout - emphasizes keeping connection alive during client buffering
    # 30 minutes - safety net while supporting client backpressure
    LIVE_TV_WRITE_TIMEOUT: float = 1800.0

    # Connection Idle Monitoring - detect and alert on long-held connections that may be resource leaks
    # Alert threshold for connections held idle (warning log when exceeded)
    # 10 minutes - emit WARNING when connection idle exceeds this
    CONNECTION_IDLE_ALERT_THRESHOLD: int = 600
    # Alert threshold for very long-held connections (error log)
    # 30 minutes - emit ERROR when connection idle exceeds this
    CONNECTION_IDLE_ERROR_THRESHOLD: int = 1800
    # Enable connection idle monitoring (can be disabled for high-throughput scenarios)
    ENABLE_CONNECTION_IDLE_MONITORING: bool = True
    # Set to True to disable the ASGI http.disconnect monitor and rely solely
    # on the periodic cleanup / chunk-timeout paths. Useful for testing the
    # timeout-based disconnect handling without needing a reverse proxy.
    DISABLE_ASGI_DISCONNECT_MONITOR: bool = False

    # Additional configuration from .env file
    DEFAULT_RETRY_ATTEMPTS: int = 3
    DEFAULT_RETRY_DELAY: int = 5
    TEMP_DIR: str = "/tmp/m3u-proxy-streams"
    LOG_DIR: str = "logs"
    LOG_FILE: str = "m3u-proxy.log"

    # Redis Configuration for pooling and multi-worker coordination
    REDIS_HOST: str = "localhost"
    REDIS_SERVER_PORT: int = 6379
    REDIS_DB: int = 0
    REDIS_PASSWORD: Optional[str] = None
    REDIS_ENABLED: bool = False
    ENABLE_TRANSCODING_POOLING: bool = True
    # Opt in to the existing local FFmpeg manager without Redis; one process only.
    ENABLE_SINGLE_PROCESS_TRANSCODING: bool = False
    # Persistent output normalizer for direct live MPEG-TS only, off by default.
    # This trusted template is CPU-only; VAAPI/QSV templates are server-owned.
    LIVE_NORMALIZE_OUTPUT: bool = False
    LIVE_NORMALIZE_PROFILE: str = (
        "-analyzeduration 1000000 -probesize 1000000 "
        "-reconnect 1 -reconnect_at_eof 1 -reconnect_streamed 1 "
        "-reconnect_delay_max 2 -reconnect_max_retries 5 "
        "-fflags +genpts+discardcorrupt -merge_pmt_versions 1 "
        "-dts_delta_threshold 1 -i {input_url} "
        "-map 0:v:0 -map 0:a:0 "
        "-vf bwdif=mode=send_field:parity=auto:deint=interlaced "
        "-fps_mode passthrough "
        "-af aresample=async=1:first_pts=0 "
        "-c:v libx264 -preset ultrafast -crf 18 -tune zerolatency -threads 2 "
        "-g 25 -bf 0 -c:a aac -b:a 128k -f mpegts {output_args}"
    )
    MAX_CLIENTS_PER_SHARED_STREAM: int = 10
    CHANGE_BUFFER_CHUNKS: int = 100

    # Worker configuration
    WORKER_ID: Optional[str] = None
    HEARTBEAT_INTERVAL: int = 30  # seconds

    # Transcoding configuration
    # HLS garbage collection configuration
    HLS_GC_ENABLED: bool = True
    HLS_GC_INTERVAL: int = 600
    HLS_GC_AGE_THRESHOLD: int = 3600  # seconds (1 hour)
    # Optional base directory for HLS transcoding output. If unset, the
    # system temp dir (tempfile.gettempdir()) will be used. Set this to
    # a directory that all workers can access if running multiple workers.
    HLS_TEMP_DIR: Optional[str] = None
    # How long (seconds) to wait for FFmpeg to produce the initial HLS playlist
    # before considering the transcoder failed and cleaning it up.
    HLS_WAIT_TIME: int = 10

    # Network Broadcast Configuration
    # Base directory for broadcast HLS output. Each network gets a subdirectory.
    HLS_BROADCAST_DIR: str = "/tmp/m3u-proxy-broadcasts"
    # Base directory for DVR recording HLS output (separate from live broadcasts).
    # Set to a path shared with the m3u-editor container so post-processing can read segments.
    DVR_RECORDING_DIR: str = "/tmp/m3u-proxy-dvr"
    # How long (seconds) a DVR recording keeps restarting FFmpeg in place after the
    # upstream drops before giving up and reporting broadcast_failed. The window is
    # continuous: it resets as soon as a new segment lands.
    DVR_RESTART_WINDOW_SECONDS: float = 60.0
    # Seconds without a new DVR segment (while FFmpeg is still running) before the
    # capture is treated as stalled and restarted.
    DVR_STALL_TIMEOUT_SECONDS: float = 30.0
    # Enable GC for orphaned broadcast directories. Uses HLS_GC_INTERVAL and
    # HLS_GC_AGE_THRESHOLD for scan interval and age threshold respectively.
    BROADCAST_GC_ENABLED: bool = True
    # Timeout (seconds) for webhook callbacks to the broadcast creator when broadcasts end
    BROADCAST_CALLBACK_TIMEOUT: int = 3
    BROADCAST_MAX_START_RETRIES: int = 3
    BROADCAST_START_RETRY_WINDOW: float = 300.0  # seconds
    # seconds - cooldown after hitting max start retries before allowing auto-retry
    BROADCAST_START_RETRY_COOLDOWN: float = 15.0
    BROADCAST_START_FAILURE_GRACE: float = 3.0  # seconds
    # Seconds to shift an embedded subtitle's second, un-throttled input via
    # -itsoffset to keep it in sync with the primary input's dialogue. The two
    # inputs independently zero their own -ss landing point, so a real
    # connection/timing gap between them shows up as a constant subtitle
    # lead/lag. Not necessarily universal across deployments — tune per
    # environment if subtitles are consistently early/late by a fixed amount.
    BROADCAST_SUBTITLE_SYNC_OFFSET_SECONDS: float = 1.0

    # API Authentication
    API_TOKEN: Optional[str] = None

    # Strict Live TS Mode Configuration
    # Enable strict mode for live MPEG-TS streams to improve playback stability
    STRICT_LIVE_TS: bool = False
    # Pre-buffer size in bytes (256KB-512KB recommended for 0.5-1s of data)
    STRICT_LIVE_TS_PREBUFFER_SIZE: int = 262144  # 256 KB default
    # Circuit breaker timeout - if no data received for this many seconds, mark upstream as bad
    STRICT_LIVE_TS_CIRCUIT_BREAKER_TIMEOUT: int = 2
    # How long to mark a failed upstream as bad (seconds) before retrying
    STRICT_LIVE_TS_CIRCUIT_BREAKER_COOLDOWN: int = 60
    # Maximum chunk wait time in seconds for pre-buffer (to avoid infinite wait)
    STRICT_LIVE_TS_PREBUFFER_TIMEOUT: int = 10

    # Minimum chunks per upstream connection before a silent reconnect is attempted.
    # Prevents infinite reconnect loops when a stream ends naturally after a few chunks.
    # At 32KB chunks and typical IPTV bitrates, a 10s+ connection delivers 300-2000 chunks.
    LIVE_SILENT_RECONNECT_MIN_CHUNKS: int = 10
    # When a live stream with failovers configured is closed cleanly by the provider
    # after a healthy run, reconnect to the same URL once before failing over: the
    # provider has usually just dropped the session, and switching feeds mid-stream
    # makes many players freeze or reconnect. If it closes again within this many
    # seconds of that retry, fail over as before. 0 (default) disables the same-URL
    # retry; m3u-editor can enable it per stream with silent_close_retry_window.
    LIVE_SILENT_CLOSE_RETRY_WINDOW_SECONDS: float = 0.0
    # Direct live only; downstream must explicitly request a new HTTP session.
    LIVE_END_SESSION_ON_RECONNECT: bool = False
    LIVE_SINGLE_RECOVERY_PER_EXIT: bool = False

    # Overlap trimming on silent reconnect (Strict Live TS Mode only).
    # Providers that close or stall periodically usually restart from their rolling
    # buffer, often 30-50 seconds behind the last byte already sent, which makes
    # players and recorders replay that section. When enabled, the tail of the
    # delivered stream is located in the new connection and everything up to it is
    # dropped, so playback resumes from the exact next byte. If no match is found,
    # data is forwarded unchanged. The new connection's PCR timestamps end the search
    # early when no match can come (already past the splice point, an unrelated
    # timeline, or catching up too slowly), so the limits below only apply while the
    # provider is still sending its replayed buffer.
    STRICT_LIVE_TS_OVERLAP_TRIM: bool = True
    # Bytes of the delivered tail used as the match signature
    STRICT_LIVE_TS_OVERLAP_SIGNATURE_SIZE: int = 16384  # 16 KB
    # Maximum bytes to hold from the new connection while searching for the overlap.
    # Must cover the provider's whole rewind: 50s at 10 Mbps is about 62 MB.
    STRICT_LIVE_TS_OVERLAP_MAX_SEARCH_SIZE: int = 67108864  # 64 MB
    # Maximum seconds (after the first byte of the new connection) to hold data while searching.
    # Whichever limit is hit first ends the search, so raise this together with MAX_SEARCH_SIZE.
    STRICT_LIVE_TS_OVERLAP_MAX_WAIT: float = 10.0
    # Also trim the overlap after a failover (Strict Live TS Mode, with
    # STRICT_LIVE_TS_OVERLAP_TRIM on). Meant for failover between accounts of the
    # same provider, such as a Provider Pool, which usually serve byte-identical
    # MPEG-TS: the replacement connection often starts a few seconds behind what the
    # client already has. Uses the signature and search limits above. On a match the
    # client continues from the exact next byte with no discontinuity marker; on no
    # match the held data is forwarded with the usual discontinuity handling. The
    # replacement is held while searching, up to the limits above, so a long search
    # can drain the player's buffer. Off by default.
    STRICT_LIVE_TS_FAILOVER_OVERLAP_TRIM: bool = False

    # Bitrate Quality Monitoring - detect slow/degraded streams and trigger failover
    # Enable bitrate monitoring for automatic failover on degraded streams
    ENABLE_BITRATE_MONITORING: bool = False
    # Minimum expected bitrate in bytes per second (default: 500 Kbps = 62500 bytes/sec)
    # Streams consistently below this threshold will trigger failover
    MIN_BITRATE_THRESHOLD: int = 62500
    # How often to check bitrate (in seconds) - measurement window
    BITRATE_CHECK_INTERVAL: float = 5.0
    # Number of consecutive low-bitrate checks before triggering failover
    # This prevents failover on brief network hiccups
    BITRATE_FAILOVER_THRESHOLD: int = 3
    # Grace period (seconds) at stream start before bitrate monitoring kicks in
    # Allows for initial buffering/connection establishment
    BITRATE_MONITORING_GRACE_PERIOD: float = 10.0

    # Per-chunk read timeout (seconds) to detect silent upstream stalls
    # When the upstream keeps the TCP connection open but stops sending data,
    # using a short per-chunk timeout allows the proxy to detect the stall
    # and trigger existing failover/reconnect logic instead of hanging.
    LIVE_CHUNK_TIMEOUT_SECONDS: float = 15.0
    # Probe the resolver during a stalled primary read on normalized VAAPI live TS.
    LIVE_PRIMARY_STALL_PROBE: bool = False

    # Per-chunk read timeout (seconds) for VOD/direct-play streams specifically.
    # Kept shorter than LIVE_CHUNK_TIMEOUT_SECONDS because VOD upstream stalls
    # (e.g. a media server re-seeking after a Range request) should trigger the
    # byte-resume reconnect quickly — most players give up on a silent
    # connection well before the live-tuned 15s grace period elapses.
    VOD_CHUNK_TIMEOUT_SECONDS: float = 5.0

    # How long (seconds) idle cleanup keeps a direct VOD player that has stopped
    # reading, because it's paused or its buffer is full. A disconnect still
    # releases it right away. 0 disables this.
    VOD_PAUSE_GRACE_SECONDS: float = 0.0

    # How long (seconds) a subscriber promoted to primary waits for the departing
    # primary to hand off its upstream connection before opening a new one. A new
    # connection makes most providers replay their buffer (viewers see the last
    # 10-20s again) and uses an extra provider connection slot.
    PRIMARY_HANDOFF_WAIT_SECONDS: float = 2.0
    # How long (seconds) the primary reader of a shared direct stream may leave a chunk
    # unread before the proxy keeps reading upstream without it, so a paused viewer
    # doesn't stall the others (including DVR recordings). 0 disables this.
    PRIMARY_STALL_SECONDS: float = 2.0

    # Maximum failover attempts before giving up on a stream.
    # Set to 0 to try all configured failover URLs (no limit).
    # Default: 0 (try every failover URL before giving up)
    MAX_FAILOVER_ATTEMPTS: int = 0

    # Stream Retry Configuration (similar to iptv-proxy)
    # These settings control retry behavior for temporary connection issues before
    # attempting failover or giving up entirely. Retries help handle brief network
    # hiccups or temporary upstream issues without immediately failing the stream.
    # Number of retry attempts for the same URL before trying failover
    STREAM_RETRY_ATTEMPTS: int = 3
    # Delay (in seconds) between retry attempts
    STREAM_RETRY_DELAY: float = 1.0
    # Total timeout (in seconds) across all retry attempts before giving up
    # Set to 0 to disable total timeout constraint
    STREAM_TOTAL_TIMEOUT: float = 30.0
    # Whether to use exponential backoff for retry delays (multiplies delay by 1.5 each retry)
    STREAM_RETRY_EXPONENTIAL_BACKOFF: bool = False

    # Silence Detection - detect silent audio streams and trigger failover
    # Enable silence detection for automatic failover on silent streams
    ENABLE_SILENCE_DETECTION: bool = False
    # Audio level threshold in dB below which audio is considered silent
    # -50 dB is a good default; raise to -40 dB for stricter detection
    SILENCE_THRESHOLD_DB: float = -50.0
    # Minimum duration of continuous silence (seconds) within a check window
    # to count as a "silent" check. Shorter values catch brief silence.
    SILENCE_DURATION: float = 3.0
    # How often to run silence analysis (seconds) - determines the analysis window
    # Each window buffers stream data and runs ffmpeg silencedetect on it
    SILENCE_CHECK_INTERVAL: float = 10.0
    # Number of consecutive silent checks before triggering failover
    # Prevents failover on brief silent moments (e.g., between songs)
    SILENCE_FAILOVER_THRESHOLD: int = 3
    # Grace period (seconds) at stream start before silence monitoring kicks in
    # Allows for initial buffering and audio decoder startup
    SILENCE_MONITORING_GRACE_PERIOD: float = 15.0

    # Stream Resolver Configuration
    # Enable streamlink as a stream backend (requires streamlink to be installed)
    STREAMLINK_ENABLED: bool = True
    # Enable yt-dlp as a stream backend (requires yt-dlp to be installed)
    YTDLP_ENABLED: bool = True

    # Sticky Session Handler Configuration
    # Enable sticky session handling by default to lock clients to specific backend origins
    # after redirects. This prevents playback loops caused by load balancers bouncing
    # between origins with different playlist states.
    # Can be overridden per stream during creation.
    USE_STICKY_SESSION: bool = False

    # Model configuration
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        env_prefix="",  # No prefix, read directly from .env
        extra="ignore",  # Ignore extra environment variables from container
    )


# Global settings instance
settings = Settings()
