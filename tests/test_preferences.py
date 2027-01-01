"""Setup and preferences through the real Textual message loop."""

import asyncio
import gc
import runpy
import weakref
from pathlib import Path
from threading import Event

import pytest
from textual import constants
from textual.pilot import Pilot
from textual.widgets import Input

from cvd import folders
from cvd.logo.animation import Animation, Mode
from cvd.settings import Language, SaveError, Settings, SettingsStore, Theme, decode
from cvd.tui import CvdApp
from cvd.tui.forms import SettingsPanel, path_rows
from cvd.tui.screen import Page
from cvd.tui.sections import MENUS, Section
from cvd.tui.widgets import LogoArea, Menu

SIZES = ((160, 50), (120, 40), (100, 30), (80, 24), (72, 24), (71, 24), (60, 20), (40, 15), (26, 7))


@pytest.fixture(autouse=True)
def colors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(constants, "COLOR_SYSTEM", "truecolor")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("COLORFGBG", "15;0")


def test_filename_wraps_as_a_unit_at_long_path_boundary() -> None:
    for name in ("ready.mp4", "файл.mp4", "画面.mp4"):
        path = "C:\\Загрузки\\подкаталог\\" + name
        for width in range(10, 32):
            rows = path_rows(path, width)
            assert "".join(rows) == path and rows[-1].endswith(name)
            assert all(0 < len(row) <= width for row in rows)


def screen_text(app: CvdApp) -> str:
    return "\n".join(line.text for line in app.screen._compositor.render_strips())


def ansi(app: CvdApp) -> str:
    return "\n".join(line.render(app.console) for line in app.screen._compositor.render_strips())


def panel(app: CvdApp) -> SettingsPanel:
    return app.screen.query_one(SettingsPanel)


def page(app: CvdApp, section: Section) -> None:
    current = app.screen
    assert isinstance(current, Page) and current.section is section
    assert current.logo.animation is app.animation


async def settled(app: CvdApp, pilot: Pilot[None]) -> None:
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize("language", list(Language))
def test_first_run_back_default_and_restart(data_root: Path, language: Language) -> None:
    async def check() -> None:
        file = data_root / "settings.json"
        app = CvdApp()
        default = folders.default_directory()
        assert default.parent.name == "Загрузки" and not default.exists()
        async with app.run_test(size=(120, 40)) as pilot:
            page(app, Section.FIRST_LANGUAGE)
            text = screen_text(app)
            assert all(
                x in text for x in ("Выберите язык", "Select language", "> Русский", "English")
            )
            assert not any(0x2800 <= ord(c) <= 0x28FF for c in text)
            assert text.count("#") + text.count("%") > 20
            assert not app.animation.busy and app._logo_timer is not None
            if language is Language.EN:
                await pilot.press("up")
            await pilot.press("enter")
            page(app, Section.FIRST_FOLDER)
            assert app.language is language and app.t("option.use") in screen_text(app)
            assert not file.exists() and not default.exists()
            await pilot.press("escape")
            page(app, Section.FIRST_LANGUAGE)
            assert panel(app).options[panel(app).selected] == language.value
            await pilot.press("enter", "enter")
            await settled(app, pilot)
            page(app, Section.HOME)
            assert len(app.screen_stack) == 1
            assert default.is_dir() and not list(default.iterdir())
            assert decode(file.read_bytes()) == Settings(language, Theme.SYSTEM, default)
            assert app.t("title.video") in screen_text(app)
        before = file.stat().st_mtime_ns
        second = CvdApp()
        async with second.run_test():
            page(second, Section.HOME)
            assert second.language is language
            assert file.stat().st_mtime_ns == before

    asyncio.run(check())


@pytest.mark.parametrize(
    ("keys", "code"),
    [
        (["escape"], 0),
        (["down", "enter", "escape", "escape"], 0),
        (["ctrl+c"], 130),
        (["enter", "ctrl+c"], 130),
    ],
)
def test_interrupted_setup_restarts(data_root: Path, keys: list[str], code: int) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            await pilot.press(*keys)
            assert app.return_code == code
        assert not (data_root / "settings.json").exists()
        again = CvdApp()
        async with again.run_test():
            page(again, Section.FIRST_LANGUAGE)

    asyncio.run(check())


