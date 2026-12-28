"""System-native WebView browser session (macOS WKWebView / Windows WebView2).

Replaces external Microsoft Edge process launches for both public work-page
parsing and the optional Douyin favorites monitor:

- **macOS**: uses system ``WebKit.WKWebView`` + ``AppKit.NSWindow``.
  - Ephemeral parsing sessions use ``WKWebsiteDataStore.nonPersistentDataStore()``.
  - Persistent plugin sessions use an isolated ``WKWebsiteDataStore`` keyed by
    deterministic UUID (macOS 14+, falling back to ``defaultDataStore()`` on
    macOS 12–13) — never touching Safari or external browser bundles under
    ``/Applications/``, eliminating macOS App Management TCC prompts.
- **Windows**: uses system ``Microsoft.Web.WebView2.WinForms.WebView2`` hosted
  on an isolated STA WinForms thread (reusing the WebView2 interop DLLs already
  shipped by ``pywebview`` and Windows 10/11's system WebView2 Runtime).
  - Ephemeral parsing sessions use an ``IsInPrivateModeEnabled`` temp folder.
  - Persistent plugin sessions use an isolated ``UserDataFolder`` under the
    plugin data directory — never launching the user's desktop Edge browser.

Exposes a minimal CDP-compatible ``call(method, params, timeout)`` client so
callers can share the exact same page-navigation, async JS evaluation, cookie
inspection, and passive XHR/fetch capture workflows on both platforms.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlparse
import uuid

from app_logging import configure_logging
from platform_support import APP_NAME, IS_MACOS, IS_WINDOWS

LOGGER = configure_logging("webview_browser")

MACOS_SAFARI_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)
WINDOWS_WEBVIEW2_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0"
)

_HOST_WINDOW: Any = None
_MACOS_LOGIN_WIN_DELEGATE_CLS: Any = None
_MACOS_NAV_DELEGATE_CLS: Any = None
ALLOWED_NAVIGATION_SCHEMES = frozenset({"http", "https", "about", "blob", "data"})


def is_allowed_navigation_url(url: str) -> bool:
    """Allow standard web schemes and silently block custom-scheme probes (e.g. bitbrowser://)."""
    cleaned = str(url or "").strip()
    if not cleaned:
        return True
    scheme = (urlparse(cleaned).scheme or "").lower()
    if not scheme:
        return True
    return scheme in ALLOWED_NAVIGATION_SCHEMES


def register_host_window(window: Any) -> None:
    """Register the main desktop pywebview window once the UI loop is live."""
    global _HOST_WINDOW
    _HOST_WINDOW = window


def is_native_webview_available() -> tuple[bool, str]:
    """Return ``(available, label)`` for diagnostics and runtime checks."""
    if IS_MACOS:
        try:
            import AppKit  # noqa: F401
            import Foundation  # noqa: F401
            import WebKit  # noqa: F401

            return True, "macOS 系统内置 WKWebView"
        except Exception as exc:
            return False, f"macOS WKWebView 不可用：{exc}"
    if IS_WINDOWS:
        try:
            import clr  # noqa: F401
            from webview.util import interop_dll_path

            core_dll = interop_dll_path("Microsoft.Web.WebView2.Core.dll")
            if core_dll and os.path.isfile(core_dll):
                return True, "Windows 系统内置 WebView2"
            return False, "缺少 WebView2 托管互操作组件"
        except Exception as exc:
            return False, f"Windows WebView2 不可用：{exc}"
    return False, "当前系统不支持内置 WebView"


def build_network_capture_script(url_substrings: tuple[str, ...]) -> str:
    """Build a passive document_start JS interceptor capturing JSON API payloads.

    Clones responses from ``window.fetch`` and reads ``XMLHttpRequest`` text
    only when the request URL matches one of ``url_substrings``. Does not alter
    request headers, credentials, or response objects consumed by the page.
    """
    if not url_substrings:
        return ""
    patterns_js = json.dumps(list(url_substrings), ensure_ascii=False)
    return f"""
    (() => {{
      if (window.__svpApiCaptureInstalled) return;
      window.__svpApiCaptureInstalled = true;
      const PATTERNS = {patterns_js};
      const queue = [];
      const MAX_QUEUE = 120;
      const matches = (url) => {{
        const s = String(url || '');
        if (!s) return false;
        for (let i = 0; i < PATTERNS.length; i += 1) {{
          if (s.includes(PATTERNS[i])) return true;
        }}
        return false;
      }};
      const pushBody = (url, text) => {{
        try {{
          if (!text || typeof text !== 'string') return;
          const parsed = JSON.parse(text);
          if (!parsed || typeof parsed !== 'object') return;
          queue.push({{ url: String(url || ''), body: parsed }});
          if (queue.length > MAX_QUEUE) queue.splice(0, queue.length - MAX_QUEUE);
        }} catch {{}}
      }};
      window.__svpDrainCapturedApi = () => {{
        if (!queue.length) return '[]';
        const batch = queue.splice(0, queue.length);
        try {{ return JSON.stringify(batch); }} catch {{ return '[]'; }}
      }};

      if (typeof window.fetch === 'function') {{
        const origFetch = window.fetch;
        window.fetch = function(input, init) {{
          let reqUrl = '';
          try {{
            reqUrl = typeof input === 'string' ? input : (input && input.url ? input.url : String(input || ''));
          }} catch {{}}
          const promise = origFetch.apply(this, arguments);
          if (matches(reqUrl) && promise && typeof promise.then === 'function') {{
            promise.then((resp) => {{
              try {{
                if (resp && typeof resp.clone === 'function') {{
                  resp.clone().text().then((txt) => pushBody(resp.url || reqUrl, txt)).catch(() => {{}});
                }}
              }} catch {{}}
            }}).catch(() => {{}});
          }}
          return promise;
        }};
      }}

      if (typeof XMLHttpRequest === 'function' && XMLHttpRequest.prototype) {{
        const origOpen = XMLHttpRequest.prototype.open;
        const origSend = XMLHttpRequest.prototype.send;
        XMLHttpRequest.prototype.open = function(method, url) {{
          try {{ this.__svpUrl = String(url || ''); }} catch {{}}
          return origOpen.apply(this, arguments);
        }};
        XMLHttpRequest.prototype.send = function() {{
          try {{
            const reqUrl = String(this.__svpUrl || '');
            if (matches(reqUrl)) {{
              this.addEventListener('load', () => {{
                try {{
                  if (this.responseType === '' || this.responseType === 'text') {{
                    pushBody(this.responseURL || reqUrl, this.responseText);
                  }}
                }} catch {{}}
              }});
            }}
          }} catch {{}}
          return origSend.apply(this, arguments);
        }};
      }}
    }})();
    """


def _store_uuid_for_profile(profile_dir: Path) -> str:
    """Return a deterministic RFC 4122 UUID string for one persistent profile dir."""
    resolved = str(Path(profile_dir).expanduser().resolve(strict=False))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"short_video_picker:wkdatastore:{resolved}"))


