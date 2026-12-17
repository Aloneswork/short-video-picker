"""Companion plugin: silent background monitor for Douyin Favorites folders.

This module is strictly opt-in (disabled by default). When explicitly enabled by
the user inside the main desktop application, it maintains an isolated persistent
Edge profile for the user's Douyin session, periodically checks a user-selected
favorites folder in headless silent mode (audio muted, video playback disabled,
media streams blocked), incrementally records newly favorited works after a
user-chosen baseline video, optionally pre-parses them via ``parser_assistant``,
and deletes original share links once parsed.
"""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen

try:
    import websocket
except ImportError:
    websocket = None

from app_config import MAX_BATCH_LINKS, resource_dir
from app_logging import configure_logging
from core import extract_aweme_author, extract_douyin_item_id, is_aweme_image_post
from platform_support import (
    CREATE_NO_WINDOW,
    IS_WINDOWS,
    app_data_dir,
    child_environment,
    child_process_options,
    open_folder_in_file_manager,
    terminate_process_tree,
)
from public_browser import (
    BROWSERS,
    BROWSER_START_TIMEOUT,
    EDGE_DISABLED_FEATURES,
    _CDP,
    _browser_user_agent,
    _free_port,
)


LOGGER = configure_logging("favorites_plugin")

ALL_FAVORITES_FOLDER_ID = "__all__"
ALL_FAVORITES_FOLDER_NAME = "全部收藏（默认列表）"
DOUYIN_FAVORITES_URL = "https://www.douyin.com/user/self?showTab=favorite_collection"

DEFAULT_POLL_INTERVAL_MINUTES = 10
MIN_POLL_INTERVAL_MINUTES = 1
MAX_POLL_INTERVAL_MINUTES = 1440
WATERMARK_LIMIT = 50
SEEN_IDS_LIMIT = 5000
LOGIN_POLL_INTERVAL_SECONDS = 1.2
LOGIN_TIMEOUT_SECONDS = 300
LOGIN_POST_SUCCESS_HOLD_SECONDS = 30
HEADLESS_NAV_TIMEOUT_SECONDS = 35
HEADLESS_SCAN_MAX_SECONDS = 180
SCAN_HARD_ITEM_LIMIT = 5000
SCROLL_IDLE_ROUNDS = 6

# Anti-risk-control throttle for彻底取消收藏:
# Wait 1s + random(0..3s) between requests and never exceed 3 items in any 3s window.
UNFAVORITE_MIN_DELAY_SECONDS = 1.0
UNFAVORITE_MAX_JITTER_SECONDS = 3.0
UNFAVORITE_WINDOW_SECONDS = 3.0
UNFAVORITE_MAX_PER_WINDOW = 3
UNFAVORITE_QUEUE_LIMIT = 300

# Block every video/audio stream at the browser network layer so even if Douyin
# renders a player node on a favorites page, zero media bytes are downloaded or
# played.
BLOCKED_MEDIA_PATTERNS: tuple[str, ...] = (
    "*douyinvod.com*",
    "*bytevcloudapi.com*",
    "*zjcdn.com*video*",
    "*.mp4*",
    "*.m3u8*",
    "*.flv*",
    "*.mp3*",
    "*.m4a*",
    "*.aac*",
    "*.webm*",
    "*.ts?*",
)

# Injected before any page script runs to guarantee silent, non-playing pages.
SILENT_NO_AUTOPLAY_SCRIPT = r"""
(() => {
  try {
    const silence = (el) => {
      try {
        el.muted = true;
        el.volume = 0;
        el.autoplay = false;
        el.preload = 'none';
        if (typeof el.pause === 'function') el.pause();
      } catch {}
    };
    const noopPlay = function () {
      silence(this);
      return Promise.resolve();
    };
    if (window.HTMLMediaElement && HTMLMediaElement.prototype) {
      HTMLMediaElement.prototype.play = noopPlay;
      try {
        Object.defineProperty(HTMLMediaElement.prototype, 'autoplay', {
          get() { return false; },
          set() {},
          configurable: true,
        });
      } catch {}
    }
    const mo = new MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.addedNodes) {
          if (!node || node.nodeType !== 1) continue;
          if (node.tagName === 'VIDEO' || node.tagName === 'AUDIO') {
            silence(node);
          } else if (node.querySelectorAll) {
            node.querySelectorAll('video,audio').forEach(silence);
          }
        }
      }
    });
    const attach = () => {
      if (document.documentElement) {
        mo.observe(document.documentElement, { childList: true, subtree: true });
      }
    };
    attach();
    document.addEventListener('DOMContentLoaded', attach, { once: true });
  } catch {}
})();
""".strip()

_AUTH_COOKIE_NAMES = frozenset({"sessionid", "sessionid_ss", "sid_tt"})
_INVALID_ACCOUNT_NAMES = frozenset(
    {"未登录", "登录", "立即登录", "登录/注册", "扫码登录", "验证码登录", "抖音", "我的"}
)
_FAVORITES_ENDPOINTS = (
    "/aweme/v1/web/user/profile/self/",
    "/aweme/v1/web/collects/list/",
    "/aweme/v1/web/collects/video/list/",
    "/aweme/v1/web/aweme/listcollection/",
    "/passport/web/account/info/",
)


def _clean_account_nickname(raw: object) -> str:
    """Filter out Douyin login-prompt placeholders like '未登录' from nicknames."""
    text = str(raw or "").strip()
    if not text or text in _INVALID_ACCOUNT_NAMES:
        return ""
    if any(token in text for token in ("未登录", "扫码登录", "验证码登录", "抖音")):
        return ""
    return text[:100]


@dataclass
class FavoriteFolder:
    collects_id: str
    name: str
    total_number: int = 0
    is_all: bool = False


@dataclass
class FavoriteVideo:
    aweme_id: str
    share_url: str
    title: str = ""
    author: str = ""
    media_type: str = "video"
    cover_url: str = ""
    create_time: int = 0
    aweme_type: int = 0


