"""Navigation through the actual Textual event loop."""

import asyncio
import gc
import socket
import weakref
from pathlib import Path
from typing import Never

import pytest
from textual import events
from textual.widgets import Input, Static

from cvd import __version__
from cvd.tui import CvdApp
from cvd.tui.forms import SettingsPanel
from cvd.tui.screen import Page
from cvd.tui.sections import FORMS, LABELS, Section
from cvd.tui.widgets import Information, LogoArea, Menu, Shortcuts, TitleLine

pytestmark = pytest.mark.usefixtures("configured")

MAIN = (
    "Скачать видео",
    "Скачать аудио",
    "Конвертер",
    "Очередь загрузок",
    "История",
    "Настройки",
    "Выход",
    "♡ Поддержать проект",
)
CONVERTER = (
    "Изменить формат видео",
    "Изменить формат аудио",
    "Извлечь аудио",
    "Сжать видео",
    "Изменить разрешение",
    "Изменить FPS",
)
SETTINGS = (
    "Язык",
    "Оформление",
    "Папка сохранения",
    "Сеть",
    "Запись истории",
    LABELS[Section.ENCODER],
    LABELS[Section.RESET],
)


def check_menu(app: CvdApp, labels: tuple[str, ...], position: int) -> None:
    menu = app.screen.query_one(Menu)
    assert app.focused is menu
    assert menu.selected == position
    lines = [
        line.lstrip() for line in menu.render().plain.replace("♥", "♡").splitlines() if line.strip()
    ]
    expected = [("> " if i == position else "") + label for i, label in enumerate(labels)]
    if labels == SETTINGS:
        assert len(lines) == len(expected)
        for actual, name in zip(lines, expected, strict=True):
            assert actual == name or actual.startswith(name + "  ")
    else:
        assert lines == expected


def test_main_screen_and_keyboard_navigation() -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            assert app.is_running
            assert len(app.screen_stack) == 1
            header = app.screen.query_one(TitleLine).render().plain
            assert header.startswith("CVD  /  Console Video Downloader")
            assert header.endswith(f"v{__version__}")
            hints = app.screen.query_one(Shortcuts).render().plain
            assert hints == "↑↓ Навигация    Enter Выбрать    Esc Выход"
            check_menu(app, MAIN, 0)
            for key, index in (
                ("up", 7),
                ("down", 0),
                ("down", 1),
                ("up", 0),
                ("end", 7),
                ("home", 0),
                ("x", 0),
            ):
                await pilot.press(key)
                check_menu(app, MAIN, index)
            assert app.return_code is None

    asyncio.run(check())


@pytest.mark.parametrize(
    ("index", "section", "message"),
    [
        (0, Section.VIDEO, "Вставьте ссылку на видео"),
        (1, Section.AUDIO, "Вставьте ссылку на аудио"),
        (2, Section.CONVERTER, None),
        (3, Section.QUEUE, "Очередь пуста"),
        (4, Section.HISTORY, "История пуста"),
        (5, Section.SETTINGS, None),
    ],
)
def test_main_routes(index: int, section: Section, message: str | None, data_root: Path) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            home = app.screen
            await pilot.press(*(["down"] * index), "enter")
            await pilot.pause()
            assert len(app.screen_stack) == 2
            page = app.screen
            assert isinstance(page, Page) and page.section is section
            assert page.query_one(TitleLine).render().plain.startswith(f"CVD  /  {MAIN[index]}")
            assert page.query_one(LogoArea).region.area > 0
            hints = page.query_one(Shortcuts).render().plain
            if index in {0, 1}:
                editor = page.query_one(Input)
                assert app.focused is editor
                assert "Enter" in hints and "Esc" in hints
                assert str(page.query_one("#instruction", Static).content) == message
                await pilot.press("q", "Q")
                assert editor.value == "qQ"
            elif page.history:
                assert "Esc" in hints and page.history.body.has_focus
                assert page.history.body.render().plain == message
            elif message is not None:
                assert hints == "Esc Назад"
                assert not page.query(Input) and not page.query(Menu)
                content = (
                    page.queue.render() if page.queue else page.query_one(Information).render()
                )
                assert content.plain == message
                await pilot.press("enter", "down", "q", "Q")
            else:
                assert hints == "↑↓ Навигация    Enter Выбрать    Esc Назад"
                check_menu(app, CONVERTER if index == 2 else SETTINGS, 0)
                await pilot.press("q", "Q")
            assert app.screen is page
            await pilot.press("escape")
            assert app.screen is home and app.return_code is None
            check_menu(app, MAIN, index)

    asyncio.run(check())
    assert {p.name for p in data_root.iterdir()} == {"settings.json", "queue.db"}


