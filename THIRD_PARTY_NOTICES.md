# Third-party notices

The application's own source code is licensed under the MIT License; see `LICENSE`.

The application and its build process use the following direct third-party packages. Their own license terms continue to apply:

| Package | Validated version | License |
| --- | ---: | --- |
| Python | 3.13 | Python Software Foundation License |
| PyInstaller | 6.19.0 | GPL-2.0-or-later with the PyInstaller bootloader exception |
| Pillow | 12.0.0 | MIT-CMU |
| pywebview | 6.2.1 | BSD-3-Clause |
| Bottle | 0.13.4 | MIT |
| proxy-tools | 0.1.0 | BSD-2-Clause |
| typing-extensions | 4.16.0 | PSF-2.0 |
| websocket-client | 1.9.0 | Apache-2.0 |
| pythonnet (Windows only) | 3.2.1 | MIT |
| clr-loader (Windows only) | 0.3.1 | MIT |
| PyObjC and the listed framework bindings (macOS only) | 12.2.1 | MIT |
| FFmpeg / ffmpeg.exe (Windows bundle only) | 9.0.2 essentials build | GPL-3.0-or-later |

## FFmpeg (Windows bundle)

The Windows release ships `bin\ffmpeg.exe` so that video covers can be generated on machines without ffmpeg installed. It is a separate executable invoked as a child process; the application does not link against its libraries and does not modify it. The exact archive is pinned in `scripts/fetch_windows_ffmpeg.py` by URL and SHA-256, and its upstream `LICENSE` is copied into `THIRD_PARTY_LICENSES` next to the build.

- Binary source: <https://www.gyan.dev/ffmpeg/builds/>
- FFmpeg project and corresponding source: <https://ffmpeg.org/download.html>
- License text: GNU General Public License version 3 or later (included as `THIRD_PARTY_LICENSES/ffmpeg-9.0.2-GPLv3-LICENSE.txt`)

If you redistribute this bundle, keep `ffmpeg.exe`'s license text with it and honor the GPL's source-availability terms for that binary. To ship a bundle without GPL code, build with `build_windows_app.cmd -SkipFfmpeg` and install ffmpeg separately.

This is a direct-dependency notice, not a complete software bill of materials for every native library embedded by Python, Pillow, or the operating system. Public binary releases include this notice, the project's MIT license, and a `THIRD_PARTY_LICENSES` directory generated from the exact release environment. The public build rejects Conda/Anaconda runtimes and stops if a required license text cannot be collected.
