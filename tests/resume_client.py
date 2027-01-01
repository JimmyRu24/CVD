"""Subprocess entry point for real queue recovery tests."""

import asyncio
import sys
from collections.abc import Callable
from pathlib import Path

from cvd.tui import CvdApp
from cvd.tui.download import DownloadPanel
from cvd.tui.queue import QueuePanel
from cvd.tui.transfer import View


async def main(mode: str, base: str) -> None:
    app = CvdApp()
    async with app.run_test(size=(80, 24)) as pilot:
        s = app.session

        async def until(check: Callable[[], bool]) -> None:
            async with asyncio.timeout(25):
                while not check():
                    for job in s.items.values():
                        assert job.view != View.FAILED, job.failure
                    await pilot.pause(0.05)

        if mode in ("begin", "crash", "disconnect"):
            await pilot.press("enter")
            panel = app.screen.query_one(DownloadPanel)
            panel.editor.value = base + "first.mp4?token=private62"
            await pilot.press("enter")
            await until(lambda: panel.view in (View.VIDEO, View.FAILED))
            assert panel.view == View.VIDEO, panel.failure
            await pilot.press("enter")
            assert panel.item
            item = panel.item
            if mode == "disconnect":
                await until(lambda: item.view == View.FAILED)
                assert not s.active
                assert item.transfer.stop.work and item.transfer.stop.work.can_resume
                assert item.transfer.stop.work.points[-1].offset == 4 * 1024**2
                await pilot.press("escape", "q")
                return
            await until(lambda: item.update.resumable)
            if mode == "crash":
                await asyncio.to_thread(Path("kill-ready").touch)
                await asyncio.Event().wait()
            await pilot.press("P", "p")
            await until(lambda: item.view == View.PAUSED)
            assert not s.active and not item.operation and not app.animation.busy
            await pilot.press("escape", "escape", "q", "down", "enter")
            await until(lambda: app.return_code is not None)
            assert app.return_code == 0
        else:
            await pilot.press("down", "down", "down", "enter")
            queue = app.screen.query_one(QueuePanel)
            assert queue.dialog == "restore" and queue.restore_index == 0
            item = next(iter(s.items.values()))
            expected = {"retry": View.FAILED, "resume": View.PAUSED, "recover": View.HELD}
            assert item.view == expected[mode], item.view
            assert not s.active
            await asyncio.to_thread(Path("prompt").touch)
            async with asyncio.timeout(15):
                while not await asyncio.to_thread(Path("go").exists):
                    await pilot.pause(0.05)
            if mode == "retry":
                await pilot.press("enter", "r")
            elif mode == "resume":
                await pilot.press("down", "enter")
                assert not s.active and item.view == View.PAUSED
                await pilot.press("p")
            else:
                await pilot.press("down", "enter")
            await until(lambda: item.finished or item.view == View.RESTART)
            assert item.result and str(item.view) == View.DONE, (item.view, item.failure)
            await pilot.press("escape", "q")


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
