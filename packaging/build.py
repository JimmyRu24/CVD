"""Build the portable Windows binary with a separate, locked uv environment."""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from release_checks import inputs

root = Path(__file__).resolve().parents[1]
work = root / "work/production"
# Never recycle an old virtual environment, spec cache, output or receipt.
work.mkdir(parents=True, exist_ok=False)
(work / "CVD-BUILD.json").write_text(
    json.dumps({"id": uuid.uuid4().hex, "inputs": inputs(root)}, sort_keys=True), encoding="utf8"
)
env = work / ".venv"
for folder in ("tmp", "local"):
    (work / folder).mkdir(parents=True, exist_ok=True)
os.chdir(root)
os.environ.update(
    UV_CACHE_DIR=str(root / "work/uv-cache"),
    UV_PROJECT_ENVIRONMENT=str(env),
    UV_PYTHON_DOWNLOADS="never",
    PYINSTALLER_CONFIG_DIR=str(work / "cache"),
    PYTHONUTF8="1",
    PYTHONNOUSERSITE="1",
    APPDATA=str(work / "local"),
    LOCALAPPDATA=str(work / "local"),
    TEMP=str(work / "tmp"),
    TMP=str(work / "tmp"),
)
os.environ.pop("PYTHONPATH", None)
py = env / "Scripts/python.exe"
subprocess.run(
    [
        "uv",
        "sync",
        "--locked",
        "--group",
        "build",
        "--python",
        sys.executable if sys.version_info[:2] == (3, 14) else "3.14",
    ],
    check=True,
)
for script in ("tools/setup_media_dependencies.py", "packaging/notices.py"):
    subprocess.run([py, script], check=True)
subprocess.run(
    [
        py,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--distpath",
        work / "dist",
        "--workpath",
        work / "build",
        "packaging/CVD.spec",
    ],
    check=True,
)
subprocess.run([py, "packaging/release_checks.py", root], check=True)
