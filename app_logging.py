"""Rotating, privacy-conscious application logging and diagnostics export."""

from __future__ import annotations

from datetime import datetime
import json
import locale
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlparse
import zipfile

from app_config import APP_BUILD, APP_VERSION
from platform_support import (
    CREATE_NO_WINDOW,
    IS_WINDOWS,
    app_data_dir,
    cache_dir,
    edge_candidates,
    find_ffmpeg,
    log_dir,
    webview2_version,
    windows_file_version,
)


APP_SUPPORT_DIR = app_data_dir()
LOG_DIR = log_dir()
LOG_PATH = LOG_DIR / "app.log"
ACTIVE_LOG_PATH = LOG_PATH
CACHE_DIR = cache_dir()
PREVIEW_CACHE_DIR = CACHE_DIR / "previews"

_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
_USER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\/\s\"'<>]+|/Users/[^/\s\"'<>]+|/home/[^/\s\"'<>]+)",
    re.I,
)


def redact_text(value: object) -> str:
    """Remove signed queries, unrelated URL paths, and local user home paths."""
    text = str(value)

    def replace_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        parsed = urlparse(raw)
        item = re.search(r"/(?:video|note|slides)/(\d{10,24})", parsed.path)
        path = f"/work/{item.group(1)}" if item else "/…"
        return f"{parsed.scheme}://{parsed.netloc}{path}"

    text = _URL_RE.sub(replace_url, text)
    try:
        home = str(Path.home())
    except RuntimeError:
        home = ""
    if home:
        for variant in {home, home.replace("\\", "/")}:
            if variant:
                text = re.sub(re.escape(variant), "~", text, flags=re.I if IS_WINDOWS else 0)
    text = _USER_PATH_RE.sub("~", text)
    return text


class _PrivacyFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_text(record.getMessage())
        record.args = ()
        return True


