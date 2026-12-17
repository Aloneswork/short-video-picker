import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from desktop import PickerApi
from platform_support import IS_WINDOWS
from plugins.douyin_favorites import (
    ALL_FAVORITES_FOLDER_ID,
    BLOCKED_MEDIA_PATTERNS,
    DEFAULT_POLL_INTERVAL_MINUTES,
    SILENT_NO_AUTOPLAY_SCRIPT,
    DouyinFavoritesPlugin,
    DouyinSilentBrowser,
    FavoriteVideo,
    UnfavoriteRateLimiter,
    build_parseable_douyin_url,
    compute_incremental_additions,
    parse_aweme_list_payload,
    parse_collects_list_payload,
)


class _FakeBrowser:
    """In-memory stand-in for DouyinSilentBrowser to test plugin workflows offline."""

    def __init__(
        self,
        profile_dir: Path,
        *,
        headless: bool = True,
        folders: list[dict] | None = None,
        videos: list[FavoriteVideo] | None = None,
        logged_in: bool = True,
        account_name: str = "测试用户",
    ) -> None:
        self.profile_dir = profile_dir
        self.headless = headless
        self._folders = folders or []
        self._videos = videos or []
        self._logged_in = logged_in
        self._account_name = account_name
        self.started = False
        self.closed = False

    def start(self, initial_url: str = "about:blank") -> None:
        self.started = True

    def close(self) -> None:
        self.closed = True

    def fetch_folders_and_profile(self, *, stop_event=None) -> dict:
        return {
            "logged_in": self._logged_in,
            "account_name": self._account_name,
            "folders": list(self._folders),
        }

    def fetch_folder_videos(
        self,
        *,
        collects_id: str,
        folder_name: str = "",
        stop_at_ids=None,
        max_items: int = 80,
        stop_event=None,
    ) -> dict:
        return {
            "logged_in": self._logged_in,
            "account_name": self._account_name,
            "folder_opened": True,
            "videos": list(self._videos[:max_items]),
        }

    def unfavorite_videos(
        self,
        targets,
        *,
        rate_limiter=None,
        stop_event=None,
        on_item_result=None,
    ) -> dict:
        succeeded = 0
        for entry in targets:
            if stop_event and stop_event.is_set():
                break
            if rate_limiter and not rate_limiter.wait_for_slot(stop_event):
                break
            succeeded += 1
            if on_item_result:
                on_item_result(entry["aweme_id"], True, "")
        return {
            "logged_in": self._logged_in,
            "succeeded": succeeded,
            "failed": 0,
            "risk_aborted": False,
            "message": f"已彻底取消收藏 {succeeded} 条。",
        }