def _get_macos_window_delegate_class() -> Any:
    global _MACOS_LOGIN_WIN_DELEGATE_CLS
    if _MACOS_LOGIN_WIN_DELEGATE_CLS is not None:
        return _MACOS_LOGIN_WIN_DELEGATE_CLS

    import AppKit

    class _NativeWebViewWindowDelegate(AppKit.NSObject):
        def windowWillClose_(self, notification: Any) -> None:
            session = getattr(self, "_session", None)
            if session is not None:
                session._on_window_closed()

    _MACOS_LOGIN_WIN_DELEGATE_CLS = _NativeWebViewWindowDelegate
    return _MACOS_LOGIN_WIN_DELEGATE_CLS


def _get_macos_navigation_delegate_class() -> Any:
    """WKNavigationDelegate that blocks external custom-scheme probes (e.g. bitbrowser://)."""
    global _MACOS_NAV_DELEGATE_CLS
    if _MACOS_NAV_DELEGATE_CLS is not None:
        return _MACOS_NAV_DELEGATE_CLS

    import AppKit
    import WebKit
    import objc

    objc.registerMetaDataForSelector(
        b"NSObject",
        b"webView:decidePolicyForNavigationAction:decisionHandler:",
        {
            "arguments": {
                4: {
                    "callable": {
                        "retval": {"type": b"v"},
                        "arguments": {0: {"type": b"^v"}, 1: {"type": b"q"}},
                    }
                }
            }
        },
    )

    class _NativeWebViewNavigationDelegate(AppKit.NSObject):
        def webView_decidePolicyForNavigationAction_decisionHandler_(
            self, webview: Any, action: Any, decision_handler: Any
        ) -> None:
            try:
                req = action.request()
                ns_url = req.URL() if req is not None else None
                url_str = str(ns_url.absoluteString() or "") if ns_url is not None else ""
                if is_allowed_navigation_url(url_str):
                    decision_handler(getattr(WebKit, "WKNavigationActionPolicyAllow", 1))
                else:
                    LOGGER.debug("macos_webview_blocked_custom_scheme url=%s", url_str[:120])
                    decision_handler(getattr(WebKit, "WKNavigationActionPolicyCancel", 0))
            except Exception:
                try:
                    decision_handler(getattr(WebKit, "WKNavigationActionPolicyAllow", 1))
                except Exception:
                    pass

        def webView_createWebViewWithConfiguration_forNavigationAction_windowFeatures_(
            self, webview: Any, config: Any, action: Any, features: Any
        ) -> Any:
            try:
                req = action.request()
                ns_url = req.URL() if req is not None else None
                url_str = str(ns_url.absoluteString() or "") if ns_url is not None else ""
                if req is not None and is_allowed_navigation_url(url_str):
                    webview.loadRequest_(req)
            except Exception:
                pass
            return None

    _MACOS_NAV_DELEGATE_CLS = _NativeWebViewNavigationDelegate
    return _MACOS_NAV_DELEGATE_CLS


class NativeWebViewClient:
    """CDP-compatible client facade backed by a ``NativeWebViewSession``."""

    def __init__(self, session: NativeWebViewSession) -> None:
        self._session = session
        self.events: list[dict[str, Any]] = []

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 12.0,
    ) -> dict[str, Any]:
        params = params or {}
        if method in {"Page.enable", "Network.enable"}:
            return {}
        if method == "Network.setBlockedURLs":
            self._session.set_media_blocked(True)
            return {}
        if method == "Page.addScriptToEvaluateOnNewDocument":
            source = str(params.get("source") or "")
            if source:
                self._session.add_init_script(source)
            return {}
        if method == "Page.navigate":
            url = str(params.get("url") or "about:blank")
            self._session.navigate(url, timeout=timeout)
            return {}
        if method == "Page.reload":
            self._session.reload(ignore_cache=bool(params.get("ignoreCache", True)), timeout=timeout)
            return {}
        if method == "Runtime.evaluate":
            expression = str(params.get("expression") or "")
            await_promise = bool(params.get("awaitPromise", False))
            value = self._session.eval_js(expression, await_promise=await_promise, timeout=timeout)
            return {"result": {"value": value}}
        if method in {"Network.getCookies", "Network.getAllCookies"}:
            urls = params.get("urls") if method == "Network.getCookies" else None
            cookies = self._session.get_cookies(urls=urls, timeout=timeout)
            return {"cookies": cookies}
        if method == "Network.clearBrowserCookies":
            self._session.clear_cookies(timeout=timeout)
            return {}
        if method == "Browser.close":
            self._session.close()
            return {}
        raise RuntimeError(f"内置 WebView 不支持的协议指令：{method}")

    def drain_captured_api_responses(self, timeout: float = 5.0) -> list[tuple[str, dict[str, Any]]]:
        """Drain passively captured JSON API responses from the page hook."""
        try:
            raw = self._session.eval_js(
                "typeof window.__svpDrainCapturedApi === 'function' ? window.__svpDrainCapturedApi() : '[]'",
                await_promise=False,
                timeout=timeout,
            )
        except Exception:
            return []
        if not isinstance(raw, str) or not raw or raw == "[]":
            return []
        try:
            entries = json.loads(raw)
        except json.JSONDecodeError:
            return []
        output: list[tuple[str, dict[str, Any]]] = []
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("url") or "")
            body = entry.get("body")
            if url and isinstance(body, dict):
                output.append((url, body))
        return output

    def take_events(self) -> list[dict[str, Any]]:
        events, self.events = self.events, []
        return events

    def close(self) -> None:
        # Individual page client handles do not tear down the underlying session;
        # callers invoke session.close() when done with the browser lifecycle.
        return


