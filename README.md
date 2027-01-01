<img src="docs/assets/logo.png" width="72" alt="CVD">

# CVD · Console Video Downloader

[Русский](README-RU.md) · **Minimal 1.0.0-rc.8** · Windows x64 · [Release notes](packaging/RELEASE-NOTES.md)

Download video or audio from a single link, or convert files on your PC. Pick a quality, add the job to the queue and keep using the menu. If you already have the video, choose **Converter → Extract audio** to save its soundtrack locally.

> Pre-release for Windows x64 testing. The executable is unsigned.

![CVD main menu in a Windows console](packaging/screens/home-en.png)

## First launch

Under **Releases**, choose the **Windows-x64** download. The **Source** archive is for development.

1. Extract the **entire** `CVD-1.0.0-rc.8-Windows-x64.zip` into a new folder. When upgrading, first close CVD and back up `%LOCALAPPDATA%\CVD`. Keep the old program folder.
2. Run **Start-CVD.cmd**. It checks for two system libraries before starting CVD. If you see a message about VCRUNTIME140 or VCRUNTIME140_1, follow [Microsoft’s Visual C++ v14 x64 instructions](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist). You decide whether to install the Microsoft runtime.
3. Press **F2** for English, choose **Install automatically** and confirm. CVD downloads two archives from GitHub Releases and checks their SHA-256 hashes, the hashes of the extracted tools and all three versions. Esc cancels the download. For offline setup, choose **Install from archives** and select the folder with both original ZIPs.
4. Choose the app language and destination folder. Open **Download video**, paste an HTTP(S) link, press Enter and choose a quality. Select **Open folder** once CVD has verified the file.

**Requirements.** CVD targets Windows 10 and 11 x64. This candidate was tested on Windows 10 x64 with the VC++ runtime installed. Clean installations of both operating systems still need testing. Python is bundled. Allow about 156 MiB of network traffic for the tools, plus free space for extraction, source tracks and output. CVD leaves the system PATH unchanged.

## What you can do

| Task | Options |
| --- | --- |
| Video | Choose a quality offered by the source, MP4 or original streams. CVD copies compatible streams without re-encoding. |
| Audio | Keep the original track or select MP3. Higher bitrates cannot restore lost detail. |
| Queue | Run up to ten downloads concurrently, pause supported streams, save jobs and retry after errors. |
| Converter | MP4, MKV, WebM, audio formats, compression, resolution and frame rate. H.264 can use the CPU or a compatible NVENC, AMF or Quick Sync encoder. |
| Preferences | English or Russian, themes, motion controls, proxy, DNS and per-job speed limits. |

![File conversion options in CVD](packaging/screens/converter-en.png)

## Keyboard controls

| Keys | Action |
| --- | --- |
| ↑ ↓ · Home · End | Move through a list |
| Enter · Esc | Select or go back |
| Ctrl+V · Shift+Insert | Paste a link if your terminal forwards the shortcut |
| P · R · X | In the queue, pause or resume, retry a failed job or request cancellation |
| Delete | Remove a finished entry from the queue after confirmation. The file stays on disk. |

To inspect available formats, open PowerShell in the CVD folder and run the following commands. Use a link you have permission to download.

```powershell
$url = Read-Host 'Link'
.\CVD.exe --list --details "$url"
```

## Limitations and privacy

- Availability depends on the website, region, network and individual recording. Playlists, live streams and DRM-protected media are unsupported. Respect the rights holder’s permissions and the terms of each service.
- Resuming a direct stream requires valid HTTP ranges, the full size and a strong ETag. If a temporary URL changes, CVD also checks source details and the bytes preceding the interruption. It will refuse to combine uncertain data. Use the menu queue for recovery between sessions. If audio fails, the CLI reports the path of any complete video track it saved.
- Settings, the queue, history and tools live in `%LOCALAPPDATA%\CVD`. Your files go to the folder you select. You can turn history off in Settings. Keep the profile and token-bearing links private. CVD does not read browser data or send telemetry.
- A site or software provider you contact can see your IP or proxy address. With automatic DNS enabled, a failed system lookup may send a public host name to Cloudflare or Google.

## Troubleshooting

- **CVD does not start.** Run `Start-CVD.cmd` from the extracted folder. If it reports a missing library, follow the Microsoft instructions above.
- **Setup failed.** Check free space and access to GitHub Releases. Retry or place both original ZIPs in the same folder and use offline setup. Keep hash verification enabled.
- **A link fails.** Check whether the content is available and permitted. HTTP 403 means the source refused access. CVD cannot remove access restrictions.

## Components and licensing

Minimal obtains external tools directly from their providers. Their licenses and [GitHub’s terms](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service) apply separately. CVD does not accept agreements for you.

- [GyanD · FFmpeg and FFprobe Essentials 9.1](https://github.com/GyanD/codexffmpeg/releases/tag/9.1) · `ffmpeg-9.1-essentials_build.zip`, SHA-256 `b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd`, GPL v3 or later.
- [denoland · Deno 2.9.9](https://github.com/denoland/deno/releases/tag/v2.9.9) · `deno-x86_64-pc-windows-msvc.zip`, SHA-256 `efdeb5d780faba02b4af2dddaaae6b360c188f97f0e43774df56e0240b7aeade`, [MIT](https://github.com/denoland/deno/blob/v2.9.9/LICENSE.md) and third-party terms.

Run `.\CVD.exe --check-bundle` after setup. Run `.\CVD.exe --licenses` or read [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt). The Windows ZIP includes the certifi source archive and the modified `tlds.txt` domain list under [MPL 2.0](https://www.mozilla.org/en-US/MPL/2.0/). Keep those files with the notices.

Original CVD code is free software under the [GNU GPL version 3](LICENSE) only (SPDX `GPL-3.0-only`), without warranty to the extent permitted by law. Third-party terms remain in effect. Get `CVD-1.0.0-rc.8-Source.zip` alongside the Windows ZIP for corresponding source, pinned dependencies and build instructions. See [SOURCE.md](packaging/SOURCE.md).

## Support the project

CVD is free. If you would like to contribute, [support CVD on Boosty](https://boosty.to/jimmy2/donate). **Support the project** below Exit opens the page in your default browser. Donations are optional and unlock no extra features.

## Build from source

Use Windows x64, CPython 3.14.4 x64 and uv. Run `python packaging/build.py` from a fresh source tree. It creates a separate environment and checks both executables. [Build and verification](docs/BUILD.md) · [Architecture (RU)](docs/ARCHITECTURE.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)
