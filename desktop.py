"""Native WebView desktop shell for Short Video Picker.

The interface is local HTML/CSS rendered by the platform WebView (WebKit on
macOS, WebView2 on Windows). Parsing and downloads remain in Python. Pywebview
and the preview cache use loopback-only HTTP servers with no externally
reachable listener.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
import csv
from datetime import datetime
from dataclasses import fields
import json
import os
from pathlib import Path
import platform
import signal
import sqlite3
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from app_config import APP_BUILD, APP_VERSION, HISTORY_LIMIT, MAX_BATCH_LINKS, resource_dir
from app_logging import configure_logging, export_diagnostic_bundle, runtime_diagnostics
from platform_support import (
    IS_WINDOWS,
    app_data_dir,
    child_environment,
    child_process_options,
    downloads_dir,
    open_folder_in_file_manager,
    read_clipboard_text,
    terminate_process_tree,
    write_clipboard_text,
)
from preview_cache import PREVIEW_CACHE_SCHEME, PreviewServer
from plugins.douyin_favorites import DouyinFavoritesPlugin
from tray_support import BackgroundTrayController
from webview_browser import register_host_window

BASE_DIR = resource_dir()
VENDOR_DIR = BASE_DIR / "vendor"
# PyInstaller's macOS bundle keeps real payload files under Contents/Resources
# while Contents/Frameworks (sys._MEIPASS) exposes them through symlinks.
# WKWebView refuses file:// URLs whose target is a symlink ("Frame load
# interrupted", WebKitErrorDomain 102), so resolve to the real file before
# building the file:// URI. Symlinks elsewhere still work for plain reads.
INDEX_URL = (BASE_DIR / "index.html").resolve().as_uri()
ICON_PATH = (BASE_DIR / "assets" / ("AppIcon.ico" if IS_WINDOWS else "AppIcon.icns")).resolve()
TRAY_ICON_PATH = (BASE_DIR / "assets" / ("AppIcon.ico" if IS_WINDOWS else "app-icon-macos.png")).resolve()
# Downloads are network-bound, so a small pool overlaps their latency without
# hammering the CDN. Same-name files are still serialised by a per-name lock so
# two saves for one resource cannot both decide the target is missing.
DOWNLOAD_WORKERS = 4
FINISHED_JOBS_RETAIN = 12
PARSE_IDLE_TIMEOUT_SECONDS = 150
if VENDOR_DIR.exists() and str(VENDOR_DIR) not in sys.path:
    sys.path.append(str(VENDOR_DIR))

import webview

from core import (
    DownloadCancelledError,
    MediaItem,
    PARSE_ERROR_CATALOG,
    download_item_with_details,
    extract_links,
    is_disallowed_remote_host,
    safe_download_filename,
)


LOGGER = configure_logging("desktop")
MEDIA_ITEM_FIELDS = {field.name for field in fields(MediaItem)}
ALLOWED_MEDIA_KINDS = {"video", "image"}
ALLOWED_URL_SCHEMES = {"http", "https"}
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


_MAIN_WINDOW: Any = None
_MAIN_HWND: int = 0
_MAIN_TRAY: BackgroundTrayController | None = None


def _active_window() -> Any:
    windows = getattr(webview, "windows", None) or []
    if windows:
        return windows[0]
    return _MAIN_WINDOW


def _capture_main_hwnd() -> None:
    """Capture the native WinForms HWND on the UI thread for safe background use."""
    global _MAIN_HWND
    if not IS_WINDOWS:
        return
    try:
        form = getattr(_MAIN_WINDOW, "native", None)
        handle = getattr(form, "Handle", None)
        if handle is None:
            return
        to_int64 = getattr(handle, "ToInt64", None)
        _MAIN_HWND = int(to_int64() if callable(to_int64) else handle)
    except Exception:
        return


def _apply_dock_badge(label: str, only_when_inactive: bool = False) -> None:
    """Update the native attention badge on AppKit's main thread."""
    if _MAIN_TRAY is not None and _MAIN_TRAY.is_in_background:
        # While hidden in macOS Accessory mode, badge updates belong strictly
        # to the top-right menu bar icon so macOS does not revive a Dock tile.
        return
    try:
        from AppKit import NSApplication

        app = NSApplication.sharedApplication()
        if app is None or (only_when_inactive and app.isActive()):
            return
        app.dockTile().setBadgeLabel_(label or None)
    except Exception:
        # The API is also imported by tests and non-macOS tooling.
        return


def _flash_taskbar() -> None:
    """Flash the Windows taskbar button for a finished background job."""
    try:
        hwnd = _MAIN_HWND
        if not hwnd:
            form = getattr(_MAIN_WINDOW, "native", None)
            handle = getattr(form, "Handle", None)
            if handle is None:
                return
            to_int64 = getattr(handle, "ToInt64", None)
            hwnd = int(to_int64() if callable(to_int64) else handle)
        if not hwnd:
            return

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("hwnd", ctypes.c_void_p),
                ("dwFlags", ctypes.c_uint),
                ("uCount", ctypes.c_uint),
                ("dwTimeout", ctypes.c_uint),
            ]

        info = FLASHWINFO(
            ctypes.sizeof(FLASHWINFO),
            hwnd,
            0x00000003 | 0x00000004,  # FLASHW_ALL | FLASHW_TIMERNOFG
            3,
            0,
        )
        ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))  # type: ignore[attr-defined]
    except Exception:
        # A missing native handle must never break a parse job.
        return


def _schedule_dock_badge(label: str, only_when_inactive: bool = False) -> None:
    if _MAIN_TRAY is not None:
        _MAIN_TRAY.set_badge(label, only_when_inactive=only_when_inactive)
    if IS_WINDOWS:
        if label and not (_MAIN_TRAY is not None and _MAIN_TRAY.is_in_background):
            _flash_taskbar()
        return
    try:
        from PyObjCTools import AppHelper

        AppHelper.callAfter(_apply_dock_badge, label, only_when_inactive)
    except Exception:
        return


