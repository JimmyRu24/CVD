"""Optional external process observer using an existing psutil installation."""

import importlib
import json
import os
import sys
import time
from collections import Counter
from contextlib import suppress


def main(pid: int) -> None:
    if site := os.getenv("CVD_PSUTIL_SITE"):
        sys.path.append(site)
    ps = importlib.import_module("psutil")
    root = ps.Process(pid)
    maxima: dict[str, Counter[str]] = {}
    cpu: dict[tuple[str, int], float] = {}
    live = set()
    samples = []
    start = time.monotonic()
    while root.is_running():
        try:
            children = root.children(recursive=True)
        except ps.NoSuchProcess:
            break
        live.update(children)
        groups: dict[str, Counter[str]] = {}
        for p in [root, *children]:
            with suppress(ps.NoSuchProcess, ps.AccessDenied), p.oneshot():
                role = (
                    "launcher"
                    if p == root
                    else "ui"
                    if p.ppid() == pid
                    else p.name().lower().split(".")[0]
                )
                times = p.cpu_times()
                cpu[role, p.pid] = times.user + times.system
                info = Counter(
                    {
                        "ws": p.memory_info().rss,
                        "threads": p.num_threads(),
                        "handles": p.num_handles(),
                        "processes": 1,
                    }
                )
                for key in (role, "tree"):
                    groups.setdefault(key, Counter()).update(info)
        for key, row in groups.items():
            maxima.setdefault(key, Counter()).__ior__(row)
        samples.append(groups.get("tree", Counter())["ws"])
        time.sleep(0.05)
    elapsed = time.monotonic() - start
    stats = {}
    for key, row in maxima.items():
        seconds = sum(v for (name, _), v in cpu.items() if key in (name, "tree"))
        stats[key] = dict(
            row,
            ws=round(row["ws"] / 2**20, 1),
            cpu_s=round(seconds, 2),
            cpu_pct=round(100 * seconds / elapsed, 1),
        )
    print(
        json.dumps(
            {
                "seconds": round(elapsed, 2),
                "maximum": stats,
                "left": sum(p.is_running() for p in live),
                "samples": len(samples),
                "tree_mib": [round(x / 2**20, 1) for x in samples[::10]],
            }
        )
    )


if __name__ == "__main__":
    main(int(sys.argv[1]))
