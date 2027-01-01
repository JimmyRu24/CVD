"""Repeatable local launch and Textual measurements. Run with the project Python."""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "work" / "stage11"


def isolate(folder: Path) -> dict[str, str]:
    env = dict(
        os.environ,
        LOCALAPPDATA=str(folder),
        HOME=str(folder),
        APPDATA=str(folder),
        WIN_PD_OVERRIDE_DOWNLOADS=str(folder),
        USERPROFILE=str(folder),
        TERM="xterm-256color",
        COLORFGBG="15;0",
        TEXTUAL_COLOR_SYSTEM="truecolor",
    )
    env.pop("NO_COLOR", None)
    return env


def setup(folder: Path) -> None:
    from cvd.settings import Settings, Theme

    data = folder / "CVD"
    data.mkdir()
    (data / "settings.json").write_bytes(
        Settings(download_directory=folder, theme=Theme.BLACK).encode()
    )


def resources() -> dict[str, float]:
    import ctypes as c
    from ctypes import wintypes as w

    class Counters(c.Structure):
        _fields_ = [
            ("size", w.DWORD),
            ("faults", w.DWORD),
            ("peak", c.c_size_t),
            ("ws", c.c_size_t),
            ("other", c.c_size_t * 6),
        ]

    kernel = c.WinDLL("kernel32")
    h = w.HANDLE(-1)
    memory = Counters()
    count = w.DWORD()
    assert c.WinDLL("psapi").GetProcessMemoryInfo(h, c.byref(memory), c.sizeof(memory))
    assert kernel.GetProcessHandleCount(h, c.byref(count))
    return {
        "ws": round(memory.ws / 2**20, 2),
        "peak": round(memory.peak / 2**20, 2),
        "handles": count.value,
    }


def probe(start: float) -> None:
    import asyncio
    from uuid import uuid4

    from cvd.history import History
    from cvd.logo.animation import Animation, Mode, Pose
    from cvd.media.models import Progress, Request, Stage, Update
    from cvd.paths import AppPaths
    from cvd.tui import CvdApp
    from cvd.tui.history import HistoryPanel
    from cvd.tui.session import Item
    from cvd.tui.transfer import Transfer
    from cvd.tui.widgets import Menu

    class Tracked(Animation):
        menu_frames = 0

        def advance(self) -> Pose:
            pose = super().advance()
            self.menu_frames += int(pose.mode is Mode.MENU)
            return pose

    values: dict[str, object] = {}

    def ms(t: float) -> float:
        return round((time.perf_counter() - t) * 1000, 2)

    async def run() -> None:
        animation = Tracked()
        app = CvdApp(animation=animation)
        async with app.run_test(size=(112, 36)) as pilot:
            menu = app.screen.query_one(Menu)
            assert (
                menu.has_focus
                and menu.render().plain
                and app.session.archive
                and app.session.archive.loaded
            )
            values["ready_ms"] = ms(start)
            values["start"] = resources()

            async def window(name: str, seconds: float) -> None:
                t = time.perf_counter()
                cpu = time.process_time()
                await asyncio.sleep(seconds)
                values[name] = dict(
                    cpu=round(100 * (time.process_time() - cpu) / (time.perf_counter() - t), 2),
                    **resources(),
                )

            await window("idle", 2.65)
            values["menu_frames"] = animation.menu_frames
            assert animation.menu_frames, (
                app.no_color,
                app.console.color_system,
                app._logo_timer,
                app.animation.pose,
            )
            app.animation.set_busy(True)
            app.refresh_logo()
            await window("motion", 2.0)
            assert app.animation.busy and app.animation.pose.mode is Mode.MENU
            app.animation.set_busy(False)
            app.refresh_logo()
            await asyncio.sleep(0.7)

            db = History(AppPaths.discover().history)

            def populate() -> None:
                with db.connection(write=True) as conn:
                    conn.executemany(
                        "INSERT INTO results(uid,utc,name,kind,source,size,"
                        "proof,video,audio,terms) "
                        "VALUES(?,?,?,'video','web',1,x'00','','',?)",
                        (
                            (
                                str(uuid4()),
                                1700000000000000 + n,
                                f"clip-{n:05d}.mp4",
                                f"clip-{n:05d}.mp4",
                            )
                            for n in range(10000)
                        ),
                    )

            await asyncio.to_thread(populate)
            samples = []
            for _ in range(15):
                mark = time.perf_counter()
                assert db.page("clip-0", cursor=9999).total == 10000
                samples.append(ms(mark))
            values["query_ms"] = median(samples)
            await pilot.press("end", "up", "up")
            changes = []
            searches = []
            for _ in range(3):
                mark = time.perf_counter()
                await pilot.press("enter")
                panel = app.screen.query_one(HistoryPanel)
                if panel.pending:
                    await panel.pending
                await pilot.pause(0)
                assert panel.page.total == 10000 and panel.body.render().plain
                changes.append(ms(mark))
                await pilot.press("slash")
                mark = time.perf_counter()
                await pilot.press("9")
                async with asyncio.timeout(4):
                    while panel.reading or panel.page.total != 3439:
                        await pilot.pause(0.005)
                await pilot.pause(0)
                assert panel.body.render().plain
                searches.append(ms(mark))
                await pilot.press("escape")
                while app.screen.query(HistoryPanel):
                    await pilot.press("escape")
            values["screen_ms"] = median(changes)
            values["search_ms"] = median(searches)
            transfer = Transfer(Request("http://127.0.0.1/unused"), None, app.session.deliver)
            item = Item(transfer, update=Update(Stage.VIDEO))
            transfer.stage = Stage.VIDEO
            app.session.active.add(item)
            stop = asyncio.Event()

            async def events() -> None:
                n = 0
                while not stop.is_set():
                    for _ in range(200):
                        n += 1
                        transfer.progress(Progress(transfer.job, Update(Stage.VIDEO, n)))
                    await asyncio.sleep(0.01)
                values["events"] = n

            keys = []
            load = asyncio.create_task(events())
            try:
                for key in ["down", "up"] * 6:
                    before = menu.render().plain
                    mark = time.perf_counter()
                    await pilot.press(key)
                    await pilot.pause(0)
                    assert before != menu.render().plain
                    keys.append(ms(mark))
            finally:
                stop.set()
                await load
                app.session.active.discard(item)
            values["key_ms"] = median(keys)
            values["key_max_ms"] = max(keys)
            values["end"] = resources()
            values["timers"] = len(app._timers)

    asyncio.run(run())
    print(json.dumps(values))


def main() -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    for _ in range(3):
        with tempfile.TemporaryDirectory(dir=BASE) as root:
            folder = Path(root)
            env = isolate(folder)
            setup(folder)
            durations = []
            for _ in range(3):
                t = time.perf_counter()
                out = subprocess.check_output(
                    [Path(sys.executable).with_name("cvd.exe"), "--version"],
                    cwd=folder,
                    env=env,
                    timeout=10,
                )
                durations.append(round(1000 * (time.perf_counter() - t), 2))
                assert out.startswith(b"CVD ")
            started = time.perf_counter()
            output = subprocess.check_output(
                [sys.executable, __file__, "probe", str(started)], env=env, cwd=folder, timeout=50
            )
            print(json.dumps({"version_ms": durations, **json.loads(output)}), flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "probe":
        assert Path.cwd().parent == BASE and Path(os.environ["LOCALAPPDATA"]) == Path.cwd()
        probe(float(sys.argv[2]))
    else:
        main()