class FavoritesPluginTests(unittest.TestCase):
    def test_default_disabled_and_follows_main_app_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "plugin"
            plugin = DouyinFavoritesPlugin(plugin_dir=plugin_dir)
            try:
                state = plugin.get_state()
                self.assertFalse(state["enabled"])
                self.assertFalse(state["auto_preparse"])
                self.assertFalse(state["auto_unfavorite"])
                self.assertEqual(state["poll_interval_minutes"], DEFAULT_POLL_INTERVAL_MINUTES)
                self.assertFalse(state["monitor_running"])

                # Starting when disabled must remain completely inert.
                plugin.start_if_enabled()
                self.assertFalse(plugin.get_state()["monitor_running"])

                # Enabling starts the background monitor thread.
                enabled_state = plugin.set_enabled(True)
                self.assertTrue(enabled_state["enabled"])
                self.assertTrue(enabled_state["monitor_running"])

                # Disabling stops the background monitor thread cleanly.
                disabled_state = plugin.set_enabled(False)
                self.assertFalse(disabled_state["enabled"])
                self.assertFalse(disabled_state["monitor_running"])

                # Re-enable, shut down like main app exit, and verify restart follows saved state.
                plugin.set_enabled(True)
            finally:
                plugin.shutdown()
            self.assertFalse(plugin.get_state()["monitor_running"])

            restarted = DouyinFavoritesPlugin(plugin_dir=plugin_dir)
            try:
                self.assertTrue(restarted.get_state()["enabled"])
                self.assertFalse(restarted.get_state()["monitor_running"])
                restarted.start_if_enabled()
                self.assertTrue(restarted.get_state()["monitor_running"])
            finally:
                restarted.shutdown()

    def test_silent_browser_enforces_headless_mute_and_no_playback(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            browser = DouyinSilentBrowser(profile, headless=True)
            args = browser.launch_arguments("msedge.exe")
            self.assertIn("--headless=new" if IS_WINDOWS else "--headless", args)
            self.assertIn("--mute-audio", args)
            self.assertIn("--disable-restore-session-state", args)
            # Edge 151+ crashes on startup if --autoplay-policy is passed.
            self.assertFalse(any(arg.startswith("--autoplay-policy=") for arg in args))
            self.assertTrue(any(arg.startswith(f"--user-data-dir={profile}") for arg in args))
            self.assertIn("*douyinvod.com*", BLOCKED_MEDIA_PATTERNS)
            self.assertIn("*.mp4*", BLOCKED_MEDIA_PATTERNS)
            self.assertIn("HTMLMediaElement.prototype.play", SILENT_NO_AUTOPLAY_SCRIPT)
            self.assertIn("el.muted = true", SILENT_NO_AUTOPLAY_SCRIPT)
            self.assertIn("el.pause()", SILENT_NO_AUTOPLAY_SCRIPT)

            headed = DouyinSilentBrowser(profile, headless=False)
            headed_args = headed.launch_arguments("msedge.exe", initial_url="https://www.douyin.com/")
            self.assertIn("--new-window", headed_args)
            self.assertIn("https://www.douyin.com/", headed_args)
            self.assertIn("--mute-audio", headed_args)
            if IS_WINDOWS:
                self.assertIn("--edge-skip-compat-layer-relaunch", headed_args)
            else:
                # macOS must use the same mock keychain in login and headless modes
                # so saved Douyin cookies remain readable in background scans.
                self.assertIn("--use-mock-keychain", args)
                self.assertIn("--use-mock-keychain", headed_args)
            self.assertFalse(any(arg.startswith("--autoplay-policy=") for arg in headed_args))

    @unittest.skipIf(IS_WINDOWS, "POSIX process session isolation check")
    def test_silent_browser_start_isolates_process_group_on_posix(self):
        from unittest.mock import MagicMock, patch

        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "douyin_favorites" / "browser_profile"
            browser = DouyinSilentBrowser(profile, headless=True)
            fake_proc = MagicMock()
            fake_proc.poll.return_value = None
            with (
                patch("plugins.douyin_favorites.BROWSERS", ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",)),
                patch("plugins.douyin_favorites.os.path.exists", return_value=True),
                patch.object(browser, "_terminate_orphaned_profile_browsers"),
                patch("plugins.douyin_favorites.subprocess.Popen", return_value=fake_proc) as popen_mock,
                patch.object(browser, "_cdp_browser_ws", return_value="ws://127.0.0.1:9999/devtools/browser/test"),
            ):
                browser.start()
            self.assertTrue(popen_mock.call_args.kwargs.get("start_new_session"))

    def test_start_tolerates_windows_launcher_relaunch_exit_zero_when_cdp_comes_up(self):
        from unittest.mock import MagicMock, patch

        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            browser = DouyinSilentBrowser(profile, headless=False)
            fake_proc = MagicMock()
            # Launcher stub exits immediately with 0 after handing off to real Edge PID
            fake_proc.poll.return_value = 0
            fake_proc.returncode = 0

            cdp_responses = ["", "", "ws://127.0.0.1:9999/devtools/browser/relaunch"]

            with (
                patch("plugins.douyin_favorites.BROWSERS", ("msedge.exe",)),
                patch("plugins.douyin_favorites.os.path.exists", return_value=True),
                patch.object(browser, "_terminate_orphaned_profile_browsers"),
                patch("plugins.douyin_favorites.subprocess.Popen", return_value=fake_proc),
                patch.object(browser, "_cdp_browser_ws", side_effect=cdp_responses),
            ):
                browser.start(initial_url="https://www.douyin.com/")
                self.assertEqual(browser.process, fake_proc)

            with patch.object(browser, "_cdp_browser_ws", return_value="ws://127.0.0.1:9999/devtools/browser/relaunch"):
                self.assertTrue(browser.is_running())
            with patch.object(browser, "_cdp_browser_ws", return_value=""):
                self.assertFalse(browser.is_running())

    def test_douyin_payload_parsing_and_clean_parseable_urls(self):
        collects_payload = {
            "collects_list": [
                {"collects_id_str": "7100001", "collects_name": "素材灵感", "total_number": 42},
                {"collects_id": 7100002, "collects_name": "摄影构图", "total_number": 15},
            ]
        }
        folders = parse_collects_list_payload(collects_payload)
        self.assertEqual(len(folders), 2)
        self.assertEqual(folders[0].collects_id, "7100001")
        self.assertEqual(folders[0].name, "素材灵感")
        self.assertEqual(folders[0].total_number, 42)

        aweme_payload = {
            "has_more": 1,
            "aweme_list": [
                {
                    "aweme_id": "7411111111111111111",
                    "aweme_type": 0,
                    "desc": "海边日落延时",
                    "author": {"nickname": "旅行记录"},
                    "share_url": "https://www.iesdouyin.com/share/video/7411111111111111111/?u_code=secret",
                },
                {
                    "aweme_id": "7422222222222222222",
                    "aweme_type": 68,
                    "desc": "胶片图集",
                    "author": {"nickname": "胶片君"},
                    "images": [{"url_list": ["https://example.com/1.jpg"]}],
                },
            ],
        }
        videos, has_more = parse_aweme_list_payload(aweme_payload)
        self.assertTrue(has_more)
        self.assertEqual(len(videos), 2)
        self.assertEqual(videos[0].share_url, "https://www.douyin.com/video/7411111111111111111")
        self.assertEqual(videos[1].share_url, "https://www.douyin.com/note/7422222222222222222")
        self.assertEqual(
            build_parseable_douyin_url("7433333333333333333", media_type="slides"),
            "https://www.iesdouyin.com/share/slides/7433333333333333333/",
        )

    def test_incremental_baseline_and_deleted_baseline_watermark_protection(self):
        def make(item_id: str) -> FavoriteVideo:
            return FavoriteVideo(
                aweme_id=item_id,
                share_url=f"https://www.douyin.com/video/{item_id}",
                title=f"视频 {item_id}",
            )

        # Normal incremental discovery above baseline v3:
        # watermarks stay anchored at baseline v3 and older items beneath it
        # so newly discovered items (soon unfavorited) never evict fallback watermarks.
        scanned = [make("500"), make("400"), make("300"), make("200"), make("100")]
        new_items, hit, watermarks = compute_incremental_additions(scanned, "300", ["300", "200", "100"], set())
        self.assertTrue(hit)
        self.assertEqual([v.aweme_id for v in new_items], ["500", "400"])
        self.assertEqual(watermarks[:3], ["300", "200", "100"])

        # Suppose baseline 300 was deleted by user; watermark 200 prevents historical dump
        scanned_after_delete = [make("600"), make("200"), make("100")]
        new_items2, hit2, _ = compute_incremental_additions(
            scanned_after_delete,
            "300",
            ["300", "200", "100"],
            {"500", "400"},
        )
        self.assertTrue(hit2)
        self.assertEqual([v.aweme_id for v in new_items2], ["600"])

        # Seen IDs are never duplicated
        new_items3, _, _ = compute_incremental_additions(
            [make("600"), make("500"), make("200")],
            "200",
            ["200"],
            {"600", "500"},
        )
        self.assertEqual(new_items3, [])

    def test_incremental_save_preparse_deletes_share_link_and_consumes_to_workspace(self):
        v_old = FavoriteVideo("7400000000000000001", "https://www.douyin.com/video/7400000000000000001", "旧视频", "作者A")
        v_new1 = FavoriteVideo("7400000000000000002", "https://www.douyin.com/video/7400000000000000002", "新增视频1", "作者B")
        v_new2 = FavoriteVideo("7400000000000000003", "https://www.douyin.com/note/7400000000000000003", "新增图文2", "作者C", "note")

        current_videos = [v_new2, v_new1, v_old]

        def factory(profile_dir, *, headless=True):
            self.assertTrue(headless)
            return _FakeBrowser(
                profile_dir,
                headless=headless,
                folders=[{"collects_id": "9988", "name": "工作素材", "total_number": 3, "is_all": False}],
                videos=current_videos,
            )

        def fake_parser(links: list[str]) -> list[dict]:
            return [
                {
                    "source_url": link,
                    "input_url": link,
                    "page_url": link,
                    "title": f"预解析标题 {idx + 1}",
                    "author": "作者",
                    "status": "ok",
                    "items": [
                        {
                            "source_url": link,
                            "page_url": link,
                            "media_url": f"https://cdn.example.com/{idx + 1}.mp4",
                            "kind": "video",
                            "title": f"预解析标题 {idx + 1}",
                            "suggested_name": f"video_{idx + 1}.mp4",
                            "preview_url": "preview-cache://sample.jpg",
                            "selected": True,
                        }
                    ],
                }
                for idx, link in enumerate(links)
            ]

        def fake_resolve(results: list[dict]) -> list[dict]:
            resolved = []
            for entry in results:
                copied = dict(entry)
                copied["items"] = [
                    {**item, "preview_url": "http://127.0.0.1:9999/sample.jpg"}
                    for item in entry.get("items") or []
                ]
                resolved.append(copied)
            return resolved

        with tempfile.TemporaryDirectory() as tmp:
            plugin = DouyinFavoritesPlugin(
                plugin_dir=Path(tmp) / "plugin",
                resolve_preview_urls=fake_resolve,
                browser_factory=factory,
                parser_runner=fake_parser,
            )
            try:
                # 1. Simulate logged-in state & select folder + baseline
                plugin.store.update_state({"logged_in": True, "auto_preparse": False})
                plugin.select_folder("9988", "工作素材")
                plugin.set_baseline(v_old.aweme_id, title=v_old.title, snapshot_ids=[v_old.aweme_id])

                # 2. Check now -> incrementally discovers v_new2 & v_new1 and writes pending_links.txt
                check = plugin.check_now()
                self.assertTrue(check["ok"])
                self.assertEqual(check["new_count"], 2)
                self.assertTrue(plugin.store.links_file_path.is_file())
                raw_links = plugin.store.links_file_path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(set(raw_links), {v_new1.share_url, v_new2.share_url})

                # 3. Pre-parse pending items -> original share links are deleted immediately after parsing!
                preparse = plugin.start_preparse()
                self.assertTrue(preparse["ok"])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    st = plugin.get_state()
                    if not st["preparsing"] and st["preparsed_count"] == 2:
                        break
                    time.sleep(0.05)

                st = plugin.get_state()
                self.assertEqual(st["preparsed_count"], 2)
                self.assertEqual(st["pending_count"], 0)
                # Original share links file must be empty/removed once parsed!
                self.assertFalse(plugin.store.links_file_path.exists())

                # 4. User loads pre-parsed items to pick & save -> preview URLs resolved and queue cleared
                consumed = plugin.consume_preparsed()
                self.assertTrue(consumed["ok"])
                self.assertEqual(len(consumed["results"]), 2)
                self.assertEqual(
                    consumed["results"][0]["items"][0]["preview_url"],
                    "http://127.0.0.1:9999/sample.jpg",
                )
                self.assertEqual(plugin.get_state()["total_queue_count"], 0)
            finally:
                plugin.shutdown()

    def test_picker_api_parse_completion_deletes_original_share_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = PickerApi(
                history_path=Path(tmp) / "history.sqlite3",
                settings_path=Path(tmp) / "settings.json",
                plugin_dir=Path(tmp) / "plugin",
            )
            try:
                initial = api.get_initial_state()
                self.assertIn("plugin", initial)
                self.assertFalse(initial["plugin"]["enabled"])

                v1 = FavoriteVideo("7455555555555555551", "https://www.douyin.com/video/7455555555555555551", "作品1")
                v2 = FavoriteVideo("7455555555555555552", "https://www.douyin.com/video/7455555555555555552", "作品2")
                api._favorites_plugin.store.add_discovered_videos(
                    [v1, v2],
                    folder_id=ALL_FAVORITES_FOLDER_ID,
                    folder_name="全部收藏",
                )
                self.assertEqual(api.plugin_get_state()["pending_count"], 2)
                self.assertTrue(api._favorites_plugin.store.links_file_path.is_file())

                # Simulate main app completing a parse job where v1 succeeds and v2 fails.
                job_id = "testjob1"
                api._parse_jobs[job_id] = {
                    "done": True,
                    "history_recorded": False,
                    "results": [
                        {
                            "input_url": v1.share_url,
                            "source_url": v1.share_url,
                            "page_url": v1.share_url,
                            "title": "作品1",
                            "items": [{"media_url": "https://cdn.example.com/1.mp4", "kind": "video"}],
                        },
                        {
                            "input_url": v2.share_url,
                            "source_url": v2.share_url,
                            "page_url": v2.share_url,
                            "title": "作品2",
                            "error_code": "DY-SECURITY-CHECK",
                            "items": [],
                        },
                    ],
                }
                api._record_parse_job_history(job_id)

                # v1 original share link is deleted; failed v2 remains for retry.
                # Parsing no longer re-enqueues into unfavorite_queue (enqueuing happens on discovery).
                st = api.plugin_get_state()
                self.assertEqual(st["pending_count"], 1)
                self.assertEqual([item["aweme_id"] for item in st["queue"]], [v2.aweme_id])
                self.assertEqual(st["unfavorite_count"], 0)
                remaining_links = api._favorites_plugin.store.links_file_path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(remaining_links, [v2.share_url])
            finally:
                api.close()

    def test_unfavorite_rate_limiter_enforces_delay_and_three_per_three_seconds_cap(self):
        now = [0.0]
        sleeps: list[float] = []

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += seconds

        # Even with tiny random jitter, rate limiter must respect >=1s gap AND <=3 items in 3s.
        jitters = iter([0.2, 0.1, 0.0, 2.5, 0.4])
        limiter = UnfavoriteRateLimiter(
            clock=fake_clock,
            sleep_fn=fake_sleep,
            uniform_fn=lambda _a, _b: next(jitters, 0.5),
        )
        acquired: list[float] = []
        for _ in range(6):
            self.assertTrue(limiter.wait_for_slot())
            acquired.append(now[0])

        # Every consecutive gap must be >= 1.0s and <= 4.0s
        gaps = [acquired[i] - acquired[i - 1] for i in range(1, len(acquired))]
        self.assertTrue(all(1.0 <= gap <= 4.05 for gap in gaps), gaps)
        # In any 3-second sliding window, at most 3 items may be processed
        for start in acquired:
            in_window = [ts for ts in acquired if start <= ts < start + 3.0]
            self.assertLessEqual(len(in_window), 3, f"Window from {start}: {in_window}")

    def test_baseline_preserved_and_unfavorite_runs_immediately_on_discovery(self):
        unfavorited_ids: list[str] = []
        v_older = FavoriteVideo("7499999999999999990", "https://www.douyin.com/video/7499999999999999990", "更早视频")
        v_base = FavoriteVideo("7499999999999999999", "https://www.douyin.com/video/7499999999999999999", "用户指定基点")
        v_new1 = FavoriteVideo("7488888888888888881", "https://www.douyin.com/video/7488888888888888881", "新收藏1")
        v_new2 = FavoriteVideo("7488888888888888882", "https://www.douyin.com/note/7488888888888888882", "新图文2", media_type="note", aweme_type=68)
        v_new3 = FavoriteVideo("7488888888888888883", "https://www.douyin.com/video/7488888888888888883", "基点被删后新收藏")
        current_videos: list[FavoriteVideo] = [v_new1, v_base, v_older]

        class _TrackingBrowser(_FakeBrowser):
            def unfavorite_videos(
                self,
                targets,
                *,
                rate_limiter=None,
                stop_event=None,
                on_item_start=None,
                on_item_result=None,
            ):
                for entry in targets:
                    if on_item_start:
                        on_item_start(entry["aweme_id"])
                    unfavorited_ids.append(entry["aweme_id"])
                    if on_item_result:
                        on_item_result(entry["aweme_id"], True, "")
                return {"logged_in": True, "succeeded": len(targets), "failed": 0, "risk_aborted": False, "message": "ok"}

        fast_limiter = lambda: UnfavoriteRateLimiter(min_delay=0.0, max_jitter=0.0, sleep_fn=lambda _s: None)

        with tempfile.TemporaryDirectory() as tmp:
            plugin = DouyinFavoritesPlugin(
                plugin_dir=Path(tmp) / "plugin",
                browser_factory=lambda prof, *, headless=True: _TrackingBrowser(
                    prof, headless=headless, videos=current_videos
                ),
                rate_limiter_factory=fast_limiter,
            )
            try:
                plugin.store.update_state({"logged_in": True, "auto_unfavorite": False})
                plugin.select_folder("__all__", "全部收藏")
                plugin.set_baseline(
                    v_base.aweme_id,
                    title=v_base.title,
                    snapshot_ids=[v_base.aweme_id, v_older.aweme_id],
                )

                # 1. With auto_unfavorite OFF: scanning saves v_new1, preserves baseline v_base,
                #    and immediately queues v_new1 (never baseline) for manual one-click unfavorite.
                res1 = plugin.check_now()
                self.assertTrue(res1["ok"])
                self.assertEqual(res1["new_count"], 1)
                st = plugin.get_state()
                self.assertEqual(st["baseline_aweme_id"], v_base.aweme_id)
                self.assertEqual(st["baseline_title"], v_base.title)
                self.assertEqual([item["aweme_id"] for item in st["queue"]], [v_new1.aweme_id])
                self.assertEqual([item["aweme_id"] for item in st["unfavorite_queue"]], [v_new1.aweme_id])
                self.assertEqual(unfavorited_ids, [])

                # Manual one-click unfavorite executes while share link remains in queue for parsing.
                man = plugin.start_unfavorite()
                self.assertTrue(man["ok"])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and (plugin.get_state()["unfavoriting"] or plugin.get_state()["unfavorite_count"] > 0):
                    time.sleep(0.05)
                self.assertEqual(unfavorited_ids, [v_new1.aweme_id])
                self.assertEqual(plugin.get_state()["unfavorite_count"], 0)
                self.assertEqual(plugin.get_state()["pending_count"], 1)

                # 2. Auto-unfavorite is disabled even if update_config(auto_unfavorite=True) is called:
                #    discovering v_new2 saves it locally, queues it for manual unfavorite without auto-running,
                #    and preserves baseline = v_base.
                plugin.update_config(auto_unfavorite=True)
                current_videos[:] = [v_new2, v_base, v_older]
                res2 = plugin.check_now()
                self.assertTrue(res2["ok"])
                self.assertEqual(res2["new_count"], 1)
                st2 = plugin.get_state()
                self.assertFalse(st2["auto_unfavorite"])
                self.assertNotIn(v_new2.aweme_id, unfavorited_ids)
                self.assertNotIn(v_base.aweme_id, unfavorited_ids)
                self.assertEqual(st2["baseline_aweme_id"], v_base.aweme_id)
                self.assertEqual(st2["baseline_title"], v_base.title)
                self.assertEqual([item["aweme_id"] for item in st2["unfavorite_queue"]], [v_new2.aweme_id])
                self.assertEqual(st2["pending_count"], 2)

                # Handover deletes from favorite_queue and triggers real unfavorite on Douyin.
                plugin.delete_queue_items([v_new2.aweme_id])
                handover_unfav = plugin.start_unfavorite([v_new2.aweme_id])
                self.assertTrue(handover_unfav["ok"])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and (plugin.get_state()["unfavoriting"] or plugin.get_state()["unfavorite_count"] > 0):
                    time.sleep(0.05)
                st2_after = plugin.get_state()
                self.assertIn(v_new2.aweme_id, unfavorited_ids)
                self.assertEqual(st2_after["unfavorite_count"], 0)
                self.assertEqual([item["aweme_id"] for item in st2_after["queue"]], [v_new1.aweme_id])

                # Backfill check: if v_new1 is still favorited above baseline on Douyin
                # even though it is already in seen_aweme_ids, scanning re-queues it into
                # unfavorite_queue without duplicating it into favorite_queue.
                current_videos[:] = [v_new1, v_base, v_older]
                res_backfill = plugin.check_now()
                self.assertTrue(res_backfill["ok"])
                self.assertEqual(res_backfill["new_count"], 0)
                self.assertEqual([item["aweme_id"] for item in plugin.get_state()["unfavorite_queue"]], [v_new1.aweme_id])

                # Explicit ignore prevents future scans from re-queuing v_new1.
                plugin.delete_unfavorite_items([v_new1.aweme_id])
                res_ignored = plugin.check_now()
                self.assertTrue(res_ignored["ok"])
                self.assertEqual(plugin.get_state()["unfavorite_count"], 0)

                # 3. If user manually deletes v_base from Douyin, scan stops at surviving watermark v_older
                #    and promotes baseline to v_older instead of dumping older favorites.
                current_videos[:] = [v_new3, v_older]
                res3 = plugin.check_now()
                self.assertTrue(res3["ok"])
                self.assertEqual(res3["new_count"], 1)
                st3 = plugin.get_state()
                self.assertEqual(st3["baseline_aweme_id"], v_older.aweme_id)
                self.assertEqual(st3["baseline_title"], v_older.title)
                self.assertNotIn(v_older.aweme_id, unfavorited_ids)
                self.assertEqual([item["aweme_id"] for item in st3["unfavorite_queue"]], [v_new3.aweme_id])
            finally:
                plugin.shutdown()

    def test_unfavorite_js_prefers_douyin_axios_instance_with_xhr_fallback(self):
        script = DouyinSilentBrowser._unfavorite_xhr_js("7488888888888888881", 68)
        self.assertIn("window.axiosInstance", script)
        self.assertIn("/aweme/v1/web/aweme/collect/", script)
        self.assertIn("&action=0&aweme_type=", script)
        self.assertIn("XMLHttpRequest", script)
        self.assertIn("x-whale-throughput-abort-data", script)
        self.assertIn("x-tt-verify-passport-decision", script)

    def test_frontend_includes_plugin_ui_and_csp_safe_script(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "index.html").read_text(encoding="utf-8")
        plugin_js = (root / "assets" / "plugin.js").read_text(encoding="utf-8")
        css = (root / "assets" / "app.css").read_text(encoding="utf-8")
        self.assertIn('id="plugin-button"', html)
        self.assertNotIn('id="composer-plugin-entry"', html)
        self.assertIn('class="plugin-button-label"', html)
        self.assertIn('class="plugin-baseline-name"', html)
        self.assertIn('id="plugin-popover"', html)
        self.assertIn('id="plugin-enabled-toggle"', html)
        self.assertIn('<input id="plugin-auto-preparse-toggle" type="checkbox">', html)
        self.assertNotIn('id="plugin-auto-unfavorite-toggle"', html)
        self.assertIn('id="plugin-unfavorite-now-btn"', html)
        self.assertIn('id="plugin-unfavorite-section"', html)
        # Section 5 and its manual one-click button must NOT be hidden by default.
        self.assertIn('<section class="plugin-section plugin-unfavorite-section" id="plugin-unfavorite-section">', html)
        self.assertNotIn('id="plugin-unfavorite-now-btn" type="button" hidden', html)
        self.assertIn('section.hidden = false;', plugin_js)
        self.assertIn('src="assets/plugin.js"', html)
        self.assertNotIn("onload=", plugin_js)
        self.assertNotIn("onerror=", plugin_js)
        self.assertIn("plugin_consume_preparsed", plugin_js)
        self.assertIn("plugin_start_unfavorite", plugin_js)
        self.assertIn("isParseBusy", plugin_js)
        self.assertIn("pendingItems.slice(0, maxBatch)", plugin_js)
        self.assertIn("!preparseEnabled", plugin_js)
        self.assertIn("baselinePickerOpen", plugin_js)
        self.assertNotIn("(${st.baseline_aweme_id})", plugin_js)
        self.assertIn("-webkit-line-clamp:2", css)
        self.assertIn(".plugin-popover", css)

    def test_invalid_login_placeholder_nickname_is_filtered_and_expired_session_clears_state(self):
        from plugins.douyin_favorites import FavoritesPluginStore, _clean_account_nickname

        self.assertEqual(_clean_account_nickname("未登录"), "")
        self.assertEqual(_clean_account_nickname("扫码登录"), "")
        self.assertEqual(_clean_account_nickname("抖音用户"), "")
        self.assertEqual(_clean_account_nickname("素材采集小号"), "素材采集小号")

        with tempfile.TemporaryDirectory() as tmp:
            store = FavoritesPluginStore(tmp)
            # Simulate a previously corrupted state.json with account_name="未登录"
            store.update_state({"logged_in": True, "account_name": "未登录", "folders_cache": [{"collects_id": "__all__", "name": "全部收藏"}]})
            loaded = store.load_state()
            self.assertEqual(loaded["account_name"], "")

            plugin = DouyinFavoritesPlugin(
                plugin_dir=tmp,
                browser_factory=lambda prof, *, headless=True: _FakeBrowser(
                    prof, headless=headless, logged_in=False, account_name="", folders=[], videos=[]
                ),
            )
            try:
                res = plugin.refresh_folders()
                self.assertFalse(res["ok"])
                self.assertFalse(res["state"]["logged_in"])
                self.assertEqual(res["state"]["account_name"], "")
                self.assertEqual(res["state"]["folders"], [])
            finally:
                plugin.shutdown()

    def test_verify_server_session_uses_profile_self_not_passport_account_info(self):
        from unittest.mock import MagicMock

        client = MagicMock()
        client.call.return_value = {
            "result": {"value": json.dumps({"state": "logged_in", "nickname": "阿龙 not alone"})}
        }
        state, nick = DouyinSilentBrowser.verify_server_session(client)
        self.assertEqual(state, "logged_in")
        self.assertEqual(nick, "阿龙 not alone")
        expr = client.call.call_args.args[1]["expression"]
        self.assertIn("/aweme/v1/web/user/profile/self/", expr)
        self.assertNotIn("/passport/web/account/info/", expr)

    def test_login_session_exits_when_macos_browser_has_no_open_pages_left(self):
        from unittest.mock import MagicMock, patch

        class _ClosingWindowBrowser(_FakeBrowser):
            def __init__(self, profile_dir, *, headless=True):
                super().__init__(profile_dir, headless=headless, logged_in=False)
                self.connect_calls = 0

            def is_running(self):
                # On macOS, closing the last Edge window leaves the process running.
                return True

            def connect_existing_page(self):
                self.connect_calls += 1
                if self.connect_calls == 1:
                    return MagicMock()
                raise RuntimeError("未找到可用的浏览器页面标签。")

            def has_douyin_auth_cookies(self, client):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            plugin = DouyinFavoritesPlugin(
                plugin_dir=tmp,
                browser_factory=lambda prof, *, headless=True: _ClosingWindowBrowser(prof, headless=headless),
            )
            try:
                with patch("plugins.douyin_favorites.LOGIN_POLL_INTERVAL_SECONDS", 0.01):
                    plugin._run_login_session(clear_existing=False)
                self.assertFalse(plugin._login_in_progress)
            finally:
                plugin.shutdown()

    def test_close_waits_for_graceful_process_exit_before_terminating(self):
        from unittest.mock import MagicMock, patch

        with tempfile.TemporaryDirectory() as tmp:
            browser = DouyinSilentBrowser(Path(tmp) / "profile", headless=False)
            fake_proc = MagicMock()
            exited = {"done": False}

            def _poll():
                return 0 if exited["done"] else None

            def _wait(timeout=None):
                exited["done"] = True
                return 0

            fake_proc.poll.side_effect = _poll
            fake_proc.wait.side_effect = _wait
            browser.process = fake_proc

            fake_cdp = MagicMock()
            with (
                patch.object(browser, "_cdp_browser_ws", side_effect=["ws://127.0.0.1:9999/devtools/browser/1", ""]),
                patch("plugins.douyin_favorites._CDP", return_value=fake_cdp),
                patch("plugins.douyin_favorites.websocket", object()),
                patch("plugins.douyin_favorites.terminate_process_tree") as mock_kill,
            ):
                browser.close()

            fake_cdp.call.assert_called_once_with("Browser.close", timeout=3)
            fake_proc.wait.assert_called_once_with(timeout=12)
            mock_kill.assert_not_called()

    def test_close_waits_for_windows_detached_relaunch_cdp_shutdown(self):
        from unittest.mock import MagicMock, patch

        with tempfile.TemporaryDirectory() as tmp:
            browser = DouyinSilentBrowser(Path(tmp) / "profile", headless=False)
            # Simulate Windows Edge compat stub having already exited with 0 while
            # the relaunched detached browser PID still owns the CDP endpoint.
            stub_proc = MagicMock()
            stub_proc.poll.return_value = 0
            browser.process = stub_proc

            fake_cdp = MagicMock()
            with (
                patch.object(
                    browser,
                    "_cdp_browser_ws",
                    side_effect=[
                        "ws://127.0.0.1:9999/devtools/browser/1",  # initial connect
                        "ws://127.0.0.1:9999/devtools/browser/1",  # still flushing
                        "",  # CDP closed cleanly
                        "",  # final orphan check
                    ],
                ),
                patch("plugins.douyin_favorites._CDP", return_value=fake_cdp),
                patch("plugins.douyin_favorites.websocket", object()),
                patch("plugins.douyin_favorites.time.sleep", lambda _s: None),
                patch.object(browser, "_terminate_orphaned_profile_browsers") as mock_orphan,
            ):
                browser.close()

            fake_cdp.call.assert_called_once_with("Browser.close", timeout=3)
            mock_orphan.assert_not_called()

    def test_connect_existing_page_prefers_douyin_favorites_tab(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            browser = DouyinSilentBrowser(Path(tmp) / "profile", headless=False)
            targets = [
                {"id": "t1", "type": "page", "url": "edge://newtab/", "webSocketDebuggerUrl": "ws://127.0.0.1/t1"},
                {"id": "t2", "type": "page", "url": "https://www.douyin.com/", "webSocketDebuggerUrl": "ws://127.0.0.1/t2"},
                {
                    "id": "t3",
                    "type": "page",
                    "url": "https://www.douyin.com/user/self?showTab=favorite_collection",
                    "webSocketDebuggerUrl": "ws://127.0.0.1/t3",
                },
            ]
            with (
                patch.object(browser, "_request_json", return_value=targets),
                patch("plugins.douyin_favorites._CDP", side_effect=lambda url: url),
            ):
                chosen = browser.connect_existing_page()
            self.assertEqual(chosen, "ws://127.0.0.1/t3")
            self.assertEqual(browser._page_target_id, "t3")

    def test_sanitize_crash_exit_type_resets_crashed_preferences(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "profile"
            prefs = prof / "Default" / "Preferences"
            prefs.parent.mkdir(parents=True, exist_ok=True)
            prefs.write_text(
                json.dumps({"profile": {"exit_type": "Crashed", "exited_cleanly": False}}),
                encoding="utf-8",
            )
            browser = DouyinSilentBrowser(prof, headless=False)
            browser._sanitize_crash_exit_type()
            updated = json.loads(prefs.read_text(encoding="utf-8"))
            self.assertEqual(updated["profile"]["exit_type"], "Normal")
            self.assertTrue(updated["profile"]["exited_cleanly"])

    def test_login_session_does_not_wipe_mid_login_cookies_and_accepts_confirmed_server_login(self):
        from unittest.mock import MagicMock, patch

        cdp_calls: list[str] = []

        class _MidLoginBrowser(_FakeBrowser):
            def __init__(self, profile_dir, *, headless=True):
                super().__init__(profile_dir, headless=headless, logged_in=True, account_name="测试用户")
                self.poll_step = 0

            def is_running(self):
                return True

            def connect_existing_page(self):
                self.poll_step += 1
                client = MagicMock()
                client.call.side_effect = lambda method, *a, **kw: cdp_calls.append(method) or {}
                return client

            def has_douyin_auth_cookies(self, client):
                # Poll 1: clean login page without cookies.
                # Poll 2+: user just scanned QR, cookies appeared.
                return self.poll_step >= 2

            def verify_server_session(self, client):
                # Poll 2: transient logged_out while handshake settles (must NOT wipe cookies!)
                # Poll 3 & 4: authoritative logged_in even while stale DOM still says 未登录.
                if self.poll_step == 2:
                    return "logged_out", ""
                return "logged_in", "测试用户"

            def _eval_json(self, client, expression, timeout=8, *, await_promise=False):
                return json.dumps({"hasLoginModal": True, "h1": "未登录"})

        with tempfile.TemporaryDirectory() as tmp:
            plugin = DouyinFavoritesPlugin(
                plugin_dir=tmp,
                browser_factory=lambda prof, *, headless=True: _MidLoginBrowser(prof, headless=headless),
            )
            try:
                with (
                    patch("plugins.douyin_favorites.LOGIN_POLL_INTERVAL_SECONDS", 0.01),
                    patch("plugins.douyin_favorites.LOGIN_POST_SUCCESS_HOLD_SECONDS", 0),
                    patch("plugins.douyin_favorites.time.sleep", lambda _s: None),
                ):
                    plugin._run_login_session(clear_existing=False)
                self.assertNotIn("Network.clearBrowserCookies", cdp_calls)
                st = plugin.get_state()
                self.assertTrue(st["logged_in"])
                self.assertEqual(st["account_name"], "测试用户")
            finally:
                plugin.shutdown()

    def test_login_session_holds_window_for_save_login_switch_until_user_finishes(self):
        from unittest.mock import MagicMock, patch

        banner_scripts: list[str] = []

        class _HoldLoginBrowser(_FakeBrowser):
            def __init__(self, profile_dir, *, headless=True):
                super().__init__(profile_dir, headless=headless, logged_in=True, account_name="保持登录测试")
                self.hold_evals = 0

            def is_running(self):
                return True

            def connect_existing_page(self):
                return MagicMock()

            def has_douyin_auth_cookies(self, client):
                return True

            def verify_server_session(self, client):
                return "logged_in", "保持登录测试"

            def _eval_json(self, client, expression, timeout=8, *, await_promise=False):
                if "__svp_login_hold_banner" in expression:
                    banner_scripts.append(expression)
                    self.hold_evals += 1
                    # Simulate user clicking "立即完成并关闭" on the 2nd banner poll.
                    return self.hold_evals >= 2
                return json.dumps({"hasLoginModal": False, "h1": "保持登录测试"})

        with tempfile.TemporaryDirectory() as tmp:
            plugin = DouyinFavoritesPlugin(
                plugin_dir=tmp,
                browser_factory=lambda prof, *, headless=True: _HoldLoginBrowser(prof, headless=headless),
            )
            try:
                with (
                    patch("plugins.douyin_favorites.LOGIN_POLL_INTERVAL_SECONDS", 0.02),
                    patch("plugins.douyin_favorites.LOGIN_POST_SUCCESS_HOLD_SECONDS", 5.0),
                ):
                    plugin._run_login_session(clear_existing=False)
                self.assertGreaterEqual(len(banner_scripts), 2)
                self.assertIn("保存登录信息", banner_scripts[0])
                st = plugin.get_state()
                self.assertTrue(st["logged_in"])
                self.assertFalse(st["login_in_progress"])
                self.assertFalse(st["login_detected"])
                self.assertEqual(st["account_name"], "保持登录测试")
            finally:
                plugin.shutdown()

    def test_login_session_hold_auto_closes_when_countdown_expires(self):
        from unittest.mock import MagicMock, patch

        banner_count = {"n": 0}

        class _CountdownBrowser(_FakeBrowser):
            def __init__(self, profile_dir, *, headless=True):
                super().__init__(profile_dir, headless=headless, logged_in=True, account_name="倒计时测试")

            def is_running(self):
                return True

            def connect_existing_page(self):
                return MagicMock()

            def has_douyin_auth_cookies(self, client):
                return True

            def verify_server_session(self, client):
                return "logged_in", "倒计时测试"

            def _eval_json(self, client, expression, timeout=8, *, await_promise=False):
                if "__svp_login_hold_banner" in expression:
                    banner_count["n"] += 1
                    return False
                return json.dumps({"hasLoginModal": False, "h1": "倒计时测试"})

        with tempfile.TemporaryDirectory() as tmp:
            plugin = DouyinFavoritesPlugin(
                plugin_dir=tmp,
                browser_factory=lambda prof, *, headless=True: _CountdownBrowser(prof, headless=headless),
            )
            try:
                with (
                    patch("plugins.douyin_favorites.LOGIN_POLL_INTERVAL_SECONDS", 0.02),
                    patch("plugins.douyin_favorites.LOGIN_POST_SUCCESS_HOLD_SECONDS", 0.08),
                ):
                    plugin._run_login_session(clear_existing=False)
                self.assertGreaterEqual(banner_count["n"], 1)
                st = plugin.get_state()
                self.assertTrue(st["logged_in"])
                self.assertEqual(st["account_name"], "倒计时测试")
            finally:
                plugin.shutdown()

    def test_anchor_miss_circuit_breaker_prevents_historical_favorites_enqueue(self):
        v_base = FavoriteVideo("7499999999999999999", "https://www.douyin.com/video/7499999999999999999", "原基点")
        v_old1 = FavoriteVideo("7411111111111111111", "https://www.douyin.com/video/7411111111111111111", "历史旧视频1")
        v_old2 = FavoriteVideo("7411111111111111112", "https://www.douyin.com/video/7411111111111111112", "历史旧视频2")

        # Direct helper check: baseline/watermark configured but absent -> empty additions.
        additions, anchor_hit, _wm = compute_incremental_additions([v_old1, v_old2], v_base.aweme_id, [v_base.aweme_id], set())
        self.assertFalse(anchor_hit)
        self.assertEqual(additions, [])

        with tempfile.TemporaryDirectory() as tmp:
            plugin = DouyinFavoritesPlugin(
                plugin_dir=Path(tmp) / "plugin",
                browser_factory=lambda prof, *, headless=True: _FakeBrowser(
                    prof, headless=headless, videos=[v_old1, v_old2]
                ),
            )
            try:
                plugin.store.update_state({"logged_in": True})
                plugin.select_folder("__all__", "全部收藏")
                plugin.set_baseline(v_base.aweme_id, title=v_base.title, snapshot_ids=[v_base.aweme_id])
                res = plugin.check_now()
                self.assertTrue(res["ok"])
                self.assertTrue(res.get("anchor_missed"))
                self.assertEqual(res["new_count"], 0)
                st = plugin.get_state()
                self.assertEqual(st["pending_count"], 0)
                self.assertEqual(st["unfavorite_count"], 0)
                self.assertIn("基点", st["last_error"])
            finally:
                plugin.shutdown()

    def test_logout_clears_scan_records_unfavorite_queue_and_baseline(self):
        v1 = FavoriteVideo("7488888888888888881", "https://www.douyin.com/video/7488888888888888881", "待处理1")
        with tempfile.TemporaryDirectory() as tmp:
            plugin = DouyinFavoritesPlugin(
                plugin_dir=Path(tmp) / "plugin",
                browser_factory=lambda prof, *, headless=True: _FakeBrowser(prof, headless=headless),
            )
            try:
                plugin.store.update_state({"logged_in": True, "account_name": "账号A"})
                plugin.select_folder("9988", "收藏夹A")
                plugin.set_baseline("7499999999999999999", title="基点A")
                added = plugin.store.add_discovered_videos([v1], folder_id="9988", folder_name="收藏夹A")
                plugin.store.add_unfavorite_candidates(added, baseline_aweme_id="7499999999999999999")
                self.assertEqual(plugin.get_state()["pending_count"], 1)
                self.assertEqual(plugin.get_state()["unfavorite_count"], 1)

                st_after = plugin.logout()
                self.assertFalse(st_after["logged_in"])
                self.assertEqual(st_after["account_name"], "")
                self.assertEqual(st_after["selected_folder_id"], "")
                self.assertEqual(st_after["baseline_aweme_id"], "")
                self.assertEqual(st_after["pending_count"], 0)
                self.assertEqual(st_after["unfavorite_count"], 0)
                self.assertFalse(plugin.store.links_file_path.exists())
                raw_state = plugin.store.load_state()
                self.assertEqual(raw_state["seen_aweme_ids"], [])
                self.assertEqual(raw_state["watermark_ids"], [])
                self.assertEqual(raw_state["ignored_unfavorite_ids"], [])
            finally:
                plugin.shutdown()

    def test_mark_links_parsed_triggers_unfavorite_only_for_succeeded_links(self):
        unfavorited_ids: list[str] = []
        v1 = FavoriteVideo("7488888888888888881", "https://www.douyin.com/video/7488888888888888881", "成功项")
        v2 = FavoriteVideo("7488888888888888882", "https://www.douyin.com/video/7488888888888888882", "失败项")

        class _UnfavBrowser(_FakeBrowser):
            def unfavorite_videos(self, targets, *, rate_limiter=None, stop_event=None, on_item_start=None, on_item_result=None):
                for entry in targets:
                    unfavorited_ids.append(entry["aweme_id"])
                    if on_item_result:
                        on_item_result(entry["aweme_id"], True, "")
                return {"logged_in": True, "succeeded": len(targets), "failed": 0, "risk_aborted": False, "message": "ok"}

        with tempfile.TemporaryDirectory() as tmp:
            plugin = DouyinFavoritesPlugin(
                plugin_dir=Path(tmp) / "plugin",
                browser_factory=lambda prof, *, headless=True: _UnfavBrowser(prof, headless=headless),
                rate_limiter_factory=lambda: UnfavoriteRateLimiter(min_delay=0.0, max_jitter=0.0, sleep_fn=lambda _s: None),
            )
            try:
                plugin.store.update_state({"logged_in": True})
                added = plugin.store.add_discovered_videos([v1, v2], folder_id="__all__", folder_name="全部收藏")
                plugin.store.add_unfavorite_candidates(added, baseline_aweme_id="")
                # Only v1 succeeded parsing; v2 failed and must stay in both queues.
                removed = plugin.mark_links_parsed([v1.share_url])
                self.assertEqual(removed, 1)
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline and (plugin.get_state()["unfavoriting"] or not unfavorited_ids):
                    time.sleep(0.05)
                self.assertEqual(unfavorited_ids, [v1.aweme_id])
                st = plugin.get_state()
                self.assertEqual([item["aweme_id"] for item in st["queue"]], [v2.aweme_id])
                self.assertEqual([item["aweme_id"] for item in st["unfavorite_queue"]], [v2.aweme_id])
                # Summary-only state omits queue arrays while reporting accurate counts.
                light = plugin.get_state(include_queues=False)
                self.assertFalse(light["queues_included"])
                self.assertEqual(light["queue"], [])
                self.assertEqual(light["pending_count"], 1)
                self.assertEqual(light["unfavorite_count"], 1)
            finally:
                plugin.shutdown()


if __name__ == "__main__":
    unittest.main()
