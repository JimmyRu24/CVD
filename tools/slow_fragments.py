"""Run real socket delays concurrently, outside the default suite."""

import contextlib
import itertools
import json
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from exercise_cvd import Server, tool
from measure_cvd import BASE, isolate, setup


def trial(hls: bool, delay: int) -> None:
    with tempfile.TemporaryDirectory(dir=BASE) as tmp:
        folder = Path(tmp)
        setup(folder)
        root = folder / "origin"
        root.mkdir()
        name = "split.m3u8" if hls else "split.mpd"
        tool(
            "ffmpeg",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "3",
            "-c:v",
            "libx264",
            "-g",
            "25",
            "-c:a",
            "aac",
            *(["-f", "hls", "-hls_time", "1"] if hls else ["-f", "dash", "-seg_duration", "1"]),
            name,
            cwd=root,
        )
        if hls:
            name = "master.m3u8"
            (root / name).write_text(
                "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=400000,"
                'RESOLUTION=320x180,CODECS="avc1.64000d,mp4a.40.2"\nsplit.m3u8\n',
                encoding="ascii",
            )
        target = "/split1.ts" if hls else "/chunk-stream0-00002.m4s"
        hits: list[float] = []

        class Handler(Server):
            def do_GET(self) -> None:
                if self.path == target:
                    hits.append(time.monotonic())
                    if len(hits) <= 3:
                        time.sleep(delay)
                with contextlib.suppress(OSError):
                    SimpleHTTPRequestHandler.do_GET(self)

        with ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(root))) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                result = subprocess.run(
                    [
                        Path(sys.executable).with_name("cvd.exe"),
                        "-q",
                        "best",
                        f"http://127.0.0.1:{server.server_port}/{name}",
                    ],
                    env=isolate(folder),
                    cwd=folder,
                    timeout=150,
                    capture_output=True,
                )
            finally:
                server.shutdown()
                thread.join()
        intervals = [round(t - hits[0], 2) for t in hits]
        print(
            json.dumps(
                {"manifest": name, "delay": delay, "times": intervals, "code": result.returncode}
            ),
            flush=True,
        )
        assert result.returncode == 0, result.stderr.decode("utf8", "replace")[-200:]
        assert len(hits) == (1 if delay < 30 else 4)
        assert all(29.5 < b - a < 32 for a, b in itertools.pairwise(hits))
        (path,) = folder.glob("*.mp4")
        tool("ffmpeg", "-xerror", "-i", path, "-f", "null", "-")


def watchdog() -> None:
    """Hold an actual worker at recv() without sending it a URL or heartbeats."""
    import os
    from multiprocessing import active_children

    from cvd.media import process
    from cvd.media.models import DownloadError, Reason

    with tempfile.TemporaryDirectory(dir=BASE) as root:
        os.environ.update(isolate(Path(root)))
        start = time.monotonic()
        try:
            with process.worker() as channel:
                process.receive(channel, threading.Event(), lambda _: None)
        except DownloadError as error:
            assert error.reason == Reason.TIMEOUT
        else:
            raise AssertionError("A silent worker unexpectedly completed")
        elapsed = time.monotonic() - start
        assert 90 <= elapsed < 100 and not active_children()
        print(json.dumps({"silent_worker_s": round(elapsed, 2), "left": 0}))


if __name__ == "__main__":
    BASE.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:] == ["--watchdog"]:
        watchdog()
        raise SystemExit(0)
    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(trial, hls, delay) for hls in (True, False) for delay in (17, 33)]
        for job in jobs:
            job.result()