class _MacOSWKWebViewBackend:
    """macOS AppKit/WebKit native WKWebView host (headless or visible window)."""

    def __init__(
        self,
        *,
        headless: bool,
        persistent: bool,
        profile_dir: Path | None,
        title: str,
        width: int,
        height: int,
        mute_and_block_media: bool,
        capture_url_substrings: tuple[str, ...],
        init_scripts: tuple[str, ...],
    ) -> None:
        self._headless = bool(headless)
        self._persistent = bool(persistent)
        self._profile_dir = Path(profile_dir) if profile_dir is not None else None
        self._title = title or APP_NAME
        self._width = int(width)
        self._height = int(height)
        self._mute_and_block_media = bool(mute_and_block_media)
        self._capture_url_substrings = tuple(capture_url_substrings)
        self._init_scripts = list(init_scripts)
        self._window: Any = None
        self._webview: Any = None
        self._config: Any = None
        self._data_store: Any = None
        self._win_delegate: Any = None
        self._nav_delegate: Any = None
        self._running = False
        self._closed = False
        self._added_scripts: set[str] = set()

    @staticmethod
    def _ensure_app_initialized() -> Any:
        import AppKit

        app = AppKit.NSApplication.sharedApplication()
        if AppKit.NSThread.isMainThread() and not app.isRunning():
            # Standalone subprocess (e.g. parser_assistant.py): stay invisible
            # with no Dock icon or menu bar, and finish AppKit bootstrap so
            # NSRunLoop can service WKWebView IPC callbacks directly.
            try:
                if app.activationPolicy() != AppKit.NSApplicationActivationPolicyRegular:
                    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyProhibited)
            except Exception:
                pass
            try:
                if not getattr(app, "_svp_finished_launching", False):
                    app.finishLaunching()
                    app._svp_finished_launching = True
            except Exception:
                pass
        return app

    @staticmethod
    def _pump_main_runloop(seconds: float = 0.03) -> None:
        import Foundation

        end = time.monotonic() + max(0.005, seconds)
        rl = Foundation.NSRunLoop.currentRunLoop()
        while time.monotonic() < end:
            rl.runMode_beforeDate_(
                Foundation.NSDefaultRunLoopMode,
                Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.015),
            )

    def _run_on_main_sync(self, fn: Any, timeout: float = 15.0) -> Any:
        import AppKit
        from PyObjCTools import AppHelper

        if AppKit.NSThread.isMainThread():
            return fn()
        done = threading.Event()
        box: dict[str, Any] = {"val": None, "err": None}

        def _exec() -> None:
            try:
                box["val"] = fn()
            except BaseException as exc:  # noqa: BLE001
                box["err"] = exc
            finally:
                done.set()

        AppHelper.callAfter(_exec)
        if not done.wait(timeout=timeout):
            raise TimeoutError("内置 WebView 主线程调度超时。")
        if box["err"] is not None:
            raise box["err"]
        return box["val"]

    def _run_async_on_main(self, start_fn: Any, timeout: float = 12.0) -> Any:
        """Execute an async AppKit/WebKit callback API and return its result."""
        import AppKit
        from PyObjCTools import AppHelper

        done = threading.Event()
        box: dict[str, Any] = {"val": None, "err": None}

        def _finish(val: Any = None, err: Any = None) -> None:
            box["val"] = val
            box["err"] = err
            done.set()

        def _kickoff() -> None:
            try:
                start_fn(_finish)
            except BaseException as exc:  # noqa: BLE001
                _finish(err=exc)

        if AppKit.NSThread.isMainThread():
            _kickoff()
            deadline = time.monotonic() + max(0.5, timeout)
            while not done.is_set() and time.monotonic() < deadline:
                self._pump_main_runloop(0.025)
        else:
            AppHelper.callAfter(_kickoff)
            done.wait(timeout=max(0.5, timeout))

        if not done.is_set():
            raise TimeoutError("内置 WebView 操作超时。")
        if box["err"] is not None:
            if isinstance(box["err"], BaseException):
                raise box["err"]
            raise RuntimeError(str(box["err"]))
        return box["val"]

    def _resolve_data_store(self, WebKit: Any, Foundation: Any) -> Any:
        if not self._persistent:
            return WebKit.WKWebsiteDataStore.nonPersistentDataStore()
        if self._profile_dir is not None and WebKit.WKWebsiteDataStore.respondsToSelector_(
            "dataStoreForIdentifier:"
        ):
            try:
                uid = Foundation.NSUUID.alloc().initWithUUIDString_(
                    _store_uuid_for_profile(self._profile_dir)
                )
                if uid is not None:
                    store = WebKit.WKWebsiteDataStore.dataStoreForIdentifier_(uid)
                    if store is not None:
                        return store
            except Exception:
                LOGGER.debug("macos_wkdatastore_identifier_fallback", exc_info=True)
        return WebKit.WKWebsiteDataStore.defaultDataStore()

    def _add_user_script_on_main(self, source: str) -> None:
        if not source or source in self._added_scripts or self._config is None:
            return
        import WebKit

        ucc = self._config.userContentController()
        script = WebKit.WKUserScript.alloc().initWithSource_injectionTime_forMainFrameOnly_(
            source,
            WebKit.WKUserScriptInjectionTimeAtDocumentStart,
            True,
        )
        ucc.addUserScript_(script)
        self._added_scripts.add(source)

    def _on_window_closed(self) -> None:
        self._closed = True
        self._running = False

    def start(self, initial_url: str = "about:blank") -> None:
        def _create() -> None:
            import AppKit
            import Foundation
            import WebKit

            app = self._ensure_app_initialized()
            cfg = WebKit.WKWebViewConfiguration.alloc().init()
            data_store = self._resolve_data_store(WebKit, Foundation)
            cfg.setWebsiteDataStore_(data_store)
            if hasattr(cfg, "setMediaTypesRequiringUserActionForPlayback_"):
                # Prevent background autoplay / unexpected sound in both silent
                # and login WebViews.
                cfg.setMediaTypesRequiringUserActionForPlayback_(
                    getattr(WebKit, "WKAudiovisualMediaTypeAll", 0xFFFFFFFF)
                )

            self._config = cfg
            self._data_store = data_store
            self._added_scripts.clear()

            capture_js = build_network_capture_script(self._capture_url_substrings)
            if capture_js:
                self._add_user_script_on_main(capture_js)
            for script_src in self._init_scripts:
                self._add_user_script_on_main(script_src)

            rect = AppKit.NSMakeRect(0.0, 0.0, float(self._width), float(self._height))
            if self._headless:
                mask = AppKit.NSWindowStyleMaskTitled
            else:
                mask = (
                    AppKit.NSWindowStyleMaskTitled
                    | AppKit.NSWindowStyleMaskClosable
                    | AppKit.NSWindowStyleMaskMiniaturizable
                    | AppKit.NSWindowStyleMaskResizable
                )
            win = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                rect,
                mask,
                AppKit.NSBackingStoreBuffered,
                False,
            )
            win.setReleasedWhenClosed_(False)
            win.setTitle_(self._title)
            delegate_cls = _get_macos_window_delegate_class()
            delegate = delegate_cls.alloc().init()
            delegate._session = self
            win.setDelegate_(delegate)

            wv = WebKit.WKWebView.alloc().initWithFrame_configuration_(rect, cfg)
            wv.setCustomUserAgent_(MACOS_SAFARI_DESKTOP_UA)
            nav_delegate = _get_macos_navigation_delegate_class().alloc().init()
            wv.setNavigationDelegate_(nav_delegate)
            if hasattr(wv, "setUIDelegate_"):
                wv.setUIDelegate_(nav_delegate)
            wv.setAutoresizingMask_(
                AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable
            )
            win.setContentView_(wv)

            self._window = win
            self._webview = wv
            self._win_delegate = delegate
            self._nav_delegate = nav_delegate
            self._closed = False
            self._running = True

            if not self._headless:
                win.center()
                win.makeKeyAndOrderFront_(None)
                if app is not None:
                    app.activateIgnoringOtherApps_(True)

            if initial_url and initial_url != "about:blank":
                ns_url = Foundation.NSURL.URLWithString_(initial_url)
                if ns_url is not None:
                    wv.loadRequest_(Foundation.NSURLRequest.requestWithURL_(ns_url))

        self._run_on_main_sync(_create, timeout=15.0)

    def is_running(self) -> bool:
        return self._running and not self._closed and self._webview is not None

    def set_media_blocked(self, enabled: bool) -> None:
        self._mute_and_block_media = bool(enabled)

    def add_init_script(self, source: str) -> None:
        if not source or source in self._added_scripts:
            return
        self._run_on_main_sync(lambda: self._add_user_script_on_main(source), timeout=6.0)

    def navigate(self, url: str, *, timeout: float = 20.0) -> None:
        def _nav() -> None:
            import Foundation

            if self._webview is None:
                raise RuntimeError("内置 WebView 尚未启动或已关闭。")
            ns_url = Foundation.NSURL.URLWithString_(url)
            if ns_url is None:
                raise ValueError(f"无效页面地址：{url}")
            self._webview.loadRequest_(Foundation.NSURLRequest.requestWithURL_(ns_url))

        self._run_on_main_sync(_nav, timeout=timeout)

    def reload(self, *, ignore_cache: bool = True, timeout: float = 20.0) -> None:
        def _reload() -> None:
            if self._webview is None:
                raise RuntimeError("内置 WebView 尚未启动或已关闭。")
            if ignore_cache and hasattr(self._webview, "reloadFromOrigin_"):
                self._webview.reloadFromOrigin_(None)
            else:
                self._webview.reload_(None)

        self._run_on_main_sync(_reload, timeout=timeout)

    def eval_js(self, expression: str, *, await_promise: bool = False, timeout: float = 12.0) -> Any:
        import WebKit

        def _start(finish: Any) -> None:
            if self._webview is None:
                finish(err=RuntimeError("内置 WebView 尚未启动或已关闭。"))
                return

            def _cb(result: Any, error: Any) -> None:
                if error is not None:
                    finish(err=RuntimeError(str(error)))
                else:
                    finish(val=_coerce_objc_value(result))

            if await_promise and hasattr(
                self._webview,
                "callAsyncJavaScript_arguments_inFrame_inContentWorld_completionHandler_",
            ):
                body = f"return await ({expression});"
                self._webview.callAsyncJavaScript_arguments_inFrame_inContentWorld_completionHandler_(
                    body,
                    None,
                    None,
                    WebKit.WKContentWorld.pageWorld(),
                    _cb,
                )
            else:
                self._webview.evaluateJavaScript_completionHandler_(expression, _cb)

        return self._run_async_on_main(_start, timeout=timeout)

    def get_cookies(self, *, urls: list[str] | None = None, timeout: float = 6.0) -> list[dict[str, Any]]:
        allowed_hosts = {
            (urlparse(str(u)).hostname or "").lower().lstrip(".")
            for u in (urls or [])
            if str(u).strip()
        }

        def _start(finish: Any) -> None:
            if self._data_store is None:
                finish(val=[])
                return

            def _cb(ns_cookies: Any) -> None:
                result: list[dict[str, Any]] = []
                for cookie in ns_cookies or []:
                    try:
                        domain = str(cookie.domain() or "")
                        host_clean = domain.lower().lstrip(".")
                        if allowed_hosts and not any(
                            h == host_clean or h.endswith("." + host_clean)
                            for h in allowed_hosts
                            if host_clean
                        ):
                            continue
                        result.append(
                            {
                                "name": str(cookie.name() or ""),
                                "value": str(cookie.value() or ""),
                                "domain": domain,
                                "path": str(cookie.path() or "/"),
                                "secure": bool(cookie.isSecure()),
                                "httpOnly": bool(cookie.isHTTPOnly()),
                            }
                        )
                    except Exception:
                        continue
                finish(val=result)

            self._data_store.httpCookieStore().getAllCookies_(_cb)

        return self._run_async_on_main(_start, timeout=timeout)

    def clear_cookies(self, *, timeout: float = 8.0) -> None:
        def _start(finish: Any) -> None:
            import Foundation
            import WebKit

            if self._data_store is None:
                finish(val=None)
                return
            types = WebKit.WKWebsiteDataStore.allWebsiteDataTypes()
            since = Foundation.NSDate.distantPast()
            self._data_store.removeDataOfTypes_modifiedSince_completionHandler_(
                types,
                since,
                lambda: finish(val=None),
            )

        self._run_async_on_main(_start, timeout=timeout)

    def reset_page(self) -> None:
        if not self.is_running():
            return
        try:
            self.navigate("about:blank", timeout=5.0)
        except Exception:
            pass

    def wait(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        if delay <= 0:
            return
        try:
            import AppKit

            if AppKit.NSThread.isMainThread():
                self._pump_main_runloop(delay)
                return
        except Exception:
            pass
        time.sleep(delay)

    def close(self) -> None:
        self._running = False
        self._closed = True
        if self._window is None and self._webview is None:
            return

        def _teardown() -> None:
            try:
                if self._webview is not None:
                    try:
                        self._webview.setNavigationDelegate_(None)
                    except Exception:
                        pass
                    try:
                        if hasattr(self._webview, "setUIDelegate_"):
                            self._webview.setUIDelegate_(None)
                    except Exception:
                        pass
                    try:
                        self._webview.stopLoading()
                    except Exception:
                        pass
                    try:
                        import Foundation

                        self._webview.loadRequest_(
                            Foundation.NSURLRequest.requestWithURL_(
                                Foundation.NSURL.URLWithString_("about:blank")
                            )
                        )
                    except Exception:
                        pass
                    try:
                        self._webview.removeFromSuperview()
                    except Exception:
                        pass
                if self._window is not None:
                    try:
                        self._window.setDelegate_(None)
                    except Exception:
                        pass
                    try:
                        self._window.orderOut_(None)
                        self._window.close()
                    except Exception:
                        pass
            finally:
                if self._win_delegate is not None:
                    self._win_delegate._session = None
                self._win_delegate = None
                self._nav_delegate = None
                self._webview = None
                self._window = None
                self._config = None
                self._data_store = None
                self._added_scripts.clear()

        try:
            self._run_on_main_sync(_teardown, timeout=6.0)
        except Exception:
            LOGGER.debug("macos_webview_close_failed", exc_info=True)

    @classmethod
    def clear_persistent_data(cls, profile_dir: Path) -> None:
        """Delete cookies & site storage for a persistent macOS WKWebsiteDataStore."""
        try:
            import AppKit
            import Foundation
            import WebKit
            from PyObjCTools import AppHelper
        except Exception:
            return

        done = threading.Event()

        def _wipe() -> None:
            try:
                store = None
                if WebKit.WKWebsiteDataStore.respondsToSelector_("dataStoreForIdentifier:"):
                    uid = Foundation.NSUUID.alloc().initWithUUIDString_(
                        _store_uuid_for_profile(profile_dir)
                    )
                    if uid is not None:
                        store = WebKit.WKWebsiteDataStore.dataStoreForIdentifier_(uid)
                if store is None:
                    store = WebKit.WKWebsiteDataStore.defaultDataStore()
                types = WebKit.WKWebsiteDataStore.allWebsiteDataTypes()
                store.removeDataOfTypes_modifiedSince_completionHandler_(
                    types,
                    Foundation.NSDate.distantPast(),
                    lambda: done.set(),
                )
            except Exception:
                done.set()

        if AppKit.NSThread.isMainThread():
            _wipe()
            deadline = time.monotonic() + 5.0
            while not done.is_set() and time.monotonic() < deadline:
                cls._pump_main_runloop(0.025)
        else:
            AppHelper.callAfter(_wipe)
            done.wait(timeout=5.0)


def _coerce_objc_value(value: Any) -> Any:
    """Convert PyObjC NSString/NSNumber/NSNull return values to plain Python."""
    if value is None:
        return None
    if isinstance(value, (bool, int, float, str)):
        return value
    try:
        import Foundation

        if isinstance(value, Foundation.NSNull):
            return None
        if isinstance(value, Foundation.NSString):
            return str(value)
        if isinstance(value, Foundation.NSNumber):
            # Distinguish boolean NSNumbers from numeric ones.
            if value.objCType() in (b"c", b"B"):
                return bool(value)
            num = float(value)
            return int(num) if num.is_integer() else num
        if isinstance(value, Foundation.NSArray):
            return [_coerce_objc_value(item) for item in value]
        if isinstance(value, Foundation.NSDictionary):
            return {str(k): _coerce_objc_value(value[k]) for k in value}
    except Exception:
        pass
    return str(value)


class _WindowsWebView2Backend:
    """Windows system WebView2 host running on its own isolated STA WinForms thread."""

    def __init__(
        self,
        *,
        headless: bool,
        persistent: bool,
        profile_dir: Path | None,
        title: str,
        width: int,
        height: int,
        mute_and_block_media: bool,
        capture_url_substrings: tuple[str, ...],
        init_scripts: tuple[str, ...],
    ) -> None:
        self._headless = bool(headless)
        self._persistent = bool(persistent)
        self._profile_dir = Path(profile_dir) if profile_dir is not None else None
        self._temp_dir: Path | None = None
        self._title = title or APP_NAME
        self._width = int(width)
        self._height = int(height)
        self._mute_and_block_media = bool(mute_and_block_media)
        self._capture_url_substrings = tuple(capture_url_substrings)
        self._init_scripts = list(init_scripts)
        self._form: Any = None
        self._webview: Any = None
        self._core: Any = None
        self._ui_thread: Any = None
        self._sync_scheduler: Any = None
        self._ready_event = threading.Event()
        self._init_error: BaseException | None = None
        self._running = False
        self._closed = False
        self._added_scripts: set[str] = set()

    @staticmethod
    def _load_dotnet() -> dict[str, Any]:
        try:
            import clr
        except Exception:
            os.environ["PYTHONNET_RUNTIME"] = "coreclr"
            import clr

        from webview.util import interop_dll_path

        for assembly in (
            "System.Windows.Forms",
            "System.Drawing",
            "System.Collections",
            "System.Threading",
        ):
            try:
                clr.AddReference(assembly)
            except Exception:
                pass
        clr.AddReference(interop_dll_path("Microsoft.Web.WebView2.Core.dll"))
        clr.AddReference(interop_dll_path("Microsoft.Web.WebView2.WinForms.dll"))
        for platform_dir in ("win-x64", "win-arm64", "win-x86"):
            dll_dir = interop_dll_path(platform_dir)
            if dll_dir and dll_dir not in os.environ.get("Path", ""):
                os.environ["Path"] = os.environ.get("Path", "") + ";" + dll_dir

        import System.Drawing as Drawing
        import System.Windows.Forms as WinForms
        from System import Action, String, Uri
        from System.Collections.Generic import List
        from System.Threading import ApartmentState, Thread, ThreadStart
        from System.Threading.Tasks import Task, TaskScheduler
        from Microsoft.Web.WebView2.Core import (
            CoreWebView2Cookie,
            CoreWebView2WebResourceContext,
        )
        from Microsoft.Web.WebView2.WinForms import (
            CoreWebView2CreationProperties,
            WebView2,
        )

        return {
            "Drawing": Drawing,
            "WinForms": WinForms,
            "Action": Action,
            "String": String,
            "Uri": Uri,
            "List": List,
            "ApartmentState": ApartmentState,
            "Thread": Thread,
            "ThreadStart": ThreadStart,
            "Task": Task,
            "TaskScheduler": TaskScheduler,
            "CoreWebView2Cookie": CoreWebView2Cookie,
            "CoreWebView2WebResourceContext": CoreWebView2WebResourceContext,
            "CoreWebView2CreationProperties": CoreWebView2CreationProperties,
            "WebView2": WebView2,
        }

    def _invoke_ui(self, fn: Any, *, timeout: float = 15.0) -> Any:
        if self._form is None or self._closed:
            raise RuntimeError("内置 WebView2 尚未启动或已关闭。")
        dn = self._load_dotnet()
        WinForms = dn["WinForms"]
        done = threading.Event()
        box: dict[str, Any] = {"val": None, "err": None}

        def _exec() -> None:
            try:
                box["val"] = fn()
            except BaseException as exc:  # noqa: BLE001
                box["err"] = exc
            finally:
                done.set()

        if getattr(self._form, "InvokeRequired", False):
            self._form.BeginInvoke(WinForms.MethodInvoker(_exec))
            if not done.wait(timeout=timeout):
                raise TimeoutError("内置 WebView2 UI 线程调度超时。")
        else:
            _exec()
        if box["err"] is not None:
            raise box["err"]
        return box["val"]

    def start(self, initial_url: str = "about:blank") -> None:
        dn = self._load_dotnet()
        Drawing = dn["Drawing"]
        WinForms = dn["WinForms"]
        Uri = dn["Uri"]
        Thread = dn["Thread"]
        ThreadStart = dn["ThreadStart"]
        ApartmentState = dn["ApartmentState"]
        TaskScheduler = dn["TaskScheduler"]
        CoreWebView2WebResourceContext = dn["CoreWebView2WebResourceContext"]
        CoreWebView2CreationProperties = dn["CoreWebView2CreationProperties"]
        WebView2 = dn["WebView2"]

        if self._persistent and self._profile_dir is not None:
            user_data_dir = Path(self._profile_dir) / "webview2"
            user_data_dir.mkdir(parents=True, exist_ok=True)
        else:
            self._temp_dir = Path(tempfile.mkdtemp(prefix="short-video-picker-wv2-"))
            user_data_dir = self._temp_dir

        self._ready_event.clear()
        self._init_error = None
        self._closed = False
        self._running = False

        def _sta_main() -> None:
            try:
                form = WinForms.Form()
                form.Text = self._title
                form.Size = Drawing.Size(self._width, self._height)
                if self._headless:
                    form.ShowInTaskbar = False
                    form.FormBorderStyle = getattr(WinForms.FormBorderStyle, "None")
                    form.StartPosition = WinForms.FormStartPosition.Manual
                    form.Location = Drawing.Point(-32000, -32000)
                    form.Opacity = 0.0
                else:
                    form.ShowInTaskbar = True
                    form.StartPosition = WinForms.FormStartPosition.CenterScreen

                wv = WebView2()
                props = CoreWebView2CreationProperties()
                props.UserDataFolder = str(user_data_dir)
                props.set_IsInPrivateModeEnabled(not self._persistent)
                args = ["--disable-features=ElasticOverscroll"]
                if self._mute_and_block_media:
                    args.append("--mute-audio")
                props.AdditionalBrowserArguments = " ".join(args)
                wv.CreationProperties = props
                wv.Dock = WinForms.DockStyle.Fill
                form.Controls.Add(wv)

                self._form = form
                self._webview = wv

                def _on_init_completed(_sender: Any, event_args: Any) -> None:
                    try:
                        if not getattr(event_args, "IsSuccess", True):
                            self._init_error = RuntimeError("系统 WebView2 初始化失败。")
                            self._ready_event.set()
                            return
                        core = wv.CoreWebView2
                        self._core = core
                        self._sync_scheduler = TaskScheduler.FromCurrentSynchronizationContext()
                        try:
                            core.Settings.UserAgent = WINDOWS_WEBVIEW2_DESKTOP_UA
                        except Exception:
                            pass
                        try:
                            core.IsMuted = True
                        except Exception:
                            pass
                        try:
                            def _on_nav_starting(_s: Any, nav_args: Any) -> None:
                                try:
                                    uri_str = str(getattr(nav_args, "Uri", "") or "")
                                    if not is_allowed_navigation_url(uri_str):
                                        nav_args.Cancel = True
                                except Exception:
                                    pass

                            core.NavigationStarting += _on_nav_starting
                        except Exception:
                            pass
                        if self._mute_and_block_media:
                            try:
                                core.AddWebResourceRequestedFilter(
                                    "*", CoreWebView2WebResourceContext.Media
                                )

                                def _block_media(_s: Any, req_args: Any) -> None:
                                    try:
                                        req_args.Response = core.Environment.CreateWebResourceResponse(
                                            None, 204, "No Content", ""
                                        )
                                    except Exception:
                                        pass

                                core.WebResourceRequested += _block_media
                            except Exception:
                                pass

                        capture_js = build_network_capture_script(self._capture_url_substrings)
                        if capture_js:
                            core.AddScriptToExecuteOnDocumentCreatedAsync(capture_js)
                            self._added_scripts.add(capture_js)
                        for script_src in self._init_scripts:
                            if script_src and script_src not in self._added_scripts:
                                core.AddScriptToExecuteOnDocumentCreatedAsync(script_src)
                                self._added_scripts.add(script_src)

                        self._running = True
                        if initial_url and initial_url != "about:blank":
                            wv.Source = Uri(initial_url)
                        self._ready_event.set()
                    except BaseException as exc:  # noqa: BLE001
                        self._init_error = exc
                        self._ready_event.set()

                def _on_closed(_sender: Any, _e: Any) -> None:
                    self._closed = True
                    self._running = False
                    self._ready_event.set()
                    try:
                        WinForms.Application.ExitThread()
                    except Exception:
                        pass

                def _on_shown(_sender: Any, _e: Any) -> None:
                    if self._headless:
                        try:
                            form.Hide()
                        except Exception:
                            pass
                    wv.EnsureCoreWebView2Async(None)

                wv.CoreWebView2InitializationCompleted += _on_init_completed
                form.Shown += _on_shown
                form.FormClosed += _on_closed
                WinForms.Application.Run(form)
            except BaseException as exc:  # noqa: BLE001
                self._init_error = exc
                self._ready_event.set()
            finally:
                self._closed = True
                self._running = False

        thread = Thread(ThreadStart(_sta_main))
        thread.SetApartmentState(ApartmentState.STA)
        thread.IsBackground = True
        self._ui_thread = thread
        thread.Start()

        if not self._ready_event.wait(timeout=25.0):
            self.close()
            raise TimeoutError("Windows 系统内置 WebView2 启动超时。")
        if self._init_error is not None:
            err = self._init_error
            self.close()
            raise err

    def is_running(self) -> bool:
        return self._running and not self._closed and self._core is not None

    def set_media_blocked(self, enabled: bool) -> None:
        self._mute_and_block_media = bool(enabled)

    def add_init_script(self, source: str) -> None:
        if not source or source in self._added_scripts:
            return

        def _add() -> None:
            if self._core is not None:
                self._core.AddScriptToExecuteOnDocumentCreatedAsync(source)
                self._added_scripts.add(source)

        self._invoke_ui(_add, timeout=6.0)

    def navigate(self, url: str, *, timeout: float = 20.0) -> None:
        dn = self._load_dotnet()
        Uri = dn["Uri"]

        def _nav() -> None:
            if self._webview is None:
                raise RuntimeError("内置 WebView2 尚未启动或已关闭。")
            self._webview.Source = Uri(url)

        self._invoke_ui(_nav, timeout=timeout)

    def reload(self, *, ignore_cache: bool = True, timeout: float = 20.0) -> None:
        def _reload() -> None:
            if self._core is not None:
                self._core.Reload()

        self._invoke_ui(_reload, timeout=timeout)

    def _exec_sync_script(self, script: str, timeout: float = 12.0) -> Any:
        dn = self._load_dotnet()
        Action = dn["Action"]
        Task = dn["Task"]
        String = dn["String"]
        done = threading.Event()
        box: dict[str, Any] = {"val": None, "err": None}

        def _on_done(task: Any) -> None:
            try:
                raw = task.Result
                box["val"] = json.loads(raw) if raw is not None else None
            except BaseException as exc:  # noqa: BLE001
                box["err"] = exc
            finally:
                done.set()

        def _kickoff() -> None:
            if self._webview is None:
                box["err"] = RuntimeError("内置 WebView2 尚未启动或已关闭。")
                done.set()
                return
            self._webview.ExecuteScriptAsync(script).ContinueWith(
                Action[Task[String]](_on_done),
                self._sync_scheduler,
            )

        self._invoke_ui(_kickoff, timeout=timeout)
        if not done.wait(timeout=timeout):
            raise TimeoutError("内置 WebView2 脚本执行超时。")
        if box["err"] is not None:
            raise box["err"]
        return box["val"]

    def eval_js(self, expression: str, *, await_promise: bool = False, timeout: float = 12.0) -> Any:
        if not await_promise:
            return self._exec_sync_script(expression, timeout=timeout)
        token = f"svp_{uuid.uuid4().hex}"
        token_js = json.dumps(token)
        kickoff = f"""
        (() => {{
          window.__svpAsyncMap = window.__svpAsyncMap || {{}};
          window.__svpAsyncMap[{token_js}] = {{ done: false }};
          Promise.resolve().then(() => ({expression})).then(
            (v) => {{ window.__svpAsyncMap[{token_js}] = {{ done: true, ok: true, value: v }}; }},
            (e) => {{ window.__svpAsyncMap[{token_js}] = {{ done: true, ok: false, error: String(e) }}; }}
          );
          return true;
        }})()
        """
        self._exec_sync_script(kickoff, timeout=min(6.0, timeout))
        poll_expr = f"""
        (() => {{
          const m = window.__svpAsyncMap && window.__svpAsyncMap[{token_js}];
          if (!m || !m.done) return null;
          delete window.__svpAsyncMap[{token_js}];
          return m;
        }})()
        """
        deadline = time.monotonic() + max(0.5, timeout)
        while time.monotonic() < deadline:
            res = self._exec_sync_script(poll_expr, timeout=min(4.0, timeout))
            if isinstance(res, dict) and res.get("done"):
                if not res.get("ok"):
                    raise RuntimeError(str(res.get("error") or "JS Promise 执行失败"))
                return res.get("value")
            time.sleep(0.05)
        raise TimeoutError("内置 WebView2 异步脚本执行超时。")

    def get_cookies(self, *, urls: list[str] | None = None, timeout: float = 6.0) -> list[dict[str, Any]]:
        dn = self._load_dotnet()
        Action = dn["Action"]
        Task = dn["Task"]
        List = dn["List"]
        CoreWebView2Cookie = dn["CoreWebView2Cookie"]

        query_urls = urls or [""]
        collected: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for target_url in query_urls:
            done = threading.Event()
            box: dict[str, Any] = {"items": []}

            def _on_done(task: Any) -> None:
                try:
                    for c in list(task.Result):
                        box["items"].append(
                            {
                                "name": str(c.Name or ""),
                                "value": str(c.Value or ""),
                                "domain": str(c.Domain or ""),
                                "path": str(c.Path or "/"),
                                "secure": bool(c.IsSecure),
                                "httpOnly": bool(c.IsHttpOnly),
                            }
                        )
                except Exception:
                    pass
                finally:
                    done.set()

            def _kickoff(url_arg: str = target_url) -> None:
                if self._core is None:
                    done.set()
                    return
                self._core.CookieManager.GetCookiesAsync(url_arg).ContinueWith(
                    Action[Task[List[CoreWebView2Cookie]]](_on_done),
                    self._sync_scheduler,
                )

            self._invoke_ui(_kickoff, timeout=timeout)
            done.wait(timeout=timeout)
            for item in box["items"]:
                key = (item["name"], item["domain"], item["path"])
                if key not in seen:
                    seen.add(key)
                    collected.append(item)
        return collected

    def clear_cookies(self, *, timeout: float = 6.0) -> None:
        def _clear() -> None:
            if self._core is not None:
                self._core.CookieManager.DeleteAllCookies()

        self._invoke_ui(_clear, timeout=timeout)

    def reset_page(self) -> None:
        if not self.is_running():
            return
        try:
            self.navigate("about:blank", timeout=5.0)
        except Exception:
            pass

    def wait(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        if delay > 0:
            time.sleep(delay)

    def close(self) -> None:
        self._running = False
        if self._form is not None and not self._closed:
            def _close_form() -> None:
                try:
                    if self._webview is not None:
                        self._webview.Dispose()
                except Exception:
                    pass
                try:
                    if self._form is not None:
                        self._form.Close()
                        self._form.Dispose()
                except Exception:
                    pass

            try:
                self._invoke_ui(_close_form, timeout=5.0)
            except Exception:
                pass
        self._closed = True
        if self._ui_thread is not None:
            try:
                self._ui_thread.Join(3000)
            except Exception:
                pass
            self._ui_thread = None
        self._core = None
        self._webview = None
        self._form = None
        self._added_scripts.clear()
        if self._temp_dir is not None:
            for _ in range(15):
                shutil.rmtree(self._temp_dir, ignore_errors=True)
                if not self._temp_dir.exists():
                    break
                time.sleep(0.1)
            self._temp_dir = None

    @classmethod
    def clear_persistent_data(cls, profile_dir: Path) -> None:
        wv2_dir = Path(profile_dir) / "webview2"
        if wv2_dir.exists():
            shutil.rmtree(wv2_dir, ignore_errors=True)


class NativeWebViewSession:
    """Platform-neutral facade over system built-in WebView (WKWebView / WebView2)."""

    def __init__(
        self,
        *,
        headless: bool = True,
        persistent: bool = False,
        profile_dir: Path | str | None = None,
        title: str = APP_NAME,
        width: int = 1280,
        height: int = 860,
        mute_and_block_media: bool = False,
        capture_url_substrings: tuple[str, ...] = (),
        init_scripts: tuple[str, ...] = (),
        backend: Any | None = None,
    ) -> None:
        self._headless = bool(headless)
        self._persistent = bool(persistent)
        self._profile_dir = Path(profile_dir) if profile_dir is not None else None
        if backend is not None:
            self._backend = backend
        elif IS_MACOS:
            self._backend = _MacOSWKWebViewBackend(
                headless=headless,
                persistent=persistent,
                profile_dir=self._profile_dir,
                title=title,
                width=width,
                height=height,
                mute_and_block_media=mute_and_block_media,
                capture_url_substrings=capture_url_substrings,
                init_scripts=init_scripts,
            )
        elif IS_WINDOWS:
            self._backend = _WindowsWebView2Backend(
                headless=headless,
                persistent=persistent,
                profile_dir=self._profile_dir,
                title=title,
                width=width,
                height=height,
                mute_and_block_media=mute_and_block_media,
                capture_url_substrings=capture_url_substrings,
                init_scripts=init_scripts,
            )
        else:
            raise RuntimeError("当前操作系统不支持系统内置 WebView 渲染器。")

    def start(self, initial_url: str = "about:blank") -> None:
        self._backend.start(initial_url=initial_url)

    def is_running(self) -> bool:
        return bool(self._backend.is_running())

    def open_client(self) -> NativeWebViewClient:
        if not self.is_running():
            raise RuntimeError("内置 WebView 会话尚未运行。")
        return NativeWebViewClient(self)

    def set_media_blocked(self, enabled: bool) -> None:
        self._backend.set_media_blocked(enabled)

    def add_init_script(self, source: str) -> None:
        self._backend.add_init_script(source)

    def navigate(self, url: str, *, timeout: float = 20.0) -> None:
        self._backend.navigate(url, timeout=timeout)

    def reload(self, *, ignore_cache: bool = True, timeout: float = 20.0) -> None:
        self._backend.reload(ignore_cache=ignore_cache, timeout=timeout)

    def eval_js(self, expression: str, *, await_promise: bool = False, timeout: float = 12.0) -> Any:
        return self._backend.eval_js(expression, await_promise=await_promise, timeout=timeout)

    def get_cookies(self, *, urls: list[str] | None = None, timeout: float = 6.0) -> list[dict[str, Any]]:
        return self._backend.get_cookies(urls=urls, timeout=timeout)

    def clear_cookies(self, *, timeout: float = 8.0) -> None:
        self._backend.clear_cookies(timeout=timeout)

    def reset_page(self) -> None:
        self._backend.reset_page()

    def wait(self, seconds: float) -> None:
        self._backend.wait(seconds)

    def close(self) -> None:
        self._backend.close()

    @staticmethod
    def clear_persistent_data(profile_dir: Path | str) -> None:
        path = Path(profile_dir)
        if IS_MACOS:
            _MacOSWKWebViewBackend.clear_persistent_data(path)
        elif IS_WINDOWS:
            _WindowsWebView2Backend.clear_persistent_data(path)
