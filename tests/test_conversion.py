"""Acceptance on generated local inputs and the installed CPU encoders."""

import asyncio
import hashlib
import subprocess
from collections.abc import Iterator
from pathlib import Path
from threading import Event

import pytest

from cvd.domain import Job, JobKind, JobState
from cvd.history import History, details
from cvd.media import files
from cvd.media.binaries import directory
from cvd.media.conversion import Decision, Tick, analyze, convert
from cvd.media.conversion_plan import Operation, Recipe, recipes
from cvd.media.local import Source, inspect
from cvd.media.models import DownloadError, Reason, Stage
from cvd.paths import AppPaths
from cvd.settings import Language, Settings, SettingsStore, Theme
from cvd.tui import CvdApp
from cvd.tui.converter import ConversionPanel, Step
from cvd.tui.widgets import Menu


def generate(path: Path, *args: str) -> Path:
    subprocess.run(
        [directory() / "ffmpeg.exe", "-v", "error", "-nostdin", "-n", *args, path],
        timeout=30,
        check=True,
    )
    return path


def packets(path: Path, stream: str) -> list[bytes]:
    report = subprocess.check_output(
        [
            directory() / "ffprobe.exe",
            "-v",
            "error",
            "-select_streams",
            stream,
            "-show_packets",
            "-show_data_hash",
            "sha256",
            "-show_entries",
            "packet=data_hash",
            "-of",
            "csv=p=0",
            path,
        ],
        timeout=10,
    )
    result = [row.split(b"SHA256:")[1][:64] for row in report.splitlines() if b"SHA256:" in row]
    assert result
    return result


@pytest.fixture(scope="module")
def movies(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Source]]:
    folder = tmp_path_factory.mktemp("Клипы [07]")
    sine = "sine=frequency=440:sample_rate=44100:duration=1.6"
    video = generate(
        folder / "Пейзаж [春] 07.mp4",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=768x432:r=30000/1001:d=1.6",
        "-f",
        "lavfi",
        "-i",
        sine,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
    )
    rotated = generate(
        folder / "Поворот.mp4", "-display_rotation", "90", "-i", str(video), "-c", "copy"
    )
    silent = generate(
        folder / "Без звука.mp4",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=432x768:r=25:d=1.6",
        "-vf",
        "setsar=4/3",
        "-c:v",
        "libx264",
        "-crf",
        "48",
    )
    music = generate(
        folder / "Музыка.flac",
        "-f",
        "lavfi",
        "-i",
        sine,
        "-f",
        "lavfi",
        "-i",
        "color=red:s=64x64:d=0.1",
        "-c:a",
        "flac",
        "-c:v",
        "png",
        "-frames:v",
        "1",
        "-disposition:v",
        "attached_pic",
    )
    multi = generate(
        folder / "Два.mkv",
        "-i",
        str(video),
        "-f",
        "lavfi",
        "-i",
        sine.replace("440", "880"),
        "-map",
        "0",
        "-map",
        "1:a",
        "-c",
        "copy",
        "-c:a:1",
        "flac",
    )
    vfr = generate(
        folder / "VFR.mp4",
        "-i",
        str(video),
        "-vf",
        "select='if(lt(n,20),1,not(mod(n,2)))'",
        "-fps_mode",
        "vfr",
        "-c:a",
        "copy",
    )
    paths = {
        "video": video,
        "rotated": rotated,
        "silent": silent,
        "music": music,
        "multi": multi,
        "vfr": vfr,
    }

    def hashes() -> list[bytes]:
        return [hashlib.sha256(p.read_bytes()).digest() for p in paths.values()]

    original = hashes()
    yield {key: analyze(f'"{p}"', Event()) for key, p in paths.items()}
    assert hashes() == original


def render(r: Recipe, folder: Path) -> Path:
    job = Job(JobKind.CONVERSION)
    ticks: list[Tick] = []
    result = convert(r, folder, job, Event(), ticks.append, lambda *_: True)
    assert result.job.id == job.id and result.job.state == JobState.COMPLETED
    assert not result.history_error
    history = History(AppPaths.discover().history)
    item = history.page().rows[0]
    assert item.uid == str(job.id) and item.kind == r.operation.value and item.source == "local"
    assert details(item).result == result and not details(item).url
    assert ticks[-1].stage == Stage.VERIFY and any(t.seconds > 0 for t in ticks)
    assert result.path.parent == folder and result.size == result.path.stat().st_size
    assert not list(folder.glob(".cvd-*"))
    return result.path


