"""Platform-specific paths, native helpers and process control.

The same source tree ships an Apple Silicon macOS bundle and an x86_64 Windows
build.  Everything that genuinely differs between the two systems lives here so
the parsing, download and UI code stays platform-neutral.  Every helper returns
an empty string / ``False`` instead of raising when an optional native
component is missing, because the desktop app treats these as degradations.
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

APP_NAME = "视频资源整理"
IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"

# Windows-only process creation flags.  A GUI build has no console, so child
# processes must never allocate one; a new process group keeps the parser
# isolated from the shell that started the app.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

FFMPEG_FILENAME = "ffmpeg.exe" if IS_WINDOWS else "ffmpeg"
EDGE_FILENAME = "msedge.exe" if IS_WINDOWS else "Microsoft Edge"


def _local_app_data() -> Path:
    raw = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if raw:
        return Path(raw)
    return Path.home() / "AppData" / "Local"


def app_data_dir() -> Path:
    """Writable per-user directory for history and other state."""
    if IS_WINDOWS:
        return _local_app_data() / APP_NAME
    if IS_MACOS:
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path.home() / ".local" / "share" / APP_NAME


def log_dir() -> Path:
    if IS_WINDOWS:
        return _local_app_data() / APP_NAME / "logs"
    if IS_MACOS:
        return Path.home() / "Library" / "Logs" / APP_NAME
    return app_data_dir() / "logs"


def cache_dir() -> Path:
    if IS_WINDOWS:
        return _local_app_data() / APP_NAME / "cache"
    if IS_MACOS:
        return Path.home() / "Library" / "Caches" / APP_NAME
    return Path.home() / ".cache" / APP_NAME


def downloads_dir() -> Path:
    """Return the user's Downloads folder, falling back to the home folder."""
    candidate = Path.home() / "Downloads"
    return candidate if candidate.is_dir() else Path.home()


def child_environment() -> dict[str, str]:
    """Environment for helper processes, forcing UTF-8 on both platforms.

    Windows would otherwise default a piped child to the ANSI code page, which
    corrupts Chinese titles and emoji in the streaming JSON protocol.
    """
    environment = dict(os.environ)
    environment["PYTHONIOENCODING"] = "utf-8"
    environment["PYTHONUTF8"] = "1"
    environment.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return environment


def child_process_options(new_group: bool = True) -> dict[str, object]:
    """Return the platform-correct ``Popen`` isolation keyword arguments."""
    if IS_WINDOWS:
        flags = CREATE_NO_WINDOW
        if new_group:
            flags |= CREATE_NEW_PROCESS_GROUP
        return {"creationflags": flags}
    return {"start_new_session": new_group}