def test_dialog_cancel_custom_and_restore(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "[green] Мои фильмы"
    folder.mkdir()
    original = folder / "example.txt"
    original.write_bytes(b"untouched")
    other = tmp_path / "Another folder"
    other.mkdir()
    selections = iter((None, folder, other))
    monkeypatch.setattr(folders, "choose_directory", lambda *_: next(selections))

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("enter", "down", "enter")
            await settled(app, pilot)
            assert panel(app).selected == 1 and not (data_root / "settings.json").exists()
            await pilot.press("enter")
            await settled(app, pilot)
            assert app.settings.download_directory == folder
            await pilot.press("end", "up", "up", "enter", "down", "down", "enter")
            await settled(app, pilot)
            assert panel(app).directory == folder and "[green]" in "".join(screen_text(app).split())
            await pilot.press("enter")
            await settled(app, pilot)
            assert (
                app.settings.download_directory == other
                and app.screen.query_one(Menu).selected == 2
            )
            await pilot.press("enter", "down", "enter")
            await settled(app, pilot)
            assert app.settings.download_directory == folders.default_directory()
            assert folders.default_directory().is_dir()
        assert list(folder.iterdir()) == [original] and original.read_bytes() == b"untouched"
        assert not list(other.iterdir())

    asyncio.run(check())


def test_manual_path_survives_resize_and_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(*args: object) -> None:
        raise OSError("private")

    monkeypatch.setattr(folders, "choose_directory", unavailable)
    path = tmp_path / "qQ [blue] Подкасты"
    path.mkdir()

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("down", "enter", "down", "enter")
            await settled(app, pilot)
            editor = app.screen.query_one(Input)
            assert app.focused is editor and "private" not in screen_text(app)
            await pilot.press("q", "Q", "enter")
            await settled(app, pilot)
            assert panel(app).error == "path" and editor.value == "qQ"
            editor.value = str(path)
            for dims in SIZES:
                await pilot.resize_terminal(*dims)
                await pilot.pause()
                assert editor.value == str(path) and app.focused is editor
                assert not editor.region.overlaps(app.screen.query_one(LogoArea).region)
                assert "Enter" in screen_text(app) and "Esc" in screen_text(app)
            await pilot.press("escape")
            assert not panel(app).manual and panel(app).selected == 1
            await pilot.press("enter")
            await settled(app, pilot)
            assert app.focused is editor and editor.value == str(path)
            await pilot.press("enter")
            await settled(app, pilot)
            page(app, Section.HOME)
            assert app.settings.download_directory == path

    asyncio.run(check())


def test_change_language_in_place(configured: Settings, data_root: Path) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:
            home = app.screen
            await pilot.press("end", "up", "up", "enter")
            menu = app.screen.query_one(Menu)
            old = (data_root / "settings.json").read_bytes()
            await pilot.press("enter", "down")
            assert "Русский  [*]" in screen_text(app) and "> English" in screen_text(app)
            await pilot.press("escape")
            assert app.settings == configured and (data_root / "settings.json").read_bytes() == old
            await pilot.press("enter", "down", "enter")
            await settled(app, pilot)
            page(app, Section.SETTINGS)
            assert app.focused is menu and menu.selected == 0
            text = screen_text(app)
            assert "Language" in text and "English" in text and "System" in text
            assert "Esc Back" in text and app.settings.language is Language.EN
            await pilot.press("enter")
            assert "> English  [*]" in screen_text(app)
            await pilot.press("escape", "escape")
            assert app.screen is home and "> Settings" in screen_text(app)
            await pilot.press("home")
            for item in MENUS[Section.HOME][:-2]:
                await pilot.press("enter")
                page(app, item)
                assert not any(
                    0x410 <= ord(c) <= 0x44F
                    for c in screen_text(app).replace(str(configured.download_directory), "")
                    if item is not Section.SETTINGS
                )
                if item in MENUS:
                    for nested in MENUS[item]:
                        await pilot.press("enter")
                        page(app, nested)
                        assert app.t(f"title.{nested.value}") in screen_text(app)
                        if nested is Section.PRIVACY:
                            assert "Save history" in screen_text(app)
                        await pilot.press("escape", "down")
                await pilot.press("escape", "down")
        assert CvdApp().language is Language.EN

    asyncio.run(check())


@pytest.mark.parametrize("plain", [True, False])
def test_black_preview_cancel_and_restart(
    configured: Settings, monkeypatch: pytest.MonkeyPatch, plain: bool, data_root: Path
) -> None:
    if plain:
        monkeypatch.setenv("NO_COLOR", "1")

    async def check() -> None:
        now = 0.0
        app = CvdApp(animation=Animation(lambda: now))
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("end", "up", "up", "enter", "down", "enter")
            app.animation.set_busy(True)
            now = 2.0
            app.refresh_logo()
            await pilot.pause()
            pose = app.animation.pose
            timer = app._logo_timer
            path = data_root / "settings.json"
            stamp = path.stat().st_mtime_ns
            assert "> Системная  [*]" in screen_text(app)
            await pilot.press("down")
            assert ("48;2;0;0;0" in ansi(app)) == (not plain)
            assert (
                app.settings == configured
                and app.animation.pose == pose
                and app._logo_timer is timer
            )
            await pilot.press("escape")
            assert not app.black
            for line in app.screen._compositor.render_strips():
                for part in line:
                    if plain:
                        assert (
                            not part.style
                            or not part.style.bgcolor
                            or part.style.bgcolor.is_default
                        )
                    else:
                        assert (
                            part.style
                            and part.style.bgcolor
                            and tuple(part.style.bgcolor.get_truecolor()) == (0, 0, 0)
                        )
            assert path.stat().st_mtime_ns == stamp
            await pilot.press("enter", "down", "enter")
            await settled(app, pilot)
            assert app.settings.theme is Theme.BLACK
            if not plain:
                for line in app.screen._compositor.render_strips():
                    for part in line:
                        assert part.style and part.style.bgcolor
                        assert tuple(part.style.bgcolor.get_truecolor()) == (0, 0, 0)
            assert (
                app.animation.pose.mode is Mode.MENU
                and app.animation.busy
                and app._logo_timer is timer
            )
            assert app.screen.query_one(Menu).selected == 1
        again = CvdApp()
        async with again.run_test() as pilot:
            assert again.settings.theme is Theme.BLACK
            assert ("48;2;0;0;0" in ansi(again)) == (not plain)
            await pilot.press("enter")
            assert ("48;2;0;0;0" in ansi(again)) == (not plain)
            if plain:
                assert "38;2;" not in ansi(again)

    asyncio.run(check())


def test_reset_is_explicit_and_preserves_user_files(configured: Settings, data_root: Path) -> None:
    assert configured.download_directory is not None
    paths = [
        data_root / "history.db",
        data_root / "queue.json",
        configured.download_directory / "example",
    ]
    for path in paths:
        path.write_bytes(b"keep")
    prefs = Settings(Language.EN, Theme.BLACK, configured.download_directory)
    file = data_root / "settings.json"
    file.write_bytes(prefs.encode())

    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            await pilot.press("end", "up", "up", "enter", "end", "enter", "enter")
            page(app, Section.SETTINGS)
            await pilot.press("enter", "down", "escape")
            assert file.read_bytes() == prefs.encode() and app.settings.theme is Theme.BLACK
            await pilot.press("enter")
            assert "> Cancel" in screen_text(app)
            await pilot.press("down", "enter")
            await settled(app, pilot)
            page(app, Section.FIRST_LANGUAGE)
            assert not app.black and app.settings == decode(file.read_bytes()) == Settings()
            await pilot.press("escape")
        second = CvdApp()
        async with second.run_test() as pilot:
            page(second, Section.FIRST_LANGUAGE)
            await pilot.press("enter", "enter")
            await settled(second, pilot)
            page(second, Section.HOME)
            assert decode(file.read_bytes()) == Settings(
                download_directory=folders.default_directory()
            )
        assert all(path.read_bytes() == b"keep" for path in paths)

    asyncio.run(check())


@pytest.mark.parametrize("raw", [b"broken", b'{"schema_version":9}'])
def test_recovery_requires_consent_and_backup(data_root: Path, raw: bytes) -> None:
    data_root.mkdir(parents=True)
    file = data_root / "settings.json"
    file.write_bytes(raw)

    async def check() -> None:
        first = CvdApp()
        async with first.run_test() as pilot:
            page(first, Section.RECOVERY)
            assert panel(first).selected == 0
            await pilot.press("enter")
        assert first.return_code == 0 and file.read_bytes() == raw
        second = CvdApp()
        async with second.run_test() as pilot:
            await pilot.press("down", "enter")
            await settled(second, pilot)
            page(second, Section.FIRST_LANGUAGE)
            (backup,) = await asyncio.to_thread(lambda: list(data_root.glob("settings-*.bak")))
            assert backup.read_bytes() == raw and decode(file.read_bytes()) == Settings()

    asyncio.run(check())


def test_media_unavailable_and_failed_save(
    configured: Settings, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = data_root / "offline drive"
    prefs = Settings(Language.EN, Theme.SYSTEM, missing)
    file = data_root / "settings.json"
    file.write_bytes(prefs.encode())

    def denied(*args: object, **kwargs: object) -> None:
        raise SaveError("private error")

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:
            page(app, Section.HOME)
            await pilot.press("end", "up", "up", "enter", "down", "down", "enter")
            await settled(app, pilot)
            assert panel(app).unavailable and "Folder unavailable" in screen_text(app)
            assert not await asyncio.to_thread(missing.exists) and "38;2;255;85;85" in ansi(app)
            await pilot.press("escape", "home", "enter", "up")
            monkeypatch.setattr(SettingsStore, "save", denied)
            await pilot.press("enter")
            await settled(app, pilot)
            page(app, Section.LANGUAGE)
            assert "Settings were not saved" in screen_text(app)
            assert "private" not in screen_text(app) and app.settings == prefs
            assert file.read_bytes() == prefs.encode()

    asyncio.run(check())


def test_preview_never_writes_settings(data_root: Path, configured: Settings) -> None:
    script = Path(__file__).resolve().parents[1] / "tools" / "preview_logo.py"
    preview: type[CvdApp] = runpy.run_path(str(script))["Preview"]

    async def check() -> None:
        app = preview()
        async with app.run_test() as pilot:
            await pilot.press("end", "up", "up", "enter", "enter", "down", "enter")
            await settled(app, pilot)
            assert app.language is Language.EN
            assert decode((data_root / "settings.json").read_bytes()) == configured

    asyncio.run(check())


def test_panels_and_timer_do_not_accumulate(configured: Settings) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            await pilot.press("end", "up", "up", "enter")
            timer = app._logo_timer
            seen = weakref.WeakSet[SettingsPanel]()
            for _ in range(3):
                for _ in range(3):
                    await pilot.press("enter")
                    seen.add(panel(app))
                    await pilot.press("escape", "down")
                await pilot.press("home")
            async with asyncio.timeout(3):
                while seen:
                    await pilot.pause(0.05)
                    gc.collect()
            assert not seen
            assert app._logo_timer is timer
            assert len(app.screen_stack) == 2

    asyncio.run(check())


@pytest.mark.parametrize("language", list(Language))
def test_responsive_forms_and_visible_selection(language: Language) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:

            async def sizes(section: Section) -> None:
                for width, height in SIZES:
                    await pilot.resize_terminal(width, height)
                    await pilot.pause()
                    page(app, section)
                    text = screen_text(app)
                    assert "Esc" in text and "Enter" in text and "↑↓" in text
                    if section is Section.SETTINGS:
                        menu = app.screen.query_one(Menu)
                        assert app.focused is menu
                        label = app.t("title." + menu.items[menu.selected].value)
                    else:
                        form = panel(app)
                        assert app.focused is form.listing
                        assert not form.region.overlaps(app.screen.query_one(LogoArea).region)
                        label = app.t("option." + form.options[form.selected])
                        if section is Section.RESET:
                            assert app.t("form.reset") in text
                    assert "> " + label in text, (section, width, height, text)
                    if section is not Section.FIRST_LANGUAGE:
                        assert app.language is language

            if language is Language.EN:
                await pilot.press("down")
            await sizes(Section.FIRST_LANGUAGE)
            await pilot.press("enter", "down")
            await sizes(Section.FIRST_FOLDER)
            await pilot.press("up", "enter")
            await settled(app, pilot)
            await pilot.press("end", "up", "up", "enter", "end")
            await sizes(Section.SETTINGS)
            for pos, section in enumerate(
                (Section.LANGUAGE, Section.APPEARANCE, Section.FOLDER, Section.RESET)
            ):
                await pilot.press(
                    "home", *(["down"] * pos if pos < 3 else ["end"]), "enter", "down"
                )
                await settled(app, pilot)
                await sizes(section)
                await pilot.press("escape")
                page(app, Section.SETTINGS)
                assert app.screen.query_one(Menu).selected == (
                    pos if pos < 3 else len(MENUS[Section.SETTINGS]) - 1
                )

    asyncio.run(check())


def test_slow_check_can_be_cancelled(monkeypatch: pytest.MonkeyPatch, data_root: Path) -> None:
    entered, finish = Event(), Event()

    def slow(path: Path, *, create: bool) -> None:
        entered.set()
        assert finish.wait(10)

    monkeypatch.setattr(folders, "check_directory", slow)

    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            try:
                await pilot.press("enter", "enter")
                assert entered.is_set() and panel(app).status == "checking"
                await pilot.resize_terminal(60, 20)
                await pilot.press("escape")
                await pilot.pause()
                assert not panel(app).status
                await pilot.press("escape")
                page(app, Section.FIRST_LANGUAGE)
            finally:
                finish.set()
            await pilot.pause()
            assert not app.settings.setup_complete and not (data_root / "settings.json").exists()

    asyncio.run(check())


def test_light_terminal_can_preview_black(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLORFGBG", "0;15")

    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            assert "38;2;" not in ansi(app)
            await pilot.press("end", "up", "up", "enter", "down", "enter", "down")
            assert "48;2;0;0;0" in ansi(app) and "38;2;255;255;255" in ansi(app)
            await pilot.press("escape")
            assert "48;2;" not in ansi(app) and "38;2;" not in ansi(app)

    asyncio.run(check())


def test_long_path_pages_and_denied_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path.joinpath(*(["Кино 東京 [red]"] * 21), "LastFolder")
    assert len(str(base)) > 260
    monkeypatch.setattr(folders, "default_directory", lambda: base)

    def denied(path: Path, *, create: bool) -> None:
        assert path == base and create
        raise PermissionError("private")

    monkeypatch.setattr(folders, "check_directory", denied)

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(26, 7)) as pilot:
            await pilot.press("enter")
            form = panel(app)
            assert "PgDn" in screen_text(app) and form.overflow > 1
            for _ in range(form.overflow):
                if form.first_line == form.overflow:
                    break
                await pilot.press("pagedown")
            assert form.first_line == form.overflow
            assert "LastFolder" in "".join(form.listing.render().plain.split())
            await pilot.press("pageup")
            assert form.first_line < form.overflow
            await pilot.press("enter")
            await settled(app, pilot)
            assert form.error == "denied" and form.first_line == 0
            assert app.t("error.folder_short") in screen_text(app)
            assert not app.settings.setup_complete and "private" not in screen_text(app)

    asyncio.run(check())


def test_retry_read_only_recovery(
    data_root: Path, configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = data_root / "settings.json"
    initial = Path.read_bytes
    denied = True

    def read(path: Path) -> bytes:
        if path == name and denied:
            raise PermissionError
        return initial(path)

    monkeypatch.setattr(Path, "read_bytes", read)

    async def check() -> None:
        nonlocal denied
        app = CvdApp()
        async with app.run_test() as pilot:
            page(app, Section.RECOVERY)
            assert "retry" in panel(app).options
            await pilot.press("down", "enter")
            await settled(app, pilot)
            page(app, Section.RECOVERY)
            denied = False
            await pilot.press("down", "enter")
            await settled(app, pilot)
            page(app, Section.HOME)
            assert app.settings == configured

    asyncio.run(check())
    assert name.read_bytes() == configured.encode()


def test_no_default_offers_manual_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def unavailable() -> Path:
        raise OSError

    monkeypatch.setattr(folders, "default_directory", unavailable)

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            assert panel(app).options == ("choose", "manual")
            await pilot.press("down", "enter")
            app.screen.query_one(Input).value = str(tmp_path)
            await pilot.press("enter")
            await settled(app, pilot)
            page(app, Section.HOME)
            assert app.settings.download_directory == tmp_path

    asyncio.run(check())


def test_logo_preferences_round_trip_and_off(data_root: Path, configured: Settings) -> None:
    from cvd.settings import Motion

    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("end", "up", "up", "enter", "down", "enter", "down", "down", "enter")
            assert "Экономный" in screen_text(app) and "Анимация логотипа" in screen_text(app)
            await pilot.press("end", "enter")
            await settled(app, pilot)
            assert app.settings.motion is Motion.OFF
            assert app._logo_timer is None
            assert not app.screen.query_one(LogoArea).display
            assert "Слежение" not in screen_text(app) and "глитч" not in screen_text(app)
            await pilot.press("escape", "escape")
            assert app._logo_timer is None
            assert decode((data_root / "settings.json").read_bytes()).motion is Motion.OFF
        again = CvdApp()
        async with again.run_test() as pilot:
            again.animation.set_busy(True)
            again.failed()
            await pilot.hover(Menu)
            assert again._logo_timer is None and not again.animation.moving

    asyncio.run(check())