class UnfavoriteRateLimiter:
    """Rate limiter enforcing ``1s + random(0..3s)`` gap and <= 3 items per 3s window."""

    def __init__(
        self,
        *,
        min_delay: float = UNFAVORITE_MIN_DELAY_SECONDS,
        max_jitter: float = UNFAVORITE_MAX_JITTER_SECONDS,
        window_seconds: float = UNFAVORITE_WINDOW_SECONDS,
        max_per_window: int = UNFAVORITE_MAX_PER_WINDOW,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        uniform_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.min_delay = max(0.0, float(min_delay))
        self.max_jitter = max(0.0, float(max_jitter))
        self.window_seconds = max(0.1, float(window_seconds))
        self.max_per_window = max(1, int(max_per_window))
        self._clock = clock
        self._sleep = sleep_fn
        self._uniform = uniform_fn
        self.timestamps: list[float] = []

    def wait_for_slot(self, stop_event: threading.Event | None = None) -> bool:
        """Sleep as needed to honor anti-risk-control pacing. Returns False if cancelled."""
        if stop_event and stop_event.is_set():
            return False
        wait_seconds = 0.0
        now = self._clock()
        if self.timestamps:
            wait_seconds = self.min_delay + max(0.0, float(self._uniform(0.0, self.max_jitter)))
        cutoff = now - self.window_seconds
        self.timestamps = [ts for ts in self.timestamps if ts > cutoff]
        if len(self.timestamps) >= self.max_per_window:
            earliest_clear = self.timestamps[0] + self.window_seconds + 0.05
            wait_seconds = max(wait_seconds, earliest_clear - now)
        if wait_seconds > 0:
            if stop_event is not None:
                if stop_event.wait(timeout=wait_seconds):
                    return False
            else:
                self._sleep(wait_seconds)
        if stop_event and stop_event.is_set():
            return False
        acquired = self._clock()
        cutoff = acquired - self.window_seconds
        self.timestamps = [ts for ts in self.timestamps if ts > cutoff]
        self.timestamps.append(acquired)
        return True


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def build_parseable_douyin_url(
    aweme_id: str,
    *,
    media_type: str = "video",
    raw_share_url: str = "",
) -> str:
    """Return a clean, directly parseable Douyin work URL without tracking params."""
    clean_id = re.sub(r"\D+", "", str(aweme_id or ""))
    if not clean_id:
        return str(raw_share_url or "").strip()
    raw_path = urlparse(str(raw_share_url or "")).path.lower()
    if "/slides/" in raw_path or media_type == "slides":
        # www.douyin.com/slides/<id> serves an empty shell page; Douyin's
        # official share links resolve to www.iesdouyin.com/share/slides/<id>/.
        return f"https://www.iesdouyin.com/share/slides/{clean_id}/"
    if "/note/" in raw_path or media_type in {"note", "image"}:
        return f"https://www.douyin.com/note/{clean_id}"
    return f"https://www.douyin.com/video/{clean_id}"


def _first_cover_url(aweme: dict[str, Any]) -> str:
    video = aweme.get("video")
    if isinstance(video, dict):
        for key in ("cover", "origin_cover", "dynamic_cover"):
            node = video.get(key)
            if isinstance(node, dict):
                urls = node.get("url_list") or node.get("urlList") or []
                if isinstance(urls, list):
                    for candidate in urls:
                        if isinstance(candidate, str) and candidate.startswith("http"):
                            return candidate
    images = aweme.get("images")
    if isinstance(images, list):
        for image in images:
            if isinstance(image, dict):
                urls = image.get("url_list") or image.get("urlList") or []
                if isinstance(urls, list):
                    for candidate in urls:
                        if isinstance(candidate, str) and candidate.startswith("http"):
                            return candidate
    return ""


def parse_collects_list_payload(payload: dict[str, Any]) -> list[FavoriteFolder]:
    """Extract favorites folders from ``/aweme/v1/web/collects/list/`` JSON."""
    raw_list = payload.get("collects_list") or payload.get("collectsList") or []
    if not isinstance(raw_list, list):
        return []
    folders: list[FavoriteFolder] = []
    seen: set[str] = set()
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        folder_id = str(
            entry.get("collects_id_str")
            or entry.get("collects_id")
            or entry.get("collectsId")
            or ""
        ).strip()
        name = str(entry.get("collects_name") or entry.get("collectsName") or "").strip()
        if not folder_id or folder_id in seen:
            continue
        seen.add(folder_id)
        raw_count = entry.get("total_number", entry.get("totalNumber", entry.get("aweme_count", 0)))
        try:
            total_number = max(0, int(raw_count or 0))
        except (TypeError, ValueError):
            total_number = 0
        folders.append(
            FavoriteFolder(
                collects_id=folder_id,
                name=name or f"收藏夹 {folder_id[-4:]}",
                total_number=total_number,
                is_all=False,
            )
        )
    return folders


def parse_aweme_list_payload(payload: dict[str, Any]) -> tuple[list[FavoriteVideo], bool]:
    """Extract favorite videos and ``has_more`` from Douyin collection list JSON."""
    raw_list = payload.get("aweme_list") or payload.get("awemeList") or []
    has_more = bool(payload.get("has_more") or payload.get("hasMore"))
    if not isinstance(raw_list, list):
        return [], has_more
    videos: list[FavoriteVideo] = []
    seen: set[str] = set()
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        aweme_id = str(entry.get("aweme_id") or entry.get("awemeId") or "").strip()
        if not aweme_id or aweme_id in seen:
            continue
        seen.add(aweme_id)
        share_info = entry.get("share_info") if isinstance(entry.get("share_info"), dict) else {}
        raw_share = str(
            entry.get("share_url")
            or share_info.get("share_url")
            or share_info.get("shareUrl")
            or ""
        ).strip()
        aweme_type_raw = entry.get("aweme_type", entry.get("awemeType", ""))
        aweme_type = str(aweme_type_raw)
        try:
            aweme_type_int = int(aweme_type_raw) if str(aweme_type_raw).strip() != "" else 0
        except (TypeError, ValueError):
            aweme_type_int = 0
        if is_aweme_image_post(entry) or aweme_type in {"68", "150"}:
            media_type = "slides" if bool(entry.get("is_slides") or entry.get("isSlides")) else "note"
            if aweme_type_int == 0:
                aweme_type_int = 68
        else:
            media_type = "video"
        title = str(entry.get("desc") or entry.get("preview_title") or "").strip()[:300]
        author = extract_aweme_author(entry)
        raw_time = entry.get("create_time", entry.get("createTime", 0))
        try:
            create_time = max(0, int(raw_time or 0))
        except (TypeError, ValueError):
            create_time = 0
        videos.append(
            FavoriteVideo(
                aweme_id=aweme_id,
                share_url=build_parseable_douyin_url(
                    aweme_id,
                    media_type=media_type,
                    raw_share_url=raw_share,
                ),
                title=title or f"抖音作品 {aweme_id}",
                author=author,
                media_type=media_type,
                cover_url=_first_cover_url(entry),
                create_time=create_time,
                aweme_type=aweme_type_int,
            )
        )
    return videos, has_more


def compute_incremental_additions(
    scanned_videos: list[FavoriteVideo],
    baseline_aweme_id: str,
    watermark_ids: list[str],
    seen_ids: set[str],
) -> tuple[list[FavoriteVideo], bool, list[str]]:
    """Return newly favorited items above the user's baseline/watermark.

    ``scanned_videos`` must be ordered newest-first (matching Douyin's folder
    order). Traversal stops at the first occurrence of ``baseline_aweme_id`` or
    any surviving ID in ``watermark_ids`` so that removing the original baseline
    video from the folder never causes the whole historical folder to be dumped.
    """
    if not scanned_videos:
        return [], False, list(watermark_ids)

    stop_set: set[str] = set()
    if baseline_aweme_id:
        stop_set.add(baseline_aweme_id)
    for item_id in watermark_ids:
        if item_id:
            stop_set.add(item_id)

    new_items: list[FavoriteVideo] = []
    local_seen: set[str] = set()
    anchor_hit = False
    anchor_idx: int | None = None

    for idx, video in enumerate(scanned_videos):
        if not video.aweme_id:
            continue
        if video.aweme_id in stop_set:
            anchor_hit = True
            anchor_idx = idx
            break
        if video.aweme_id in seen_ids or video.aweme_id in local_seen:
            continue
        local_seen.add(video.aweme_id)
        new_items.append(video)

    # Keep rolling watermarks anchored at the surviving baseline/watermark and
    # older videos beneath it, so newly discovered items above the baseline
    # (which may be unfavorited immediately) never evict fallback watermarks.
    if anchor_idx is not None:
        anchor_tail = [video.aweme_id for video in scanned_videos[anchor_idx : anchor_idx + WATERMARK_LIMIT]]
        merged_watermarks: list[str] = []
        for candidate_id in anchor_tail + list(watermark_ids):
            if candidate_id and candidate_id not in merged_watermarks:
                merged_watermarks.append(candidate_id)
            if len(merged_watermarks) >= WATERMARK_LIMIT:
                break
        return new_items, True, merged_watermarks

    # Safety circuit breaker: when a baseline/watermark was configured but NONE
    # of them appeared in this scan (e.g. baseline deleted, folder switched or
    # partial load), NEVER treat the entire historical folder as new additions.
    if stop_set:
        return [], False, list(watermark_ids)[:WATERMARK_LIMIT]

    return new_items, False, list(watermark_ids)[:WATERMARK_LIMIT]


def _default_state() -> dict[str, Any]:
    return {
        "enabled": False,  # Always disabled by default; user opts in explicitly.
        "auto_preparse": False,  # Pre-parsing is opt-in (default OFF).
        "auto_unfavorite": False,  # Auto-unfavorite after parse is opt-in (default OFF).
        "poll_interval_minutes": DEFAULT_POLL_INTERVAL_MINUTES,
        "logged_in": False,
        "account_name": "",
        "selected_folder_id": "",
        "selected_folder_name": "",
        "baseline_aweme_id": "",
        "baseline_title": "",
        "watermark_ids": [],
        "seen_aweme_ids": [],
        "folders_cache": [],
        "last_check_at": "",
        "last_new_count": 0,
        "last_error": "",
    }


class FavoritesPluginStore:
    """Thread-safe persistent local store for plugin config, queue, and links file."""

    def __init__(self, plugin_dir: str | Path | None = None) -> None:
        self.root = (
            Path(plugin_dir).expanduser()
            if plugin_dir is not None
            else app_data_dir() / "plugins" / "douyin_favorites"
        )
        self.state_path = self.root / "state.json"
        self.db_path = self.root / "queue.sqlite3"
        self.links_file_path = self.root / "pending_links.txt"
        self.profile_dir = self.root / "browser_profile"
        self._lock = threading.RLock()
        self._db_initialized = False

    def ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def load_state(self) -> dict[str, Any]:
        with self._lock:
            state = _default_state()
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    state.update(raw)
            except (OSError, json.JSONDecodeError):
                pass
            state["enabled"] = bool(state.get("enabled", False))
            state["auto_preparse"] = bool(state.get("auto_preparse", False))
            # Auto-unfavorite on discovery is disabled; manual unfavorite remains available.
            state["auto_unfavorite"] = False
            try:
                interval = int(state.get("poll_interval_minutes") or DEFAULT_POLL_INTERVAL_MINUTES)
            except (TypeError, ValueError):
                interval = DEFAULT_POLL_INTERVAL_MINUTES
            state["poll_interval_minutes"] = max(
                MIN_POLL_INTERVAL_MINUTES,
                min(MAX_POLL_INTERVAL_MINUTES, interval),
            )
            state["logged_in"] = bool(state.get("logged_in", False))
            state["account_name"] = _clean_account_nickname(state.get("account_name"))
            state["watermark_ids"] = [str(v) for v in (state.get("watermark_ids") or []) if str(v)][:WATERMARK_LIMIT]
            state["seen_aweme_ids"] = [str(v) for v in (state.get("seen_aweme_ids") or []) if str(v)][-SEEN_IDS_LIMIT:]
            state["ignored_unfavorite_ids"] = [
                str(v) for v in (state.get("ignored_unfavorite_ids") or []) if str(v)
            ][-SEEN_IDS_LIMIT:]
            state["folders_cache"] = list(state.get("folders_cache") or [])
            return state

    def update_state(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            state = self.load_state()
            state.update(updates)
            state["watermark_ids"] = [str(v) for v in (state.get("watermark_ids") or []) if str(v)][:WATERMARK_LIMIT]
            state["seen_aweme_ids"] = [str(v) for v in (state.get("seen_aweme_ids") or []) if str(v)][-SEEN_IDS_LIMIT:]
            state["ignored_unfavorite_ids"] = [
                str(v) for v in (state.get("ignored_unfavorite_ids") or []) if str(v)
            ][-SEEN_IDS_LIMIT:]
            self.ensure_dirs()
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.state_path)
            return state

    def _conn(self) -> sqlite3.Connection:
        self.ensure_dirs()
        conn = sqlite3.connect(str(self.db_path), timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        if not self._db_initialized:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.Error:
                pass
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS favorite_queue (
                    aweme_id TEXT PRIMARY KEY,
                    share_url TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    author TEXT NOT NULL DEFAULT '',
                    folder_id TEXT NOT NULL DEFAULT '',
                    folder_name TEXT NOT NULL DEFAULT '',
                    media_type TEXT NOT NULL DEFAULT 'video',
                    aweme_type INTEGER NOT NULL DEFAULT 0,
                    discovered_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    error_message TEXT NOT NULL DEFAULT '',
                    parse_result_json TEXT NOT NULL DEFAULT ''
                )
                """
            )
            # Migrate existing tables created before aweme_type was stored.
            cols = {row[1] for row in conn.execute("PRAGMA table_info(favorite_queue)").fetchall()}
            if "aweme_type" not in cols:
                conn.execute("ALTER TABLE favorite_queue ADD COLUMN aweme_type INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS unfavorite_queue (
                    aweme_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    author TEXT NOT NULL DEFAULT '',
                    aweme_type INTEGER NOT NULL DEFAULT 0,
                    parsed_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ready',
                    error_message TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.commit()
            self._db_initialized = True
        return conn

    def sync_links_file(self) -> None:
        """Keep ``pending_links.txt`` synchronized with unparsed share links only."""
        with self._lock:
            conn = self._conn()
            try:
                rows = conn.execute(
                    "SELECT share_url FROM favorite_queue "
                    "WHERE status IN ('pending', 'failed') AND share_url != '' "
                    "ORDER BY discovered_at ASC, rowid ASC"
                ).fetchall()
            finally:
                conn.close()
            lines = [str(row["share_url"]).strip() for row in rows if str(row["share_url"]).strip()]
            self.ensure_dirs()
            if lines:
                tmp = self.links_file_path.with_suffix(".txt.tmp")
                tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.replace(tmp, self.links_file_path)
            else:
                try:
                    self.links_file_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def add_discovered_videos(
        self,
        videos: list[FavoriteVideo],
        *,
        folder_id: str,
        folder_name: str,
    ) -> list[dict[str, Any]]:
        """Incrementally persist newly discovered videos into local storage."""
        if not videos:
            return []
        timestamp = _now_iso()
        added: list[dict[str, Any]] = []
        with self._lock:
            conn = self._conn()
            try:
                with conn:
                    for video in videos:
                        cursor = conn.execute(
                            """
                            INSERT OR IGNORE INTO favorite_queue (
                                aweme_id, share_url, title, author,
                                folder_id, folder_name, media_type, aweme_type,
                                discovered_at, status, error_message, parse_result_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', '')
                            """,
                            (
                                video.aweme_id,
                                video.share_url,
                                video.title[:300],
                                video.author[:120],
                                folder_id,
                                folder_name[:120],
                                video.media_type,
                                int(video.aweme_type or 0),
                                timestamp,
                            ),
                        )
                        if cursor.rowcount:
                            added.append(
                                {
                                    "aweme_id": video.aweme_id,
                                    "share_url": video.share_url,
                                    "title": video.title[:300],
                                    "author": video.author[:120],
                                    "folder_id": folder_id,
                                    "folder_name": folder_name[:120],
                                    "media_type": video.media_type,
                                    "aweme_type": int(video.aweme_type or 0),
                                    "discovered_at": timestamp,
                                    "status": "pending",
                                }
                            )
            finally:
                conn.close()
            if added:
                state = self.load_state()
                seen = list(state.get("seen_aweme_ids") or [])
                seen_set = set(seen)
                for item in added:
                    if item["aweme_id"] not in seen_set:
                        seen.append(item["aweme_id"])
                        seen_set.add(item["aweme_id"])
                self.update_state({"seen_aweme_ids": seen[-SEEN_IDS_LIMIT:]})
                self.sync_links_file()
        return added

    def queue_counts(self) -> tuple[int, int, int, int]:
        """Return (pending_count, preparsed_count, total_queue_count, unfavorite_count) without JSON parsing."""
        with self._lock:
            conn = self._conn()
            try:
                rows = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM favorite_queue GROUP BY status"
                ).fetchall()
                unfav_row = conn.execute("SELECT COUNT(*) AS cnt FROM unfavorite_queue").fetchone()
            finally:
                conn.close()
        pending = 0
        preparsed = 0
        total = 0
        for row in rows:
            status = str(row["status"])
            cnt = int(row["cnt"] or 0)
            total += cnt
            if status in {"pending", "failed", "preparsing"}:
                pending += cnt
            elif status == "preparsed":
                preparsed += cnt
        unfav_count = int(unfav_row["cnt"] or 0) if unfav_row is not None else 0
        return pending, preparsed, total, unfav_count

    def list_queue(self, include_payload: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn()
            try:
                rows = conn.execute(
                    "SELECT aweme_id, share_url, title, author, folder_id, folder_name, "
                    "media_type, discovered_at, status, error_message, parse_result_json "
                    "FROM favorite_queue ORDER BY rowid DESC"
                ).fetchall()
            finally:
                conn.close()
            output: list[dict[str, Any]] = []
            for row in rows:
                entry = {
                    "aweme_id": str(row["aweme_id"]),
                    "share_url": str(row["share_url"]),
                    "title": str(row["title"]),
                    "author": str(row["author"]),
                    "folder_id": str(row["folder_id"]),
                    "folder_name": str(row["folder_name"]),
                    "media_type": str(row["media_type"]),
                    "discovered_at": str(row["discovered_at"]),
                    "status": str(row["status"]),
                    "error_message": str(row["error_message"]),
                    "item_count": 0,
                }
                raw_json = str(row["parse_result_json"] or "")
                if raw_json:
                    try:
                        parsed = json.loads(raw_json)
                        items = parsed.get("items") if isinstance(parsed, dict) else []
                        entry["item_count"] = len(items) if isinstance(items, list) else 0
                        if include_payload and isinstance(parsed, dict):
                            entry["parse_result"] = parsed
                    except json.JSONDecodeError:
                        pass
                output.append(entry)
            return output

    def mark_preparsing(self, aweme_ids: list[str]) -> None:
        if not aweme_ids:
            return
        with self._lock:
            conn = self._conn()
            try:
                with conn:
                    conn.executemany(
                        "UPDATE favorite_queue SET status = 'preparsing', error_message = '' "
                        "WHERE aweme_id = ? AND status IN ('pending', 'failed')",
                        [(item_id,) for item_id in aweme_ids],
                    )
            finally:
                conn.close()

    def save_preparse_result(self, aweme_id: str, result: dict[str, Any]) -> bool:
        """Store pre-parsed media result and immediately delete the raw share link."""
        items = result.get("items") if isinstance(result.get("items"), list) else []
        with self._lock:
            conn = self._conn()
            try:
                with conn:
                    if items:
                        # Parsed successfully: clear the original share link so it is
                        # removed from pending_links.txt while keeping the pre-parsed
                        # media cards ready for user selection & download.
                        conn.execute(
                            "UPDATE favorite_queue SET status = 'preparsed', share_url = '', "
                            "error_message = '', parse_result_json = ?, "
                            "title = CASE WHEN ? != '' THEN ? ELSE title END, "
                            "author = CASE WHEN ? != '' THEN ? ELSE author END "
                            "WHERE aweme_id = ?",
                            (
                                json.dumps(result, ensure_ascii=False),
                                str(result.get("title") or "").strip()[:300],
                                str(result.get("title") or "").strip()[:300],
                                str(result.get("author") or "").strip()[:120],
                                str(result.get("author") or "").strip()[:120],
                                aweme_id,
                            ),
                        )
                    else:
                        err = str(result.get("error") or result.get("error_code") or "预解析未返回媒体")[:240]
                        conn.execute(
                            "UPDATE favorite_queue SET status = 'failed', error_message = ? WHERE aweme_id = ?",
                            (err, aweme_id),
                        )
            finally:
                conn.close()
            self.sync_links_file()
        return bool(items)

    def reset_stuck_preparsing(self) -> None:
        with self._lock:
            conn = self._conn()
            try:
                with conn:
                    conn.execute(
                        "UPDATE favorite_queue SET status = 'pending' WHERE status = 'preparsing'"
                    )
            finally:
                conn.close()
            self.sync_links_file()

    def consume_preparsed(self, aweme_ids: list[str] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Pop pre-parsed ParseResult payloads and return ``(results, consumed_meta)``."""
        with self._lock:
            conn = self._conn()
            try:
                if aweme_ids:
                    placeholders = ",".join("?" for _ in aweme_ids)
                    rows = conn.execute(
                        f"SELECT aweme_id, title, author, aweme_type, parse_result_json FROM favorite_queue "
                        f"WHERE status = 'preparsed' AND aweme_id IN ({placeholders}) ORDER BY rowid ASC",
                        aweme_ids,
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT aweme_id, title, author, aweme_type, parse_result_json FROM favorite_queue "
                        "WHERE status = 'preparsed' ORDER BY rowid ASC"
                    ).fetchall()
                results: list[dict[str, Any]] = []
                consumed_meta: list[dict[str, Any]] = []
                for row in rows:
                    consumed_meta.append(
                        {
                            "aweme_id": str(row["aweme_id"]),
                            "title": str(row["title"]),
                            "author": str(row["author"]),
                            "aweme_type": int(row["aweme_type"] or 0),
                        }
                    )
                    try:
                        parsed = json.loads(str(row["parse_result_json"] or ""))
                        if isinstance(parsed, dict):
                            results.append(parsed)
                    except json.JSONDecodeError:
                        continue
                if consumed_meta:
                    with conn:
                        conn.executemany(
                            "DELETE FROM favorite_queue WHERE aweme_id = ?",
                            [(entry["aweme_id"],) for entry in consumed_meta],
                        )
            finally:
                conn.close()
            self.sync_links_file()
        return results, consumed_meta

    def delete_by_aweme_ids(self, aweme_ids: list[str] | None = None) -> int:
        with self._lock:
            conn = self._conn()
            try:
                with conn:
                    if aweme_ids is None:
                        cursor = conn.execute("DELETE FROM favorite_queue")
                    elif aweme_ids:
                        placeholders = ",".join("?" for _ in aweme_ids)
                        cursor = conn.execute(
                            f"DELETE FROM favorite_queue WHERE aweme_id IN ({placeholders})",
                            aweme_ids,
                        )
                    else:
                        return 0
                    deleted = max(0, int(cursor.rowcount or 0))
            finally:
                conn.close()
            self.sync_links_file()
        return deleted

    def pop_parsed_links(self, links: list[str]) -> list[dict[str, Any]]:
        """Delete parsed original share links and return their metadata for unfavorite tracking."""
        if not links:
            return []
        target_ids: set[str] = set()
        target_urls: set[str] = set()
        for link in links:
            cleaned = str(link or "").strip()
            if not cleaned:
                continue
            target_urls.add(cleaned)
            item_id = extract_douyin_item_id(cleaned)
            if item_id:
                target_ids.add(item_id)
        if not target_ids and not target_urls:
            return []
        with self._lock:
            conn = self._conn()
            try:
                rows = conn.execute(
                    "SELECT aweme_id, share_url, title, author, aweme_type "
                    "FROM favorite_queue WHERE status IN ('pending', 'failed', 'preparsing')"
                ).fetchall()
                matched = [
                    {
                        "aweme_id": str(row["aweme_id"]),
                        "title": str(row["title"]),
                        "author": str(row["author"]),
                        "aweme_type": int(row["aweme_type"] or 0),
                    }
                    for row in rows
                    if str(row["aweme_id"]) in target_ids or str(row["share_url"]) in target_urls
                ]
            finally:
                conn.close()
        if matched:
            self.delete_by_aweme_ids([item["aweme_id"] for item in matched])
        return matched

    def delete_parsed_links(self, links: list[str]) -> int:
        """Delete original share links from the local queue once they have been parsed."""
        return len(self.pop_parsed_links(links))

    def add_unfavorite_candidates(
        self,
        items: list[dict[str, Any]],
        *,
        baseline_aweme_id: str = "",
    ) -> list[str]:
        """Record parsed favorite videos eligible for徹底取消收藏 (never touches baseline)."""
        if not items:
            return []
        timestamp = _now_iso()
        added_ids: list[str] = []
        with self._lock:
            conn = self._conn()
            try:
                with conn:
                    for entry in items:
                        aweme_id = str(entry.get("aweme_id") or "").strip()
                        if not aweme_id or (baseline_aweme_id and aweme_id == baseline_aweme_id):
                            continue
                        cursor = conn.execute(
                            """
                            INSERT OR IGNORE INTO unfavorite_queue (
                                aweme_id, title, author, aweme_type, parsed_at, status, error_message
                            ) VALUES (?, ?, ?, ?, ?, 'ready', '')
                            """,
                            (
                                aweme_id,
                                str(entry.get("title") or "")[:300],
                                str(entry.get("author") or "")[:120],
                                int(entry.get("aweme_type") or 0),
                                timestamp,
                            ),
                        )
                        if cursor.rowcount:
                            added_ids.append(aweme_id)
                    conn.execute(
                        "DELETE FROM unfavorite_queue WHERE rowid NOT IN "
                        "(SELECT rowid FROM unfavorite_queue ORDER BY rowid DESC LIMIT ?)",
                        (UNFAVORITE_QUEUE_LIMIT,),
                    )
            finally:
                conn.close()
        return added_ids

    def list_unfavorite_queue(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn()
            try:
                rows = conn.execute(
                    "SELECT aweme_id, title, author, aweme_type, parsed_at, status, error_message "
                    "FROM unfavorite_queue ORDER BY rowid DESC"
                ).fetchall()
            finally:
                conn.close()
            return [
                {
                    "aweme_id": str(row["aweme_id"]),
                    "title": str(row["title"]),
                    "author": str(row["author"]),
                    "aweme_type": int(row["aweme_type"] or 0),
                    "parsed_at": str(row["parsed_at"]),
                    "status": str(row["status"]),
                    "error_message": str(row["error_message"]),
                }
                for row in rows
            ]

    def mark_unfavorite_status(self, aweme_id: str, status: str, error_message: str = "") -> None:
        with self._lock:
            conn = self._conn()
            try:
                with conn:
                    if status == "done":
                        conn.execute("DELETE FROM unfavorite_queue WHERE aweme_id = ?", (aweme_id,))
                    else:
                        conn.execute(
                            "UPDATE unfavorite_queue SET status = ?, error_message = ? WHERE aweme_id = ?",
                            (status, str(error_message or "")[:240], aweme_id),
                        )
            finally:
                conn.close()

    def reset_stuck_unfavorite(self) -> None:
        with self._lock:
            conn = self._conn()
            try:
                with conn:
                    conn.execute(
                        "UPDATE unfavorite_queue SET status = 'ready' WHERE status = 'running'"
                    )
            finally:
                conn.close()

    def delete_unfavorite_items(self, aweme_ids: list[str] | None = None) -> int:
        with self._lock:
            conn = self._conn()
            try:
                with conn:
                    if aweme_ids is None:
                        cursor = conn.execute("DELETE FROM unfavorite_queue")
                    elif aweme_ids:
                        placeholders = ",".join("?" for _ in aweme_ids)
                        cursor = conn.execute(
                            f"DELETE FROM unfavorite_queue WHERE aweme_id IN ({placeholders})",
                            aweme_ids,
                        )
                    else:
                        return 0
                    return max(0, int(cursor.rowcount or 0))
            finally:
                conn.close()

    def clear_browser_profile(self) -> None:
        with self._lock:
            if self.profile_dir.exists():
                shutil.rmtree(self.profile_dir, ignore_errors=True)


class DouyinSilentBrowser:
    """Persistent-profile Edge controller with strict silent/non-playback guards.

    - ``headless=True`` (default for all monitoring, folder listing, and scanning):
      runs completely hidden (``--headless=new`` + ``CREATE_NO_WINDOW``), mutes
      audio, disables autoplay, injects media-blocking JS, and blocks video/audio
      stream URLs at the CDP network layer.
    - ``headless=False`` (used ONLY when the user clicks "登录抖音"):
      opens an isolated ``--app`` Edge window pointing to Douyin so the user can
      scan QR / sign in, while still keeping ``--mute-audio`` enabled.
    """

    def __init__(self, profile_dir: Path, *, headless: bool = True) -> None:
        self.profile_dir = Path(profile_dir)
        self.headless = bool(headless)
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.process: subprocess.Popen[bytes] | None = None
        self._page_target_id = ""

    def launch_arguments(self, browser: str, initial_url: str = "about:blank") -> list[str]:
        # Note: Do NOT pass --autoplay-policy=document-user-gesture-required;
        # Edge 151+ crashes immediately on startup (0x80000003) when that
        # switch is set. Audio muting and playback suppression are enforced
        # cleanly via --mute-audio, CDP Network.setBlockedURLs, and
        # SILENT_NO_AUTOPLAY_SCRIPT.
        arguments = [
            browser,
            f"--remote-debugging-port={self.port}",
            f"--remote-allow-origins=http://127.0.0.1:{self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-restore-session-state",
            "--mute-audio",
            "--disable-sync",
            "--disable-background-mode",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-extensions",
            f"--disable-features={','.join(EDGE_DISABLED_FEATURES)}",
            f"--user-agent={_browser_user_agent(browser)}",
            "--window-size=1280,900",
        ]
        if not IS_WINDOWS:
            # Keep cookie encryption consistent between interactive login and
            # background headless scans on macOS and avoid Keychain popups.
            arguments.append("--use-mock-keychain")
        if self.headless:
            arguments.extend(
                [
                    "--headless=new" if IS_WINDOWS else "--headless",
                    "--disable-gpu",
                    "--disable-background-networking",
                ]
            )
            if not IS_WINDOWS:
                arguments.append("--no-startup-window")
            arguments.append(initial_url)
        else:
            if IS_WINDOWS:
                # Prevent Edge's Windows compat-layer stub from relaunching
                # into a detached PID and exiting the launcher process with 0.
                arguments.append("--edge-skip-compat-layer-relaunch")
            arguments.extend(["--hide-crash-restore-bubble", "--new-window", initial_url])
        return arguments

    def _request_json(self, path: str, method: str = "GET", timeout: float = 2.0) -> Any:
        request = Request(f"{self.base}{path}", method=method)
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def _cdp_browser_ws(self, timeout: float = 1.5) -> str:
        try:
            payload = self._request_json("/json/version", timeout=timeout)
            return str(payload.get("webSocketDebuggerUrl") or "") if isinstance(payload, dict) else ""
        except Exception:
            return ""

    def _terminate_orphaned_profile_browsers(self) -> None:
        """Stop stale Edge processes still holding THIS plugin's isolated profile."""
        resolved_profile = str(self.profile_dir.resolve())
        profile_token = resolved_profile.lower()
        if not profile_token or "douyin_favorites" not in profile_token:
            return
        if IS_WINDOWS:
            script = (
                "$target = $env:SVP_PROFILE_DIR.ToLowerInvariant(); "
                "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" -ErrorAction SilentlyContinue | "
                "Where-Object { $_.CommandLine -and $_.CommandLine.ToLowerInvariant().Contains($target) } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            env = dict(os.environ)
            env["SVP_PROFILE_DIR"] = profile_token
            try:
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", script],
                    capture_output=True,
                    timeout=8,
                    env=env,
                    creationflags=CREATE_NO_WINDOW,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            return
        import signal

        try:
            completed = subprocess.run(
                ["ps", "-eo", "pid=,command="],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return
        if completed.returncode != 0:
            return
        current_pid = os.getpid()
        matched_pids: list[int] = []
        for raw_line in completed.stdout.splitlines():
            parts = raw_line.strip().split(None, 1)
            if len(parts) != 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            if pid == current_pid:
                continue
            cmdline = parts[1]
            lowered = cmdline.lower()
            if (
                ("microsoft edge" in lowered or "msedge" in lowered)
                and "--user-data-dir=" in cmdline
                and profile_token in lowered
            ):
                matched_pids.append(pid)
        for pid in matched_pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        if matched_pids:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                alive = False
                for pid in matched_pids:
                    try:
                        os.kill(pid, 0)
                        alive = True
                    except OSError:
                        pass
                if not alive:
                    break
                time.sleep(0.1)
            for pid in matched_pids:
                try:
                    os.kill(pid, 0)
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

    def _sanitize_crash_exit_type(self) -> None:
        """Mark prior unclean exit as Normal so Edge does not auto-restore stale tabs."""
        prefs_path = self.profile_dir / "Default" / "Preferences"
        if not prefs_path.is_file():
            return
        try:
            raw = prefs_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        profile_section = data.get("profile")
        if not isinstance(profile_section, dict):
            return
        if profile_section.get("exit_type") == "Normal" and profile_section.get("exited_cleanly") is True:
            return
        profile_section["exit_type"] = "Normal"
        profile_section["exited_cleanly"] = True
        tmp_path = prefs_path.with_suffix(".tmp")
        try:
            tmp_path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp_path, prefs_path)
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def start(self, initial_url: str = "about:blank") -> None:
        browser = next((path for path in BROWSERS if os.path.exists(path)), "")
        if not browser:
            raise RuntimeError("未找到本机 Microsoft Edge，无法启动抖音收藏监控插件。")
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        # Ensure no leftover Edge process from a previous crashed/relaunch run
        # keeps this plugin's isolated profile locked (which would cause Edge
        # to hand off and exit 0 immediately without opening CDP).
        self._terminate_orphaned_profile_browsers()
        if not self.headless:
            self._sanitize_crash_exit_type()
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if IS_WINDOWS:
            if self.headless:
                popen_kwargs["creationflags"] = CREATE_NO_WINDOW
        else:
            # Isolate Edge in its own session/process group so terminating it
            # never signals the parent desktop application.
            popen_kwargs["start_new_session"] = True
        self.process = subprocess.Popen(
            self.launch_arguments(browser, initial_url=initial_url),
            **popen_kwargs,
        )
        deadline = time.monotonic() + BROWSER_START_TIMEOUT
        relaunch_grace_deadline: float | None = None
        last_error = ""
        while time.monotonic() < deadline:
            if self._cdp_browser_ws(timeout=1.0):
                return
            rc = self.process.poll()
            if rc is not None:
                if rc == 0:
                    # On Windows, Edge can occasionally relaunch itself into a
                    # child PID and exit the initial stub with code 0. Keep
                    # checking our CDP port for a short grace period before
                    # treating exit-0 as a failure.
                    if relaunch_grace_deadline is None:
                        relaunch_grace_deadline = min(deadline, time.monotonic() + 8.0)
                    elif time.monotonic() >= relaunch_grace_deadline:
                        raise RuntimeError("插件浏览器提前退出（状态 0），且未检测到调试端口。")
                else:
                    raise RuntimeError(f"插件浏览器提前退出（状态 {rc}）。")
            time.sleep(0.25)
        detail = f"：{last_error}" if last_error else ""
        raise RuntimeError(f"插件浏览器启动超时{detail}")

    def is_running(self) -> bool:
        if self.process is not None and self.process.poll() is None:
            return True
        return bool(self._cdp_browser_ws(timeout=1.0))

    def close(self) -> None:
        # Prefer graceful CDP Browser.close and wait for Edge to exit on its own
        # BEFORE sending any OS signal. Edge closes its CDP HTTP server (~50ms)
        # while NetworkService is still flushing Default/Cookies and SQLite
        # journals (~300-500ms); interrupting it early with SIGTERM/killpg
        # silently drops freshly-acquired login cookies.
        browser_ws = self._cdp_browser_ws(timeout=1.0)
        sent_browser_close = False
        if browser_ws and websocket is not None:
            try:
                client = _CDP(browser_ws)
                try:
                    client.call("Browser.close", timeout=3)
                    sent_browser_close = True
                finally:
                    client.close()
            except Exception:
                pass
        waited_for_process = False
        if self.process is not None:
            if self.process.poll() is None:
                waited_for_process = True
                if sent_browser_close:
                    try:
                        self.process.wait(timeout=12)
                    except subprocess.TimeoutExpired:
                        pass
                if self.process.poll() is None:
                    terminate_process_tree(self.process, force=False)
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        terminate_process_tree(self.process, force=True)
                        try:
                            self.process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
            self.process = None
        if sent_browser_close and not waited_for_process:
            # Handle detached relaunch PIDs (e.g., Windows Edge stub exiting 0):
            # wait for CDP to drop AND profile lock markers to clear so cookies flush.
            for _ in range(25):
                if not self._cdp_browser_ws(timeout=0.3):
                    break
                time.sleep(0.15)
            lock_markers = (
                self.profile_dir / "RunningChromeVersion",
                self.profile_dir / "SingletonLock",
                self.profile_dir / "lockfile",
            )
            if any(os.path.lexists(marker) for marker in lock_markers):
                flush_deadline = time.monotonic() + 4.0
                while time.monotonic() < flush_deadline:
                    if not any(os.path.lexists(marker) for marker in lock_markers):
                        break
                    time.sleep(0.15)
            else:
                time.sleep(0.8)
        if self._cdp_browser_ws(timeout=0.5):
            self._terminate_orphaned_profile_browsers()
        self._page_target_id = ""

    @staticmethod
    def _rank_page_target(target: dict[str, Any]) -> tuple[int, str]:
        url = str(target.get("url") or "").strip().lower()
        if "douyin.com" in url and "/user/self" in url:
            return (0, url)
        if "douyin.com" in url or "iesdouyin.com" in url:
            return (1, url)
        if url.startswith(("https://", "http://")):
            return (2, url)
        return (3, url)

    def connect_existing_page(self) -> _CDP:
        """Connect to the primary open Douyin page target (used for interactive login)."""
        targets = self._request_json("/json/list", timeout=3)
        page_targets = [
            target
            for target in (targets if isinstance(targets, list) else [])
            if isinstance(target, dict)
            and target.get("type") == "page"
            and target.get("webSocketDebuggerUrl")
        ]
        if not page_targets:
            raise RuntimeError("未找到可用的浏览器页面标签。")
        page_targets.sort(key=self._rank_page_target)
        chosen = page_targets[0]
        self._page_target_id = str(chosen.get("id") or "")
        return _CDP(str(chosen["webSocketDebuggerUrl"]))

    def open_silent_page(self) -> _CDP:
        """Open a fresh page target with audio muted, playback disabled, and media blocked."""
        target = self._request_json(
            f"/json/new?{quote('about:blank', safe=':/?=&')}",
            method="PUT",
            timeout=4,
        )
        self._page_target_id = str(target.get("id") or "")
        client = _CDP(str(target["webSocketDebuggerUrl"]))
        client.call("Page.enable", timeout=6)
        client.call("Network.enable", timeout=6)
        client.call("Network.setBlockedURLs", {"urls": list(BLOCKED_MEDIA_PATTERNS)}, timeout=6)
        client.call(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": SILENT_NO_AUTOPLAY_SCRIPT},
            timeout=6,
        )
        return client

    @staticmethod
    def _drain_events(client: _CDP, duration: float = 0.6) -> list[dict[str, Any]]:
        """Read incoming CDP events without blocking the socket for long."""
        events = client.take_events()
        deadline = time.monotonic() + max(0.05, duration)
        while time.monotonic() < deadline:
            remaining = max(0.02, deadline - time.monotonic())
            client.socket.settimeout(min(0.15, remaining))
            try:
                raw_frame = client.socket.recv()
            except Exception:
                break
            if not raw_frame:
                break
            try:
                message = json.loads(raw_frame)
            except json.JSONDecodeError:
                continue
            if message.get("method"):
                events.append(message)
        return events

    @staticmethod
    def _read_json_body(client: _CDP, request_id: str) -> dict[str, Any] | None:
        try:
            body_result = client.call(
                "Network.getResponseBody",
                {"requestId": request_id},
                timeout=6,
            )
        except Exception:
            return None
        raw = str(body_result.get("body") or "")
        if not raw:
            return None
        if body_result.get("base64Encoded"):
            try:
                raw = base64.b64decode(raw).decode("utf-8", errors="replace")
            except Exception:
                return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def has_douyin_auth_cookies(client: _CDP) -> bool:
        def _has_valid_auth(cookies: list[dict[str, Any]], *, check_domain: bool = False) -> bool:
            for cookie in cookies:
                if not isinstance(cookie, dict):
                    continue
                if check_domain:
                    domain = str(cookie.get("domain") or "").lower().lstrip(".")
                    if not (domain.endswith("douyin.com") or domain.endswith("iesdouyin.com")):
                        continue
                name = str(cookie.get("name") or "").lower()
                value = str(cookie.get("value") or "").strip()
                if name in _AUTH_COOKIE_NAMES and len(value) >= 8:
                    return True
            return False

        try:
            result = client.call(
                "Network.getCookies",
                {"urls": ["https://www.douyin.com/", "https://sso.douyin.com/"]},
                timeout=5,
            )
            if _has_valid_auth(result.get("cookies") or []):
                return True
        except Exception:
            pass
        try:
            all_result = client.call("Network.getAllCookies", timeout=5)
            return _has_valid_auth(all_result.get("cookies") or [], check_domain=True)
        except Exception:
            return False

    @staticmethod
    def _eval_json(client: _CDP, expression: str, timeout: float = 8, *, await_promise: bool = False) -> Any:
        params: dict[str, Any] = {"expression": expression, "returnByValue": True}
        if await_promise:
            params["awaitPromise"] = True
        result = client.call(
            "Runtime.evaluate",
            params,
            timeout=timeout,
        )
        return result.get("result", {}).get("value")

    @classmethod
    def verify_server_session(cls, client: _CDP, timeout: float = 10) -> tuple[str, str]:
        """Verify live Douyin login status against Douyin's profile endpoint.

        Cookie presence alone cannot distinguish an active login from an
        expired or server-revoked session (where ``sessionid``/``sid_tt``
        remain in the browser DB while Douyin returns ``status_code=8``).
        Note: ``/passport/web/account/info/`` returns ``error_code=1011``
        ("用户不存在") on ``www.douyin.com`` even for logged-in web users, so
        ``/aweme/v1/web/user/profile/self/`` is the authoritative check.

        Returns ``(state, nickname)`` where ``state`` is one of:
        ``"logged_in"``, ``"logged_out"``, ``"not_ready"``, or ``"unknown"``.
        """
        expression = """
        (async () => {
          try {
            const host = (location && location.hostname) || '';
            if (!host.endsWith('douyin.com')) {
              return JSON.stringify({ state: 'not_ready', nickname: '' });
            }
            const resp = await fetch('/aweme/v1/web/user/profile/self/?device_platform=webapp&aid=6383', {
              credentials: 'include',
            });
            if (!resp.ok) {
              return JSON.stringify({ state: 'unknown', nickname: '' });
            }
            const profile = await resp.json();
            if (profile && typeof profile === 'object') {
              const user = (profile.user && typeof profile.user === 'object') ? profile.user : null;
              if (Number(profile.status_code) === 0 && user && (user.uid || user.sec_uid || user.nickname)) {
                return JSON.stringify({
                  state: 'logged_in',
                  nickname: String(user.nickname || '').trim(),
                });
              }
              if (Number(profile.status_code) === 8 || user === null) {
                return JSON.stringify({ state: 'logged_out', nickname: '' });
              }
            }
            return JSON.stringify({ state: 'unknown', nickname: '' });
          } catch (err) {
            return JSON.stringify({ state: 'unknown', nickname: '' });
          }
        })()
        """
        try:
            raw = cls._eval_json(client, expression, timeout=timeout, await_promise=True)
            parsed = json.loads(raw) if isinstance(raw, str) and raw else {}
        except Exception:
            return "unknown", ""
        state = str(parsed.get("state") or "unknown")
        if state not in {"logged_in", "logged_out", "not_ready", "unknown"}:
            state = "unknown"
        return state, _clean_account_nickname(parsed.get("nickname"))

    @staticmethod
    def _login_hold_banner_js(remaining_seconds: int) -> str:
        secs = max(0, int(remaining_seconds))
        return f"""
        (() => {{
          try {{
            if (window.__svpLoginFinishNow) return true;
            const id = '__svp_login_hold_banner';
            let bar = document.getElementById(id);
            const msg = '✅ 已检测到抖音登录成功！建议先开启页面中的「保存登录信息」以延长登录态，完成后直接关闭此窗口即可（约 {secs} 秒后自动关闭）。';
            if (!bar) {{
              bar = document.createElement('div');
              bar.id = id;
              Object.assign(bar.style, {{
                position: 'fixed',
                top: '14px',
                left: '50%',
                transform: 'translateX(-50%)',
                zIndex: '2147483647',
                display: 'flex',
                alignItems: 'center',
                gap: '12px',
                maxWidth: '92vw',
                padding: '10px 16px',
                borderRadius: '12px',
                background: 'rgba(17, 24, 39, 0.94)',
                color: '#ffffff',
                fontSize: '13px',
                lineHeight: '1.45',
                fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif',
                boxShadow: '0 10px 30px rgba(0, 0, 0, 0.32)',
                border: '1px solid rgba(255, 255, 255, 0.16)',
              }});
              const text = document.createElement('span');
              text.id = id + '_text';
              text.textContent = msg;
              const btn = document.createElement('button');
              btn.type = 'button';
              btn.textContent = '立即完成并关闭';
              Object.assign(btn.style, {{
                flexShrink: '0',
                padding: '5px 12px',
                borderRadius: '8px',
                border: 'none',
                background: '#4f46e5',
                color: '#ffffff',
                fontSize: '12px',
                fontWeight: '600',
                cursor: 'pointer',
              }});
              btn.addEventListener('click', () => {{
                window.__svpLoginFinishNow = true;
                btn.disabled = true;
                btn.textContent = '正在关闭…';
              }});
              bar.appendChild(text);
              bar.appendChild(btn);
              (document.body || document.documentElement).appendChild(bar);
            }} else {{
              const text = document.getElementById(id + '_text');
              if (text) text.textContent = msg;
            }}
            return Boolean(window.__svpLoginFinishNow);
          }} catch {{
            return false;
          }}
        }})()
        """

    def _collect_network_responses(
        self,
        client: _CDP,
        *,
        pending_requests: dict[str, str],
        captured: list[tuple[str, dict[str, Any]]],
        wait_seconds: float,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Pump CDP events and decode JSON bodies for target Douyin API endpoints."""
        newly_captured: list[tuple[str, dict[str, Any]]] = []
        finished_ids: list[str] = []
        for event in self._drain_events(client, duration=wait_seconds):
            method = event.get("method")
            params = event.get("params") or {}
            if method == "Network.responseReceived":
                resp = params.get("response") or {}
                url = str(resp.get("url") or "")
                req_id = str(params.get("requestId") or "")
                if req_id and any(ep in url for ep in _FAVORITES_ENDPOINTS):
                    pending_requests[req_id] = url
            elif method == "Network.loadingFinished":
                req_id = str(params.get("requestId") or "")
                if req_id in pending_requests:
                    finished_ids.append(req_id)
        for req_id in finished_ids:
            url = pending_requests.pop(req_id, "")
            body = self._read_json_body(client, req_id)
            if body is not None:
                entry = (url, body)
                captured.append(entry)
                newly_captured.append(entry)
        return newly_captured

    @staticmethod
    def _extract_profile_nickname(captured: list[tuple[str, dict[str, Any]]]) -> str:
        for url, payload in captured:
            if "/aweme/v1/web/user/profile/self/" in url:
                user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
                nickname = _clean_account_nickname(user.get("nickname"))
                if nickname:
                    return nickname
            elif "/passport/web/account/info/" in url:
                data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                if payload.get("message") == "success":
                    nickname = _clean_account_nickname(data.get("screen_name") or data.get("name"))
                    if nickname:
                        return nickname
        return ""

    @staticmethod
    def _click_subtab_js(label: str) -> str:
        target = json.dumps(label)
        return f"""
        (() => {{
          const target = {target};
          const nodes = Array.from(document.querySelectorAll('span, div, button, a, li'));
          const candidates = nodes.filter((el) => {{
            const text = (el.textContent || '').trim();
            if (!text || text.length > 24) return false;
            if (text !== target && !text.startsWith(target + ' ') && !/^\\s*/.test(text)) return false;
            if (text !== target && !new RegExp('^' + target + '\\\\s*\\\\d*$').test(text)) return false;
            const rect = el.getBoundingClientRect();
            return rect.width > 12 && rect.height > 12 && rect.top >= 0 && rect.top < 760;
          }});
          candidates.sort((a, b) => a.getBoundingClientRect().height - b.getBoundingClientRect().height);
          if (candidates.length) {{
            candidates[0].click();
            return true;
          }}
          return false;
        }})()
        """

    @staticmethod
    def _click_folder_js(folder_name: str, collects_id: str) -> str:
        name_js = json.dumps(folder_name)
        id_js = json.dumps(collects_id)
        return f"""
        (() => {{
          const targetName = {name_js}.trim();
          const targetId = {id_js}.trim();
          if (targetId) {{
            const byHref = document.querySelector(`a[href*="${{targetId}}"]`);
            if (byHref) {{ byHref.click(); return true; }}
          }}
          if (!targetName) return false;
          const nodes = Array.from(document.querySelectorAll('a, div, span, p, li, h2, h3, h4'));
          const exact = nodes.filter((el) => {{
            const text = (el.textContent || '').trim();
            if (text !== targetName) return false;
            const rect = el.getBoundingClientRect();
            return rect.width > 10 && rect.height > 10;
          }});
          if (exact.length) {{
            exact[0].scrollIntoView({{ block: 'center' }});
            exact[0].click();
            return true;
          }}
          const fuzzy = nodes.filter((el) => {{
            const text = (el.textContent || '').trim();
            if (!text.includes(targetName) || text.length > targetName.length + 24) return false;
            const rect = el.getBoundingClientRect();
            return rect.width > 20 && rect.height > 20;
          }});
          if (fuzzy.length) {{
            fuzzy.sort((a, b) => (a.textContent || '').length - (b.textContent || '').length);
            fuzzy[0].scrollIntoView({{ block: 'center' }});
            fuzzy[0].click();
            return true;
          }}
          return false;
        }})()
        """

    @staticmethod
    def _scroll_page_js() -> str:
        return """
        (() => {
          const docHeight = Math.max(
            document.documentElement ? document.documentElement.scrollHeight : 0,
            document.body ? document.body.scrollHeight : 0
          );
          window.scrollTo(0, docHeight);
          window.scrollBy(0, 1200);
          const scrollers = Array.from(document.querySelectorAll('div, section, main')).filter((el) => {
            const style = window.getComputedStyle(el);
            return (style.overflowY === 'auto' || style.overflowY === 'scroll')
              && el.scrollHeight > el.clientHeight + 80
              && el.clientHeight > 220;
          });
          scrollers.sort((a, b) => b.scrollHeight - a.scrollHeight);
          for (const box of scrollers.slice(0, 4)) {
            box.scrollTop = box.scrollHeight;
          }
          return true;
        })()
        """

    @staticmethod
    def _extract_dom_videos_js() -> str:
        return """
        (() => {
          const seen = new Set();
          const out = [];
          const anchors = Array.from(document.querySelectorAll('a[href*="/video/"], a[href*="/note/"], a[href*="/slides/"]'));
          for (const a of anchors) {
            const href = a.href || a.getAttribute('href') || '';
            const m = href.match(/\\/(video|note|slides)\\/(\\d{10,24})/);
            if (!m) continue;
            const kind = m[1];
            const id = m[2];
            if (seen.has(id)) continue;
            seen.add(id);
            const title = (a.getAttribute('title') || a.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 200);
            out.push({ aweme_id: id, media_type: kind, title, share_url: `https://www.douyin.com/${kind}/${id}` });
          }
          return JSON.stringify(out);
        })()
        """

    def fetch_folders_and_profile(self, *, stop_event: threading.Event | None = None) -> dict[str, Any]:
        """Headless silent load of the user's Douyin favorites folders."""
        client = self.open_silent_page()
        pending_requests: dict[str, str] = {}
        captured: list[tuple[str, dict[str, Any]]] = []
        try:
            try:
                client.call("Page.navigate", {"url": DOUYIN_FAVORITES_URL}, timeout=20)
            except TimeoutError:
                pass

            start_ts = time.monotonic()
            deadline = start_ts + HEADLESS_NAV_TIMEOUT_SECONDS
            clicked_tab = False
            collects_list_received = False
            session_checked = False
            server_state = "unknown"
            server_nickname = ""
            folders_by_id: dict[str, FavoriteFolder] = {}
            all_count = 0
            has_more_folders = False

            while time.monotonic() < deadline:
                if stop_event and stop_event.is_set():
                    raise InterruptedError("插件已停止。")
                new_items = self._collect_network_responses(
                    client,
                    pending_requests=pending_requests,
                    captured=captured,
                    wait_seconds=0.8,
                )
                for url, payload in new_items:
                    if "/aweme/v1/web/collects/list/" in url:
                        if int(payload.get("status_code") or 0) == 8:
                            server_state = "logged_out"
                            break
                        collects_list_received = True
                        for folder in parse_collects_list_payload(payload):
                            folders_by_id[folder.collects_id] = folder
                        has_more_folders = bool(payload.get("has_more") or payload.get("hasMore"))
                    elif "/aweme/v1/web/aweme/listcollection/" in url:
                        if int(payload.get("status_code") or 0) == 8:
                            server_state = "logged_out"
                            break
                        awemes, _ = parse_aweme_list_payload(payload)
                        all_count = max(all_count, len(awemes))
                    elif "/aweme/v1/web/user/profile/self/" in url:
                        if int(payload.get("status_code") or 0) == 8:
                            server_state = "logged_out"
                            break
                if server_state == "logged_out":
                    break

                elapsed = time.monotonic() - start_ts
                if not session_checked and elapsed >= 2.2:
                    state_now, nick_now = self.verify_server_session(client)
                    if state_now != "not_ready":
                        session_checked = True
                        server_state = state_now
                        if nick_now:
                            server_nickname = nick_now
                        if state_now == "logged_out":
                            break

                if not clicked_tab and elapsed >= 2.5:
                    clicked = bool(self._eval_json(client, self._click_subtab_js("收藏夹")))
                    if clicked:
                        clicked_tab = True
                if collects_list_received and not has_more_folders:
                    break
                if collects_list_received and has_more_folders:
                    self._eval_json(client, self._scroll_page_js())
                    has_more_folders = False

            if server_state in {"unknown", "not_ready"}:
                server_state, nick_final = self.verify_server_session(client)
                if nick_final:
                    server_nickname = nick_final

            if server_state == "logged_out":
                return {
                    "logged_in": False,
                    "account_name": "",
                    "folders": [],
                }

            if server_state == "logged_in":
                logged_in = True
            else:
                dom_state_raw = self._eval_json(
                    client,
                    """(() => {
                      const text = (document.body?.innerText || '');
                      const hasLoginModal = text.includes('扫码登录') && text.includes('验证码登录');
                      const h1 = (document.querySelector('h1')?.innerText || '').trim().slice(0, 80);
                      return JSON.stringify({ hasLoginModal, h1 });
                    })()""",
                )
                dom_state = json.loads(dom_state_raw) if isinstance(dom_state_raw, str) and dom_state_raw else {}
                logged_in = self.has_douyin_auth_cookies(client) and not bool(dom_state.get("hasLoginModal")) and str(dom_state.get("h1") or "").strip() != "未登录"

            if not logged_in:
                return {
                    "logged_in": False,
                    "account_name": "",
                    "folders": [],
                }

            # Fallback: if tab-click did not trigger /collects/list/, fetch it directly inside the logged-in page.
            if not collects_list_received:
                try:
                    raw_collects = self._eval_json(
                        client,
                        """(async () => {
                          try {
                            const r = await fetch('/aweme/v1/web/collects/list/?device_platform=webapp&aid=6383&cursor=0&count=50', { credentials: 'include' });
                            if (!r.ok) return '';
                            return await r.text();
                          } catch { return ''; }
                        })()""",
                        timeout=8,
                        await_promise=True,
                    )
                    if isinstance(raw_collects, str) and raw_collects:
                        parsed_collects = json.loads(raw_collects)
                        if isinstance(parsed_collects, dict):
                            if int(parsed_collects.get("status_code") or 0) == 8:
                                return {"logged_in": False, "account_name": "", "folders": []}
                            for folder in parse_collects_list_payload(parsed_collects):
                                folders_by_id[folder.collects_id] = folder
                except Exception:
                    pass

            nickname = self._extract_profile_nickname(captured) or server_nickname
            if not nickname:
                dom_name = self._eval_json(
                    client,
                    "(() => (document.querySelector('h1')?.innerText || '').trim().slice(0, 80))()",
                )
                nickname = _clean_account_nickname(dom_name)

            folders = [
                FavoriteFolder(
                    collects_id=ALL_FAVORITES_FOLDER_ID,
                    name=ALL_FAVORITES_FOLDER_NAME,
                    total_number=all_count,
                    is_all=True,
                ),
                *folders_by_id.values(),
            ]
            return {
                "logged_in": True,
                "account_name": nickname,
                "folders": [asdict(folder) for folder in folders],
            }
        finally:
            try:
                client.close()
            except Exception:
                pass

    def fetch_folder_videos(
        self,
        *,
        collects_id: str,
        folder_name: str = "",
        stop_at_ids: set[str] | None = None,
        max_items: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Headless silent load of videos in a specific favorites folder.

        Reads sequentially from the newest item downward until either a
        baseline/watermark ID in ``stop_at_ids`` is reached, Douyin reports
        ``has_more == False``, or ``max_items`` (when set) is satisfied.
        """
        stop_ids = set(stop_at_ids or set())
        effective_max = (
            min(SCAN_HARD_ITEM_LIMIT, int(max_items))
            if max_items is not None and int(max_items) > 0
            else SCAN_HARD_ITEM_LIMIT
        )
        is_all = not collects_id or collects_id == ALL_FAVORITES_FOLDER_ID
        client = self.open_silent_page()
        pending_requests: dict[str, str] = {}
        captured: list[tuple[str, dict[str, Any]]] = []
        try:
            try:
                client.call("Page.navigate", {"url": DOUYIN_FAVORITES_URL}, timeout=20)
            except TimeoutError:
                pass

            start_ts = time.monotonic()
            hard_deadline = start_ts + HEADLESS_SCAN_MAX_SECONDS
            deadline = min(hard_deadline, start_ts + HEADLESS_NAV_TIMEOUT_SECONDS)
            videos: list[FavoriteVideo] = []
            seen_ids: set[str] = set()
            has_more = True
            target_hit = False
            folder_opened = is_all
            clicked_collections_tab = False
            idle_scrolls = 0
            session_checked = False
            server_state = "unknown"
            server_nickname = ""

            def ingest_payload(url: str, payload: dict[str, Any]) -> int:
                nonlocal has_more, target_hit, server_state
                if int(payload.get("status_code") or 0) == 8:
                    server_state = "logged_out"
                    return 0
                if is_all:
                    if "/aweme/v1/web/aweme/listcollection/" not in url:
                        return 0
                else:
                    if "/aweme/v1/web/collects/video/list/" not in url:
                        return 0
                    query_id = (parse_qs(urlparse(url).query).get("collects_id") or [""])[0]
                    if query_id and collects_id and query_id != collects_id:
                        return 0
                batch, page_has_more = parse_aweme_list_payload(payload)
                has_more = page_has_more
                added = 0
                for item in batch:
                    if item.aweme_id in seen_ids:
                        continue
                    seen_ids.add(item.aweme_id)
                    videos.append(item)
                    added += 1
                    if item.aweme_id in stop_ids:
                        target_hit = True
                return added

            while time.monotonic() < deadline:
                if stop_event and stop_event.is_set():
                    raise InterruptedError("插件已停止。")
                new_items = self._collect_network_responses(
                    client,
                    pending_requests=pending_requests,
                    captured=captured,
                    wait_seconds=0.8,
                )
                added_round = 0
                for url, payload in new_items:
                    added_round += ingest_payload(url, payload)
                if server_state == "logged_out":
                    break
                if added_round > 0:
                    # Extend idle deadline while pages are actively flowing in.
                    deadline = min(hard_deadline, time.monotonic() + HEADLESS_NAV_TIMEOUT_SECONDS)

                elapsed = time.monotonic() - start_ts
                if not session_checked and not videos and elapsed >= 2.2:
                    state_now, nick_now = self.verify_server_session(client)
                    if state_now != "not_ready":
                        session_checked = True
                        server_state = state_now
                        if nick_now:
                            server_nickname = nick_now
                        if state_now == "logged_out":
                            break

                if not is_all and not folder_opened and elapsed >= 2.2:
                    if not clicked_collections_tab:
                        if self._eval_json(client, self._click_subtab_js("收藏夹")):
                            clicked_collections_tab = True
                            continue
                    if self._eval_json(client, self._click_folder_js(folder_name, collects_id)):
                        folder_opened = True
                        continue
                    # Scroll folder list to bring the chosen folder into view
                    self._eval_json(client, self._scroll_page_js())
                    continue

                if target_hit or len(videos) >= effective_max:
                    break
                if videos and not has_more:
                    break
                if videos or (folder_opened and elapsed >= 4.0):
                    if added_round > 0:
                        idle_scrolls = 0
                    else:
                        idle_scrolls += 1
                    if idle_scrolls >= SCROLL_IDLE_ROUNDS and videos:
                        break
                    self._eval_json(client, self._scroll_page_js())

            if server_state == "logged_out":
                return {
                    "logged_in": False,
                    "account_name": "",
                    "folder_opened": False,
                    "videos": [],
                }

            # DOM fallback if network capture returned nothing (e.g. SSR page)
            if not videos and folder_opened:
                raw_dom = self._eval_json(client, self._extract_dom_videos_js())
                if isinstance(raw_dom, str) and raw_dom:
                    try:
                        dom_items = json.loads(raw_dom)
                    except json.JSONDecodeError:
                        dom_items = []
                    for entry in dom_items if isinstance(dom_items, list) else []:
                        if not isinstance(entry, dict):
                            continue
                        item_id = str(entry.get("aweme_id") or "").strip()
                        if not item_id or item_id in seen_ids:
                            continue
                        seen_ids.add(item_id)
                        videos.append(
                            FavoriteVideo(
                                aweme_id=item_id,
                                share_url=build_parseable_douyin_url(
                                    item_id,
                                    media_type=str(entry.get("media_type") or "video"),
                                ),
                                title=str(entry.get("title") or f"抖音作品 {item_id}")[:300],
                                author="",
                                media_type=str(entry.get("media_type") or "video"),
                            )
                        )
                        if item_id in stop_ids or len(videos) >= effective_max:
                            break

            if not videos and server_state in {"unknown", "not_ready"}:
                server_state, nick_final = self.verify_server_session(client)
                if nick_final:
                    server_nickname = nick_final

            if server_state == "logged_out":
                logged_in = False
                videos = []
            elif videos or server_state == "logged_in":
                logged_in = True
            else:
                logged_in = self.has_douyin_auth_cookies(client)
            nickname = self._extract_profile_nickname(captured) or server_nickname
            return {
                "logged_in": logged_in,
                "account_name": nickname if logged_in else "",
                "folder_opened": folder_opened,
                "videos": videos,
            }
        finally:
            try:
                client.close()
            except Exception:
                pass

    @staticmethod
    def _unfavorite_xhr_js(aweme_id: str, aweme_type: int = 0) -> str:
        id_js = json.dumps(str(aweme_id))
        type_num = int(aweme_type or 0)
        return f"""
        (async () => {{
          const awemeId = {id_js};
          const awemeType = {type_num};
          const bodyStr = 'aweme_id=' + encodeURIComponent(awemeId) + '&action=0&aweme_type=' + awemeType;
          const readHeader = (headers, name) => {{
            if (!headers) return '';
            const lower = name.toLowerCase();
            if (typeof headers.get === 'function') {{
              return String(headers.get(name) || headers.get(lower) || '');
            }}
            for (const key of Object.keys(headers)) {{
              if (key.toLowerCase() === lower) return String(headers[key] || '');
            }}
            return '';
          }};
          const hasRiskHeader = (headers) => {{
            const whale = readHeader(headers, 'x-whale-throughput-abort-data');
            const verify = readHeader(headers, 'x-tt-verify-passport-decision');
            return Boolean(whale) || Boolean(verify && verify !== '0');
          }};
          const readCookie = (name) => {{
            const parts = String(document.cookie || '').split(';');
            for (const part of parts) {{
              const idx = part.indexOf('=');
              if (idx < 0) continue;
              if (part.slice(0, idx).trim() === name) return decodeURIComponent(part.slice(idx + 1).trim());
            }}
            return '';
          }};

          // 1. Prefer Douyin's own window.axiosInstance so webid, uifid, version_code,
          //    CSRF token, and bdms/a_bogus signing interceptors are applied natively.
          const axiosFn = (typeof window.axiosInstance === 'function')
            ? window.axiosInstance
            : (window.axiosInstance && typeof window.axiosInstance.request === 'function'
              ? window.axiosInstance.request.bind(window.axiosInstance)
              : null);
          if (axiosFn) {{
            try {{
              const resp = await axiosFn({{
                url: '/aweme/v1/web/aweme/collect/',
                method: 'POST',
                params: {{
                  device_platform: 'webapp',
                  aid: 6383,
                  channel: 'channel_pc_web',
                  pc_client_type: 1,
                  update_version_code: '170400',
                  cookie_enabled: true,
                  platform: 'PC',
                }},
                data: bodyStr,
                withCredentials: true,
                timeout: 12000,
                headers: {{
                  'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                }},
              }});
              const isWrapped = resp && typeof resp === 'object' && ('data' in resp) && typeof resp.status === 'number';
              const httpStatus = isWrapped ? resp.status : 200;
              const data = isWrapped ? resp.data : resp;
              const headers = isWrapped ? resp.headers : null;
              const parsed = (typeof data === 'string') ? (() => {{ try {{ return JSON.parse(data); }} catch {{ return null; }} }})() : data;
              const snippet = typeof data === 'string' ? data.slice(0, 180) : JSON.stringify(data || {{}}).slice(0, 180);
              return JSON.stringify({{
                via: 'axiosInstance',
                http_status: httpStatus,
                status_code: parsed && typeof parsed.status_code === 'number' ? parsed.status_code : null,
                status_msg: parsed ? String(parsed.status_msg || '') : '',
                risk_header: hasRiskHeader(headers),
                snippet,
              }});
            }} catch (err) {{
              if (err && err.response) {{
                const resp = err.response;
                const data = resp.data;
                const parsed = (typeof data === 'string') ? (() => {{ try {{ return JSON.parse(data); }} catch {{ return null; }} }})() : data;
                const snippet = typeof data === 'string' ? data.slice(0, 180) : JSON.stringify(data || {{}}).slice(0, 180);
                return JSON.stringify({{
                  via: 'axiosInstance',
                  http_status: Number(resp.status || 0),
                  status_code: parsed && typeof parsed.status_code === 'number' ? parsed.status_code : null,
                  status_msg: parsed ? String(parsed.status_msg || '') : String(err.message || ''),
                  risk_header: hasRiskHeader(resp.headers),
                  snippet,
                }});
              }}
              // Fall through to raw XHR if axiosInstance failed before issuing HTTP.
            }}
          }}

          // 2. Fallback: raw XMLHttpRequest (still intercepted by Douyin's bdms XHR hook).
          return await new Promise((resolve) => {{
            try {{
              const xhr = new XMLHttpRequest();
              const uifid = readCookie('UIFID') || readCookie('uifid');
              const uifidQuery = uifid ? ('&uifid=' + encodeURIComponent(uifid)) : '';
              const url = '/aweme/v1/web/aweme/collect/?device_platform=webapp&aid=6383&channel=channel_pc_web&pc_client_type=1&version_code=170400&version_name=17.4.0&update_version_code=170400&cookie_enabled=true&platform=PC' + uifidQuery;
              xhr.open('POST', url, true);
              xhr.withCredentials = true;
              xhr.setRequestHeader('Content-Type', 'application/x-www-form-urlencoded; charset=UTF-8');
              if (uifid) {{
                try {{ xhr.setRequestHeader('uifid', uifid); }} catch {{}}
              }}
              xhr.timeout = 12000;
              xhr.onload = () => {{
                const raw = xhr.responseText || '';
                let parsed = null;
                try {{ parsed = JSON.parse(raw); }} catch {{}}
                const riskHeader = xhr.getResponseHeader('x-whale-throughput-abort-data') || '';
                const verifyHeader = xhr.getResponseHeader('x-tt-verify-passport-decision') || '';
                resolve(JSON.stringify({{
                  via: 'xhr',
                  http_status: xhr.status,
                  status_code: parsed && typeof parsed.status_code === 'number' ? parsed.status_code : null,
                  status_msg: parsed ? String(parsed.status_msg || '') : '',
                  risk_header: Boolean(riskHeader) || Boolean(verifyHeader && verifyHeader !== '0'),
                  snippet: raw.slice(0, 180)
                }}));
              }};
              xhr.onerror = () => resolve(JSON.stringify({{ via: 'xhr', http_status: 0, error: 'network_error' }}));
              xhr.ontimeout = () => resolve(JSON.stringify({{ via: 'xhr', http_status: 0, error: 'timeout' }}));
              xhr.send(bodyStr);
            }} catch (err) {{
              resolve(JSON.stringify({{ via: 'xhr', http_status: 0, error: String(err) }}));
            }}
          }});
        }})()
        """

    def unfavorite_videos(
        self,
        targets: list[dict[str, Any]],
        *,
        rate_limiter: UnfavoriteRateLimiter | None = None,
        stop_event: threading.Event | None = None,
        on_item_start: Callable[[str], None] | None = None,
        on_item_result: Callable[[str, bool, str], None] | None = None,
    ) -> dict[str, Any]:
        """Thoroughly cancel favorites (action=0) in headless silent mode with rate limiting."""
        limiter = rate_limiter or UnfavoriteRateLimiter()
        client = self.open_silent_page()
        succeeded = 0
        failed = 0
        risk_aborted = False
        abort_reason = ""
        try:
            try:
                client.call("Page.navigate", {"url": DOUYIN_FAVORITES_URL}, timeout=20)
            except TimeoutError:
                pass
            # Wait for Douyin's axiosInstance + bdms signer to initialize on the page.
            self._drain_events(client, duration=1.5)
            ready_deadline = time.monotonic() + 4.5
            while time.monotonic() < ready_deadline:
                if stop_event and stop_event.is_set():
                    break
                ready = bool(
                    self._eval_json(
                        client,
                        "(() => typeof window.axiosInstance === 'function' || Boolean(window.axiosInstance && typeof window.axiosInstance.request === 'function'))()",
                    )
                )
                if ready:
                    break
                self._drain_events(client, duration=0.35)
            if not self.has_douyin_auth_cookies(client):
                return {
                    "logged_in": False,
                    "succeeded": 0,
                    "failed": 0,
                    "risk_aborted": False,
                    "message": "抖音登录态已过期，无法取消收藏，请重新登录。",
                }

            for entry in targets:
                if stop_event and stop_event.is_set():
                    break
                if not limiter.wait_for_slot(stop_event):
                    break
                aweme_id = str(entry.get("aweme_id") or "").strip()
                aweme_type = int(entry.get("aweme_type") or 0)
                if not aweme_id:
                    continue
                if on_item_start:
                    on_item_start(aweme_id)
                try:
                    raw = client.call(
                        "Runtime.evaluate",
                        {
                            "expression": self._unfavorite_xhr_js(aweme_id, aweme_type),
                            "returnByValue": True,
                            "awaitPromise": True,
                        },
                        timeout=16,
                    )
                    val = raw.get("result", {}).get("value", "{}")
                    parsed = json.loads(val) if isinstance(val, str) else {}
                except Exception as exc:  # noqa: BLE001
                    parsed = {"http_status": 0, "error": str(exc)[:140]}

                http_status = int(parsed.get("http_status") or 0)
                status_code = parsed.get("status_code")
                status_msg = str(parsed.get("status_msg") or "").strip()
                snippet = str(parsed.get("snippet") or "")
                via = str(parsed.get("via") or "unknown")
                is_risk = (
                    bool(parsed.get("risk_header"))
                    or http_status in {403, 429}
                    or any(tok in (status_msg + snippet).lower() for tok in ("验证", "频繁", "风控", "captcha", "verify"))
                )
                if http_status == 200 and status_code == 0:
                    succeeded += 1
                    if on_item_result:
                        on_item_result(aweme_id, True, "")
                else:
                    failed += 1
                    err_text = status_msg or parsed.get("error") or f"HTTP {http_status} / status_code={status_code}"
                    if is_risk:
                        err_text = f"触发抖音风控保护已自动暂停：{err_text}"
                    LOGGER.warning(
                        "favorites_unfavorite_item_failed aweme_id=%s via=%s http=%s code=%s risk=%s msg=%s",
                        aweme_id,
                        via,
                        http_status,
                        status_code,
                        is_risk,
                        err_text[:160],
                    )
                    if on_item_result:
                        on_item_result(aweme_id, False, err_text)
                    if is_risk:
                        risk_aborted = True
                        abort_reason = err_text
                        break
            return {
                "logged_in": True,
                "succeeded": succeeded,
                "failed": failed,
                "risk_aborted": risk_aborted,
                "message": abort_reason or f"已彻底取消收藏 {succeeded} 条" + (f"，失败 {failed} 条" if failed else "") + "。",
            }
        finally:
            try:
                client.close()
            except Exception:
                pass


class DouyinFavoritesPlugin:
    """High-level coordinator for the Douyin favorites monitoring companion plugin."""

    def __init__(
        self,
        *,
        plugin_dir: str | Path | None = None,
        resolve_preview_urls: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
        on_new_items: Callable[[int], None] | None = None,
        browser_factory: Callable[..., DouyinSilentBrowser] | None = None,
        parser_runner: Callable[[list[str]], list[dict[str, Any]]] | None = None,
        rate_limiter_factory: Callable[[], UnfavoriteRateLimiter] | None = None,
    ) -> None:
        self.store = FavoritesPluginStore(plugin_dir=plugin_dir)
        self._resolve_preview_urls = resolve_preview_urls
        self._on_new_items = on_new_items
        self._browser_factory = browser_factory or DouyinSilentBrowser
        self._parser_runner = parser_runner
        self._rate_limiter_factory = rate_limiter_factory or UnfavoriteRateLimiter

        self._lock = threading.RLock()
        self._browser_lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._monitor_stop_event = threading.Event()
        self._unfavorite_stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._login_thread: threading.Thread | None = None
        self._preparse_thread: threading.Thread | None = None
        self._unfavorite_thread: threading.Thread | None = None

        self._active_browser: DouyinSilentBrowser | None = None
        self._login_browser: DouyinSilentBrowser | None = None
        self._preparse_process: subprocess.Popen[str] | None = None

        self._checking = False
        self._login_in_progress = False
        self._login_detected = False
        self._login_finish_event = threading.Event()
        self._preparsing = False
        self._unfavoriting = False
        self._pending_unfavorite_ids: set[str] = set()
        self._unfavorite_progress = ""
        self._next_check_at = ""
        self._status_message = ""
        self.store.reset_stuck_preparsing()
        self.store.reset_stuck_unfavorite()

    # ── Lifecycle (bound to main program) ────────────────────────────────

    def start_if_enabled(self) -> None:
        """Start background monitoring only when the user previously enabled it."""
        state = self.store.load_state()
        if state.get("enabled"):
            self._start_monitor_thread()

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        flag = bool(enabled)
        self.store.update_state({"enabled": flag, "last_error": ""})
        if flag:
            self._start_monitor_thread()
            LOGGER.info("favorites_plugin_enabled")
        else:
            self._stop_monitor_thread()
            LOGGER.info("favorites_plugin_disabled")
        return self.get_state()

    def shutdown(self) -> None:
        """Cleanly stop all background threads, browsers, and pre-parse processes."""
        self._shutdown_event.set()
        self._monitor_stop_event.set()
        self._unfavorite_stop_event.set()
        self._login_finish_event.set()
        self._wake_event.set()
        with self._lock:
            login_browser = self._login_browser
            active_browser = self._active_browser
            preparse_proc = self._preparse_process
        if login_browser is not None:
            login_browser.close()
        if active_browser is not None:
            active_browser.close()
        if preparse_proc is not None:
            terminate_process_tree(preparse_proc, force=False)
        for thread in (self._monitor_thread, self._login_thread, self._preparse_thread, self._unfavorite_thread):
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=3)
        with self._lock:
            self._monitor_thread = None
            self._login_in_progress = False
            self._login_detected = False
            self._checking = False
            self._preparsing = False
            self._unfavoriting = False
            self._unfavorite_progress = ""
            self._next_check_at = ""

    def _start_monitor_thread(self) -> None:
        with self._lock:
            if self._shutdown_event.is_set():
                return
            if self._monitor_thread is not None and self._monitor_thread.is_alive():
                self._wake_event.set()
                return
            self._monitor_stop_event.clear()
            self._wake_event.clear()
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop,
                daemon=True,
                name="douyin-favorites-monitor",
            )
            self._monitor_thread.start()

    def _stop_monitor_thread(self) -> None:
        self._monitor_stop_event.set()
        self._wake_event.set()
        with self._lock:
            active_browser = self._active_browser
            preparse_proc = self._preparse_process
            monitor_thread = self._monitor_thread
        if active_browser is not None:
            active_browser.close()
        if preparse_proc is not None:
            terminate_process_tree(preparse_proc, force=False)
        if monitor_thread is not None and monitor_thread.is_alive() and monitor_thread is not threading.current_thread():
            monitor_thread.join(timeout=3)
        with self._lock:
            self._monitor_thread = None
            self._checking = False
            self._preparsing = False
            self._next_check_at = ""
            self._status_message = ""

    def _monitor_loop(self) -> None:
        """Poll the user's selected Douyin favorites folder every N minutes."""
        while not self._monitor_stop_event.is_set() and not self._shutdown_event.is_set():
            state = self.store.load_state()
            if not state.get("enabled"):
                break
            interval_seconds = int(state.get("poll_interval_minutes") or DEFAULT_POLL_INTERVAL_MINUTES) * 60
            ready = bool(state.get("logged_in") and state.get("selected_folder_id"))
            if ready and not self._login_in_progress:
                try:
                    self._perform_incremental_check(stop_event=self._monitor_stop_event)
                except InterruptedError:
                    break
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("favorites_monitor_cycle_error detail=%s", str(exc)[:200])
                    self.store.update_state({"last_error": str(exc)[:240]})
            if self._monitor_stop_event.is_set() or self._shutdown_event.is_set():
                break
            next_time = datetime.now().astimezone() + timedelta(seconds=interval_seconds)
            with self._lock:
                self._next_check_at = next_time.isoformat(timespec="seconds")
            self._wake_event.clear()
            self._wake_event.wait(timeout=interval_seconds)
        with self._lock:
            self._next_check_at = ""

    # ── State & Config ───────────────────────────────────────────────────

    def get_state(self, *, include_queues: bool = True) -> dict[str, Any]:
        state = self.store.load_state()
        if include_queues:
            queue = self.store.list_queue(include_payload=False)
            unfavorite_queue = self.store.list_unfavorite_queue()
            pending_count = sum(1 for item in queue if item["status"] in {"pending", "failed", "preparsing"})
            preparsed_count = sum(1 for item in queue if item["status"] == "preparsed")
            total_queue_count = len(queue)
            unfavorite_count = len(unfavorite_queue)
        else:
            queue = []
            unfavorite_queue = []
            pending_count, preparsed_count, total_queue_count, unfavorite_count = self.store.queue_counts()
        with self._lock:
            checking = self._checking
            login_in_progress = self._login_in_progress
            login_detected = self._login_detected
            preparsing = self._preparsing
            unfavoriting = self._unfavoriting
            unfavorite_progress = self._unfavorite_progress
            next_check_at = self._next_check_at
            status_message = self._status_message
            monitor_running = bool(self._monitor_thread is not None and self._monitor_thread.is_alive())

        if not state["enabled"]:
            monitor_phase = "disabled"
            monitor_label = "未开启（默认关闭）"
        elif login_in_progress:
            monitor_phase = "logging_in"
            monitor_label = (
                "已检测到登录成功 · 可先开启「保存登录信息」后关闭窗口"
                if login_detected
                else "等待在独立登录窗口中完成抖音登录…"
            )
        elif not state["logged_in"]:
            monitor_phase = "needs_login"
            monitor_label = "已开启 · 请先登录抖音"
        elif not state["selected_folder_id"]:
            monitor_phase = "needs_folder"
            monitor_label = "已开启 · 请选择要监控的收藏夹"
        elif checking:
            monitor_phase = "checking"
            monitor_label = "正在后台静默扫描新增收藏…"
        elif unfavoriting:
            monitor_phase = "unfavoriting"
            monitor_label = f"正在按风控节奏取消收藏（{unfavorite_progress or '处理中'}）…"
        elif preparsing:
            monitor_phase = "preparsing"
            monitor_label = "正在后台预解析新增视频…"
        else:
            monitor_phase = "monitoring"
            monitor_label = f"后台隐式监控中 · 每 {state['poll_interval_minutes']} 分钟检查"

        return {
            "ok": True,
            "enabled": state["enabled"],
            "auto_preparse": state["auto_preparse"],
            "auto_unfavorite": state["auto_unfavorite"],
            "poll_interval_minutes": state["poll_interval_minutes"],
            "logged_in": state["logged_in"],
            "account_name": state["account_name"],
            "selected_folder_id": state["selected_folder_id"],
            "selected_folder_name": state["selected_folder_name"],
            "baseline_aweme_id": state["baseline_aweme_id"],
            "baseline_title": state["baseline_title"],
            "folders": state["folders_cache"],
            "last_check_at": state["last_check_at"],
            "last_new_count": state["last_new_count"],
            "last_error": state["last_error"],
            "next_check_at": next_check_at,
            "checking": checking,
            "login_in_progress": login_in_progress,
            "login_detected": login_detected,
            "preparsing": preparsing,
            "unfavoriting": unfavoriting,
            "unfavorite_progress": unfavorite_progress,
            "monitor_running": monitor_running,
            "monitor_phase": monitor_phase,
            "monitor_label": monitor_label,
            "status_message": status_message,
            "pending_count": pending_count,
            "preparsed_count": preparsed_count,
            "total_queue_count": total_queue_count,
            "queue": queue,
            "unfavorite_count": unfavorite_count,
            "unfavorite_queue": unfavorite_queue,
            "queues_included": include_queues,
            "links_file": str(self.store.links_file_path),
            "storage_dir": str(self.store.root),
        }

    def update_config(
        self,
        *,
        poll_interval_minutes: int | None = None,
        auto_preparse: bool | None = None,
        auto_unfavorite: bool | None = None,
    ) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        if poll_interval_minutes is not None:
            try:
                minutes = int(poll_interval_minutes)
            except (TypeError, ValueError):
                return {"ok": False, "message": "检查间隔必须是有效的分钟数。"}
            updates["poll_interval_minutes"] = max(
                MIN_POLL_INTERVAL_MINUTES,
                min(MAX_POLL_INTERVAL_MINUTES, minutes),
            )
        if auto_preparse is not None:
            updates["auto_preparse"] = bool(auto_preparse)
        if auto_unfavorite is not None:
            updates["auto_unfavorite"] = bool(auto_unfavorite)
        if updates:
            self.store.update_state(updates)
            self._wake_event.set()
        return self.get_state()

    # ── Douyin Login Session ─────────────────────────────────────────────

    def start_login(self) -> dict[str, Any]:
        """Open an isolated, muted Edge app window solely to sign in to Douyin."""
        relogin = bool(self.store.load_state().get("logged_in"))
        with self._lock:
            if self._login_in_progress:
                return {"ok": True, "message": "登录窗口已打开，请在弹出窗口中完成抖音登录。"}
            self._login_in_progress = True
            self._login_detected = False
            self._login_finish_event.clear()
            self._status_message = "请在弹出的独立登录窗口中扫码或验证码登录抖音，登录成功后将保留 30 秒方便开启「保存登录信息」。"
        self.store.update_state({"last_error": ""})
        self._login_thread = threading.Thread(
            target=self._run_login_session,
            kwargs={"clear_existing": relogin},
            daemon=True,
            name="douyin-favorites-login",
        )
        self._login_thread.start()
        return {"ok": True, "message": "已打开独立登录窗口，请登录抖音账号。"}

    def _run_login_session(self, *, clear_existing: bool = False) -> None:
        browser = self._browser_factory(self.store.profile_dir, headless=False)
        LOGGER.info("favorites_login_start clear_existing=%s", bool(clear_existing))
        with self._browser_lock:
            with self._lock:
                self._login_browser = browser
            try:
                browser.start(initial_url=DOUYIN_FAVORITES_URL)
                deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
                logged_in = False
                nickname = ""
                silent_guard_injected = False
                stale_cookies_cleared = False
                initial_stale_check_done = False
                seen_page = False
                missing_page_rounds = 0
                poll_round = 0
                consecutive_server_logged_in = 0
                while time.monotonic() < deadline and not self._shutdown_event.is_set():
                    if not browser.is_running():
                        break
                    try:
                        client = browser.connect_existing_page()
                    except Exception:
                        if seen_page:
                            missing_page_rounds += 1
                            # On macOS, closing the last Edge window leaves the
                            # browser process alive with zero page targets.
                            if missing_page_rounds >= 3:
                                break
                        time.sleep(LOGIN_POLL_INTERVAL_SECONDS)
                        continue
                    seen_page = True
                    missing_page_rounds = 0
                    poll_round += 1
                    try:
                        if not silent_guard_injected:
                            try:
                                client.call("Page.enable", timeout=5)
                                client.call(
                                    "Page.addScriptToEvaluateOnNewDocument",
                                    {"source": SILENT_NO_AUTOPLAY_SCRIPT},
                                    timeout=5,
                                )
                                client.call(
                                    "Runtime.evaluate",
                                    {"expression": SILENT_NO_AUTOPLAY_SCRIPT},
                                    timeout=5,
                                )
                                silent_guard_injected = True
                            except Exception:
                                pass
                        if clear_existing and not stale_cookies_cleared:
                            try:
                                client.call("Network.enable", timeout=5)
                                client.call("Network.clearBrowserCookies", timeout=5)
                                client.call("Page.navigate", {"url": DOUYIN_FAVORITES_URL}, timeout=15)
                                LOGGER.info("favorites_login_cleared_existing_cookies")
                            except Exception:
                                pass
                            stale_cookies_cleared = True
                            initial_stale_check_done = True
                            time.sleep(1.5)
                            continue

                        has_auth = browser.has_douyin_auth_cookies(client)
                        if not has_auth and not initial_stale_check_done:
                            # Profile already started cleanly without auth cookies;
                            # never auto-wipe freshly arriving cookies mid-login.
                            initial_stale_check_done = True
                            stale_cookies_cleared = True

                        should_verify_server = has_auth or (poll_round % 3 == 0)
                        if should_verify_server:
                            server_state, server_nick = browser.verify_server_session(client)
                            if (
                                has_auth
                                and server_state == "logged_out"
                                and not stale_cookies_cleared
                                and not initial_stale_check_done
                            ):
                                # Existing cookies in the profile were already rejected by Douyin
                                # at startup; wipe them once so the window shows a clean QR/SMS prompt.
                                try:
                                    client.call("Network.enable", timeout=5)
                                    client.call("Network.clearBrowserCookies", timeout=5)
                                    client.call("Page.navigate", {"url": DOUYIN_FAVORITES_URL}, timeout=15)
                                    LOGGER.info("favorites_login_cleared_stale_cookies")
                                except Exception:
                                    pass
                                stale_cookies_cleared = True
                                initial_stale_check_done = True
                                consecutive_server_logged_in = 0
                                time.sleep(1.5)
                                continue
                            if server_state != "not_ready":
                                initial_stale_check_done = True
                            if server_state == "logged_in":
                                consecutive_server_logged_in += 1
                                dom_info = browser._eval_json(
                                    client,
                                    """(() => {
                                      const text = (document.body?.innerText || '');
                                      const hasLoginModal = text.includes('扫码登录') && text.includes('验证码登录');
                                      const h1 = (document.querySelector('h1')?.innerText || '').trim().slice(0, 80);
                                      return JSON.stringify({ hasLoginModal, h1 });
                                    })()""",
                                )
                                parsed = json.loads(dom_info) if isinstance(dom_info, str) else {}
                                h1_raw = str(parsed.get("h1") or "").strip()
                                dom_ready = not parsed.get("hasLoginModal") and h1_raw != "未登录"
                                # Trust authoritative server verification immediately once DOM settles,
                                # or after 2 consecutive server confirmations if a lingering modal/tab
                                # has not yet refreshed.
                                if dom_ready or consecutive_server_logged_in >= 2:
                                    logged_in = True
                                    nickname = server_nick or _clean_account_nickname(h1_raw)
                                    LOGGER.info(
                                        "favorites_login_detected dom_ready=%s nick_present=%s",
                                        dom_ready,
                                        bool(nickname),
                                    )
                                    break
                            else:
                                consecutive_server_logged_in = 0
                        else:
                            consecutive_server_logged_in = 0
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.debug("favorites_login_poll_error detail=%s", str(exc)[:160])
                    finally:
                        try:
                            client.close()
                        except Exception:
                            pass
                    time.sleep(LOGIN_POLL_INTERVAL_SECONDS)

                if logged_in and not self._shutdown_event.is_set():
                    hold_seconds = max(0.0, float(LOGIN_POST_SUCCESS_HOLD_SECONDS))
                    with self._lock:
                        self._login_detected = True
                        if hold_seconds > 0:
                            self._status_message = (
                                f"已检测到抖音登录成功！建议先在登录窗口开启「保存登录信息」，"
                                f"完成后可手动关闭窗口（约 {int(round(hold_seconds))} 秒后自动关闭）。"
                            )
                    if hold_seconds > 0:
                        hold_deadline = time.monotonic() + hold_seconds
                        hold_missing_rounds = 0
                        poll_step = min(1.0, max(0.01, float(LOGIN_POLL_INTERVAL_SECONDS)))
                        while (
                            time.monotonic() < hold_deadline
                            and not self._shutdown_event.is_set()
                            and not self._login_finish_event.is_set()
                        ):
                            if not browser.is_running():
                                break
                            remaining = max(1, int(math.ceil(hold_deadline - time.monotonic())))
                            with self._lock:
                                self._status_message = (
                                    f"已检测到抖音登录成功！建议先在登录窗口开启「保存登录信息」，"
                                    f"完成后可手动关闭窗口（约 {remaining} 秒后自动关闭）。"
                                )
                            finish_clicked = False
                            try:
                                hold_client = browser.connect_existing_page()
                            except Exception:
                                hold_missing_rounds += 1
                                # User closed the login window manually on macOS (0 open pages).
                                if hold_missing_rounds >= 2:
                                    break
                            else:
                                hold_missing_rounds = 0
                                try:
                                    finish_clicked = bool(
                                        browser._eval_json(
                                            hold_client,
                                            DouyinSilentBrowser._login_hold_banner_js(remaining),
                                            timeout=4,
                                        )
                                    )
                                except Exception:
                                    pass
                                finally:
                                    try:
                                        hold_client.close()
                                    except Exception:
                                        pass
                            if finish_clicked:
                                break
                            wait_slice = min(poll_step, max(0.01, hold_deadline - time.monotonic()))
                            if self._login_finish_event.wait(timeout=wait_slice):
                                break
                    else:
                        # Short settle when hold_seconds is explicitly 0 (e.g. unit tests).
                        time.sleep(0.01)

                LOGGER.info("favorites_login_closing_browser logged_in=%s", logged_in)
                browser.close()
                time.sleep(0.5)
                if logged_in:
                    self.store.update_state(
                        {
                            "logged_in": True,
                            "account_name": _clean_account_nickname(nickname),
                            "last_error": "",
                        }
                    )
                    with self._lock:
                        self._status_message = "抖音登录成功，已关闭登录窗口并正在后台读取收藏夹…"
                    verified = False
                    if not self._shutdown_event.is_set():
                        verified = self._verify_login_silently()
                    with self._lock:
                        self._status_message = (
                            "抖音登录成功，已切换为后台隐式模式。"
                            if verified
                            else ""
                        )
                    if verified:
                        self._wake_event.set()
                else:
                    # User may have closed the window after logging in; verify silently once.
                    if not self._shutdown_event.is_set():
                        verified = self._verify_login_silently()
                        with self._lock:
                            self._status_message = (
                                "抖音登录成功，已切换为后台隐式模式。"
                                if verified
                                else ""
                            )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("favorites_login_failed detail=%s", str(exc)[:200])
                self.store.update_state({"last_error": f"登录窗口启动失败：{exc}"})
            finally:
                browser.close()
                with self._lock:
                    self._login_browser = None
                    self._login_in_progress = False
                    self._login_detected = False
                    self._login_finish_event.clear()

    def _verify_login_silently(self) -> bool:
        browser = self._browser_factory(self.store.profile_dir, headless=True)
        try:
            browser.start()
            result = browser.fetch_folders_and_profile(stop_event=self._shutdown_event)
            LOGGER.info(
                "favorites_silent_verify logged_in=%s folders=%s",
                bool(result.get("logged_in")),
                len(result.get("folders") or []),
            )
            if result.get("logged_in"):
                self.store.update_state(
                    {
                        "logged_in": True,
                        "account_name": _clean_account_nickname(result.get("account_name")),
                        "folders_cache": list(result.get("folders") or []),
                        "last_error": "",
                    }
                )
                return True
            self.store.update_state(
                {
                    "logged_in": False,
                    "account_name": "",
                    "folders_cache": [],
                    "last_error": "抖音登录态已过期或尚未完成登录，请点击「登录抖音」。",
                }
            )
            return False
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("favorites_silent_verify_failed detail=%s", str(exc)[:200])
        finally:
            browser.close()
        return False

    def cancel_login(self) -> dict[str, Any]:
        with self._lock:
            browser = self._login_browser
            login_detected = self._login_detected
        self._login_finish_event.set()
        if login_detected:
            return {"ok": True, "message": "正在保存登录态并关闭登录窗口…"}
        if browser is not None:
            browser.close()
        return {"ok": True, "message": "已关闭登录窗口。"}

    def logout(self) -> dict[str, Any]:
        """Close active browsers, wipe isolated login profile, and clear all scan/unfavorite queues."""
        self.cancel_login()
        self.stop_unfavorite()
        with self._browser_lock:
            with self._lock:
                active = self._active_browser
            if active is not None:
                active.close()
            self.store.clear_browser_profile()
            self.store.delete_by_aweme_ids(None)
            self.store.delete_unfavorite_items(None)
            self.store.update_state(
                {
                    "logged_in": False,
                    "account_name": "",
                    "selected_folder_id": "",
                    "selected_folder_name": "",
                    "baseline_aweme_id": "",
                    "baseline_title": "",
                    "watermark_ids": [],
                    "seen_aweme_ids": [],
                    "ignored_unfavorite_ids": [],
                    "folders_cache": [],
                    "last_check_at": "",
                    "last_new_count": 0,
                    "last_error": "",
                }
            )
        return self.get_state()

    # ── Folders, Baseline, and Incremental Monitoring ────────────────────

    def refresh_folders(self) -> dict[str, Any]:
        """Silently fetch the user's Douyin favorites folders in headless mode."""
        if self._login_in_progress:
            return {"ok": False, "message": "请先完成当前抖音登录。"}
        with self._browser_lock:
            browser = self._browser_factory(self.store.profile_dir, headless=True)
            with self._lock:
                self._active_browser = browser
            try:
                browser.start()
                result = browser.fetch_folders_and_profile(stop_event=self._shutdown_event)
                logged_in = bool(result.get("logged_in"))
                folders = list(result.get("folders") or [])
                nickname = _clean_account_nickname(result.get("account_name"))
                updates: dict[str, Any] = {
                    "logged_in": logged_in,
                    "account_name": nickname if logged_in else "",
                    "folders_cache": folders if logged_in else [],
                    "last_error": "" if logged_in else "抖音登录态已过期或尚未登录，请重新登录。",
                }
                self.store.update_state(updates)
                if not logged_in:
                    return {"ok": False, "message": "抖音登录态已过期或尚未登录，请重新登录。", "state": self.get_state()}
                return {
                    "ok": True,
                    "folders": folders,
                    "message": f"已获取 {len(folders)} 个收藏列表。",
                    "state": self.get_state(),
                }
            except Exception as exc:  # noqa: BLE001
                message = f"读取收藏夹列表失败：{exc}"
                self.store.update_state({"last_error": message[:240]})
                return {"ok": False, "message": message, "state": self.get_state()}
            finally:
                browser.close()
                with self._lock:
                    self._active_browser = None

    def select_folder(self, collects_id: str, folder_name: str = "") -> dict[str, Any]:
        cleaned_id = str(collects_id or "").strip()
        if not cleaned_id:
            return {"ok": False, "message": "请选择一个有效的收藏夹。"}
        state = self.store.load_state()
        resolved_name = str(folder_name or "").strip()
        if not resolved_name:
            for folder in state.get("folders_cache") or []:
                if str(folder.get("collects_id")) == cleaned_id:
                    resolved_name = str(folder.get("name") or "")
                    break
        if not resolved_name:
            resolved_name = ALL_FAVORITES_FOLDER_NAME if cleaned_id == ALL_FAVORITES_FOLDER_ID else cleaned_id
        changed = cleaned_id != state.get("selected_folder_id")
        updates: dict[str, Any] = {
            "selected_folder_id": cleaned_id,
            "selected_folder_name": resolved_name,
            "last_error": "",
        }
        if changed:
            # Switching folders resets the folder-specific baseline/watermarks.
            updates.update(
                {
                    "baseline_aweme_id": "",
                    "baseline_title": "",
                    "watermark_ids": [],
                }
            )
        self.store.update_state(updates)
        return {"ok": True, "message": f"已选定收藏夹：{resolved_name}", "state": self.get_state()}

    def load_folder_videos(self, collects_id: str = "", limit: int = 200) -> dict[str, Any]:
        """Silently load videos in the chosen folder so the user can pick a baseline."""
        if self._login_in_progress:
            return {"ok": False, "message": "请先完成当前抖音登录。"}
        state = self.store.load_state()
        target_id = str(collects_id or state.get("selected_folder_id") or "").strip()
        if not target_id:
            return {"ok": False, "message": "请先指定一个收藏夹。"}
        folder_name = str(state.get("selected_folder_name") or "")
        for folder in state.get("folders_cache") or []:
            if str(folder.get("collects_id")) == target_id:
                folder_name = str(folder.get("name") or folder_name)
                break

        with self._browser_lock:
            browser = self._browser_factory(self.store.profile_dir, headless=True)
            with self._lock:
                self._active_browser = browser
            try:
                browser.start()
                result = browser.fetch_folder_videos(
                    collects_id=target_id,
                    folder_name=folder_name,
                    max_items=max(20, min(500, int(limit))) if int(limit or 0) > 0 else None,
                    stop_event=self._shutdown_event,
                )
                logged_in = bool(result.get("logged_in"))
                if not logged_in:
                    self.store.update_state(
                        {
                            "logged_in": False,
                            "account_name": "",
                            "folders_cache": [],
                            "last_error": "抖音登录态已过期或尚未登录，请重新登录。",
                        }
                    )
                    return {
                        "ok": False,
                        "message": "抖音登录态已过期或尚未登录，请重新登录。",
                        "videos": [],
                        "state": self.get_state(),
                    }
                videos = list(result.get("videos") or [])
                message = (
                    f"已加载 {len(videos)} 条收藏视频，请点击其中一条作为增量基点。"
                    if videos
                    else "该收藏夹暂无可读取的视频，请确认收藏夹内有内容或稍后重试。"
                )
                return {
                    "ok": True,
                    "videos": [asdict(video) for video in videos],
                    "message": message,
                    "state": self.get_state(),
                }
            except Exception as exc:  # noqa: BLE001
                message = f"读取收藏夹视频失败：{exc}"
                self.store.update_state({"last_error": message[:240]})
                return {"ok": False, "message": message, "videos": []}
            finally:
                browser.close()
                with self._lock:
                    self._active_browser = None

    def set_baseline(
        self,
        aweme_id_or_url: str,
        *,
        title: str = "",
        snapshot_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Set the baseline (anchor) video from which newly favorited videos are tracked."""
        raw = str(aweme_id_or_url or "").strip()
        aweme_id = extract_douyin_item_id(raw) or (raw if re.fullmatch(r"\d{10,24}", raw) else "")
        if not aweme_id:
            return {"ok": False, "message": "未能识别有效的抖音视频 ID 或链接，请重新选择或粘贴完整视频链接。"}

        # Build watermark list starting AT the baseline downward so videos newer
        # than the baseline remain eligible for incremental capture on the next check.
        watermarks: list[str] = [aweme_id]
        if snapshot_ids:
            clean_snapshot = [str(v).strip() for v in snapshot_ids if str(v).strip()]
            if aweme_id in clean_snapshot:
                idx = clean_snapshot.index(aweme_id)
                for older_id in clean_snapshot[idx + 1 : idx + WATERMARK_LIMIT]:
                    if older_id not in watermarks:
                        watermarks.append(older_id)

        self.store.update_state(
            {
                "baseline_aweme_id": aweme_id,
                "baseline_title": str(title or "").strip()[:200] or f"视频 {aweme_id}",
                "watermark_ids": watermarks[:WATERMARK_LIMIT],
                "last_error": "",
            }
        )
        # Ensure the baseline video is never left in the unfavorite queue.
        self.store.delete_unfavorite_items([aweme_id])
        self._wake_event.set()
        return {
            "ok": True,
            "message": f"已将「{str(title or aweme_id)[:40]}」设为监控基点。",
            "state": self.get_state(),
        }

    def check_now(self) -> dict[str, Any]:
        """Run one immediate silent incremental scan on the configured folder."""
        state = self.store.load_state()
        if self._login_in_progress:
            return {"ok": False, "message": "请先完成当前抖音登录。"}
        if not state.get("logged_in"):
            return {"ok": False, "message": "请先登录抖音账号。"}
        if not state.get("selected_folder_id"):
            return {"ok": False, "message": "请先指定要监控的收藏夹。"}
        try:
            summary = self._perform_incremental_check()
            return {"ok": True, **summary, "state": self.get_state()}
        except Exception as exc:  # noqa: BLE001
            message = f"检查新增收藏失败：{exc}"
            self.store.update_state({"last_error": message[:240]})
            return {"ok": False, "message": message, "state": self.get_state()}

    def _perform_incremental_check(self, *, stop_event: threading.Event | None = None) -> dict[str, Any]:
        effective_stop = stop_event or self._shutdown_event
        state = self.store.load_state()
        folder_id = str(state.get("selected_folder_id") or "")
        folder_name = str(state.get("selected_folder_name") or "")
        baseline_id = str(state.get("baseline_aweme_id") or "")
        watermark_ids = list(state.get("watermark_ids") or [])
        seen_ids = set(state.get("seen_aweme_ids") or [])
        stop_ids = set(watermark_ids)
        if baseline_id:
            stop_ids.add(baseline_id)

        with self._lock:
            if self._checking:
                return {"new_count": 0, "message": "已有检查任务正在进行。"}
            self._checking = True
            self._status_message = "正在后台静默扫描收藏夹…"

        try:
            with self._browser_lock:
                browser = self._browser_factory(self.store.profile_dir, headless=True)
                with self._lock:
                    self._active_browser = browser
                try:
                    browser.start()
                    scan = browser.fetch_folder_videos(
                        collects_id=folder_id,
                        folder_name=folder_name,
                        stop_at_ids=stop_ids,
                        max_items=None,
                        stop_event=effective_stop,
                    )
                finally:
                    browser.close()
                    with self._lock:
                        self._active_browser = None

            if not scan.get("logged_in"):
                self.store.update_state(
                    {
                        "logged_in": False,
                        "account_name": "",
                        "folders_cache": [],
                        "last_check_at": _now_iso(),
                        "last_error": "抖音登录态已过期，请点击「登录抖音」。",
                    }
                )
                return {"new_count": 0, "message": "抖音登录态已过期，请重新登录。"}

            scanned_videos: list[FavoriteVideo] = list(scan.get("videos") or [])
            if not scanned_videos:
                self.store.update_state(
                    {
                        "last_check_at": _now_iso(),
                        "last_new_count": 0,
                        "last_error": "",
                    }
                )
                return {"new_count": 0, "message": "未在目标收藏夹中读取到视频。"}

            # If user didn't pick a baseline yet, initialize baseline to the
            # current top video instead of dumping the whole existing folder.
            if not baseline_id and not watermark_ids:
                top = scanned_videos[0]
                self.store.update_state(
                    {
                        "baseline_aweme_id": top.aweme_id,
                        "baseline_title": top.title[:200],
                        "watermark_ids": [v.aweme_id for v in scanned_videos[:WATERMARK_LIMIT]],
                        "last_check_at": _now_iso(),
                        "last_new_count": 0,
                        "last_error": "",
                    }
                )
                return {
                    "new_count": 0,
                    "message": f"未指定基点，已自动以最新视频「{top.title[:24]}」作为基点，后续新增将自动捕获。",
                }

            new_videos, anchor_hit, next_watermarks = compute_incremental_additions(
                scanned_videos,
                baseline_id,
                watermark_ids,
                seen_ids,
            )

            if not anchor_hit:
                # Circuit breaker: baseline and all fallback watermarks were absent
                # from this scan. Refuse to enqueue historical items or schedule
                # unfavorite until the user re-confirms the baseline.
                warning_msg = (
                    "本次扫描未找到设定的基点视频或备用记录，已暂停本轮入队与取消收藏以保护历史收藏，请重新确认基点。"
                )
                LOGGER.warning(
                    "favorites_anchor_missed folder=%s baseline=%s scanned=%s",
                    folder_id,
                    baseline_id,
                    len(scanned_videos),
                )
                self.store.update_state(
                    {
                        "last_check_at": _now_iso(),
                        "last_new_count": 0,
                        "last_error": warning_msg,
                    }
                )
                return {"new_count": 0, "anchor_missed": True, "message": warning_msg}

            added = self.store.add_discovered_videos(
                new_videos,
                folder_id=folder_id,
                folder_name=folder_name,
            )
            updates: dict[str, Any] = {
                "watermark_ids": next_watermarks,
                "last_check_at": _now_iso(),
                "last_new_count": len(added),
                "last_error": "",
            }
            # Preserve the user's configured baseline video whenever it is still
            # present in the folder (do NOT overwrite it with the newest video).
            # Only fall back to a surviving watermark video if the previous
            # baseline was removed from Douyin and a lower watermark was hit.
            effective_baseline_id = baseline_id
            baseline_video = (
                next((v for v in scanned_videos if v.aweme_id == baseline_id), None)
                if baseline_id
                else None
            )
            if baseline_video is not None:
                current_title = str(state.get("baseline_title") or "").strip()
                if not current_title or current_title == f"视频 {baseline_id}":
                    updates["baseline_title"] = baseline_video.title[:200]
            elif anchor_hit:
                fallback_video = next((v for v in scanned_videos if v.aweme_id in stop_ids), None)
                if fallback_video is not None:
                    effective_baseline_id = fallback_video.aweme_id
                    updates["baseline_aweme_id"] = fallback_video.aweme_id
                    updates["baseline_title"] = fallback_video.title[:200]

            if scan.get("account_name"):
                updates["account_name"] = str(scan["account_name"])
            self.store.update_state(updates)

            # Also detect any videos still sitting ABOVE the baseline on Douyin
            # (e.g. already parsed earlier, or skipped in an earlier run) that
            # have not been explicitly ignored, and backfill them into
            # unfavorite_queue so nothing stays stuck favorited on Douyin.
            ignored_unfav = set(state.get("ignored_unfavorite_ids") or [])
            stop_boundary = set(stop_ids)
            if effective_baseline_id:
                stop_boundary.add(effective_baseline_id)
            above_baseline_candidates: list[dict[str, Any]] = []
            for video in scanned_videos:
                if video.aweme_id in stop_boundary:
                    break
                if video.aweme_id in ignored_unfav:
                    continue
                above_baseline_candidates.append(
                    {
                        "aweme_id": video.aweme_id,
                        "share_url": video.share_url,
                        "title": video.title[:300],
                        "author": video.author[:120],
                        "media_type": video.media_type,
                        "aweme_type": int(video.aweme_type or 0),
                    }
                )
            requeued_unfav: list[str] = []
            if above_baseline_candidates:
                requeued_unfav = self.store.add_unfavorite_candidates(
                    above_baseline_candidates,
                    baseline_aweme_id=effective_baseline_id,
                )

            if added:
                LOGGER.info("favorites_discovered count=%s folder=%s", len(added), folder_id)
                self.store.add_unfavorite_candidates(
                    added,
                    baseline_aweme_id=effective_baseline_id,
                )
                if self._on_new_items is not None:
                    try:
                        self._on_new_items(len(added))
                    except Exception:
                        pass
                if state.get("auto_preparse"):
                    self.start_preparse([item["aweme_id"] for item in added])
                return {
                    "new_count": len(added),
                    "message": f"发现 {len(added)} 条新增收藏视频，已保存链接待移交解析。",
                }
            if requeued_unfav:
                return {
                    "new_count": 0,
                    "message": f"暂无新增待解析视频；检测到基点上方仍有 {len(requeued_unfav)} 条未取消收藏的视频，已补入「5. 待取消」，可一键取消收藏。",
                }
            return {"new_count": 0, "message": "暂无新增收藏视频。"}
        finally:
            with self._lock:
                self._checking = False
                self._status_message = ""

    # ── Pre-parsing & Post-parse Link Cleanup ────────────────────────────

    def start_preparse(self, aweme_ids: list[str] | None = None) -> dict[str, Any]:
        """Pre-parse pending share links in the background using ``parser_assistant``."""
        queue = self.store.list_queue(include_payload=False)
        target_set = set(aweme_ids) if aweme_ids else None
        targets = [
            item
            for item in queue
            if item["status"] in {"pending", "failed"}
            and item["share_url"]
            and (target_set is None or item["aweme_id"] in target_set)
        ]
        if not targets:
            return {"ok": False, "message": "没有待预解析的新增链接。"}
        with self._lock:
            if self._preparsing:
                return {"ok": True, "message": "后台预解析已在运行中。"}
            self._preparsing = True
            self._status_message = f"正在后台预解析 {len(targets)} 条链接…"
        self.store.mark_preparsing([item["aweme_id"] for item in targets])
        self._preparse_thread = threading.Thread(
            target=self._run_preparse_worker,
            args=(targets,),
            daemon=True,
            name="douyin-favorites-preparse",
        )
        self._preparse_thread.start()
        return {"ok": True, "count": len(targets), "message": f"已开始后台预解析 {len(targets)} 条视频。"}

    def _run_preparse_worker(self, targets: list[dict[str, Any]]) -> None:
        try:
            for offset in range(0, len(targets), MAX_BATCH_LINKS):
                if self._shutdown_event.is_set():
                    break
                chunk = targets[offset : offset + MAX_BATCH_LINKS]
                links = [item["share_url"] for item in chunk]
                results = (
                    self._parser_runner(links)
                    if self._parser_runner is not None
                    else self._invoke_parser_assistant(links)
                )
                by_id: dict[str, dict[str, Any]] = {}
                for result in results:
                    source = str(result.get("input_url") or result.get("source_url") or result.get("page_url") or "")
                    item_id = extract_douyin_item_id(source)
                    if item_id:
                        by_id[item_id] = result
                for index, item in enumerate(chunk):
                    matched = by_id.get(item["aweme_id"])
                    if matched is None and index < len(results):
                        matched = results[index]
                    if matched is not None:
                        self.store.save_preparse_result(item["aweme_id"], matched)
                    else:
                        self.store.save_preparse_result(
                            item["aweme_id"],
                            {"items": [], "error": "预解析未返回结果", "error_code": "PARSER-BAD-OUTPUT"},
                        )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("favorites_preparse_failed detail=%s", str(exc)[:200])
            self.store.reset_stuck_preparsing()
        finally:
            self.store.reset_stuck_preparsing()
            with self._lock:
                self._preparsing = False
                self._status_message = ""

    def _invoke_parser_assistant(self, links: list[str]) -> list[dict[str, Any]]:
        base_dir = resource_dir()
        command = (
            [sys.executable, "--parser-assistant", "--stream"]
            if getattr(sys, "frozen", False)
            else [sys.executable, str(base_dir / "parser_assistant.py"), "--stream"]
        )
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=base_dir,
            encoding="utf-8",
            errors="replace",
            env=child_environment(),
            **child_process_options(),
        )
        with self._lock:
            self._preparse_process = process
        collected: list[dict[str, Any]] = []
        final_results: list[dict[str, Any]] | None = None
        try:
            if process.stdin is not None:
                process.stdin.write(json.dumps({"links": links, "profile_mode": False}, ensure_ascii=False))
                process.stdin.close()
            if process.stdout is not None:
                for raw_line in process.stdout:
                    if self._shutdown_event.is_set():
                        terminate_process_tree(process, force=False)
                        break
                    try:
                        event = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if event.get("event") == "progress":
                        collected.extend(event.get("results") or [])
                    elif event.get("event") == "complete" and isinstance(event.get("result"), dict):
                        final_results = list(event["result"].get("results") or [])
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                terminate_process_tree(process, force=True)
        finally:
            with self._lock:
                self._preparse_process = None
        return final_results if final_results is not None else collected

    def consume_preparsed(self, aweme_ids: list[str] | None = None) -> dict[str, Any]:
        """Load pre-parsed results into the main workspace and remove them from the queue."""
        results, consumed_meta = self.store.consume_preparsed(aweme_ids)
        if not results:
            return {"ok": False, "results": [], "message": "暂无可打开的预解析结果。", "state": self.get_state()}
        if self._resolve_preview_urls is not None:
            results = self._resolve_preview_urls(results)
        consumed_ids = [str(meta.get("aweme_id") or "").strip() for meta in consumed_meta if meta.get("aweme_id")]
        if consumed_ids:
            state = self.store.load_state()
            if state.get("logged_in") and not self._login_in_progress:
                try:
                    self.start_unfavorite(consumed_ids)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("favorites_preparse_unfavorite_failed detail=%s", str(exc)[:160])
        return {
            "ok": True,
            "results": results,
            "count": len(results),
            "message": f"已打开 {len(results)} 条预解析结果，原分享链接已清理，请勾选需要保存的资源。",
            "state": self.get_state(),
        }

    def mark_links_parsed(self, links: list[str], *, trigger_unfavorite: bool = True) -> int:
        """Called after main-UI parsing succeeds: delete succeeded share links and auto-unfavorite them."""
        matched = self.store.pop_parsed_links(links)
        if matched and trigger_unfavorite:
            matched_ids = [str(item.get("aweme_id") or "").strip() for item in matched if item.get("aweme_id")]
            if matched_ids:
                state = self.store.load_state()
                if state.get("logged_in") and not self._login_in_progress:
                    try:
                        self.start_unfavorite(matched_ids)
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning("favorites_post_parse_unfavorite_failed detail=%s", str(exc)[:160])
        return len(matched)

    def start_unfavorite(self, aweme_ids: list[str] | None = None) -> dict[str, Any]:
        """Start throttled background thorough unfavorite (action=0) for discovered favorites."""
        state = self.store.load_state()
        if self._login_in_progress:
            return {"ok": False, "message": "请先完成当前抖音登录。"}
        if not state.get("logged_in"):
            return {"ok": False, "message": "请先登录抖音账号后再取消收藏。"}
        baseline_id = str(state.get("baseline_aweme_id") or "")
        queue = self.store.list_unfavorite_queue()
        target_set = set(aweme_ids) if aweme_ids else None
        targets = [
            item
            for item in queue
            if item["status"] in {"ready", "failed"}
            and item["aweme_id"] != baseline_id
            and (target_set is None or item["aweme_id"] in target_set)
        ]
        if not targets:
            return {"ok": False, "message": "没有待取消收藏的视频。"}
        with self._lock:
            if self._unfavoriting:
                self._pending_unfavorite_ids.update(item["aweme_id"] for item in targets)
                return {
                    "ok": True,
                    "count": len(targets),
                    "message": f"后台取消收藏正在运行中，已追加 {len(targets)} 条到队列。",
                    "state": self.get_state(),
                }
            self._unfavoriting = True
            self._unfavorite_stop_event.clear()
            self._unfavorite_progress = f"0/{len(targets)}"
            self._status_message = f"正在按风控节奏彻底取消收藏（0/{len(targets)}，间隔 1~4 秒）…"
        self._unfavorite_thread = threading.Thread(
            target=self._run_unfavorite_worker,
            args=(targets,),
            daemon=True,
            name="douyin-favorites-unfavorite",
        )
        self._unfavorite_thread.start()
        return {
            "ok": True,
            "count": len(targets),
            "message": f"已开始后台彻底取消 {len(targets)} 条收藏（风控限速：间隔 1~4 秒，3 秒内最多 3 条）。",
            "state": self.get_state(),
        }

    def stop_unfavorite(self) -> dict[str, Any]:
        with self._lock:
            self._pending_unfavorite_ids.clear()
        self._unfavorite_stop_event.set()
        return {"ok": True, "message": "已请求停止取消收藏任务。", "state": self.get_state()}

    def delete_unfavorite_items(self, aweme_ids: list[str] | None = None) -> dict[str, Any]:
        existing = self.store.list_unfavorite_queue()
        if aweme_ids is None:
            ignored_now = [item["aweme_id"] for item in existing]
        else:
            wanted = {str(v).strip() for v in aweme_ids if str(v).strip()}
            ignored_now = [item["aweme_id"] for item in existing if item["aweme_id"] in wanted]
        deleted = self.store.delete_unfavorite_items(aweme_ids)
        if ignored_now:
            state = self.store.load_state()
            merged = list(dict.fromkeys([*(state.get("ignored_unfavorite_ids") or []), *ignored_now]))
            self.store.update_state({"ignored_unfavorite_ids": merged})
        message = "已忽略全部待取消收藏项。" if aweme_ids is None else f"已忽略 {deleted} 条。"
        return {"ok": True, "deleted": deleted, "message": message, "state": self.get_state()}

    def _run_unfavorite_worker(self, targets: list[dict[str, Any]]) -> None:
        batch = list(targets)
        try:
            while batch and not self._shutdown_event.is_set() and not self._unfavorite_stop_event.is_set():
                total = len(batch)
                processed = 0
                risk_aborted = False
                logged_out = False
                with self._browser_lock:
                    if self._shutdown_event.is_set() or self._unfavorite_stop_event.is_set():
                        return
                    browser = self._browser_factory(self.store.profile_dir, headless=True)
                    with self._lock:
                        self._active_browser = browser
                    try:
                        browser.start()
                        limiter = self._rate_limiter_factory()

                        def on_item_start(aweme_id: str) -> None:
                            self.store.mark_unfavorite_status(aweme_id, "running")

                        def on_item(aweme_id: str, ok: bool, err: str) -> None:
                            nonlocal processed
                            processed += 1
                            if ok:
                                self.store.mark_unfavorite_status(aweme_id, "done")
                            else:
                                self.store.mark_unfavorite_status(aweme_id, "failed", err)
                            with self._lock:
                                self._unfavorite_progress = f"{processed}/{total}"
                                self._status_message = f"正在按风控节奏彻底取消收藏（{processed}/{total}）…"

                        stop_combo = self._unfavorite_stop_event
                        unfav_kwargs: dict[str, Any] = {
                            "rate_limiter": limiter,
                            "stop_event": stop_combo,
                            "on_item_result": on_item,
                        }
                        # Pass on_item_start when supported by the browser implementation.
                        if "on_item_start" in browser.unfavorite_videos.__code__.co_varnames:
                            unfav_kwargs["on_item_start"] = on_item_start
                        result = browser.unfavorite_videos(batch, **unfav_kwargs)
                        if not result.get("logged_in"):
                            logged_out = True
                            self.store.update_state(
                                {"logged_in": False, "last_error": str(result.get("message") or "登录态已过期")}
                            )
                        elif result.get("risk_aborted"):
                            risk_aborted = True
                            self.store.update_state({"last_error": str(result.get("message") or "触发风控已暂停")[:240]})
                        else:
                            self.store.update_state({"last_error": ""})
                        LOGGER.info(
                            "favorites_unfavorite_done succeeded=%s failed=%s risk=%s",
                            result.get("succeeded", 0),
                            result.get("failed", 0),
                            result.get("risk_aborted", False),
                        )
                    finally:
                        browser.close()
                        with self._lock:
                            self._active_browser = None
                if logged_out or risk_aborted or self._shutdown_event.is_set() or self._unfavorite_stop_event.is_set():
                    break
                with self._lock:
                    queued_ids = set(self._pending_unfavorite_ids)
                    self._pending_unfavorite_ids.clear()
                if not queued_ids:
                    break
                st = self.store.load_state()
                baseline_id = str(st.get("baseline_aweme_id") or "")
                batch = [
                    item
                    for item in self.store.list_unfavorite_queue()
                    if item["status"] in {"ready", "failed"}
                    and item["aweme_id"] != baseline_id
                    and item["aweme_id"] in queued_ids
                ]
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("favorites_unfavorite_error detail=%s", str(exc)[:200])
            self.store.update_state({"last_error": f"取消收藏失败：{exc}"[:240]})
        finally:
            self.store.reset_stuck_unfavorite()
            with self._lock:
                self._pending_unfavorite_ids.clear()
                self._unfavoriting = False
                self._unfavorite_progress = ""
                self._status_message = ""

    def delete_queue_items(self, aweme_ids: list[str] | None = None) -> dict[str, Any]:
        deleted = self.store.delete_by_aweme_ids(aweme_ids)
        message = "已清空新增列表。" if aweme_ids is None else f"已移除 {deleted} 条记录。"
        return {"ok": True, "deleted": deleted, "message": message, "state": self.get_state()}

    def open_storage_dir(self) -> dict[str, Any]:
        self.store.ensure_dirs()
        ok, message = open_folder_in_file_manager(self.store.root)
        return {"ok": ok, "message": message}