def terminate_process_tree(process: subprocess.Popen, force: bool = False) -> None:
    """Stop a helper process and its descendants without raising."""
    if process is None or process.poll() is not None:
        return
    if IS_WINDOWS:
        # Edge and the parser assistant both spawn grandchildren.  ``terminate``
        # only touches the direct child, so ask taskkill for the whole tree.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        return
    import signal

    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        pgid = os.getpgid(process.pid)
        if pgid != os.getpgrp():
            os.killpg(pgid, sig)
        else:
            process.send_signal(sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass


def cleanup_stale_browser_profiles(max_age_hours: float = 6.0) -> None:
    """Remove throw-away browser profiles left behind by a hard kill.

    On Windows a terminated parser cannot run its ``finally`` block, so an
    isolated Edge profile can survive in %TEMP%.  Only directories created by
    this application are touched, and only when they are clearly stale.
    """
    try:
        root = Path(tempfile.gettempdir())
        deadline = time.time() - max_age_hours * 3600
        for candidate in root.glob("short-video-picker-public-*"):
            try:
                if candidate.is_dir() and candidate.stat().st_mtime < deadline:
                    shutil.rmtree(candidate, ignore_errors=True)
            except OSError:
                continue
    except OSError:
        return


def read_clipboard_text() -> tuple[bool, str, str]:
    """Read plain text from the system clipboard.

    Returns ``(ok, text, message)``.  WebView2 renders a local ``file://`` page
    where ``navigator.clipboard`` needs a user gesture and permission, so the
    desktop shell reads the clipboard natively instead.
    """
    if IS_WINDOWS:
        return _read_windows_clipboard()
    if IS_MACOS:
        try:
            completed = subprocess.run(
                ["/usr/bin/pbpaste"],
                text=True,
                capture_output=True,
                timeout=3,
            )
        except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
            return False, "", f"无法读取剪贴板：{exc}"
        if completed.returncode != 0:
            return False, "", "无法读取剪贴板，请手动粘贴。"
        return True, completed.stdout, ""
    try:
        completed = subprocess.run(
            ["xclip", "-selection", "clipboard", "-o"],
            text=True,
            capture_output=True,
            timeout=3,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        return False, "", f"无法读取剪贴板：{exc}"
    if completed.returncode != 0:
        return False, "", "无法读取剪贴板，请手动粘贴。"
    return True, completed.stdout, ""


def _read_windows_clipboard() -> tuple[bool, str, str]:
    """Read CF_UNICODETEXT through user32 without extra dependencies."""
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    user32.GetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]

    opened = False
    # Another process can hold the clipboard for a few milliseconds while it
    # copies; a short retry loop is more reliable than failing the paste.
    for _ in range(8):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        return False, "", "剪贴板正被其他程序占用，请稍后重试或手动粘贴。"
    try:
        handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
        if not handle:
            return True, "", ""
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return False, "", "无法读取剪贴板内容，请手动粘贴。"
        try:
            return True, ctypes.wstring_at(pointer), ""
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def write_clipboard_text(text: str) -> tuple[bool, str]:
    """Write plain text to the system clipboard.

    Returns ``(ok, message)`` so local WebView pages do not depend solely on
    ``navigator.clipboard.writeText`` under ``file://``.
    """
    value = str(text or "")
    if IS_WINDOWS:
        return _write_windows_clipboard(value)
    if IS_MACOS:
        try:
            completed = subprocess.run(
                ["/usr/bin/pbcopy"],
                input=value,
                text=True,
                capture_output=True,
                timeout=3,
            )
        except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
            return False, f"无法写入剪贴板：{exc}"
        if completed.returncode != 0:
            return False, "无法写入剪贴板，请手动复制。"
        return True, ""
    try:
        completed = subprocess.run(
            ["xclip", "-selection", "clipboard"],
            input=value,
            text=True,
            capture_output=True,
            timeout=3,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        return False, f"无法写入剪贴板：{exc}"
    if completed.returncode != 0:
        return False, "无法写入剪贴板，请手动复制。"
    return True, ""


def _write_windows_clipboard(text: str) -> tuple[bool, str]:
    """Write CF_UNICODETEXT through user32 without extra dependencies."""
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p

    raw = (text + "\0").encode("utf-16-le")
    opened = False
    for _ in range(8):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        return False, "剪贴板正被其他程序占用，请稍后重试或手动复制。"
    handle = None
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0002, len(raw))  # GMEM_MOVEABLE
        if not handle:
            return False, "无法分配剪贴板内存，请手动复制。"
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            handle = None
            return False, "无法锁定剪贴板内存，请手动复制。"
        try:
            ctypes.memmove(pointer, raw, len(raw))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
            kernel32.GlobalFree(handle)
            handle = None
            return False, "无法写入剪贴板内容，请手动复制。"
        # Once SetClipboardData succeeds, the system owns the memory handle.
        handle = None
        return True, ""
    finally:
        if handle:
            kernel32.GlobalFree(handle)
        user32.CloseClipboard()


def open_folder_in_file_manager(folder: str | Path) -> tuple[bool, str]:
    """Open an existing local directory in Explorer / Finder."""
    target = Path(folder).expanduser()
    if not target.is_dir():
        return False, "保存目录不存在或尚未创建。"
    try:
        if IS_WINDOWS:
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif IS_MACOS:
            subprocess.Popen(["/usr/bin/open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
    except OSError as exc:
        return False, f"无法打开文件夹：{exc}"
    return True, ""


def bundled_binary(name: str) -> str:
    """Locate a binary shipped inside the frozen application, if any."""
    roots: list[Path] = []
    frozen_root = getattr(sys, "_MEIPASS", "")
    if frozen_root:
        roots.append(Path(frozen_root))
    roots.append(Path(sys.executable).resolve().parent)
    if not frozen_root:
        # A source run can use the vendor mirror that the Windows build script
        # populates (``vendor/ffmpeg/bin/ffmpeg.exe``).
        roots.append(Path(__file__).resolve().parent / "vendor" / "ffmpeg")
    for root in roots:
        for candidate in (root / "bin" / name, root / name):
            if candidate.is_file():
                return str(candidate)
    return ""


def find_ffmpeg() -> str:
    """Locate ffmpeg without assuming Homebrew or a PATH-configured shell."""
    bundled = bundled_binary(FFMPEG_FILENAME)
    if bundled:
        return bundled
    discovered = shutil.which("ffmpeg")
    if discovered:
        return discovered
    if IS_WINDOWS:
        candidates = [
            Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "chocolatey" / "bin" / "ffmpeg.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe",
            Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
        ]
    elif IS_MACOS:
        candidates = [Path("/opt/homebrew/bin/ffmpeg"), Path("/usr/local/bin/ffmpeg")]
    else:
        candidates = [Path("/usr/bin/ffmpeg"), Path("/usr/local/bin/ffmpeg")]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return ""


def edge_candidates() -> list[str]:
    """Return the installed Edge executables in priority order.

    The parser deliberately never falls back to Google Chrome: taking over the
    user's daily browser profile would be both surprising and unsafe.
    """
    if IS_WINDOWS:
        roots = [
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        output: list[str] = []
        for root in roots:
            if not root:
                continue
            candidate = Path(root) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if candidate.is_file():
                output.append(str(candidate))
        return list(dict.fromkeys(output))
    if IS_MACOS:
        candidates = [
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            str(Path.home() / "Applications" / "Microsoft Edge.app" / "Contents" / "MacOS" / "Microsoft Edge"),
        ]
        existing = [path for path in candidates if os.path.isfile(path)]
        return existing if existing else [candidates[0]]
    found = shutil.which("microsoft-edge") or shutil.which("microsoft-edge-stable")
    return [found] if found else []


def windows_file_version(path: str) -> str:
    """Read the ``VS_FIXEDFILEINFO`` version resource of a Windows binary.

    Edge keeps its launcher stub directly in ``Application``, so the directory
    name cannot be used to learn the installed Chromium version.
    """
    if not IS_WINDOWS:
        return ""
    try:
        version_dll = ctypes.windll.version  # type: ignore[attr-defined]
        version_dll.GetFileVersionInfoSizeW.restype = ctypes.c_uint32
        version_dll.GetFileVersionInfoSizeW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
        size = version_dll.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        buffer = ctypes.create_string_buffer(size)
        version_dll.GetFileVersionInfoW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        if not version_dll.GetFileVersionInfoW(path, 0, size, buffer):
            return ""
        pointer = ctypes.c_void_p()
        length = ctypes.c_uint()
        version_dll.VerQueryValueW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint),
        ]
        if not version_dll.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
            return ""

        class VS_FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", ctypes.c_uint32),
                ("dwStrucVersion", ctypes.c_uint32),
                ("dwFileVersionMS", ctypes.c_uint32),
                ("dwFileVersionLS", ctypes.c_uint32),
                ("dwProductVersionMS", ctypes.c_uint32),
                ("dwProductVersionLS", ctypes.c_uint32),
                ("dwFileFlagsMask", ctypes.c_uint32),
                ("dwFileFlags", ctypes.c_uint32),
                ("dwFileOS", ctypes.c_uint32),
                ("dwFileType", ctypes.c_uint32),
                ("dwFileSubtype", ctypes.c_uint32),
                ("dwFileDateMS", ctypes.c_uint32),
                ("dwFileDateLS", ctypes.c_uint32),
            ]

        info = ctypes.cast(pointer, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
        if info.dwSignature != 0xFEEF04BD:
            return ""
        return (
            f"{info.dwFileVersionMS >> 16}."
            f"{info.dwFileVersionMS & 0xFFFF}."
            f"{info.dwFileVersionLS >> 16}."
            f"{info.dwFileVersionLS & 0xFFFF}"
        )
    except (AttributeError, OSError, ValueError):
        return ""


def webview2_version() -> str:
    """Read the installed Microsoft Edge WebView2 Runtime version."""
    if not IS_WINDOWS:
        return ""
    try:
        import winreg
    except ImportError:
        return ""
    keys = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
    )
    for root, path in keys:
        try:
            with winreg.OpenKey(root, path) as handle:
                value, _kind = winreg.QueryValueEx(handle, "pv")
        except OSError:
            continue
        text = str(value or "").strip()
        if text:
            return text
    return ""
