# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller recipe for the self-contained Windows x86_64 application.

Dependencies may come from a clean virtual environment or an optional local
``vendor`` mirror. The mirror is deliberately not required by the repository.

The macOS recipe lives in ``short_video_picker.spec``; this one drops the
``BUNDLE`` stage, targets the native architecture and embeds the icon and
version resource that Windows Explorer reads.
"""

import json
import os
from pathlib import Path
import sys

from PyInstaller.utils.hooks import collect_data_files


ROOT = Path(os.environ["SHORT_VIDEO_PICKER_ROOT"]).resolve()
RUNTIME_VENDOR = Path(os.environ["SHORT_VIDEO_PICKER_VENDOR"]).resolve()
RELEASE_LICENSES = Path(os.environ["SHORT_VIDEO_PICKER_LICENSES"]).resolve()
VERSION_FILE = Path(os.environ["SHORT_VIDEO_PICKER_VERSION_FILE"]).resolve()
if RUNTIME_VENDOR.is_dir():
    sys.path.insert(0, str(RUNTIME_VENDOR))

VERSION = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))
APP_NAME = "视频资源整理"
DATAS = [
    (str(ROOT / "index.html"), "."),
    (str(ROOT / "version.json"), "."),
    (str(ROOT / "LICENSE"), "."),
    (str(ROOT / "THIRD_PARTY_NOTICES.md"), "."),
    (str(RELEASE_LICENSES), "THIRD_PARTY_LICENSES"),
    (str(ROOT / "assets" / "AppIcon.ico"), "assets"),
    (str(ROOT / "assets" / "app-icon.png"), "assets"),
    (str(ROOT / "assets" / "app.css"), "assets"),
    (str(ROOT / "assets" / "app-core.js"), "assets"),
    (str(ROOT / "assets" / "app.js"), "assets"),
    (str(ROOT / "assets" / "plugin.js"), "assets"),
]
DATAS += collect_data_files("webview", subdir="js")
# Video covers need a decoder; the build script ships a pinned ffmpeg.exe so a
# machine without ffmpeg still gets first-frame previews.
FFMPEG_BINARY = ROOT / "vendor" / "ffmpeg" / "bin" / "ffmpeg.exe"
if FFMPEG_BINARY.is_file():
    DATAS.append((str(FFMPEG_BINARY), "bin"))


# pywebview loads its GUI backend through importlib at runtime, so the
# WinForms/WebView2 backend and the .NET bridge must be listed explicitly.
HIDDEN_IMPORTS = [
    "clr",
    "clr_loader",
    "pythonnet",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "bottle",
    "proxy_tools",
    "typing_extensions",
    "websocket",
    "plugins.douyin_favorites",
    "tray_support",
    "webview_browser",
    "PIL",
    "PIL.Image",
    "PIL.AvifImagePlugin",
    "PIL.JpegImagePlugin",
    "PIL.PngImagePlugin",
    "PIL.WebPImagePlugin",
]

a = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)] + ([str(RUNTIME_VENDOR)] if RUNTIME_VENDOR.is_dir() else []),
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=(
        [str(RUNTIME_VENDOR / "webview" / "__pyinstaller")]
        if (RUNTIME_VENDOR / "webview" / "__pyinstaller").is_dir()
        else []
    ),
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "OpenSSL",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "PySide6",
        "PIL.ImageQt",
        "PIL.ImageTk",
        "attrs",
        "bcrypt",
        "cefpython3",
        "cryptography",
        "gi",
        "importlib_metadata",
        "jinja2",
        "kivy",
        "mako",
        "markupsafe",
        "numpy",
        "psutil",
        "pygments",
        "qtpy",
        "readline",
        "service_identity",
        "setuptools",
        "tkinter",
        "tornado",
        "twisted",
        "ujson",
        "uvloop",
        "yaml",
        "zope",
    ],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "assets" / "AppIcon.ico"),
    version=str(VERSION_FILE),
    uac_admin=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)
