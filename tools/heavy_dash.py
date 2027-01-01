"""Opt-in real DASH test. Requires at least 8 GiB free under work/."""

import json
import shutil
import tempfile
import time
from collections import Counter
from http.server import SimpleHTTPRequestHandler
from pathlib import Path

from exercise_cvd import Server, launch, tool
from measure_cvd import BASE, setup

MIB = 2**20


def digest(path: Path) -> bytes:
    return tool(
        "ffmpeg",
        "-xerror",
        "-i",
        path,
        "-map",
        "0:v",
        "-map",
        "0:a",
        "-c",
        "copy",
        "-f",
        "streamhash",
        "-hash",
        "sha256",
        "-",
    )


def run(folder: Path) -> None:
    free = shutil.disk_usage(folder).free
    if free < 8192 * MIB:
        raise RuntimeError("Less than 8 GiB free")
    setup(folder)
    root = folder / "origin"
    root.mkdir()
    seconds = 560
    tool(
        "ffmpeg",
        "-nostdin",
        "-n",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=1280x720:rate=30",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440",
        "-t",
        str(seconds),
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-qp",
        "0",
        "-threads",
        "4",
        "-g",
        "60",
        "-sc_threshold",
        "0",
        "-c:a",
        "aac",
        "-f",
        "dash",
        "-seg_duration",
        "2",
        "split.mpd",
        cwd=root,
    )
    sizes = {p.name: p.stat().st_size for p in root.glob("*.m4s")}
    video = ["init-stream0.m4s", *sorted(k for k in sizes if k.startswith("chunk-stream0-"))]
    offset = 0
    for target in video:
        if offset >= 40 * MIB:
            break
        offset += sizes[target]
    assert 40 * MIB <= offset < 50 * MIB
    size = sum(sizes.values())
    print(
        json.dumps(
            {
                "free": free,
                "source": size,
                "video": sum(sizes[k] for k in video),
                "target": target,
                "offset": offset,
                "segment": sizes[target],
            }
        ),
        flush=True,
    )
    assert 1024 * MIB <= size <= 2 * 1024 * MIB
    source_hash = digest(root / "split.mpd")
    print(source_hash.decode("ascii"), flush=True)
    hits: Counter[str] = Counter()
    analysis: Counter[str] = Counter()
    events: list[tuple[str, float, int, int]] = []
    cut = 98304

    class Handler(Server):
        def do_GET(self) -> None:
            key = self.path.lstrip("/")
            if key == "split.mpd" or "Lavf" in self.headers.get("User-Agent", ""):
                analysis[key] += 1
                SimpleHTTPRequestHandler.do_GET(self)
                return
            if key not in sizes:
                self.send_error(404)
                return
            hits[key] += 1
            header = self.headers.get("Range", "")
            start = int(header[6:].split("-")[0]) if header.startswith("bytes=") else 0
            partial = key == target and hits[key] == 1
            sent = cut if partial else sizes[key] - start
            events.append((key, time.monotonic(), start, sent))
            if partial:
                self.send_response(200)
                self.send_header("Content-Length", str(sizes[key]))
                self.end_headers()
                with (root / key).open("rb") as f:
                    self.wfile.write(f.read(cut))
                self.close_connection = True
            else:
                super().do_GET()

    start = time.monotonic()
    report = launch(folder, 0, Handler)
    elapsed = round(time.monotonic() - start, 2)
    result = folder / report["results"][0]
    duration = events[-1][1] - events[0][1]
    wire = sum(row[-1] for row in events)
    print(
        json.dumps(
            {
                "elapsed": elapsed,
                "seconds_to_last_get": round(duration, 3),
                "requests": len(events),
                "distinct": len(hits),
                "target_gets": hits[target],
                "ranges": [row[2] for row in events if row[0] == target],
                "analysis": analysis,
                "sent": wire,
                "final": result.stat().st_size,
                **report,
            }
        ),
        flush=True,
    )
    expected = Counter(dict.fromkeys(sizes, 1))
    expected[target] += 1
    assert hits == expected
    index = video.index(target)
    assert [row[0] for row in events[: index + 2]] == [*video[: index + 1], target]
    assert sum(row[-1] for row in events[:index]) == offset
    resume = events[index + 1][2]
    assert 0 <= resume <= cut and wire == size + cut - resume
    samples = [p[0] for p in report["progress"]]
    assert samples == sorted(samples) and max(samples) > 38944973
    probe = json.loads(
        tool(
            "ffprobe",
            "-show_entries",
            "format=duration:stream=codec_name,codec_type,width,height,r_frame_rate",
            "-of",
            "json",
            result,
        )
    )
    print(json.dumps(probe), flush=True)
    assert abs(float(probe["format"]["duration"]) - seconds) < 0.2
    v, a = probe["streams"]
    assert (v["codec_name"], v["height"], v["r_frame_rate"], a["codec_name"]) == (
        "h264",
        720,
        "30/1",
        "aac",
    )
    assert digest(result) == source_hash
    for at in (0, seconds // 2, seconds - 1):
        tool(
            "ffmpeg",
            "-xerror",
            "-ss",
            str(at),
            "-i",
            result,
            "-t",
            "0.5",
            "-map",
            "0:v",
            "-map",
            "0:a",
            "-f",
            "null",
            "-",
        )
    print("PASS DASH, both stream hashes, decode 0/middle/end, history", flush=True)


if __name__ == "__main__":
    BASE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=BASE) as tmp:
        run(Path(tmp))
