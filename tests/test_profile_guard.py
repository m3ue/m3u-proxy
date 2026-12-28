"""What a stream profile's arguments may ask of yt-dlp, Streamlink and FFmpeg."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import api
from config import settings
from pooled_stream_manager import SharedTranscodingProcess
from profile_guard import (
    UnsafeProfileError,
    check_ffmpeg_arguments,
    resolver_arguments,
)
from transcoding import get_profile_manager

URL = "http://provider.example/live/u/p/123.ts"


@pytest.mark.parametrize(
    "resolver,arguments,expected",
    [
        ("streamlink", "best --hls-live-edge 3", ["best", "--hls-live-edge", "3"]),
        (
            "streamlink",
            "720p,best --twitch-disable-ads --http-header 'X-A=b c'",
            ["720p,best", "--twitch-disable-ads", "--http-header", "X-A=b c"],
        ),
        (
            "ytdlp",
            "bestvideo+bestaudio/best --no-playlist",
            ["bestvideo+bestaudio/best", "--no-playlist"],
        ),
        (
            "ytdlp",
            "-f best --extractor-args youtube:player_client=web --downloader ffmpeg",
            [
                "-f",
                "best",
                "--extractor-args=youtube:player_client=web",
                "--downloader=ffmpeg",
            ],
        ),
    ],
)
def test_ordinary_resolver_arguments_pass(resolver, arguments, expected):
    assert resolver_arguments(resolver, arguments) == expected


@pytest.mark.parametrize(
    "arguments",
    [
        "best --exec 'touch /tmp/x'",
        "best --exec='touch /tmp/x'",
        "best --exe 'touch /tmp/x'",
        "best --netrc-cmd 'touch /tmp/x'",
        "best --config-locations /tmp/x",
        "best --plugin-dirs /tmp/x",
        "best --downloader /tmp/x",
        "best --downloader m3u8:/tmp/ffmpeg",
        "best --ffmpeg-location /tmp",
        "best --postprocessor-args 'ffmpeg:-f tee'",
        "best --js-runtimes node:/tmp/x",
        "best --cookies /etc/passwd",
        "best -a /etc/passwd",
        "best -o /tmp/x",
        "best -P /tmp",
        "best -fbest",
        "best --load-info-json /tmp/x",
        "best --enable-file-urls file:///etc/passwd",
        "best http://other.example/video",
        "best -- --exec",
        "best --proxy",
    ],
)
def test_ytdlp_refuses_commands_and_files(arguments):
    with pytest.raises(UnsafeProfileError):
        resolver_arguments("ytdlp", arguments)


@pytest.mark.parametrize(
    "arguments",
    [
        "best --player /tmp/x",
        "best --player=/tmp/x",
        "best --playe /tmp/x",
        "best --player-args x",
        "best -p /tmp/x",
        "best -p/tmp/x",
        "best -o /tmp/x",
        "best --output=/tmp/x",
        "best --outp /tmp/x",
        "best --record /tmp/x",
        "best -r /tmp/x",
        "best --config /tmp/x",
        "best --plugin-dir /tmp/x",
        "best --ffmpeg-ffmpeg /tmp/x",
        "best --webbrowser-exec /tmp/x",
        "best --logfile /tmp/x",
        "best @/etc/passwd",
    ],
)
def test_streamlink_refuses_commands_and_files(arguments):
    with pytest.raises(UnsafeProfileError):
        resolver_arguments("streamlink", arguments)


def render(template, url=URL):
    profile = get_profile_manager().create_profile_from_template("custom", template)
    return profile.render(
        {"input_url": url, "output_args": "pipe:1", "format": "mpegts"}
    )


@pytest.mark.parametrize(
    "template",
    [
        "-fflags +genpts -i {input_url} -c:v libx264 -preset faster -b:v {bitrate|2000k} -c:a aac -f mpegts {output_args|pipe:1}",
        "-fflags +genpts -i {input_url} -c:v libx264 -hls_time 2 -hls_list_size 30 -hls_flags program_date_time -hls_segment_type fmp4 -hls_segment_filename segment_%03d.ts -f hls index.m3u8",
        "-i {input_url} -vf yadif=1:-1:0 -fps_mode vfr -profile:v high -level 41 -ac 2 -f mpegts {output_args}",
        "-vaapi_device /dev/dri/renderD128 -hwaccel vaapi -hwaccel_output_format vaapi -i {input_url} -vf scale_vaapi=w=1280:h=720:format=nv12 -c:v h264_vaapi -f mpegts pipe:1",
        "-init_hw_device qsv=hw:/dev/dri/renderD128 -i {input_url} -c:v h264_qsv -f mpegts pipe:1",
        "-y -nostdin -re -reconnect 1 -i {input_url} -map 0:v:0 -map 0:a:0? -vf bwdif=mode=send_field:parity=auto,scale=iw/2:-2 -af aresample=async=1:first_pts=0 -f mpegts -",
        "-i {input_url} -filter_complex [0:v]split=2[a][b];[b]scale=iw/4:-1[c];[a][c]overlay=(W-w)/2:10[v] -map [v] -x264-params keyint=50:scenecut=0 -metadata title=a/b -f mpegts pipe:1",
        "-user_agent VLC/3.0 -i {input_url} -vn -c:a copy -f {format} {output_args}",
    ],
)
def test_ordinary_ffmpeg_templates_pass(template):
    check_ffmpeg_arguments(render(template), URL)


def test_the_built_in_profiles_pass():
    for profile in get_profile_manager().profiles.values():
        arguments = profile.render(
            {"input_url": URL, "output_args": "pipe:1", "format": "mpegts"}
        )
        check_ffmpeg_arguments(arguments, URL)


@pytest.mark.parametrize(
    "extra",
    [
        "-i /etc/passwd",
        "-i concat:/etc/passwd",
        "/app/out.ts",
        "file:out.ts",
        "http://other.example/upload",
        "-force_fps out.ts",
        "-f tee [f=mpegts]/app/out.ts",
        "-f segment out%d.ts",
        "-f image2 out%d.png",
        "-vf movie=/etc/passwd",
        "-vf movie=secret.ts",
        "-vf movie@a=secret.ts",
        "-vf drawtext=textfile=/etc/passwd",
        "-vf drawtext=textfile=secret.txt",
        "-vf drawtext=/text=secret.txt",
        "-vf drawtext=te\\xtfile=secret.txt",
        "-vf subtitles=secret.srt",
        "-vf psnr=f=out.log",
        "-vf metadata=print:file=out.log",
        "-filter_complex amovie=/etc/passwd[a]",
        "-filter_complex_script graph.txt",
        "-filter_script:v graph.txt",
        "-/vf graph.txt",
        "-attach /etc/passwd",
        "-dump_attachment:t:0 out.bin",
        "-progress /app/out.log",
        "-passlogfile out",
        "-stats_enc_pre out.log",
        "-vstats_file out.log",
        "-report",
        "-fpre preset.txt",
        "-protocol_whitelist file,http",
        "-hls_segment_filename /app/seg%d.ts",
        "-hls_segment_filename ../seg%d.ts",
        "-hls_key_info_file key.txt",
        "-x264-params stats=out.log",
        "-x265-params crf=20:csv=out.csv",
        "-some_new_option /etc/passwd",
        "-some_new_option file:secret.ts",
        "-init_hw_device vaapi=va:/dev/dri/../../etc/passwd",
        "-c:v",
    ],
)
def test_ffmpeg_refuses_files(extra):
    with pytest.raises(UnsafeProfileError):
        check_ffmpeg_arguments(render("-i {input_url} -f mpegts pipe:1 " + extra), URL)


@pytest.fixture
def client():
    with (
        patch.object(settings, "API_TOKEN", None),
        patch.object(
            api.stream_manager, "get_or_create_stream", AsyncMock(return_value="id")
        ) as create,
    ):
        test_client = TestClient(api.app)
        test_client.create = create
        yield test_client


def transcode(client, **fields):
    return client.post("/transcode", json={"url": URL, **fields})


def test_transcode_refuses_an_unsafe_resolver_profile(client):
    response = transcode(
        client, resolver="ytdlp", resolver_args="best --exec 'touch /tmp/x'"
    )
    assert response.status_code == 400
    assert "--exec" in response.json()["detail"]
    client.create.assert_not_called()


def test_transcode_checks_ffmpeg_only_for_a_restricted_profile(client):
    template = "-i {input_url} -vf movie=/data/logo.png -f mpegts {output_args}"
    assert transcode(client, profile=template, restrict_profile=True).status_code == 400
    client.create.assert_not_called()
    assert transcode(client, profile=template).status_code == 200


def test_transcode_checks_the_variables_too(client):
    response = transcode(
        client,
        profile="-i {input_url} -f mpegts {output_args}",
        profile_variables={"output_args": "/app/out.ts"},
        restrict_profile=True,
    )
    assert response.status_code == 400


def test_a_url_cant_add_ffmpeg_options(client):
    response = transcode(
        client,
        url="http://provider.example/a -f tee '/app/out.ts",
        profile="-i {input_url} -f mpegts {output_args}",
    )
    assert response.status_code == 200
    arguments = next(
        value
        for value in client.create.call_args.kwargs.values()
        if isinstance(value, list) and "-i" in value
    )
    assert arguments == [
        "-i",
        "http://provider.example/a%20-f%20tee%20%27/app/out.ts",
        "-f",
        "mpegts",
        "pipe:1",
    ]


@pytest.mark.asyncio
async def test_the_process_refuses_unsafe_arguments_itself():
    process = SharedTranscodingProcess(
        "id",
        URL,
        "resolver",
        [],
        resolver_type="ytdlp",
        resolver_args="best --exec x",
    )
    with patch("asyncio.create_subprocess_exec", AsyncMock()) as start:
        assert await process.start_process() is False
    start.assert_not_called()