def _application_path() -> str:
    """Return the actual .app bundle, or the source directory in dev mode."""
    for candidate in (BASE_DIR, *BASE_DIR.parents):
        if candidate.suffix.lower() == ".app":
            return str(candidate)
    return str(BASE_DIR)


class PickerApi:
    def __init__(
        self,
        history_path: str | Path | None = None,
        preview_server: PreviewServer | None = None,
        settings_path: str | Path | None = None,
        plugin_dir: str | Path | None = None,
    ) -> None:
        self._jobs: dict[str, dict[str, Any]] = {}
        self._parse_jobs: dict[str, dict[str, Any]] = {}
        self._parse_processes: dict[str, subprocess.Popen[str]] = {}
        self._download_cancels: dict[str, threading.Event] = {}
        self._jobs_lock = threading.Lock()
        # A per-filename lock so a bulk save and a card save for the *same*
        # resource cannot race and make a duplicate before either one sees the
        # target file. Downloads of different files run concurrently.
        self._name_locks: dict[str, threading.Lock] = {}
        self._name_locks_guard = threading.Lock()
        self._result_presence = False
        self._preview_server = preview_server
        self._history_path = (
            Path(history_path).expanduser()
            if history_path is not None
            else app_data_dir() / "parse_history.sqlite3"
        )
        self._history_initialized = False
        self._history_lock = threading.Lock()
        self._settings_path = (
            Path(settings_path).expanduser()
            if settings_path is not None
            else app_data_dir() / "settings.json"
        )
        self._favorites_plugin = DouyinFavoritesPlugin(
            plugin_dir=plugin_dir,
            resolve_preview_urls=self._resolve_preview_urls,
            on_new_items=lambda count: _schedule_dock_badge(str(count), only_when_inactive=True),
        )

    def start_plugins(self) -> None:
        """Start any companion plugins the user has opted into."""
        self._favorites_plugin.start_if_enabled()

    @staticmethod
    def _prune_finished_jobs(store: dict[str, dict[str, Any]], retain: int = FINISHED_JOBS_RETAIN) -> None:
        finished = [key for key, value in store.items() if value.get("done")]
        for stale_key in finished[:-retain] if len(finished) > retain else []:
            store.pop(stale_key, None)

    def _load_settings(self) -> dict[str, Any]:
        try:
            data = json.loads(self._settings_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_settings(self, updates: dict[str, Any]) -> None:
        try:
            current = self._load_settings()
            current.update(updates)
            self._settings_path.parent.mkdir(parents=True, exist_ok=True)
            self._settings_path.write_text(
                json.dumps(current, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            return

    def _preferred_folder(self) -> str:
        saved = str(self._load_settings().get("folder") or "").strip()
        if saved:
            try:
                validated = self._validated_folder(saved)
                candidate = Path(validated)
                if candidate.is_dir() or candidate.parent.is_dir():
                    return validated
            except ValueError:
                pass
        return str(downloads_dir() / "ShortVideoPicker")

    def start_parse(self, text: str, profile_mode: bool = False) -> dict[str, Any]:
        links = extract_links(text)
        if not links:
            return self._parse_api_error("INPUT-NO-LINK")
        if profile_mode and len(links) != 1:
            return self._parse_api_error("PROFILE-ONE-LINK")
        if profile_mode:
            hostname = (urlparse(links[0]).hostname or "").lower()
            if hostname != "douyin.com" and not hostname.endswith(".douyin.com"):
                return self._parse_api_error("PROFILE-LINK")
        truncated = len(links) > MAX_BATCH_LINKS
        links = links[:MAX_BATCH_LINKS]
        job_id = uuid4().hex
        job: dict[str, Any] = {
            "ok": True,
            "job_id": job_id,
            "total": len(links),
            "completed": 0,
            "current": "正在准备解析…",
            "done": False,
            "cancelled": False,
            "cancel_requested": False,
            "truncated": truncated,
            "results": [],
            "message": "",
            "error_code": "",
        }
        with self._jobs_lock:
            if any(not existing.get("done") for existing in self._parse_jobs.values()):
                return self._parse_api_error("PARSE-BUSY")
            self._prune_finished_jobs(self._parse_jobs)
            self._parse_jobs[job_id] = job
        _schedule_dock_badge("")
        threading.Thread(
            target=self._run_parse_job,
            args=(job_id, links, bool(profile_mode)),
            daemon=True,
            name=f"parse-{job_id[:8]}",
        ).start()
        return {"ok": True, "job_id": job_id, "total": len(links), "truncated": truncated}

    def parse_status(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._parse_jobs.get(job_id)
            if not job:
                return {"ok": False, "message": "解析任务已失效。", "done": True, "results": []}
            snapshot = dict(job)
            snapshot["results"] = self._resolve_preview_urls(list(job.get("results") or []))
            return snapshot

    def cancel_parse(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._parse_jobs.get(job_id)
            if not job:
                return {"ok": False, "message": "解析任务已失效。"}
            if job.get("done"):
                return {"ok": True, "message": "解析任务已经结束。"}
            job["cancel_requested"] = True
            job["current"] = "正在终止解析…"
            process = self._parse_processes.get(job_id)
        if process is not None:
            self._signal_parse_process(process, signal.SIGTERM)
        return {"ok": True, "message": "已请求终止解析。"}

    def clear_notification(self) -> dict[str, Any]:
        _schedule_dock_badge("")
        return {"ok": True}

    def set_result_presence(self, has_results: bool) -> dict[str, Any]:
        """Mirror the current front-end workspace state for native close protection."""
        with self._jobs_lock:
            self._result_presence = bool(has_results)
        return {"ok": True, "has_results": bool(has_results)}

    def has_results(self) -> bool:
        with self._jobs_lock:
            return self._result_presence

    def has_active_tasks(self) -> bool:
        """Return True while any parse, download, scan, or unfavorite job is running."""
        with self._jobs_lock:
            active_parse = any(not job.get("done") for job in self._parse_jobs.values())
            active_download = any(not job.get("done") for job in self._jobs.values())
        if active_parse or active_download:
            return True
        try:
            st = self._favorites_plugin.get_state(include_queues=False)
            return bool(st.get("checking") or st.get("preparsing") or st.get("unfavoriting"))
        except Exception:
            return False

    @staticmethod
    def _history_where_clause(query: str = "", result_filter: str = "all") -> tuple[str, list[str], str]:
        normalized_filter = result_filter if result_filter in {"all", "success", "partial", "failed"} else "all"
        clauses: list[str] = []
        parameters: list[str] = []
        if normalized_filter == "success":
            clauses.append("result_status IN ('success', 'partial')")
        elif normalized_filter == "partial":
            clauses.append("result_status = 'partial'")
        elif normalized_filter == "failed":
            clauses.append("result_status IN ('failed', 'cancelled')")
        normalized_query = str(query or "").strip()
        if normalized_query:
            escaped = (
                normalized_query.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            clauses.append(
                "(title LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\' "
                "OR input_url LIKE ? ESCAPE '\\' OR source_url LIKE ? ESCAPE '\\')"
            )
            pattern = f"%{escaped}%"
            parameters.extend([pattern, pattern, pattern, pattern])
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, parameters, normalized_filter

    def get_parse_history(self, query: str = "", result_filter: str = "all") -> dict[str, Any]:
        """Return the newest local parse records, optionally filtered."""
        where, parameters, normalized_filter = self._history_where_clause(query, result_filter)
        try:
            connection = self._history_connection()
            try:
                rows = connection.execute(
                    "SELECT id, parsed_at, input_url, source_url, title, author, result_status, "
                    "error_code, item_count, content_type, content_label "
                    f"FROM parse_history{where} ORDER BY id DESC LIMIT ?",
                    [*parameters, HISTORY_LIMIT],
                ).fetchall()
                total = int(connection.execute("SELECT COUNT(*) FROM parse_history").fetchone()[0])
            finally:
                connection.close()
        except (OSError, sqlite3.Error) as exc:
            return {"ok": False, "message": f"无法读取解析记录：{exc}", "records": [], "total": 0}
        return {
            "ok": True,
            "records": [dict(row) for row in rows],
            "total": total,
            "filter": normalized_filter,
        }

    def delete_parse_history(
        self,
        record_id: int | None = None,
        query: str = "",
        result_filter: str = "all",
    ) -> dict[str, Any]:
        """Delete one history record by ID, filtered records, or clear all records."""
        try:
            connection = self._history_connection()
            try:
                with connection:
                    if record_id is not None:
                        cursor = connection.execute("DELETE FROM parse_history WHERE id = ?", (int(record_id),))
                        deleted = max(0, int(cursor.rowcount or 0))
                        message = "已删除该条解析记录。"
                    else:
                        where, parameters, _ = self._history_where_clause(query, result_filter)
                        cursor = connection.execute(f"DELETE FROM parse_history{where}", parameters)
                        deleted = max(0, int(cursor.rowcount or 0))
                        message = (
                            f"已删除当前筛选的 {deleted} 条解析记录。"
                            if where
                            else "已清空本地解析记录。"
                        )
            finally:
                connection.close()
        except (OSError, ValueError, sqlite3.Error) as exc:
            return {"ok": False, "message": f"无法删除解析记录：{exc}"}
        return {"ok": True, "deleted": deleted, "message": message}

    @staticmethod
    def _safe_csv_cell(value: Any) -> Any:
        if isinstance(value, str) and value and value[0] in _CSV_FORMULA_PREFIXES:
            return f"'{value}"
        return value

    def export_parse_history(
        self,
        file_format: str = "csv",
        query: str = "",
        result_filter: str = "all",
    ) -> dict[str, Any]:
        normalized = str(file_format or "csv").lower()
        if normalized not in {"csv", "txt"}:
            return {"ok": False, "message": "只支持导出 CSV 或 TXT。"}
        where, parameters, _ = self._history_where_clause(query, result_filter)
        try:
            connection = self._history_connection()
            try:
                rows = connection.execute(
                    "SELECT parsed_at, input_url, source_url, title, author, result_status, "
                    "error_code, item_count, content_type, content_label "
                    f"FROM parse_history{where} ORDER BY id DESC",
                    parameters,
                ).fetchall()
            finally:
                connection.close()
        except (OSError, sqlite3.Error) as exc:
            LOGGER.exception("history_export_read_failed")
            return {"ok": False, "message": f"无法读取解析记录：{exc}"}
        window = _active_window()
        if window is None:
            return {"ok": False, "message": "窗口尚未就绪，无法打开保存对话框。"}
        suffix = ".csv" if normalized == "csv" else ".txt"
        default_name = f"视频资源整理-解析记录-{datetime.now():%Y%m%d-%H%M%S}{suffix}"
        paths = window.create_file_dialog(
            webview.FileDialog.SAVE,
            directory=str(downloads_dir()),
            save_filename=default_name,
            file_types=("CSV 文件 (*.csv)",) if normalized == "csv" else ("文本文件 (*.txt)",),
        )
        if not paths:
            return {"ok": False, "cancelled": True, "message": "已取消导出。"}
        target = Path(paths[0]).expanduser()
        if target.suffix.lower() != suffix:
            target = target.with_suffix(suffix)
        headers = [
            "解析时间", "输入链接", "来源链接", "标题", "作者", "结果", "错误码", "资源数", "内容类型", "内容标签"
        ]
        values = [tuple(row) for row in rows]
        try:
            if normalized == "csv":
                with target.open("w", encoding="utf-8-sig", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(headers)
                    writer.writerows(
                        tuple(self._safe_csv_cell(cell) for cell in row) for row in values
                    )
            else:
                with target.open("w", encoding="utf-8") as handle:
                    handle.write("\t".join(headers) + "\n")
                    for row in values:
                        handle.write("\t".join(str(value or "") for value in row) + "\n")
        except OSError as exc:
            LOGGER.exception("history_export_write_failed path=%s", target)
            return {"ok": False, "message": f"无法写入导出文件：{exc}"}
        LOGGER.info("history_exported format=%s rows=%s", normalized, len(values))
        return {"ok": True, "path": str(target), "count": len(values), "message": f"已导出 {len(values)} 条记录。"}

    def get_runtime_diagnostics(self) -> dict[str, object]:
        return runtime_diagnostics()

    def export_diagnostics(self) -> dict[str, Any]:
        window = _active_window()
        if window is None:
            return {"ok": False, "message": "窗口尚未就绪，无法打开保存对话框。"}
        paths = window.create_file_dialog(
            webview.FileDialog.FOLDER,
            directory=str(downloads_dir()),
        )
        if not paths:
            return {"ok": False, "cancelled": True, "message": "已取消导出。"}
        try:
            archive = export_diagnostic_bundle(paths[0])
        except OSError as exc:
            LOGGER.exception("diagnostic_export_failed")
            return {"ok": False, "message": f"诊断包导出失败：{exc}"}
        return {"ok": True, "path": str(archive), "message": "诊断包已导出。"}

    def shutdown(self) -> None:
        """Terminate active parser groups, companion plugins, and downloads before exiting."""
        self._favorites_plugin.shutdown()
        with self._jobs_lock:
            processes = list(self._parse_processes.values())
            for job in self._parse_jobs.values():
                if not job.get("done"):
                    job["cancel_requested"] = True
            cancels = list(self._download_cancels.values())
        for event in cancels:
            event.set()
        for process in processes:
            self._signal_parse_process(process, signal.SIGTERM)

    def close(self) -> None:
        self.shutdown()
        if self._preview_server is not None:
            self._preview_server.close()

    def _history_connection(self) -> sqlite3.Connection:
        self._history_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self._history_path), timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        if not self._history_initialized:
            with self._history_lock:
                if not self._history_initialized:
                    try:
                        connection.execute("PRAGMA journal_mode = WAL")
                    except sqlite3.Error:
                        pass
                    connection.execute(
                        """
                        CREATE TABLE IF NOT EXISTS parse_history (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            parsed_at TEXT NOT NULL,
                            input_url TEXT NOT NULL,
                            source_url TEXT NOT NULL,
                            title TEXT NOT NULL DEFAULT '',
                            author TEXT NOT NULL DEFAULT '',
                            result_status TEXT NOT NULL,
                            error_code TEXT NOT NULL DEFAULT '',
                            item_count INTEGER NOT NULL DEFAULT 0,
                            content_type TEXT NOT NULL DEFAULT '',
                            content_label TEXT NOT NULL DEFAULT ''
                        )
                        """
                    )
                    connection.execute(
                        "CREATE INDEX IF NOT EXISTS idx_parse_history_status "
                        "ON parse_history(result_status, id DESC)"
                    )
                    connection.commit()
                    self._history_initialized = True
        return connection

    def _record_parse_history(
        self,
        results: list[dict[str, Any]],
        *,
        parsed_at: str | None = None,
    ) -> None:
        if not results:
            return
        timestamp = parsed_at or datetime.now().astimezone().isoformat(timespec="seconds")
        rows: list[tuple[Any, ...]] = []
        for result in results:
            items = result.get("items") if isinstance(result.get("items"), list) else []
            code = str(result.get("error_code") or "")
            if items:
                result_status = "partial" if result.get("error") else "success"
            elif code == "PARSE-CANCELLED":
                result_status = "cancelled"
            else:
                result_status = "failed"
            source_url = str(result.get("source_url") or result.get("page_url") or "")
            input_url = str(result.get("input_url") or source_url)
            rows.append(
                (
                    timestamp,
                    input_url,
                    source_url,
                    str(result.get("title") or "")[:500],
                    str(result.get("author") or "")[:200],
                    result_status,
                    code[:120],
                    len(items),
                    str(result.get("content_type") or "")[:80],
                    str(result.get("content_label") or "")[:120],
                )
            )
        connection = self._history_connection()
        try:
            with connection:
                connection.executemany(
                    """
                    INSERT INTO parse_history (
                        parsed_at, input_url, source_url, title, author,
                        result_status, error_code, item_count, content_type, content_label
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                connection.execute(
                    "DELETE FROM parse_history WHERE id NOT IN "
                    "(SELECT id FROM parse_history ORDER BY id DESC LIMIT ?)",
                    (HISTORY_LIMIT,),
                )
        finally:
            connection.close()

    def _record_parse_job_history(self, job_id: str) -> None:
        with self._jobs_lock:
            job = self._parse_jobs.get(job_id)
            if not job or not job.get("done") or job.get("history_recorded"):
                return
            job["history_recorded"] = True
            results = [dict(result) for result in (job.get("results") or [])]
        succeeded_links = [
            str(result.get("input_url") or result.get("source_url") or result.get("page_url") or "")
            for result in results
            if isinstance(result.get("items"), list) and result.get("items")
        ]
        if succeeded_links:
            try:
                self._favorites_plugin.mark_links_parsed(succeeded_links)
            except Exception:
                LOGGER.warning("favorites_plugin_cleanup_failed")
        try:
            self._record_parse_history(results)
        except (OSError, sqlite3.Error) as exc:
            # Parsing must still complete even if the local history database is
            # temporarily unavailable. Expose diagnostics through parse_status.
            with self._jobs_lock:
                current = self._parse_jobs.get(job_id)
                if current is not None:
                    current["history_error"] = f"解析已完成，但记录写入失败：{exc}"

    def _run_parse_job(self, job_id: str, links: list[str], profile_mode: bool = False) -> None:
        process: subprocess.Popen[str] | None = None
        final_result: dict[str, Any] | None = None
        stderr_chunks: list[str] = []
        stderr_thread: threading.Thread | None = None
        watchdog: threading.Timer | None = None
        timed_out = threading.Event()
        stderr = ""

        def reset_watchdog(active_process: subprocess.Popen[str]) -> None:
            nonlocal watchdog
            if watchdog is not None:
                watchdog.cancel()
            if PARSE_IDLE_TIMEOUT_SECONDS <= 0:
                return

            def on_timeout() -> None:
                timed_out.set()
                LOGGER.warning("parse_job_idle_timeout job=%s", job_id[:8])
                self._signal_parse_process(active_process, signal.SIGTERM)

            watchdog = threading.Timer(PARSE_IDLE_TIMEOUT_SECONDS, on_timeout)
            watchdog.daemon = True
            watchdog.start()

        try:
            LOGGER.info("parse_job_started job=%s links=%s", job_id[:8], len(links))
            parser_command = (
                [sys.executable, "--parser-assistant", "--stream"]
                if getattr(sys, "frozen", False)
                else [sys.executable, str(BASE_DIR / "parser_assistant.py"), "--stream"]
            )
            process = subprocess.Popen(
                parser_command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                cwd=BASE_DIR,
                # Windows would otherwise decode the child's UTF-8 JSON with the
                # ANSI code page and corrupt Chinese titles.
                encoding="utf-8",
                errors="replace",
                env=child_environment(),
                **child_process_options(),
            )
            if process.stderr is not None:
                # Drain stderr concurrently so verbose child diagnostics cannot
                # fill the OS pipe buffer and deadlock stdout streaming.
                def drain_stderr(stream: Any) -> None:
                    try:
                        data = stream.read()
                        if data:
                            stderr_chunks.append(str(data)[-65536:])
                    except OSError:
                        return

                stderr_thread = threading.Thread(
                    target=drain_stderr,
                    args=(process.stderr,),
                    daemon=True,
                    name=f"parse-stderr-{job_id[:8]}",
                )
                stderr_thread.start()
            reset_watchdog(process)
            with self._jobs_lock:
                self._parse_processes[job_id] = process
                cancel_requested = bool(self._parse_jobs[job_id].get("cancel_requested"))
            if cancel_requested:
                self._signal_parse_process(process, signal.SIGTERM)
            elif process.stdin is not None:
                process.stdin.write(
                    json.dumps({"links": links, "profile_mode": profile_mode}, ensure_ascii=False)
                )
                process.stdin.close()

            if process.stdout is not None:
                for raw_line in process.stdout:
                    reset_watchdog(process)
                    try:
                        event = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if event.get("event") == "progress":
                        with self._jobs_lock:
                            job = self._parse_jobs[job_id]
                            job["completed"] = int(event.get("completed") or 0)
                            job["total"] = int(event.get("total") or len(links))
                            job["current"] = str(event.get("current") or "正在解析…")
                            job["results"].extend(event.get("results") or [])
                    elif event.get("event") == "complete" and isinstance(event.get("result"), dict):
                        final_result = event["result"]

            try:
                return_code = process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._signal_parse_process(process, signal.SIGKILL)
                return_code = process.wait(timeout=5)
            if stderr_thread is not None:
                stderr_thread.join(timeout=2)
            stderr = "".join(stderr_chunks).strip()
            if stderr:
                LOGGER.warning("parser_stderr job=%s detail=%s", job_id[:8], stderr[-1000:])

            with self._jobs_lock:
                cancelled = bool(self._parse_jobs[job_id].get("cancel_requested"))
            if cancelled:
                self._finish_cancelled_parse(job_id, links)
            elif timed_out.is_set():
                self._finish_failed_parse(
                    job_id,
                    links,
                    "PARSER-TIMEOUT",
                    f"超过 {PARSE_IDLE_TIMEOUT_SECONDS} 秒无进展",
                )
                _schedule_dock_badge("1", only_when_inactive=True)
            elif final_result is not None and return_code == 0:
                with self._jobs_lock:
                    truncated = bool(self._parse_jobs[job_id].get("truncated"))
                if truncated:
                    final_result["message"] = (
                        f"{final_result.get('message', '')}。单批最多 {MAX_BATCH_LINKS} 条，剩余链接未执行"
                    )
                with self._jobs_lock:
                    job = self._parse_jobs[job_id]
                    job.update(final_result)
                    job["total"] = len(links)
                    job["completed"] = len(links)
                    job["current"] = "解析完成"
                    job["done"] = True
                _schedule_dock_badge("1", only_when_inactive=True)
            else:
                code = "PARSER-CRASH" if return_code else "PARSER-BAD-OUTPUT"
                self._finish_failed_parse(job_id, links, code, stderr[-240:] if stderr else "")
                _schedule_dock_badge("1", only_when_inactive=True)
            LOGGER.info("parse_job_finished job=%s return_code=%s", job_id[:8], return_code)
        except (OSError, BrokenPipeError) as exc:
            LOGGER.exception("parse_job_failed job=%s", job_id[:8])
            with self._jobs_lock:
                cancelled = bool(self._parse_jobs[job_id].get("cancel_requested"))
            if cancelled:
                self._finish_cancelled_parse(job_id, links)
            elif timed_out.is_set():
                self._finish_failed_parse(
                    job_id,
                    links,
                    "PARSER-TIMEOUT",
                    f"超过 {PARSE_IDLE_TIMEOUT_SECONDS} 秒无进展",
                )
                _schedule_dock_badge("1", only_when_inactive=True)
            else:
                self._finish_failed_parse(job_id, links, "PARSER-CRASH", str(exc))
                _schedule_dock_badge("1", only_when_inactive=True)
        finally:
            if watchdog is not None:
                watchdog.cancel()
            with self._jobs_lock:
                self._parse_processes.pop(job_id, None)
            self._record_parse_job_history(job_id)

    def _finish_failed_parse(
        self,
        job_id: str,
        links: list[str],
        code: str,
        detail: str = "",
    ) -> None:
        message, hint, retryable = PARSE_ERROR_CATALOG.get(code, PARSE_ERROR_CATALOG["PARSE-UNEXPECTED"])
        with self._jobs_lock:
            job = self._parse_jobs[job_id]
            completed = min(int(job.get("completed") or 0), len(links))
            results = list(job.get("results") or [])
            pending = links[completed:]
            if not results and not pending:
                pending = links
            results.extend(
                {
                    "source_url": link,
                    "input_url": link,
                    "page_url": link,
                    "title": "分享链接",
                    "author": "",
                    "status": "error",
                    "error": message,
                    "error_code": code,
                    "error_hint": hint,
                    "retryable": retryable,
                    "content_type": "",
                    "content_label": "",
                    "debug": [f"解析助手异常结束：{detail}"] if detail else [],
                    "items": [],
                }
                for link in pending
            )
            api_message = f"{message} {hint}"
            if detail:
                api_message += f"（{detail}）"
            job.update(
                ok=any(entry.get("items") for entry in results),
                message=api_message,
                error_code=code,
                results=results,
                current="解析异常结束",
                done=True,
            )

    def _finish_cancelled_parse(self, job_id: str, links: list[str]) -> None:
        message, hint, retryable = PARSE_ERROR_CATALOG["PARSE-CANCELLED"]
        with self._jobs_lock:
            job = self._parse_jobs[job_id]
            completed = min(int(job.get("completed") or 0), len(links))
            pending = links[completed:]
            job["results"].extend(
                {
                    "source_url": link,
                    "input_url": link,
                    "page_url": link,
                    "title": "分享链接",
                    "author": "",
                    "status": "cancelled",
                    "error": message,
                    "error_code": "PARSE-CANCELLED",
                    "error_hint": hint,
                    "retryable": retryable,
                    "content_type": "",
                    "content_label": "",
                    "debug": ["用户主动终止了本次批量解析。"],
                    "items": [],
                }
                for link in pending
            )
            job.update(
                ok=any(entry.get("items") for entry in job["results"]),
                message=f"已终止解析：完成 {completed}/{len(links)} 条，其余 {len(pending)} 条未执行。",
                error_code="PARSE-CANCELLED",
                current="已终止解析",
                done=True,
                cancelled=True,
            )

    @staticmethod
    def _signal_parse_process(process: subprocess.Popen[str], sig: signal.Signals) -> None:
        # Windows has no POSIX signal delivery for child processes, so the
        # platform helper switches to a whole-tree termination there.
        terminate_process_tree(process, force=sig == getattr(signal, "SIGKILL", None))

    @staticmethod
    def _parse_api_error(code: str) -> dict[str, Any]:
        message, hint, _retryable = PARSE_ERROR_CATALOG[code]
        return {"ok": False, "message": f"{message} {hint}", "error_code": code, "results": []}

    def clipboard_text(self) -> dict[str, Any]:
        """Read the system clipboard outside the WebView's local-file rules."""
        ok, text, message = read_clipboard_text()
        if not ok:
            return {"ok": False, "text": "", "message": message or "无法读取剪贴板，请手动粘贴。"}
        return {"ok": True, "text": text}

    def copy_text(self, text: str) -> dict[str, Any]:
        """Write plain text to the system clipboard natively."""
        ok, message = write_clipboard_text(text)
        if not ok:
            return {"ok": False, "message": message or "复制失败，请手动复制。"}
        return {"ok": True}

    def choose_folder(self) -> str:
        window = _active_window()
        if window is None:
            return ""
        paths = window.create_file_dialog(webview.FileDialog.FOLDER)
        chosen = paths[0] if paths else ""
        if chosen:
            try:
                self._save_settings({"folder": self._validated_folder(chosen)})
            except ValueError:
                pass
        return chosen

    def open_folder(self, folder: str) -> dict[str, Any]:
        try:
            safe_folder = self._validated_folder(folder)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        ok, message = open_folder_in_file_manager(safe_folder)
        return {"ok": ok, "message": message}

    def start_download(self, values: list[dict[str, Any]], folder: str) -> dict[str, Any]:
        if not values:
            return {"ok": False, "message": "请先选择至少一个资源。"}
        if not folder:
            return {"ok": False, "message": "请先选择保存位置。"}
        try:
            safe_values = [self._validated_media_value(value) for value in values]
            safe_folder = self._validated_folder(folder)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        self._save_settings({"folder": safe_folder})
        return self._start_job(safe_values, safe_folder)

    def cancel_download(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if not job:
                return {"ok": False, "message": "保存任务已失效。"}
            if job.get("done"):
                return {"ok": True, "message": "保存任务已经结束。"}
            job["cancel_requested"] = True
            job["current"] = "正在取消保存…"
            cancel_event = self._download_cancels.get(job_id)
        if cancel_event is not None:
            cancel_event.set()
        return {"ok": True, "message": "已请求取消保存。"}

    def retry_download(self, job_id: str, folder: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            failed_values = [dict(value) for value in (job.get("failed_values") or [])] if job else []
        if not failed_values:
            return {"ok": False, "message": "没有可重试的失败项目。"}
        return self.start_download(failed_values, folder)

    def download_status(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else {"ok": False, "message": "保存任务已失效。", "done": True}

    def _start_job(self, values: list[dict[str, Any]], folder: str) -> dict[str, Any]:
        job_id = uuid4().hex
        cancel_event = threading.Event()
        job: dict[str, Any] = {
            "ok": True,
            "job_id": job_id,
            "total": len(values),
            "completed": 0,
            "saved": 0,
            "existing": 0,
            "failed": 0,
            "cancelled": 0,
            "cancel_requested": False,
            "renamed": 0,
            "current": "正在准备保存…",
            "done": False,
            "results": [],
            "failed_values": [],
        }
        with self._jobs_lock:
            self._prune_finished_jobs(self._jobs)
            self._jobs[job_id] = job
            self._download_cancels[job_id] = cancel_event
        thread = threading.Thread(
            target=self._run_download_job,
            args=(job_id, values, folder, cancel_event),
            daemon=True,
        )
        thread.start()
        return {"ok": True, "job_id": job_id}

    def _run_download_job(
        self,
        job_id: str,
        values: list[dict[str, Any]],
        folder: str,
        cancel_event: threading.Event,
    ) -> None:
        workers = min(DOWNLOAD_WORKERS, len(values)) or 1
        try:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="download") as pool:
                for _ in pool.map(
                    lambda value: self._download_one(job_id, value, folder, cancel_event),
                    values,
                ):
                    pass
        finally:
            with self._jobs_lock:
                self._download_cancels.pop(job_id, None)
                no_active_downloads = not self._download_cancels
            if no_active_downloads:
                with self._name_locks_guard:
                    self._name_locks.clear()
            current_label = "已取消保存" if cancel_event.is_set() else "保存完成"
            self._update_job(job_id, done=True, current=current_label)

    def _download_one(
        self,
        job_id: str,
        value: dict[str, Any],
        folder: str,
        cancel_event: threading.Event,
    ) -> None:
        name = str(value.get("suggested_name") or "资源")
        media_url = str(value.get("media_url") or "")
        if cancel_event.is_set():
            outcome = "cancelled"
            result = {"name": name, "media_url": media_url, "status": "cancelled", "error": "已取消保存"}
        else:
            self._update_job(job_id, current=name)
            try:
                item = MediaItem(**value)
                target_filename = safe_download_filename(item)
                with self._name_lock(folder, target_filename):
                    details = download_item_with_details(item, folder, cancel_event=cancel_event)
                outcome = str(details["status"])
                result = {"name": name, "media_url": media_url, **details}
            except DownloadCancelledError:
                outcome = "cancelled"
                result = {"name": name, "media_url": media_url, "status": "cancelled", "error": "已取消保存"}
            except Exception as exc:  # noqa: BLE001 - preserve per-item failure detail.
                LOGGER.exception("download_failed name=%s url=%s", name, media_url)
                outcome = "failed"
                result = {"name": name, "media_url": media_url, "status": "failed", "error": str(exc)}
        with self._jobs_lock:
            job = self._jobs[job_id]
            job[outcome] = int(job.get(outcome, 0)) + 1
            if result.get("renamed_due_to_collision"):
                job["renamed"] = int(job.get("renamed", 0)) + 1
            job["completed"] += 1
            job["results"].append(result)
            if outcome in {"failed", "cancelled"}:
                job["failed_values"].append(value)

    def _name_lock(self, folder: str, name: str) -> threading.Lock:
        key = os.path.join(folder, name)
        with self._name_locks_guard:
            lock = self._name_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._name_locks[key] = lock
            return lock

    def _update_job(self, job_id: str, **changes: Any) -> None:
        with self._jobs_lock:
            self._jobs[job_id].update(changes)

    def get_initial_state(self) -> dict[str, Any]:
        diagnostics = runtime_diagnostics()
        return {
            "folder": self._preferred_folder(),
            "version": APP_VERSION,
            "build": APP_BUILD,
            "app_path": _application_path(),
            "max_batch_links": MAX_BATCH_LINKS,
            "history_limit": HISTORY_LIMIT,
            "runtime": diagnostics,
            "plugin": self._favorites_plugin.get_state(),
        }

    # ── Douyin Favorites Companion Plugin Bridge ────────────────────────

    def plugin_get_state(self, include_queues: bool = True) -> dict[str, Any]:
        return self._favorites_plugin.get_state(include_queues=bool(include_queues))

    def plugin_set_enabled(self, enabled: bool) -> dict[str, Any]:
        return self._favorites_plugin.set_enabled(bool(enabled))

    def plugin_update_config(
        self,
        poll_interval_minutes: int | None = None,
        auto_preparse: bool | None = None,
        auto_unfavorite: bool | None = None,
    ) -> dict[str, Any]:
        return self._favorites_plugin.update_config(
            poll_interval_minutes=poll_interval_minutes,
            auto_preparse=auto_preparse,
            auto_unfavorite=auto_unfavorite,
        )

    def plugin_start_login(self) -> dict[str, Any]:
        return self._favorites_plugin.start_login()

    def plugin_cancel_login(self) -> dict[str, Any]:
        return self._favorites_plugin.cancel_login()

    def plugin_logout(self) -> dict[str, Any]:
        return self._favorites_plugin.logout()

    def plugin_refresh_folders(self) -> dict[str, Any]:
        return self._favorites_plugin.refresh_folders()

    def plugin_select_folder(self, collects_id: str, folder_name: str = "") -> dict[str, Any]:
        return self._favorites_plugin.select_folder(collects_id, folder_name)

    def plugin_load_folder_videos(self, collects_id: str = "", limit: int = 40) -> dict[str, Any]:
        return self._favorites_plugin.load_folder_videos(collects_id=collects_id, limit=limit)

    def plugin_set_baseline(
        self,
        aweme_id_or_url: str,
        title: str = "",
        snapshot_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._favorites_plugin.set_baseline(
            aweme_id_or_url,
            title=title,
            snapshot_ids=snapshot_ids,
        )

    def plugin_check_now(self) -> dict[str, Any]:
        return self._favorites_plugin.check_now()

    def plugin_preparse_items(self, aweme_ids: list[str] | None = None) -> dict[str, Any]:
        return self._favorites_plugin.start_preparse(aweme_ids)

    def plugin_consume_preparsed(self, aweme_ids: list[str] | None = None) -> dict[str, Any]:
        return self._favorites_plugin.consume_preparsed(aweme_ids)

    def plugin_mark_links_parsed(self, links: list[str]) -> dict[str, Any]:
        deleted = self._favorites_plugin.mark_links_parsed(links)
        return {"ok": True, "deleted": deleted, "state": self._favorites_plugin.get_state()}

    def plugin_delete_queue_items(self, aweme_ids: list[str] | None = None) -> dict[str, Any]:
        return self._favorites_plugin.delete_queue_items(aweme_ids)

    def plugin_start_unfavorite(self, aweme_ids: list[str] | None = None) -> dict[str, Any]:
        return self._favorites_plugin.start_unfavorite(aweme_ids)

    def plugin_stop_unfavorite(self) -> dict[str, Any]:
        return self._favorites_plugin.stop_unfavorite()

    def plugin_delete_unfavorite_items(self, aweme_ids: list[str] | None = None) -> dict[str, Any]:
        return self._favorites_plugin.delete_unfavorite_items(aweme_ids)

    def plugin_open_storage_dir(self) -> dict[str, Any]:
        return self._favorites_plugin.open_storage_dir()

    def _resolve_preview_urls(self, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        for result in results:
            copied = dict(result)
            items = []
            for value in result.get("items") or []:
                item = dict(value)
                preview = str(item.get("preview_url") or "")
                if preview.startswith(f"{PREVIEW_CACHE_SCHEME}://"):
                    item["preview_url"] = self._preview_server.resolve(preview) if self._preview_server else ""
                items.append(item)
            copied["items"] = items
            output.append(copied)
        return output

    @staticmethod
    def _validated_folder(folder: str) -> str:
        target = Path(str(folder or "")).expanduser()
        if not target.is_absolute():
            raise ValueError("保存位置必须是本机绝对路径。")
        resolved = target.resolve(strict=False)
        # "/" on macOS, "C:\\" on Windows: a bare volume root is never a
        # sensible destination for a batch download.
        if resolved == Path(resolved.anchor):
            raise ValueError("不能把磁盘根目录作为保存位置。")
        return str(resolved)

    @staticmethod
    def _validated_media_value(value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError("资源参数格式无效。")
        unknown = set(value) - MEDIA_ITEM_FIELDS
        if unknown:
            raise ValueError(f"资源包含不支持的字段：{', '.join(sorted(unknown))}")
        copied = {key: value[key] for key in MEDIA_ITEM_FIELDS if key in value}
        kind = str(copied.get("kind") or "")
        if kind not in ALLOWED_MEDIA_KINDS:
            raise ValueError("资源类型必须是视频或图片。")
        media_url = str(copied.get("media_url") or "")
        if urlparse(media_url).scheme.lower() not in ALLOWED_URL_SCHEMES:
            raise ValueError("资源地址必须使用 http 或 https。")
        if is_disallowed_remote_host(media_url):
            raise ValueError("资源地址不能指向本机或链路本地地址。")
        copied["media_url"] = media_url
        copied["suggested_name"] = os.path.basename(str(copied.get("suggested_name") or ""))[:240]
        headers = copied.get("headers")
        if headers is not None and not isinstance(headers, dict):
            raise ValueError("资源请求头格式无效。")
        copied["headers"] = {
            key: str(value)[:1000]
            for key, value in (headers or {}).items()
            if key in {"User-Agent", "Referer", "Accept"}
        }
        options = copied.get("quality_options")
        safe_options: list[dict[str, Any]] = []
        if isinstance(options, list):
            for option in options[:20]:
                if not isinstance(option, dict):
                    continue
                option_url = str(option.get("url") or "")
                if (
                    urlparse(option_url).scheme.lower() not in ALLOWED_URL_SCHEMES
                    or is_disallowed_remote_host(option_url)
                ):
                    continue
                try:
                    bitrate = max(0, int(option.get("bitrate") or 0))
                except (TypeError, ValueError):
                    bitrate = 0
                safe_options.append(
                    {
                        "label": str(option.get("label") or "清晰度")[:80],
                        "url": option_url,
                        "bitrate": bitrate,
                    }
                )
        copied["quality_options"] = safe_options
        copied["quality_label"] = str(copied.get("quality_label") or "")[:80]
        return copied


def _prepare_close(window: Any, api: PickerApi) -> None:
    """Enable native confirmation only while visible parse cards would be lost."""
    window.confirm_close = api.has_results()


def main() -> None:
    global _MAIN_WINDOW, _MAIN_TRAY
    preview_server = PreviewServer()
    preview_server.start()
    api = PickerApi(preview_server=preview_server)
    window = webview.create_window(
        "视频资源整理",
        url=INDEX_URL,
        js_api=api,
        width=820,
        height=600,
        min_size=(520, 300),
        background_color="#fbfbfa",
        localization={
            "global.quitConfirmation": "现在已经有解析内容，是否确认退出？",
            "global.quit": "确认退出",
            "global.cancel": "取消",
        },
    )
    _MAIN_WINDOW = window
    tray = BackgroundTrayController(
        window=window,
        api=api,
        icon_path=TRAY_ICON_PATH,
        prepare_close=_prepare_close,
    )
    _MAIN_TRAY = tray
    window.events.closing += tray.handle_window_closing

    def close_resources() -> None:
        tray.cleanup()
        api.close()

    window.events.closed += close_resources
    debug_enabled = os.environ.get("SHORT_VIDEO_PICKER_WEBVIEW_DEBUG") == "1"

    def on_shown() -> None:
        _capture_main_hwnd()
        register_host_window(window)
        tray.ensure_ready()
        api.start_plugins()
        LOGGER.info("webview_event shown")

    def on_loaded() -> None:
        tray.ensure_ready()
        LOGGER.info("webview_event loaded")

    window.events.shown += on_shown
    window.events.restored += lambda: _schedule_dock_badge("")
    window.events.before_load += lambda: LOGGER.info("webview_event before_load")
    window.events.loaded += on_loaded
    if debug_enabled:
        os.environ["PYWEBVIEW_LOG"] = "DEBUG"
    LOGGER.info(
        "desktop_start path=%s python=%s arch=%s debug=%s",
        _application_path(), sys.version.split()[0], platform.machine(), debug_enabled,
    )
    try:
        webview.start(
            gui="edgechromium" if IS_WINDOWS else "cocoa",
            private_mode=False,
            icon=str(ICON_PATH),
            debug=debug_enabled,
        )
    except BaseException:
        LOGGER.exception("desktop_fatal")
        raise
    finally:
        tray.cleanup()
        api.close()
        _MAIN_TRAY = None


if __name__ == "__main__":
    main()
