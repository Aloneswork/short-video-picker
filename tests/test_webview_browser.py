"""Unit & live tests for system-native WebView browser sessions (WKWebView / WebView2)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from platform_support import IS_MACOS
from webview_browser import (
    NativeWebViewClient,
    NativeWebViewSession,
    _store_uuid_for_profile,
    build_network_capture_script,
    is_allowed_navigation_url,
    is_native_webview_available,
)


class _FakeWebViewBackend:
    def __init__(self) -> None:
        self.running = False
        self.navigated: list[str] = []
        self.scripts: list[str] = []
        self.media_blocked = False
        self.cookies: list[dict] = [{"name": "sessionid", "value": "1234567890", "domain": ".douyin.com"}]
        self.eval_responses: dict[str, object] = {}

    def start(self, initial_url: str = "about:blank") -> None:
        self.running = True
        self.navigated.append(initial_url)

    def is_running(self) -> bool:
        return self.running

    def set_media_blocked(self, enabled: bool) -> None:
        self.media_blocked = enabled

    def add_init_script(self, source: str) -> None:
        self.scripts.append(source)

    def navigate(self, url: str, *, timeout: float = 20.0) -> None:
        self.navigated.append(url)

    def reload(self, *, ignore_cache: bool = True, timeout: float = 20.0) -> None:
        self.navigated.append("RELOAD")

    def eval_js(self, expression: str, *, await_promise: bool = False, timeout: float = 12.0):
        if "__svpDrainCapturedApi" in expression:
            return json.dumps([{"url": "https://www.douyin.com/aweme/v1/web/collects/list/", "body": {"status_code": 0}}])
        return self.eval_responses.get(expression, "ok")

    def get_cookies(self, *, urls=None, timeout: float = 6.0):
        return list(self.cookies)

    def clear_cookies(self, *, timeout: float = 8.0) -> None:
        self.cookies.clear()

    def reset_page(self) -> None:
        self.navigated.append("about:blank")

    def wait(self, seconds: float) -> None:
        return

    def close(self) -> None:
        self.running = False


class NativeWebViewBrowserTests(unittest.TestCase):
    def test_store_uuid_is_deterministic_and_isolated_per_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "profile_a"
            p2 = Path(tmp) / "profile_b"
            self.assertEqual(_store_uuid_for_profile(p1), _store_uuid_for_profile(p1))
            self.assertNotEqual(_store_uuid_for_profile(p1), _store_uuid_for_profile(p2))

    def test_network_capture_script_embeds_target_endpoints(self):
        self.assertEqual(build_network_capture_script(()), "")
        script = build_network_capture_script(("/aweme/v1/web/collects/list/",))
        self.assertIn("__svpDrainCapturedApi", script)
        self.assertIn("/aweme/v1/web/collects/list/", script)
        self.assertIn("XMLHttpRequest", script)

    def test_cdp_compatible_client_delegates_to_native_session(self):
        backend = _FakeWebViewBackend()
        session = NativeWebViewSession(backend=backend)
        session.start("https://www.douyin.com/")
        client = session.open_client()

        client.call("Page.enable")
        client.call("Network.enable")
        client.call("Network.setBlockedURLs", {"urls": ["*.mp4*"]})
        client.call("Page.addScriptToEvaluateOnNewDocument", {"source": "window.__x = 1;"})
        client.call("Page.navigate", {"url": "https://www.douyin.com/note/123"})
        self.assertTrue(backend.media_blocked)
        self.assertIn("window.__x = 1;", backend.scripts)
        self.assertEqual(backend.navigated[-1], "https://www.douyin.com/note/123")

        res = client.call("Runtime.evaluate", {"expression": "1+1", "returnByValue": True})
        self.assertEqual(res["result"]["value"], "ok")

        cookies_res = client.call("Network.getCookies", {"urls": ["https://www.douyin.com/"]})
        self.assertEqual(len(cookies_res["cookies"]), 1)

        captured = client.drain_captured_api_responses()
        self.assertEqual(len(captured), 1)
        self.assertIn("/collects/list/", captured[0][0])

        client.call("Network.clearBrowserCookies")
        self.assertEqual(backend.cookies, [])

        client.close()
        self.assertTrue(session.is_running())
        session.close()
        self.assertFalse(session.is_running())

    def test_custom_url_scheme_probes_are_blocked_while_web_schemes_allowed(self):
        self.assertTrue(is_allowed_navigation_url("https://www.douyin.com/user/self"))
        self.assertTrue(is_allowed_navigation_url("http://127.0.0.1:8080/"))
        self.assertTrue(is_allowed_navigation_url("about:blank"))
        self.assertTrue(is_allowed_navigation_url("blob:https://www.douyin.com/abc"))
        self.assertTrue(is_allowed_navigation_url("data:text/html,ok"))
        self.assertFalse(is_allowed_navigation_url("bitbrowser://cc/"))
        self.assertFalse(is_allowed_navigation_url("snssdk1128://aweme/detail/123"))
        self.assertFalse(is_allowed_navigation_url("douyin://user/123"))

    def test_native_webview_availability_check_reports_platform_engine(self):
        ok, label = is_native_webview_available()
        self.assertIsInstance(ok, bool)
        self.assertTrue(bool(label))

    @unittest.skipUnless(IS_MACOS, "macOS live WKWebView test")
    def test_macos_wkwebview_runs_sync_and_async_js_and_closes_cleanly(self):
        session = NativeWebViewSession(
            headless=True,
            persistent=False,
            mute_and_block_media=True,
            init_scripts=("window.__svpLiveInit = 'ready';",),
        )
        try:
            session.start("about:blank")
            self.assertTrue(session.is_running())
            client = session.open_client()
            sync_val = client.call(
                "Runtime.evaluate",
                {"expression": "JSON.stringify({ sum: 2 + 3, init: window.__svpLiveInit || '' })"},
            )["result"]["value"]
            parsed = json.loads(sync_val)
            self.assertEqual(parsed["sum"], 5)

            async_val = client.call(
                "Runtime.evaluate",
                {
                    "expression": "(async () => { await new Promise(r => setTimeout(r, 20)); return 'async_ok'; })()",
                    "awaitPromise": True,
                },
            )["result"]["value"]
            self.assertEqual(async_val, "async_ok")

            # Navigating to a custom anti-detect probe scheme must be silently
            # blocked by WKNavigationDelegate without crashing or launching Finder.
            client.call("Page.navigate", {"url": "bitbrowser://cc/"})
            session.wait(0.25)
            self.assertTrue(session.is_running())
        finally:
            session.close()
        self.assertFalse(session.is_running())


if __name__ == "__main__":
    unittest.main()
