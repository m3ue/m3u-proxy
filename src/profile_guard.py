"""Checks on the arguments a stream profile hands to yt-dlp, Streamlink and FFmpeg.

Anyone the editor lets use the proxy writes these, and the tools have options that run
programs or read and write files on the proxy's host.
"""

import re
import shlex
from typing import List

# yt-dlp options a profile may use, by whether they take a value. An allowlist, as yt-dlp
# keeps gaining options that run programs or name files (--exec, --netrc-cmd, --js-runtimes).
_YTDLP_VALUES = frozenset(
    """
    --format --format-sort --merge-output-format --playlist-items --match-filters
    --age-limit --user-agent --referer --add-headers --add-header --proxy
    --geo-verification-proxy --xff --impersonate --extractor-args --extractor-retries
    --retries --fragment-retries --retry-sleep --concurrent-fragments --limit-rate
    --throttled-rate --buffer-size --http-chunk-size --socket-timeout --source-address
    --sleep-requests --sleep-interval --min-sleep-interval --max-sleep-interval
    --wait-for-video --download-sections --compat-options --username --password
    --twofactor --video-password -f -S -I -N -r -R -u -p -2
    """.split()
)
_YTDLP_FLAGS = frozenset(
    """
    --no-playlist --yes-playlist --live-from-start --no-live-from-start
    --no-wait-for-video --format-sort-force --no-format-sort-force --video-multistreams
    --no-video-multistreams --audio-multistreams --no-audio-multistreams
    --prefer-free-formats --no-prefer-free-formats --check-formats --check-all-formats
    --no-check-formats --hls-use-mpegts --no-hls-use-mpegts --hls-split-discontinuity
    --no-hls-split-discontinuity --skip-unavailable-fragments
    --abort-on-unavailable-fragments --resize-buffer --no-resize-buffer --no-part
    --no-cache-dir --no-mtime --no-cookies --no-config --ignore-config --no-exec
    --no-check-certificates --prefer-insecure --legacy-server-connect --force-ipv4
    --force-ipv6 --ignore-errors --no-abort-on-error --abort-on-error --quiet --no-quiet
    --no-warnings --verbose --no-progress --progress --newline --geo-bypass
    --no-geo-bypass -4 -6 -i -q -v
    """.split()
)
# FFmpeg fetches live HLS, but the option also takes a program's path
_YTDLP_DOWNLOADERS = re.compile(
    r"^(?:(?:dash|m3u8|http|https|rtmp)(?:,\w+)*:)?(?:native|ffmpeg)$"
)

# Streamlink options that run a program, load code, or name a file on the host. The rest
# (its own and its plugins') are left to it.
_STREAMLINK_DENIED = (
    "--player",
    "--title",
    "--output",
    "--record",
    "--record-and-pipe",
    "--config",
    "--plugin-dir",
    "--plugin-dirs",
    "--logfile",
    "--ffmpeg-ffmpeg",
    "--ffmpeg-verbose-path",
    "--webbrowser-executable",
    "--http-cookies-file",
    "--http-ssl-cert",
    "--http-ssl-cert-crt-key",
    "--url",
)
_STREAMLINK_SHORT = frozenset({"-4", "-6", "-Q", "-l"})


class UnsafeProfileError(ValueError):
    """A stream profile's arguments ask for something a profile may not do."""


def _split(arguments: str) -> List[str]:
    try:
        return shlex.split(arguments)
    except ValueError:
        return [arguments]


def resolver_arguments(resolver: str, arguments: str) -> List[str]:
    """Split a resolver profile's arguments, refusing the ones that could run a program or
    reach a file on the host.

    Raises:
        UnsafeProfileError: naming the option refused.
    """
    tokens = _split(arguments)
    return _ytdlp(tokens) if resolver == "ytdlp" else _streamlink(tokens)


def _refuse(tool: str, option: str) -> UnsafeProfileError:
    return UnsafeProfileError(
        f"{tool} option {option} isn't allowed in a stream profile"
    )


def _ytdlp(tokens: List[str]) -> List[str]:
    checked: List[str] = []
    index = 0
    if tokens and not tokens[0].startswith("-"):
        checked.append(tokens[0])
        index = 1
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token.startswith("-") or token in ("-", "--"):
            # Anything else on its own is another URL to download
            raise _refuse("yt-dlp", token)
        name, equals, value = token.partition("=")
        if token in _YTDLP_FLAGS:
            checked.append(token)
            continue
        if name not in _YTDLP_VALUES and name not in (
            "--downloader",
            "--external-downloader",
        ):
            raise _refuse("yt-dlp", name)
        if not (equals and name.startswith("--")):
            if equals or index >= len(tokens):
                raise _refuse("yt-dlp", token)
            value = tokens[index]
            index += 1
        if name.endswith("downloader") and not _YTDLP_DOWNLOADERS.match(value):
            raise _refuse("yt-dlp", f"{name} {value}")
        checked.extend([f"{name}={value}"] if name.startswith("--") else [name, value])
    return checked


def _streamlink(tokens: List[str]) -> List[str]:
    for token in tokens:
        if token.startswith("@"):
            # Reads more arguments from a file
            raise _refuse("streamlink", token)
        if not token.startswith("-") or token == "-":
            continue
        name = token.partition("=")[0]
        if not name.startswith("--"):
            if name not in _STREAMLINK_SHORT and not re.fullmatch(r"-[\d.]+", name):
                raise _refuse("streamlink", name)
            continue
        # A unique beginning of an option's name works as the option, and every --player-*
        # option belongs to the player
        if name.startswith("--player") or any(
            denied.startswith(name) for denied in _STREAMLINK_DENIED
        ):
            raise _refuse("streamlink", name)
    return tokens


