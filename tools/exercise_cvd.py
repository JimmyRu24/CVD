"""Independent loopback server and Pilot client for queue and DASH tests."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from measure_cvd import BASE, isolate, resources, setup

from cvd.media.binaries import directory


def tool(name: str, *args: str | Path, cwd: Path | None = None) -> bytes:
    return subprocess.check_output(
        [directory() / (name + ".exe"), "-v", "error", *args], timeout=300, cwd=cwd
    )


async def client(url: str, limit: int) -> None:
    from unittest.mock import patch

    from cvd.history import History
    from cvd.media.models import Stage
    from cvd.paths import AppPaths
    from cvd.settings import Language
    from cvd.tui import CvdApp
    from cvd.tui.converter import ConversionPanel, Step
    from cvd.tui.download import DownloadPanel
    from cvd.tui.history import HistoryPanel
    from cvd.tui.transfer import View

    app = CvdApp()
    session = app.session
    started = time.monotonic()
    async with app.run_test(size=(112, 36)) as pilot:
        session.set_limit(limit or 1)
        high = 0
        progress: list[tuple[int, float, float]] = []
        stages: list[Stage] = []

        def sample() -> None:
            nonlocal high
            high = max(high, len(session.active))
            assert high <= max(limit, 1)
            for item in session.items.values():
                if item.failure and item.view != View.CANCELLED:
                    raise AssertionError((item.view, item.failure.reason, item.failure.detail))
                if not limit:
                    update = item.update
                    if not stages or stages[-1] != update.stage:
                        stages.append(update.stage)
                    if (
                        update.stage == Stage.VIDEO
                        and update.downloaded
                        and (not progress or update.downloaded != progress[-1][0])
                    ):
                        progress.append(
                            (
                                update.downloaded,
                                round(time.monotonic() - started, 3),
                                resources()["ws"],
                            )
                        )

        async def until(check: Callable[[], bool]) -> None:
            async with asyncio.timeout(240):
                while not check():
                    sample()
                    await asyncio.sleep(0.025)
                sample()

        for n in range(limit + 2 if limit else 1):
            await pilot.press("home", "enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = url + (f"{n}.mp4" if limit else "split.mpd")
            await pilot.press("enter")

            def ready(p: DownloadPanel = panel) -> bool:
                assert not p.failure, p.failure
                return p.view == View.VIDEO

            await until(ready)
            await pilot.press("enter")
            if limit:

                def admitted(p: DownloadPanel = panel) -> bool:
                    return p.view == View.QUEUED or p.update.resumable

                await until(admitted)
                await pilot.press("escape", "escape")
        jobs = list(session.items.values())
        if limit:
            assert high == limit and list(session.waiting) == jobs[-2:]
            for width in (72, 130, 86, 112):
                await pilot.resize_terminal(width, 36)
            session.toggle(jobs[0])
            await until(lambda: jobs[0].view == View.PAUSED and jobs[-2] in session.active)
            session.cancel(jobs[1])
            await until(lambda: jobs[1].view == View.CANCELLED and jobs[-1] in session.active)
            session.toggle(jobs[0])
            if os.environ.get("CVD_CYCLE"):
                source = str(Path.cwd() / "origin" / "source.mp4")
                with patch("cvd.folders.choose_file", return_value=source):
                    await pilot.press(
                        "home", "down", "down", "enter", "down", "down", "down", "enter"
                    )
                    panel_c = app.screen.query_one(ConversionPanel)
                    await until(lambda: panel_c.step == Step.OPTIONS)
                await pilot.press("enter", "enter")
                await until(lambda: panel_c.step in (Step.DONE, Step.LARGER, Step.FAILED))
                if panel_c.step == Step.LARGER:
                    await pilot.press("down", "enter")
                    await until(lambda: panel_c.step == Step.DONE)
                assert panel_c.result and session.active
                await pilot.press("down", "down", "down", "enter")
                await pilot.press("end", "up", "up", "enter", "slash", "m", "p", "4")
                history = app.screen.query_one(HistoryPanel)
                await until(lambda: not history.reading and history.page.total == 1)
                await pilot.press("escape")
                while app.screen.query(HistoryPanel):
                    await pilot.press("escape")
                await pilot.press("end", "up", "enter", "enter", "down", "enter")
                await until(lambda: app.language == Language.EN)
                await pilot.press("escape", "q", "down", "enter")
                assert app._exit_task
                await app._exit_task
                assert app.return_code == 0
                return
            await asyncio.to_thread(Path("release").touch)
        await until(lambda: all(j.finished for j in jobs))
        assert not session.active and not session.waiting
        results = [j.result.path.name for j in jobs if j.result]
        assert len(set(results)) == len(results) == limit + 1
        db = History(AppPaths.discover().history)
        assert (await asyncio.to_thread(db.page)).total == len(results)
        await pilot.pause(0.8)
        print(
            json.dumps(
                {
                    "high": high,
                    "results": results,
                    "stages": stages,
                    "progress": progress,
                    "timers": len(app._timers),
                    "memory": resources(),
                }
            ),
            flush=True,
        )
        await pilot.press("q")


async def restore(limit: int) -> None:
    from cvd.history import History
    from cvd.paths import AppPaths
    from cvd.settings import Language
    from cvd.tui import CvdApp
    from cvd.tui.transfer import View

    await asyncio.to_thread(Path("release").touch)
    app = CvdApp()
    async with app.run_test(size=(112, 36)) as pilot:
        items = list(app.session.items.values())
        assert len(items) == limit + 1 and all(i.view == View.HELD for i in items)
        assert app.language == Language.EN
        await pilot.press("down", "enter")
        async with asyncio.timeout(60):
            while not all(i.finished for i in items):
                assert not any(i.failure for i in items)
                await pilot.pause(0.05)
        expected = await asyncio.to_thread((Path("origin") / "source.mp4").read_bytes)
        for item in items:
            assert item.result and await asyncio.to_thread(item.result.path.read_bytes) == expected
        db = History(AppPaths.discover().history)
        assert (await asyncio.to_thread(db.page)).total == limit + 2
        assert not app.session.active and not app.session.waiting
        await pilot.pause(1)
        print(
            json.dumps({"restored": len(items), "history": limit + 2, "timers": len(app._timers)})
        )
        await pilot.press("q")


class Server(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        key = self.path.lstrip("/")
        if "/" in key or "\\" in key or not key or key.startswith("."):
            self.send_error(404)
            return
        header = self.headers.get("Range", "")
        role = "probe" if "Lavf" in self.headers.get("User-Agent", "") else "request"
        root = Path(self.directory)
        if key.endswith(".mp4"):
            key = "source.mp4"
        path = root / key
        length = path.stat().st_size
        start = int(header[6:].split("-")[0]) if header.startswith("bytes=") else 0
        self.send_response(206 if header else 200)
        self.send_header("Content-Length", str(length - start))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", '"stable"')
        self.send_header(
            "Content-Type", "application/dash+xml" if key.endswith(".mpd") else "video/mp4"
        )
        if header:
            self.send_header("Content-Range", f"bytes {start}-{length - 1}/{length}")
        self.end_headers()
        try:
            with path.open("rb") as f:
                f.seek(start)
                if key == "source.mp4" and header and not start and role == "request":
                    self.wfile.write(f.read(16384))
                    for _ in range(150):
                        if (root.parent / "release").exists():
                            break
                        time.sleep(0.4)
                        self.wfile.write(f.read(512))
                self.copyfile(f, self.wfile)
        except OSError:
            pass


def launch(folder: Path, limit: int, handler: type[Server]) -> dict[str, Any]:
    root = folder / "origin"
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(handler, directory=str(root))) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/"
        try:
            with subprocess.Popen(
                [sys.executable, __file__, "client", url, str(limit)],
                env=isolate(folder),
                cwd=folder,
                stdout=subprocess.PIPE,
            ) as child:
                watch = None
                try:
                    if interpreter := os.getenv("CVD_OBSERVER"):
                        watch = subprocess.Popen(
                            [
                                interpreter,
                                "-I",
                                Path(__file__).with_name("watch_cvd.py"),
                                str(child.pid),
                            ],
                            stdout=subprocess.PIPE,
                            env=isolate(folder),
                            cwd=folder,
                        )
                    raw, _ = child.communicate(timeout=480)
                    assert child.returncode == 0
                finally:
                    if child.poll() is None:
                        child.kill()
                    if watch:
                        observation = json.loads(watch.communicate(timeout=15)[0])
                        print(json.dumps(observation), flush=True)
                        assert observation["left"] == 0
            return dict(json.loads(raw))
        finally:
            server.shutdown()
            thread.join()


def queue(limit: int) -> None:
    with tempfile.TemporaryDirectory(dir=BASE) as tmp:
        folder = Path(tmp)
        setup(folder)
        root = folder / "origin"
        root.mkdir()
        tool(
            "ffmpeg",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=480x270:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "5",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            root / "source.mp4",
        )
        print(json.dumps(launch(folder, limit, Server)), flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "client":
        assert Path.cwd().parent == BASE and Path(os.environ["LOCALAPPDATA"]) == Path.cwd()
        asyncio.run(client(sys.argv[2], int(sys.argv[3])))
        if int(sys.argv[3]) and os.environ.get("CVD_CYCLE"):
            asyncio.run(restore(int(sys.argv[3])))
    else:
        BASE.mkdir(parents=True, exist_ok=True)
        for size in (3, 3) if os.environ.get("CVD_CYCLE") else (1, 3, 10):
            queue(size)