def test_remux(movies: dict[str, Source], tmp_path: Path) -> None:
    src = movies["video"]
    plans = recipes(src, Operation.VIDEO_FORMAT)
    assert [r.ext for r in plans] == ["mkv", "webm"]
    result = render(plans[0], tmp_path)
    for stream in ("a:0", "v:0"):
        assert packets(src.clip.path, stream) == packets(result, stream)
    again = render(plans[0], tmp_path)
    assert History(AppPaths.discover().history).page().total == 2
    assert again.stem.endswith("(1)") and result.exists()
    web = inspect(render(plans[1], tmp_path))
    assert web.video == "vp9" and web.audio[0].codec == "opus"
    mp4 = recipes(movies["multi"], Operation.VIDEO_FORMAT)[0]
    assert mp4.ext == "mp4" and mp4.encoder == "copy"
    assert [s.encoder for s in mp4.sounds] == ["copy", "aac"]
    assert len(inspect(render(mp4, tmp_path)).audio) == 2


def test_audio_formats(movies: dict[str, Source], tmp_path: Path) -> None:
    src = movies["music"]
    assert src.clip.extras and not src.clip.video
    plans = recipes(src, Operation.AUDIO_FORMAT)
    assert [r.bitrate for r in plans if r.ext == "mp3"] == [320, 256, 192, 128]
    for ext in ("mp3", "m4a", "wav", "opus"):
        track = inspect(render(next(r for r in plans if r.ext == ext), tmp_path))
        assert not track.video and track.audio[0].channels == 1
    multi = movies["multi"]
    original = recipes(multi, Operation.EXTRACT, 1)[-1]
    result = render(original, tmp_path)
    assert result.suffix == ".flac" and packets(result, "a:0") == packets(multi.clip.path, "a:1")
    assert not inspect(result).video
    flac = next(r for r in recipes(movies["video"], Operation.EXTRACT) if r.ext == "flac")
    assert inspect(render(flac, tmp_path)).audio[0].codec == "flac"


def test_geometry_and_timing(movies: dict[str, Source], tmp_path: Path) -> None:
    for key in ("video", "rotated", "silent"):
        src = movies[key]
        plan = recipes(src, Operation.RESOLUTION)[0]
        clip = inspect(render(plan, tmp_path))
        assert min(clip.width, clip.height) == 360
        assert (clip.height > clip.width) == (key != "video")
        assert abs(clip.aspect / src.clip.aspect - 1) < 0.005
    assert movies["rotated"].clip.rotation in (90, 270)
    assert movies["vfr"].clip.variable and not movies["video"].clip.variable
    for key in ("video", "vfr"):
        plans = recipes(movies[key], Operation.FPS)
        assert [p.fps for p in plans] == [24, 25, 30, 50, 60]
        clip = inspect(render(plans[2], tmp_path))
        assert clip.fps == 30 and not clip.variable
        assert abs(clip.audio[0].duration - clip.duration) < 0.08
        assert packets(clip.path, "a:0") == packets(movies[key].clip.path, "a:0")


def test_larger(movies: dict[str, Source], tmp_path: Path) -> None:
    silent = movies["silent"]
    with pytest.raises(DownloadError, match=Reason.NO_AUDIO):
        recipes(silent, Operation.EXTRACT)
    plan = recipes(silent, Operation.COMPRESS)[0]
    asked = []
    before = set(tmp_path.iterdir())

    def reject(kind: Decision, path: Path, size: int) -> bool:
        asked.append(kind)
        assert size > silent.clip.size
        return False

    with pytest.raises(DownloadError, match=Reason.CANCELLED):
        convert(plan, tmp_path, Job(JobKind.CONVERSION), Event(), lambda _: None, reject)
    assert not AppPaths.discover().history.exists()
    assert asked == [Decision.LARGER] and set(tmp_path.iterdir()) == before
    assert render(plan, tmp_path).stat().st_size > silent.clip.size
    compact = recipes(movies["video"], Operation.COMPRESS)[1]
    assert render(compact, tmp_path).stat().st_size < compact.source.size


def test_invalid_local(tmp_path: Path) -> None:
    bad = tmp_path / "test.mp4"
    bad.write_bytes(b"#EXTM3U\n#EXTINF:2,\nhttp://127.0.0.1:1/example.ts")
    empty = tmp_path / "empty"
    empty.touch()
    for raw in (str(bad), str(empty), str(tmp_path), "https://example.invalid", "NUL", "broken"):
        with pytest.raises(DownloadError, match=Reason.INVALID):
            analyze(raw, Event())


