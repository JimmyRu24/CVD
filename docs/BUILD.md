# Windows x64 · Build and verification

Reference environment: Windows 10 x64 build 19045, CPython 3.14.4 x64 from python-build-standalone 20260414, uv 0.11.7, PyInstaller 6.22.3. Use a short fresh path. Run PowerShell from the extracted source root. The system needs the Microsoft VC++ x64 v14 runtime. Check that `python --version` selects 3.14.4. No developer's working folder, global package installation or change to PATH is required.

## Build both executables

```powershell
$env:UV_CACHE_DIR = Join-Path $PWD 'work\uv-cache'
$env:UV_PYTHON_DOWNLOADS = 'never'
uv lock --check
python packaging/build.py
$py = '.\work\production\.venv\Scripts\python.exe'
uv pip check --python $py
.\work\production\dist\CVD-minimal.exe --version
.\work\production\dist\CVD.exe --check-bundle
```

The build requires access to the locked Python packages and two official media tool archives, or verified caches. The script creates a new `work/production` and refuses to reuse it. Keep previous builds elsewhere and start again in a fresh source copy. It installs the locked build group, checks the tools, generates notices and builds both variants. The Standalone executable is for local use only. Its third-party source requirements differ from Minimal.

The build records its identifier and hashes of code, resources, manifest, lock and license inside the images. Windows uses the first three semantic numbers plus a revision. Alpha, beta and RC use serials 1–19999 with offsets 0, 20000 and 40000 respectively. Stable uses 65535. For example, RC8 is 1.0.0.40008 and stable is 1.0.0.65535. The displayed string stays semantic. The spec sets the prerelease flag only for candidates. Independent builds need not be byte-identical. Compare versions, source hashes, package contents, component versions and test results. A local build receipt is a consistency check, not a publisher signature.

## Verify the code

```powershell
$env:LOCALAPPDATA = Join-Path $PWD 'work\production\local'
$ruff = '.\work\production\.venv\Scripts\ruff.exe'
& $ruff check src tests tools packaging release.py
& $ruff format --check src tests tools packaging release.py
& $py -m mypy
& $py -m pytest -q
```

## Package Minimal and its source

```powershell
& $py release.py .\third-party-sources .\outputs\candidate
Get-FileHash .\outputs\candidate\Public\*.zip -Algorithm SHA256
```

Use a new output directory. The complete **Source** ZIP includes the dependency sources in `third-party-sources`. Nine upstream archives with sample credentials are under `filtered/`. Each records the removed test fixtures or redacted examples in CVD-SOURCE-CHANGES.txt. Production modules and build scripts are unchanged. Repackaging or running the original upstream test suites requires pristine archives. The release script retrieves missing originals from [source-lock.json](../packaging/source-lock.json), verifies their SHA-256 and applies the same exclusions. This extra step is not required for the Windows executable build. Stop on any mismatch. The source archives allow inspection and modification of the dependencies. The normal Windows build uses locked wheels, not a native rebuild of every upstream package. Follow the build files inside each upstream source archive for native changes. Build a replacement package, update the corresponding pin, source hashes and notices, and rebuild from a clean tree. No signing key is required. See [Distribution](../packaging/DISTRIBUTION.md) for the licensing boundary.

The packager validates metadata, the Minimal marker, the embedded license and exact notices, the receipt, docs, and executable bytes. It writes the repository tree under GitHub and release assets under Public. Keep both ZIPs together. Extract the Windows ZIP into a new directory and use Start-CVD.cmd. To check a modified build, run it from its own directory with a fresh test profile and test media. Back up the entire CVD profile before switching versions.

## Обновление yt-dlp

Проверьте официальную версию, журнал изменений и лицензии. Обновите точное ограничение в pyproject.toml и выполните `uv lock --upgrade-package yt-dlp`. Проверьте согласованность yt-dlp-ejs, Deno, обработчиков и закреплённых исходников, включая JS. Обновите список исходников и уведомления. Соберите в новой папке, выполните проверки выше, проверьте разрешённый пример и обновление с предыдущей версии. Автоматического обновления движка нет.