@pytest.mark.parametrize(("index", "labels"), [(2, CONVERTER), (5, SETTINGS)])
def test_every_nested_item_and_back(index: int, labels: tuple[str, ...]) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press(*(["down"] * index), "enter")
            submenu = app.screen
            await pilot.press("up")
            check_menu(app, labels, len(labels) - 1)
            await pilot.press("down")
            check_menu(app, labels, 0)
            for i, title in enumerate(labels):
                await pilot.press("enter")
                assert len(app.screen_stack) == 3
                page = app.screen
                assert isinstance(page, Page)
                if page.converter:
                    await pilot.pause()
                    assert app.focused is page.converter.editor
                    assert app.t("convert.manual") in page.converter.body.render().plain
                    assert "Esc" in page.query_one(Shortcuts).render().plain
                elif page.section in FORMS:
                    assert page.query_one(TitleLine).render().plain.startswith(f"CVD  /  {title}")
                    assert app.focused is page.query_one(SettingsPanel).listing
                    assert "Esc Назад" in page.query_one(Shortcuts).render().plain
                else:
                    info = page.query_one(Information).render().plain
                    assert info.splitlines() == [title, "", "Недоступно в текущей версии"]
                    assert page.query_one(Shortcuts).render().plain == "Esc Назад"
                await pilot.press("escape")
                assert app.screen is submenu
                check_menu(app, labels, i)
                await pilot.press("down")
            await pilot.press("escape")
            check_menu(app, MAIN, index)

    asyncio.run(check())


def test_menu_does_not_accumulate_screens_or_use_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> Never:
        pytest.fail("Navigation attempted to use the network")

    async def check() -> None:
        # Install guards once asyncio has created its own local wake-up socket.
        monkeypatch.setattr(socket, "getaddrinfo", forbidden)
        monkeypatch.setattr(socket, "create_connection", forbidden)
        monkeypatch.setattr(socket.socket, "connect", forbidden)
        monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
        app = CvdApp()
        async with app.run_test() as pilot:
            home = app.screen
            for index in range(6):
                await pilot.press("enter", "escape")
                check_menu(app, MAIN, index)
                if index < 5:
                    await pilot.press("down")
            pages = weakref.WeakSet[Page]()
            for _ in range(10):
                await pilot.press("enter", "enter")
                assert len(app.screen_stack) == 3
                for page in app.screen_stack[1:]:
                    assert isinstance(page, Page)
                    pages.add(page)
                del page
                await pilot.press("escape", "escape")
                assert list(app.screen_stack) == [home]
                check_menu(app, MAIN, 5)
            await pilot.pause()
            gc.collect()
            assert not pages

    asyncio.run(check())


def test_typing_in_a_focused_field_does_not_quit() -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            # Only the test supplies an input. No link field is mounted by CVD.
            field = Input()
            await app.screen.mount(field)
            field.focus()
            await pilot.pause()
            await pilot.press("q", "Q")
            assert field.value == "qQ"
            assert app.return_code is None

    asyncio.run(check())


def test_service_shortcuts_and_nested_interrupt() -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            home = app.screen
            theme = app.theme
            await pilot.press("ctrl+p", "ctrl+q", "ctrl+t", "f1")
            assert not app.use_command_palette
            assert app.screen is home and app.theme == theme
            await pilot.press("down", "down", "enter", "enter", "ctrl+c")
            assert app.return_code == 130

    asyncio.run(check())


@pytest.mark.parametrize(("key", "letter"), [("alt+q", "q"), ("alt+shift+q", "Q")])
def test_console_letter_after_escape(key: str, letter: str) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            await pilot.press("enter")
            app.post_message(events.Key(key, letter))
            await pilot.pause()
            assert len(app.screen_stack) == 2
            await pilot.press("escape")
            app.post_message(events.Key(key, letter))
            await pilot.pause()
            assert app.return_code == 0

    asyncio.run(check())


@pytest.mark.parametrize(
    ("keys", "code"),
    [(("escape",), 0), (("q",), 0), (("Q",), 0), (("ctrl+c",), 130), (("end", "up", "enter"), 0)],
)
def test_exit_keys(keys: tuple[str, ...], code: int) -> None:
    async def check() -> None:
        app = CvdApp()
        async with app.run_test() as pilot:
            await pilot.press(*keys)
            # Check before the context manager can shut down the app on its own.
            assert app.return_code == code
        assert not app.is_running
        assert app.return_code == code

    asyncio.run(check())
