"""Validation and stream planning with deterministic provider records."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from cvd.download_cli import Console
from cvd.media import engine, ffmpeg
from cvd.media.models import DownloadError, Media, Quality, Reason, Request, Size
from cvd.media.selection import audio_plan, estimate, normalize, qualities, validate, video_plan
from cvd.settings import Language


@pytest.mark.parametrize(
    "url",
    [
        "https://youtube.com/watch?v=BaW_jenozKc&list=PLabc&t=4s",
        "https://m.youtube.com/watch?list=X&v=BaW_jenozKc",
        "https://www.youtube.com/shorts/BaW_jenozKc?feature=share",
        "http://youtu.be/BaW_jenozKc?t=1",
        "https://пример.рф/файл?signature=ab%2B%2F&x=3",
        "http://127.0.0.1:8000/a%20b.mp4",
        "https://example.net/path?redirect=https://cdn.example.net/file",
    ],
)
def test_one_url_kept_intact(url: str) -> None:
    request = Request(url, quality="1080p")
    assert validate(request) == "1080" and request.url == url and url not in repr(request)


@pytest.mark.parametrize(
    "url",
    [
        "",
        " ",
        "http://",
        "example.org",
        "https://bad host/path",
        "file:///D:/clip",
        "ftp://example.org",
        "--exec=calc",
        "https://a.org --exec run",
        "https://user:pw@host/",
        "https://a.org https://b.org",
        "https://a.org/,http://b.org",
        "http://localhost:70000",
        "https://[::1",
        "https://x/\x00",
        "https://a\\b",
        "https://site/%yz",
    ],
)
def test_invalid_urls(url: str) -> None:
    with pytest.raises(DownloadError) as err:
        validate(Request(url))
    assert err.value.reason is Reason.URL


@pytest.mark.parametrize(
    "path", ["playlist?list=PLab", "channel/abc", "@creator/videos", "user/test", "watch?list=123"]
)
def test_playlist_rejected_before_fetch(path: str) -> None:
    with pytest.raises(DownloadError) as err:
        validate(Request("https://www.youtube.com/" + path))
    assert err.value.reason is Reason.PLAYLIST


@pytest.mark.parametrize(
    ("meta", "reason"),
    [
        ({"_type": "playlist", "entries": []}, Reason.PLAYLIST),
        ({"_type": "multi_video"}, Reason.PLAYLIST),
        ({"is_live": True}, Reason.LIVE),
        ({"live_status": "is_upcoming"}, Reason.LIVE),
        ({"availability": "private"}, Reason.LOGIN),
        ({"formats": [{"has_drm": True}]}, Reason.RESTRICTED),
        ({"formats": []}, Reason.UNAVAILABLE),
    ],
)
def test_media_rejections(meta: dict[str, Any], reason: Reason) -> None:
    with pytest.raises(DownloadError) as err:
        normalize(meta)
    assert err.value.reason == reason


def sample() -> Media:
    raw = {
        "id": "demo",
        "title": "[b] Материал 東京\x1b",
        "uploader": "Автор",
        "duration": 10,
        "extractor_key": "Test",
        "live_status": "was_live",
        "formats": [
            {
                "format_id": "portrait",
                "vcodec": "avc1.4d",
                "acodec": "none",
                "width": 1080,
                "height": 1920,
                "fps": 30,
                "filesize": 400,
            },
            {
                "format_id": "fast",
                "vcodec": "avc1",
                "acodec": "none",
                "width": 1920,
                "height": 1080,
                "fps": 60,
                "filesize": 800,
            },
            {
                "format_id": "fast-av1",
                "vcodec": "av01",
                "acodec": "none",
                "height": 1080,
                "fps": 59.94,
                "filesize": 750,
                "tbr": 5000,
            },
            {
                "format_id": "ultra",
                "vcodec": "vp9",
                "acodec": "none",
                "width": 3840,
                "height": 2160,
                "fps": 30,
                "filesize_approx": 2500,
            },
            {
                "format_id": "aac",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
                "abr": 128,
                "filesize": 100,
            },
            {"format_id": "opus", "vcodec": "none", "acodec": "opus", "abr": 160, "filesize": 160},
            {
                "format_id": "low",
                "vcodec": "h264",
                "acodec": "aac",
                "width": 640,
                "height": 360,
                "tbr": 900,
                "filesize": 200,
            },
            {"format_id": "board", "protocol": "mhtml", "height": 4000},
            {"format_id": "locked", "vcodec": "av01", "height": 4320, "has_drm": True},
        ],
    }
    return normalize(raw)


def test_choices_codec_fps_audio_and_sizes() -> None:
    media = sample()
    assert media.title == "[b] Материал 東京" and media.duration == 10 and media.author == "Автор"
    assert (media.identifier, media.source) == ("demo", "Test")
    choices = qualities(media)
    assert [c.primary.resolution for c in choices] == [2160, 1080, 1080, 1080, 360]
    assert [c.primary.format_id for c in choices] == [
        "ultra",
        "fast",
        "fast-av1",
        "portrait",
        "low",
    ]
    assert [c.primary.fps for c in choices[1:4]] == [60, 59.94, 30]
    assert choices[0].size == Size(2600, True) and choices[1].size == Size(900)
    assert choices[4].size == Size(200) and choices[4].sound is None
    assert choices[1].audio_codec == "mp4a.40.2"
    assert not video_plan(choices[1], False).transcode
    unknown = replace(choices[1].primary, size=None)
    assert Quality(unknown, choices[1].sound).size is None
    best = video_plan(choices[0], False)
    assert best.encode_video and not best.encode_audio and best.quality.primary.height == 2160
    original = video_plan(qualities(media, True)[0], True)
    assert original.quality.audio_codec == "opus"
    assert original.extension == "webm" and not original.transcode
    assert audio_plan(media, None).extension == "opus"
    assert audio_plan(media, 192).mp3_rate == 192


def test_select_exact_or_fail_and_no_upscale(tmp_path: Path) -> None:
    media = sample()
    cli = Console(Language.EN, False)
    req = Request("https://example.org", quality="1080")
    selected = engine.select(media, req, validate(req), cli)
    assert selected.quality.primary.format_id == "fast"
    for value, reason in (("720", Reason.QUALITY), ("best", Reason.TRANSCODE)):
        with pytest.raises(DownloadError) as caught:
            engine.select(media, req, value, cli)
        assert caught.value.reason is reason
    video = video_plan(qualities(media)[0], False)
    cmd = ffmpeg.command(video, [tmp_path / "a", tmp_path / "b"], tmp_path / "final.mp4")
    assert "-n" in cmd and "-y" not in cmd and "-r" not in cmd
    assert cmd[cmd.index("-c:v") + 1] == "libx264" and cmd[cmd.index("-c:a") + 1] == "copy"
    assert "1:a:0" in cmd and not any("scale=" in s for s in cmd)
    copy = video_plan(qualities(media)[0], True)
    cmd = ffmpeg.command(copy, [tmp_path / "a", tmp_path / "b"], tmp_path / "final.mkv")
    assert cmd.count("copy") == 2 and "-vf" not in cmd
    mp3 = ffmpeg.command(audio_plan(media, 256), [tmp_path / "a"], tmp_path / "song.mp3")
    assert "256k" in mp3 and "libmp3lame" in mp3 and "0:V:0" not in mp3


def test_audio_fallback_and_silence() -> None:
    media = sample()
    only_video = replace(media, streams=media.streams[:2])
    assert not qualities(only_video)[0].audio_codec
    with pytest.raises(DownloadError) as err:
        audio_plan(only_video, 320)
    assert err.value.reason == Reason.NO_AUDIO
    muxed = replace(media, streams=media.streams[-1:])
    assert audio_plan(muxed, None).extension == "m4a"
    assert audio_plan(muxed, 128).quality.primary.video
    assert not audio_plan(media, 320).quality.primary.video


def test_size_fallback_order() -> None:
    assert estimate({"filesize": 200, "filesize_approx": 222, "tbr": 492}, 10) == Size(200)
    assert estimate({"filesize_approx": 222, "tbr": 492}, 10) == Size(222, True)
    assert estimate({"tbr": 492}, 10) == Size(615000, True)
    assert estimate({"tbr": 42}, None) is None and estimate({"filesize": -1}, 10) is None


@pytest.mark.parametrize(
    "route",
    [
        "youtube.com/watch?v=%20",
        "youtube.com/watch?v=1%0A",
        "youtube.com/watch?v=1https://example.org",
        "youtube.com/watch?v=a&v=b",
        "youtu.be/%00",
        "youtube.com/embed/%20",
        "youtube.com/shorts/x%2fy",
        "youtu.be/id%3Ahttps%3A%2F%2Fother.invalid",
    ],
)
def test_bad_youtube_identifier(route: str) -> None:
    with pytest.raises(DownloadError, match=Reason.URL.value):
        validate(Request("https://" + route))


def test_keep_track_variants_and_reject_substitution() -> None:
    from cvd.media.models import Stage, Stream, Update
    from cvd.tui.transfer import Intent

    streams = tuple(
        Stream(
            i, str(i), "mp4", "avc1" if i != 2 else "vp9", "aac", 1920, 1080, fps, Size(2000), 2000
        )
        for i, fps in enumerate((23.976, 24, 30, 25, 50, 60, 24))
    )
    video = Media("id", "title", None, "site", 1, streams)
    choices = qualities(video)
    assert {q.primary for q in choices} == set(streams)
    intent = Intent.from_plan(video_plan(Quality(streams[1]), False))
    assert intent.matches(Quality(replace(streams[1], index=55)))
    assert not intent.matches(Quality(streams[-1]))
    assert not intent.matches(Quality(replace(streams[1], bitrate=500)))
    first = Update(Stage.VIDEO, 80, Size(80), track=1, other_bytes=20)
    last = Update(Stage.AUDIO, 0, Size(20), track=2, other_bytes=80)
    assert first.amounts == last.amounts == (80, Size(100))
    assert first.fraction == last.fraction == 0.8
    assert replace(last, downloaded=20).fraction == 1
    assert replace(first, other_bytes=None).fraction is None
    assert replace(first, total=Size(70, True)).fraction is None


def test_unknown_audio_size_does_not_hide_deliveries_or_invent_a_total() -> None:
    video = {"vcodec": "vp9", "acodec": "none", "height": 1440, "fps": 30}
    media = normalize(
        {
            "duration": 120,
            "formats": [
                {"vcodec": "none", "acodec": "opus"},
                {**video, "format_id": "271", "protocol": "https", "filesize": 10000000},
                {**video, "format_id": "620", "protocol": "m3u8_native", "tbr": 800},
            ],
        }
    )
    b, a = qualities(media)
    assert a.size is b.size is None
    console = Console(Language.EN, False)
    assert "HLS" in console.describe(a) and "~12.0 MB +?" in console.describe(a)
    assert "HTTPS" in console.describe(b) and "10.0 MB +?" in console.describe(b)


def test_direct_tracks_beat_unlabelled_hls_but_preserve_explicit_language() -> None:
    raw: list[dict[str, object]] = [
        {"format_id": "234", "vcodec": "none", "protocol": "m3u8_native"},
        {
            "format_id": "140",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "protocol": "https",
            "language_preference": -1,
            "filesize": 1234,
        },
        {
            "format_id": "137",
            "vcodec": "avc1",
            "acodec": "none",
            "filesize": 65536,
            "protocol": "https",
            "height": 1080,
        },
        {
            "format_id": "270",
            "vcodec": "avc1",
            "acodec": "none",
            "tbr": 5201.0,
            "protocol": "m3u8_native",
            "height": 1080,
        },
    ]
    media = normalize({"formats": raw, "duration": 12})
    best, other = qualities(media)
    assert best.size == Size(66770) and best.primary.format_id == "137"
    assert other.primary.format_id == "270"
    assert audio_plan(media, None).quality.primary.format_id == "140"
    raw[0]["language_preference"] = 10
    preferred = normalize({"formats": raw})
    assert audio_plan(preferred, None).quality.primary.format_id == "234"
