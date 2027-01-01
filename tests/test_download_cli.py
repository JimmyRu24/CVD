"""Argument parsing, first-run continuation and localized terminal presentation."""

import sys
from pathlib import Path
from typing import Any

import pytest

from cvd import cli, download_cli
from cvd.download_cli import Console
from cvd.media import engine
from cvd.media.models import DownloadError, Media, Reason, Request, Stage, Stream, Update
from cvd.media.selection import qualities, validate
from cvd.settings import Language, Settings, SettingsStore

URL = "https://youtu.be/BaW_jenozKc?list=PLdemo&t=1"
MEDIA = Media(
    "id",
    "Тест",
    "Автор",
    "Test",
    10,
    (
        Stream(0, "1", "mp4", "avc1", "aac", 1920, 1080, 30),
        Stream(1, "2", "mp4", "avc1", "aac", 1280, 720, 60),
    ),
)


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], Request(URL)),
        (["-q", "1080"], Request(URL, quality="1080")),
        (["--quality", "720"], Request(URL, quality="720")),
        (["--original", "-q", "best"], Request(URL, original=True, quality="best")),
        (["-a"], Request(URL, audio=True)),
        (["--audio", "-q", "320"], Request(URL, audio=True, quality="320")),
        (["-a", "--original"], Request(URL, audio=True, original=True)),
        (["--list"], Request(URL, list_only=True)),
    ],
)
def test_arguments(args: list[str], expected: Request, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def record(request: Request, language: Language) -> int:
        seen.append(request)
        return 0

    monkeypatch.setattr(download_cli, "execute", record)
    assert cli.main([URL, *args]) == 0 and seen == [expected]


@pytest.mark.parametrize(("label", "pixels"), [("4K", "2160"), ("8k", "4320"), ("720p", "720")])
def test_aliases(label: str, pixels: str) -> None:
    assert validate(Request(URL, quality=label)) == pixels


@pytest.mark.parametrize(
    "args",
    [
        [URL, "-q", "best", "-q", "720"],
        [URL, URL],
        ["--audio"],
        [URL, "--exec", "private"],
    ],
)
def test_bad_arguments(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "private" not in error and URL not in error


@pytest.mark.parametrize(
    "flags",
    [
        ["--audio", "--original", "-q", "320"],
        ["--list", "-q", "best"],
        ["-a", "-q", "720"],
        ["--list", "--original"],
        ["-q", "0"],
        ["-q", "360x"],
    ],
)
def test_conflicts_before_setup(flags: list[str], data_root: Path) -> None:
    with pytest.raises(DownloadError) as err:
        validate(Request(URL, True, "320", True))
    assert err.value.reason == Reason.CONFLICT
    assert cli.main([URL, *flags]) == 2
    assert not data_root.exists()


def test_noninteractive_no_prompt(configured: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("Unexpected prompt"))
    monkeypatch.setattr(engine, "run", lambda *_: pytest.fail("Unexpected fetch"))
    assert cli.main([URL]) == 2 and cli.main([URL, "-a"]) == 2


@pytest.mark.parametrize("accept", [True, False])
def test_wizard_continues_same_request(
    accept: bool, tmp_path: Path, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: "")
    requests = []

    def setup() -> int:
        if accept:
            store = SettingsStore(data_root / "settings.json")
            store.load()
            store.save(Settings(Language.EN, download_directory=tmp_path))
        return 0

    def run(request: Request, folder: Path, console: Console, *args: Any) -> None:
        requests.append(request)
        assert folder == tmp_path and console.language == Language.EN
        raise DownloadError(Reason.CANCELLED)

    monkeypatch.setattr(download_cli, "setup", setup)
    monkeypatch.setattr(engine, "run", run)
    assert cli.main([URL, "-q", "best"]) == 130
    assert requests == ([Request(URL, quality="best")] if accept else [])


def test_dialog_default_cancel_and_options(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    console = Console(Language.EN, True)
    answers = iter(["", "x", "3", "5", "2", "1"])
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))
    with pytest.raises(DownloadError) as cancel:
        console.copy(tmp_path / "file.mp4")
    assert cancel.value.reason == Reason.CANCELLED
    assert console.video(MEDIA, qualities(MEDIA), True).primary.height == 720
    assert console.audio(MEDIA) is None
    assert not console.transcode()
    assert console.copy(tmp_path / "file.mp4")


@pytest.mark.parametrize("language", list(Language))
def test_noninteractive_errors_and_help(
    language: Language, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    console = Console(language, False)
    with pytest.raises(DownloadError) as err:
        console.transcode()
    assert err.value.reason == Reason.TRANSCODE
    for reason in Reason:
        console.error(Request(URL), DownloadError(reason))
        output = capsys.readouterr().err
        assert console.t("reason." + reason) in output
        assert URL not in output and "Traceback" not in output and "\x1b" not in output
    assert "%" not in console.status(Update(Stage.VIDEO, 128))
    assert console.t("download.unknown") in console.describe(qualities(MEDIA)[0])