# FFmpeg's options without a value. Its other options take the next argument, and an argument
# that is neither is an output.
_FFMPEG_FLAGS = frozenset(
    """
    y n re copyts start_at_zero shortest bitexact accurate_seek seek_timestamp vn an sn dn
    autorotate autoscale fix_sub_duration fix_sub_duration_heartbeat ignore_unknown
    copy_unknown recast_media stdin stats xerror hide_banner benchmark benchmark_all
    find_stream_info auto_conversion_filters display_hflip display_vflip force_fps
    copyinkf debug_ts psnr dump hex
    """.split()
)
# Options that name a file, or widen what an input may open
_FFMPEG_DENIED = frozenset(
    """
    filter_script filter_complex_script attach dump_attachment passlogfile vstats_file
    vstats report progress sdp_file protocol_whitelist format_whitelist safe
    hls_key_info_file hls_enc_key_url master_pl_name pre vpre apre spre fpre
    print_graphs print_graphs_file stats_enc_pre stats_enc_post stats_mux_pre ca_file cafile
    cert_file cert key_file key stats_file x264-stats dash_segment_filename
    allowed_extensions allowed_segment_extensions hls_subtitle_path hls_base_url
    """.split()
)
_FFMPEG_FILTERS = frozenset({"vf", "af", "filter", "filter_complex", "lavfi"})
# Text sent to the source or written to the output, never opened
_FFMPEG_TEXT = frozenset(
    {"user_agent", "headers", "referer", "cookies", "metadata", "http_proxy"}
)
# Muxers and demuxers that open files of their own
_FFMPEG_FORMATS = frozenset(
    """
    tee segment stream_segment ssegment image2 concat dash hds smoothstreaming webm_chunk
    webm_dash_manifest fifo ffmetadata
    """.split()
)
_FFMPEG_FILE_FILTERS = re.compile(
    r"(?<![a-z0-9])(?:a?movie|textfile|fontfile|subtitles|ass|lut1d|lut3d|a?sendcmd|a?zmq|"
    r"frei0r(?:_src)?|ladspa|lv2|libvmaf|whisper|signature|vidstab\w+|openclsrc|"
    r"program_opencl|psnr|xpsnr|ssim\w*|removelogo|find_rect|cover_rect|nnedi|deshake|coreimage\w*|sofalizer|arnndn|dnn_\w+|sr|derain|"
    r"\w*file(?:name)?|\w*path|result|model|input|destination)(?![a-z0-9])\s*(?:@\w+\s*)?="
)
# An encoder's own options (-x264-params and the like) that write or read a file
_FFMPEG_ENCODER_FILES = re.compile(
    r"(?:^|:)\s*(?:stats|csv|cqmfile|qpfile|zonefile|lambda-file|scaling-list|recon|"
    r"dump-yuv|dolby-vision-rpu|dhdr10-info|analysis-\w+|\w*-?file\w*)\s*="
)
_FFMPEG_PROTOCOLS = re.compile(
    r"(?<![a-z0-9])(?:file|concatf?|subfile|fd|unix|tee|crypto|cache|async|data)[:,]"
)
_FFMPEG_PATH = re.compile(r"(?:^|[^a-z0-9)\]}.])(?:/(?!dev/dri/)|\.\.?/|~)")
_SEGMENT_NAME = re.compile(r"^[\w%-]+\.(?:ts|m4s|mp4|aac|vtt)$")
_PLAYLIST_NAME = re.compile(r"^[\w-]+\.m3u8$")


def check_ffmpeg_arguments(arguments: List[str], input_url: str) -> None:
    """Hold a rendered FFmpeg profile to the stream: its one input and the pipe the proxy
    reads, and no file on the host.

    Raises:
        UnsafeProfileError: naming the argument refused.
    """
    index = 0
    while index < len(arguments):
        token = arguments[index]
        index += 1
        bare = token.strip("\"'")
        if not token.startswith("-") or token == "-":
            if bare not in ("-", "pipe:", "pipe:1") and not _PLAYLIST_NAME.match(bare):
                raise _refuse("FFmpeg", f"output {bare}")
            continue
        name = token[2:] if token.startswith("--") else token[1:]
        option = name.split(":", 1)[0].lower()
        if option in _FFMPEG_FLAGS or (
            option.startswith("no") and option[2:] in _FFMPEG_FLAGS
        ):
            continue
        # -/option reads the option's value from a file
        if option in _FFMPEG_DENIED or "/" in name or index >= len(arguments):
            raise _refuse("FFmpeg", token)
        raw = arguments[index]
        index += 1
        # What FFmpeg reads once its quotes and escapes are gone
        value = re.sub(r"[\\'\"]", "", raw).strip().lower()
        refused = _refuse("FFmpeg", f"{token} {raw}")
        if option == "i":
            if raw != input_url:
                raise refused
            continue
        if option == "f":
            if any(part in _FFMPEG_FORMATS for part in value.split(",")):
                raise refused
            continue
        if option in _FFMPEG_TEXT:
            continue
        if option in ("hls_segment_filename", "hls_fmp4_init_filename"):
            if not _SEGMENT_NAME.match(value):
                raise refused
            continue
        if option in _FFMPEG_FILTERS and _FFMPEG_FILE_FILTERS.search(value):
            raise refused
        if option.endswith(("params", "opts")) and _FFMPEG_ENCODER_FILES.search(value):
            raise refused
        if _FFMPEG_PROTOCOLS.search(value) or _FFMPEG_PATH.search(value):
            raise refused