def configure_logging(component: str = "desktop") -> logging.Logger:
    global ACTIVE_LOG_PATH
    logger = logging.getLogger("short_video_picker")
    if not logger.handlers:
        log_path = LOG_PATH
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                log_path,
                maxBytes=1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
        except OSError:
            fallback_dir = Path(tempfile.gettempdir()) / "视频资源整理-logs"
            fallback_dir.mkdir(parents=True, exist_ok=True)
            log_path = fallback_dir / "app.log"
            handler = RotatingFileHandler(
                log_path,
                maxBytes=1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
        ACTIVE_LOG_PATH = log_path
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(process)d %(name)s %(message)s")
        )
        handler.addFilter(_PrivacyFilter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    child = logger.getChild(component)
    child.info("component_start version=%s build=%s", APP_VERSION, APP_BUILD)
    return child


def _decode_tool_output(data: bytes) -> str:
    """Decode localized CLI output without guessing a single code page.

    Windows tools answer in the OEM/ANSI code page, macOS tools in UTF-8, and a
    few builds emit mixed encodings; diagnostics must never crash on that.
    """
    if not data:
        return ""
    encodings = ["utf-8"]
    if IS_WINDOWS:
        encodings.extend(["mbcs", locale.getpreferredencoding(False)])
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _command_version(command: list[str]) -> str:
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=4,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    output = _decode_tool_output(completed.stdout).strip() or _decode_tool_output(completed.stderr).strip()
    return output.splitlines()[0][:200] if output else ""


def _edge_version(edge: str) -> str:
    """Describe the installed Edge without ever starting it.

    ``msedge.exe --version`` is a macOS/Linux habit.  On Windows the same call
    means "open this URL in the running Edge session" — it prints
    「正在现有浏览器会话中打开。」and, when Edge is not running, launches a full
    browser window.  A diagnostic must not have side effects, so read the file
    version resource instead.
    """
    if IS_WINDOWS:
        version = windows_file_version(edge)
        return f"Microsoft Edge {version}" if version else "已安装"
    return _command_version([edge, "--version"])


def _webview_check() -> tuple[bool, str, str]:
    """Return ``(ok, detail, guidance)`` for the platform WebView runtime."""
    if IS_WINDOWS:
        runtime = webview2_version()
        try:
            import webview  # noqa: F401
            from webview.platforms import winforms  # noqa: F401

            detail = f"WebView2 {runtime or '未知版本'} · pywebview 可用"
            if not runtime:
                return False, "未检测到 Edge WebView2 Runtime", "请安装 Microsoft Edge WebView2 Runtime 后重新打开程序。"
            return True, detail, ""
        except Exception as exc:  # noqa: BLE001 - diagnostic boundary.
            return False, type(exc).__name__, "桌面界面运行时损坏或缺少 WebView2，请重新安装应用。"
    try:
        import AppKit  # noqa: F401
        import webview  # noqa: F401

        return True, "PyObjC/pywebview 可用", ""
    except Exception as exc:  # noqa: BLE001
        return False, type(exc).__name__, "桌面界面运行时损坏，请重新安装应用。"


def runtime_diagnostics() -> dict[str, object]:
    checks: list[dict[str, object]] = []

    def add(name: str, ok: bool, level: str, detail: str, guidance: str = "") -> None:
        checks.append(
            {"name": name, "ok": bool(ok), "level": level, "detail": detail, "guidance": guidance}
        )

    frozen = bool(getattr(sys, "frozen", False))
    add(
        "内置 Python",
        frozen,
        "error" if not frozen else "ok",
        f"Python {platform.python_version()} · {platform.machine()} · {'应用内置' if frozen else '开发环境'}",
        "正式分发请使用自包含构建包。" if not frozen else "",
    )
    try:
        from PIL import Image

        add("Pillow", True, "ok", f"{getattr(Image, '__version__', '可用')}")
    except Exception as exc:  # noqa: BLE001 - diagnostic boundary.
        add("Pillow", False, "error", type(exc).__name__, "图片预览与 JPG 转换不可用，请重新安装应用。")

    webview_ok, webview_detail, webview_guidance = _webview_check()
    add(
        "Windows WebView2" if IS_WINDOWS else "macOS WebView",
        webview_ok,
        "ok" if webview_ok else "error",
        webview_detail,
        webview_guidance,
    )

    try:
        from webview_browser import is_native_webview_available

        engine_ok, engine_detail = is_native_webview_available()
    except Exception as exc:  # noqa: BLE001 - diagnostic boundary.
        engine_ok, engine_detail = False, type(exc).__name__
    add(
        "内置页面解析引擎",
        engine_ok,
        "ok" if engine_ok else "warning",
        engine_detail,
        "系统内置 WebView 不可用，复杂作品将仅使用公开分享页兜底。" if not engine_ok else "",
    )

    ffmpeg = find_ffmpeg()
    ffmpeg_ok = bool(ffmpeg and os.path.isfile(ffmpeg))
    add(
        "ffmpeg",
        ffmpeg_ok,
        "warning" if not ffmpeg_ok else "ok",
        _command_version([ffmpeg, "-version"]) if ffmpeg_ok else "未找到",
        "无公开封面的视频不会生成首帧预览；可安装 ffmpeg 后重启应用。" if not ffmpeg_ok else "",
    )

    errors = [entry for entry in checks if not entry["ok"] and entry["level"] == "error"]
    warnings = [entry for entry in checks if not entry["ok"] and entry["level"] == "warning"]
    return {
        "ok": not errors,
        "version": APP_VERSION,
        "build": APP_BUILD,
        "python": sys.version.split()[0],
        "architecture": platform.machine(),
        "frozen": frozen,
        "executable": str(Path(sys.executable).resolve()),
        "checks": checks,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "log_path": str(ACTIVE_LOG_PATH),
        "preview_cache_path": str(PREVIEW_CACHE_DIR),
    }


def _redacted_diagnostics(raw: dict[str, object]) -> dict[str, object]:
    """Return a copy of runtime diagnostics with local user paths redacted."""
    redacted = dict(raw)
    for key in ("executable", "log_path", "preview_cache_path"):
        if key in redacted:
            redacted[key] = redact_text(redacted[key])
    checks = redacted.get("checks")
    if isinstance(checks, list):
        redacted["checks"] = [
            {
                **entry,
                "detail": redact_text(entry.get("detail", "")),
                "guidance": redact_text(entry.get("guidance", "")),
            }
            if isinstance(entry, dict)
            else entry
            for entry in checks
        ]
    return redacted


def export_diagnostic_bundle(destination_dir: str | Path) -> Path:
    destination = Path(destination_dir).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = destination / f"视频资源整理-诊断-{timestamp}.zip"
    report = json.dumps(_redacted_diagnostics(runtime_diagnostics()), ensure_ascii=False, indent=2)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("runtime.json", report)
        bundle.writestr(
            "README.txt",
            "诊断包不包含 Cookie、浏览器配置或媒体文件。日志中的 URL 查询参数与本地用户路径已脱敏。\n",
        )
        log_candidates = [ACTIVE_LOG_PATH]
        log_candidates.extend(sorted(ACTIVE_LOG_PATH.parent.glob("app.log.*")))
        for index, path in enumerate(log_candidates):
            if path.is_file():
                bundle.writestr(
                    f"logs/app-{index}.log",
                    redact_text(path.read_text(encoding="utf-8", errors="replace")),
                )
    return archive