def test_publication(
    movies: dict[str, Source], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = recipes(movies["video"], Operation.EXTRACT)[-1]
    target = tmp_path / plan.filename

    def conflict(tick: Tick) -> None:
        if tick.stage == Stage.VERIFY and not target.exists():
            target.hardlink_to(plan.source.path)

    def accept(reason: Decision, path: Path, size: int) -> bool:
        assert reason == Decision.DUPLICATE and path == target and size > 0
        return True

    result = convert(plan, tmp_path, Job(JobKind.CONVERSION), Event(), conflict, accept)
    assert target.samefile(plan.source.path) and not result.path.samefile(target)
    target.unlink()

    def blocked(*args: object, **kwargs: object) -> Path:
        raise PermissionError

    monkeypatch.setattr(files, "publish", blocked)
    with pytest.raises(DownloadError, match=Reason.PERMISSION) as exc:
        render(plan, tmp_path)
    recovery = exc.value.recovery
    assert recovery and inspect(recovery).audio and result.path.exists()
    from cvd.media.recovery import recover_files

    before = hashlib.sha256(recovery.read_bytes()).digest()
    for _ in range(2):
        assert recover_files() == ([recovery], "")
        assert hashlib.sha256(recovery.read_bytes()).digest() == before


def test_io_errors(
    movies: dict[str, Source], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import tempfile
    from dataclasses import replace

    r = recipes(movies["video"], Operation.COMPRESS)[0]
    with pytest.raises(DownloadError, match=Reason.FOLDER):
        render(r, tmp_path / "offline")
    with pytest.raises(DownloadError, match=Reason.INVALID):
        render(replace(r, source=replace(r.source, path=tmp_path / "gone.mp4")), tmp_path)

    def full(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(tempfile, "mkdtemp", full)
    with pytest.raises(DownloadError, match=Reason.SPACE):
        render(r, tmp_path)


@pytest.mark.parametrize(
    ("language", "theme"), [(Language.RU, Theme.SYSTEM), (Language.EN, Theme.BLACK)]
)
def test_converter_ui(
    movies: dict[str, Source],
    configured: Settings,
    monkeypatch: pytest.MonkeyPatch,
    data_root: Path,
    language: Language,
    theme: Theme,
) -> None:
    from dataclasses import replace

    store = SettingsStore(data_root / "settings.json")
    store.load()
    store.save(replace(configured, language=language, theme=theme))
    chosen = "video"
    monkeypatch.setattr(
        "cvd.folders.choose_file", lambda *_: str(movies[chosen].clip.path) if chosen else None
    )

    async def run() -> None:
        nonlocal chosen
        app = CvdApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("down", "down", "enter")
            menu = app.screen.query_one(Menu)

            async def settled() -> ConversionPanel:
                panel = app.screen.query_one(ConversionPanel)
                assert panel.operation_task
                await asyncio.wait_for(panel.operation_task, 20)
                await pilot.pause()
                return panel

            for i, key in enumerate(("video", "music", "multi", "video", "rotated", "vfr")):
                chosen = key
                await pilot.press("enter")
                panel = await settled()
                assert not app.animation.busy and panel.body.has_focus
                if i == 2:
                    assert panel.step.value == Step.TRACK.value
                    await pilot.press("down", "enter")
                    assert panel.track == 1
                assert panel.step.value == Step.OPTIONS.value
                await pilot.resize_terminal(26, 7)
                await pilot.pause()
                assert ">" in panel.body.render().plain
                await pilot.resize_terminal(80, 24)
                if i == 1:
                    await pilot.press("enter")
                    assert panel.step == Step.RATE and panel.index == 0
                    await pilot.press("escape")
                if i == 3:
                    await pilot.press("enter")
                    assert panel.step == Step.REVIEW
                    await pilot.press("enter")
                    panel = await settled()
                    assert panel.step == Step.DONE and panel.result
                    assert panel.result.path.parent == configured.download_directory
                    assert panel.result.size < movies["video"].clip.size and not app.animation.busy
                    await pilot.press("down", "down", "enter")
                else:
                    await pilot.press("escape")
                    if i == 2:
                        await pilot.press("escape")
                assert menu.has_focus and menu.selected == i
                await pilot.press("down")
            chosen = ""
            await pilot.press("enter")
            await pilot.pause()
            assert menu.has_focus and menu.selected == 0
            chosen = "silent"
            await pilot.press("down", "down", "enter")
            panel = await settled()
            assert panel.step == Step.FAILED and panel.error == "reason.no_audio"

    asyncio.run(run())


def test_manual_path(
    movies: dict[str, Source], configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")

    async def run() -> None:
        app = CvdApp()
        async with app.run_test(size=(60, 20)) as pilot:
            await pilot.press("down", "down", "enter", "enter")
            panel = app.screen.query_one(ConversionPanel)
            await pilot.press("q", "P")
            assert panel.editor.value == "qP"
            panel.editor.value = f'"{movies["video"].clip.path}"'
            await pilot.press("enter")
            assert panel.operation_task
            await panel.operation_task
            assert panel.step.value == Step.OPTIONS.value and not app.session.items

    asyncio.run(run())
