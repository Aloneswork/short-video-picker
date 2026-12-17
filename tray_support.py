"""Native background-run & system tray / menu bar support (macOS & Windows).

Behavior on both platforms:
- Clicking the window close button (``×``) hides the window to run quietly in
  the background without staying suspended in the foreground (on macOS, switches
  activation policy to ``Accessory`` to hide from Dock / Cmd+Tab while keeping
  the top-right menu bar icon; on Windows, hides from taskbar while keeping the
  system tray ``NotifyIcon``).
- Clicking the minimize button (``-``) keeps the native OS minimize behavior
  (minimizes to Dock on macOS / taskbar on Windows).
- Clicking the top-right menu bar icon (macOS) or system tray icon (Windows)
  lets the user restore the window, inspect companion-plugin status, hide to
  background, or fully quit the application.
- If the native status bar / tray icon fails to initialize for any reason, the
  controller safely degrades to normal window-closing behavior so the user is
  never left with an unreachable hidden process.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import sys
import threading
from typing import Any

from app_logging import configure_logging
from platform_support import APP_NAME, IS_MACOS, IS_WINDOWS

LOGGER = configure_logging("tray")

_MACOS_DELEGATE_CLS: Any = None


def _is_system_or_app_termination() -> bool:
    """Detect OS shutdown / Cmd+Q termination frames during synchronous closing."""
    try:
        frame = sys._getframe(1)
    except (AttributeError, ValueError):
        return False
    depth = 0
    while frame is not None and depth < 24:
        code_name = frame.f_code.co_name
        if code_name == "applicationShouldTerminate_":
            return True
        if code_name == "on_closing":
            args = frame.f_locals.get("args")
            reason = str(getattr(args, "CloseReason", "") or "")
            if reason in {"WindowsShutDown", "TaskManagerClosing", "ApplicationExitCall"}:
                return True
        frame = frame.f_back
        depth += 1
    return False


def _get_macos_delegate_class() -> Any:
    """Lazily define the single AppKit NSObject delegate class for NSStatusBar."""
    global _MACOS_DELEGATE_CLS
    if _MACOS_DELEGATE_CLS is not None:
        return _MACOS_DELEGATE_CLS

    import AppKit

    class _ShortVideoPickerStatusBarDelegate(AppKit.NSObject):
        def menuWillOpen_(self, menu: Any) -> None:
            controller = getattr(self, "_controller", None)
            if controller is None:
                return
            try:
                controller._refresh_menu_state()
            except Exception:
                LOGGER.debug("macos_tray_menu_refresh_failed", exc_info=True)

        def showWindow_(self, sender: Any) -> None:
            controller = getattr(self, "_controller", None)
            if controller is not None:
                controller.show_window()

        def hideWindow_(self, sender: Any) -> None:
            controller = getattr(self, "_controller", None)
            if controller is not None:
                controller.hide_to_background()

        def quitApp_(self, sender: Any) -> None:
            controller = getattr(self, "_controller", None)
            if controller is not None:
                controller.request_quit()

    _MACOS_DELEGATE_CLS = _ShortVideoPickerStatusBarDelegate
    return _MACOS_DELEGATE_CLS


class _MacOSTrayBackend:
    """AppKit NSStatusBar icon (top-right menu bar) + Accessory background mode."""

    def __init__(
        self,
        *,
        window: Any,
        icon_path: Path,
        on_show: Callable[[], None],
        on_hide: Callable[[], None],
        on_quit: Callable[[], None],
        status_provider: Callable[[], str],
    ) -> None:
        self._window = window
        self._icon_path = Path(icon_path)
        self._on_show = on_show
        self._on_hide = on_hide
        self._on_quit = on_quit
        self._status_provider = status_provider
        self._status_item: Any = None
        self._delegate: Any = None
        self._menu: Any = None
        self._show_item: Any = None
        self._hide_item: Any = None
        self._status_menu_item: Any = None
        self._in_background = False
        self._installed = False

    def install(self) -> bool:
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            LOGGER.warning("macos_tray_import_failed", exc_info=True)
            return False

        ready = threading.Event()
        outcome = {"ok": False}

        def _setup() -> None:
            try:
                status_bar = AppKit.NSStatusBar.systemStatusBar()
                item = status_bar.statusItemWithLength_(AppKit.NSVariableStatusItemLength)
                button = item.button()
                if button is not None:
                    image = None
                    if self._icon_path.is_file():
                        image = AppKit.NSImage.alloc().initWithContentsOfFile_(str(self._icon_path))
                    if image is not None:
                        image.setSize_(AppKit.NSMakeSize(18.0, 18.0))
                        image.setTemplate_(False)
                        button.setImage_(image)
                        button.setImagePosition_(getattr(AppKit, "NSImageLeft", 2))
                    else:
                        button.setTitle_("视")
                    button.setToolTip_(APP_NAME)

                delegate_cls = _get_macos_delegate_class()
                delegate = delegate_cls.alloc().init()
                delegate._controller = self

                menu = AppKit.NSMenu.alloc().init()
                menu.setAutoenablesItems_(False)
                menu.setDelegate_(delegate)

                show_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "显示主窗口", "showWindow:", ""
                )
                show_item.setTarget_(delegate)
                menu.addItem_(show_item)

                hide_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "收起到后台", "hideWindow:", ""
                )
                hide_item.setTarget_(delegate)
                menu.addItem_(hide_item)

                menu.addItem_(AppKit.NSMenuItem.separatorItem())

                status_item_row = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"{APP_NAME} · 运行中", None, ""
                )
                status_item_row.setEnabled_(False)
                menu.addItem_(status_item_row)

                menu.addItem_(AppKit.NSMenuItem.separatorItem())

                quit_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "退出程序", "quitApp:", ""
                )
                quit_item.setTarget_(delegate)
                menu.addItem_(quit_item)

                item.setMenu_(menu)

                self._status_item = item
                self._delegate = delegate
                self._menu = menu
                self._show_item = show_item
                self._hide_item = hide_item
                self._status_menu_item = status_item_row
                self._installed = True
                outcome["ok"] = True
            except Exception:
                LOGGER.warning("macos_tray_setup_failed", exc_info=True)
            finally:
                ready.set()

        try:
            if AppKit.NSThread.isMainThread():
                _setup()
            else:
                AppHelper.callAfter(_setup)
                ready.wait(timeout=3.0)
        except Exception:
            LOGGER.warning("macos_tray_dispatch_failed", exc_info=True)
            return False
        return outcome["ok"]

    def _refresh_menu_state(self) -> None:
        if self._status_menu_item is not None:
            self._status_menu_item.setTitle_(self._status_provider())
        if self._hide_item is not None:
            self._hide_item.setEnabled_(not self._in_background)

    def show_window(self) -> None:
        self._on_show()

    def hide_to_background(self) -> None:
        self._on_hide()

    def request_quit(self) -> None:
        self._on_quit()

    def apply_hide_to_background(self) -> None:
        self._in_background = True
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            return

        def _hide() -> None:
            try:
                ns_window = getattr(self._window, "native", None)
                if ns_window is not None:
                    fullscreen_mask = getattr(AppKit, "NSWindowStyleMaskFullScreen", 1 << 14)
                    if ns_window.styleMask() & fullscreen_mask:
                        ns_window.toggleFullScreen_(None)
                    ns_window.orderOut_(None)
                app = AppKit.NSApp()
                if app is not None:
                    accessory = getattr(AppKit, "NSApplicationActivationPolicyAccessory", 1)
                    app.setActivationPolicy_(accessory)
            except Exception:
                LOGGER.warning("macos_hide_to_background_failed", exc_info=True)

        if AppKit.NSThread.isMainThread():
            _hide()
        else:
            AppHelper.callAfter(_hide)

    def apply_show_window(self) -> None:
        self._in_background = False
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            return

        def _raise_front() -> None:
            try:
                ns_window = getattr(self._window, "native", None)
                if ns_window is not None:
                    if ns_window.isMiniaturized():
                        ns_window.deminiaturize_(None)
                    ns_window.makeKeyAndOrderFront_(None)
                app = AppKit.NSApp()
                if app is not None:
                    app.unhide_(None)
                    app.activateIgnoringOtherApps_(True)
            except Exception:
                LOGGER.debug("macos_raise_window_failed", exc_info=True)

        def _show() -> None:
            try:
                app = AppKit.NSApp()
                if app is not None:
                    regular = getattr(AppKit, "NSApplicationActivationPolicyRegular", 0)
                    app.setActivationPolicy_(regular)
                _raise_front()
                # Re-activate after one run-loop tick because switching from
                # Accessory -> Regular policy completes asynchronously in AppKit.
                AppHelper.callLater(0.06, _raise_front)
            except Exception:
                LOGGER.warning("macos_show_window_failed", exc_info=True)

        if AppKit.NSThread.isMainThread():
            _show()
        else:
            AppHelper.callAfter(_show)

    def set_badge(self, label: str, *, only_when_inactive: bool = False) -> None:
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            return

        def _apply() -> None:
            try:
                app = AppKit.NSApp()
                if only_when_inactive and not self._in_background and app is not None and app.isActive():
                    return
                if self._status_item is not None:
                    button = self._status_item.button()
                    if button is not None:
                        cleaned = str(label or "").strip()
                        button.setTitle_(f" {cleaned}" if cleaned else "")
            except Exception:
                return

        if AppKit.NSThread.isMainThread():
            _apply()
        else:
            AppHelper.callAfter(_apply)

    def confirm_quit_dialog(self, message: str, quit_label: str, cancel_label: str) -> bool:
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            return True

        done = threading.Event()
        result = {"ok": False}

        def _prompt() -> None:
            try:
                app = AppKit.NSApp()
                if app is not None:
                    app.activateIgnoringOtherApps_(True)
                alert = AppKit.NSAlert.alloc().init()
                alert.setMessageText_(APP_NAME)
                alert.setInformativeText_(message)
                alert.addButtonWithTitle_(quit_label)
                alert.addButtonWithTitle_(cancel_label)
                response = alert.runModal()
                result["ok"] = response == getattr(AppKit, "NSAlertFirstButtonReturn", 1000)
            except Exception:
                result["ok"] = True
            finally:
                done.set()

        if AppKit.NSThread.isMainThread():
            _prompt()
        else:
            AppHelper.callAfter(_prompt)
            done.wait(timeout=60.0)
        return result["ok"]

    def wake_event_loop(self) -> None:
        """Post a synthetic AppKit event so NSApp.run() exits promptly after stop_."""
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            return

        def _post() -> None:
            try:
                app = AppKit.NSApp()
                if app is None:
                    return
                event_type = getattr(AppKit, "NSEventTypeApplicationDefined", 15)
                event = AppKit.NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
                    event_type,
                    AppKit.NSMakePoint(0.0, 0.0),
                    0,
                    0.0,
                    0,
                    None,
                    0,
                    0,
                    0,
                )
                if event is not None:
                    app.postEvent_atStart_(event, True)
            except Exception:
                return

        try:
            AppHelper.callLater(0.05, _post)
        except Exception:
            return

    def cleanup(self) -> None:
        if not self._installed and self._status_item is None:
            return
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            return

        def _remove() -> None:
            try:
                if self._status_item is not None:
                    AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(self._status_item)
                    self._status_item = None
                self._menu = None
                self._delegate = None
                self._show_item = None
                self._hide_item = None
                self._status_menu_item = None
                self._installed = False
            except Exception:
                return

        try:
            if AppKit.NSThread.isMainThread():
                _remove()
            else:
                AppHelper.callAfter(_remove)
        except Exception:
            return


class _WindowsTrayBackend:
    """WinForms NotifyIcon (system tray) + taskbar-hidden background mode."""

    def __init__(
        self,
        *,
        window: Any,
        icon_path: Path,
        on_show: Callable[[], None],
        on_hide: Callable[[], None],
        on_quit: Callable[[], None],
        status_provider: Callable[[], str],
    ) -> None:
        self._window = window
        self._icon_path = Path(icon_path)
        self._on_show = on_show
        self._on_hide = on_hide
        self._on_quit = on_quit
        self._status_provider = status_provider
        self._notify_icon: Any = None
        self._context_menu: Any = None
        self._status_item: Any = None
        self._hide_item: Any = None
        self._in_background = False
        self._installed = False

    def _invoke_ui(self, fn: Callable[[], None]) -> bool:
        form = getattr(self._window, "native", None)
        if form is None:
            return False
        try:
            from System import Action

            if getattr(form, "InvokeRequired", False):
                form.Invoke(Action(fn))
            else:
                fn()
            return True
        except Exception:
            LOGGER.warning("windows_tray_invoke_failed", exc_info=True)
            return False

    def install(self) -> bool:
        try:
            import System.Drawing as Drawing
            import System.Windows.Forms as WinForms
        except Exception:
            LOGGER.warning("windows_tray_import_failed", exc_info=True)
            return False

        outcome = {"ok": False}

        def _setup() -> None:
            try:
                menu = WinForms.ContextMenuStrip()

                show_item = WinForms.ToolStripMenuItem("显示主窗口")
                show_item.Click += lambda _s, _e: self._on_show()
                menu.Items.Add(show_item)

                hide_item = WinForms.ToolStripMenuItem("收起到后台")
                hide_item.Click += lambda _s, _e: self._on_hide()
                menu.Items.Add(hide_item)

                menu.Items.Add(WinForms.ToolStripSeparator())

                status_item = WinForms.ToolStripMenuItem(f"{APP_NAME} · 运行中")
                status_item.Enabled = False
                menu.Items.Add(status_item)

                menu.Items.Add(WinForms.ToolStripSeparator())

                quit_item = WinForms.ToolStripMenuItem("退出程序")
                quit_item.Click += lambda _s, _e: self._on_quit()
                menu.Items.Add(quit_item)

                def _on_opening(_s: Any, _e: Any) -> None:
                    try:
                        status_item.Text = self._status_provider()
                        hide_item.Enabled = not self._in_background
                    except Exception:
                        pass

                menu.Opening += _on_opening

                notify = WinForms.NotifyIcon()
                if self._icon_path.is_file():
                    notify.Icon = Drawing.Icon(str(self._icon_path))
                else:
                    form = getattr(self._window, "native", None)
                    if form is not None and getattr(form, "Icon", None) is not None:
                        notify.Icon = form.Icon
                notify.Text = APP_NAME
                notify.ContextMenuStrip = menu

                def _on_mouse_click(_s: Any, e: Any) -> None:
                    if e.Button == WinForms.MouseButtons.Left:
                        self._on_show()

                notify.MouseClick += _on_mouse_click
                notify.DoubleClick += lambda _s, _e: self._on_show()
                notify.Visible = True

                self._notify_icon = notify
                self._context_menu = menu
                self._status_item = status_item
                self._hide_item = hide_item
                self._installed = True
                outcome["ok"] = True
            except Exception:
                LOGGER.warning("windows_tray_setup_failed", exc_info=True)

        self._invoke_ui(_setup)
        return outcome["ok"]

    def apply_hide_to_background(self) -> None:
        self._in_background = True

        def _hide() -> None:
            form = getattr(self._window, "native", None)
            if form is None:
                return
            try:
                form.ShowInTaskbar = False
                form.Hide()
            except Exception:
                LOGGER.warning("windows_hide_to_background_failed", exc_info=True)

        self._invoke_ui(_hide)

    def apply_show_window(self) -> None:
        self._in_background = False

        def _show() -> None:
            form = getattr(self._window, "native", None)
            if form is None:
                return
            try:
                import System.Windows.Forms as WinForms

                form.ShowInTaskbar = True
                if form.WindowState == WinForms.FormWindowState.Minimized:
                    form.WindowState = WinForms.FormWindowState.Normal
                form.Show()
                form.Activate()
                # Toggle TopMost briefly so Windows foreground focus lock yields.
                prev_top = bool(getattr(form, "TopMost", False))
                form.TopMost = True
                form.TopMost = prev_top
            except Exception:
                LOGGER.warning("windows_show_window_failed", exc_info=True)

        self._invoke_ui(_show)

    def set_badge(self, label: str, *, only_when_inactive: bool = False) -> None:
        def _apply() -> None:
            if self._notify_icon is None:
                return
            try:
                cleaned = str(label or "").strip()
                tip = f"{APP_NAME} ({cleaned} 条新动态)" if cleaned else APP_NAME
                self._notify_icon.Text = tip[:63]
            except Exception:
                return

        self._invoke_ui(_apply)

    def confirm_quit_dialog(self, message: str, quit_label: str, cancel_label: str) -> bool:
        outcome = {"ok": True}

        def _prompt() -> None:
            try:
                import System.Windows.Forms as WinForms

                res = WinForms.MessageBox.Show(
                    message,
                    APP_NAME,
                    WinForms.MessageBoxButtons.OKCancel,
                    WinForms.MessageBoxIcon.Asterisk,
                )
                outcome["ok"] = res == WinForms.DialogResult.OK
            except Exception:
                outcome["ok"] = True

        self._invoke_ui(_prompt)
        return outcome["ok"]

    def cleanup(self) -> None:
        if not self._installed and self._notify_icon is None:
            return

        def _dispose() -> None:
            try:
                if self._notify_icon is not None:
                    self._notify_icon.Visible = False
                    self._notify_icon.Dispose()
                    self._notify_icon = None
                if self._context_menu is not None:
                    self._context_menu.Dispose()
                    self._context_menu = None
                self._status_item = None
                self._hide_item = None
                self._installed = False
            except Exception:
                return

        self._invoke_ui(_dispose)


class BackgroundTrayController:
    """Platform-neutral lifecycle controller for background mode & tray icon."""

    def __init__(
        self,
        *,
        window: Any,
        api: Any,
        icon_path: Path,
        prepare_close: Callable[[Any, Any], None],
        backend: Any | None = None,
        termination_checker: Callable[[], bool] | None = None,
    ) -> None:
        self._window = window
        self._api = api
        self._icon_path = Path(icon_path)
        self._prepare_close = prepare_close
        self._termination_checker = termination_checker or _is_system_or_app_termination
        self._lock = threading.Lock()
        self._enabled = False
        self._in_background = False
        self._allow_quit = False
        self._backend = backend if backend is not None else self._build_backend()

    def _build_backend(self) -> Any | None:
        kwargs = {
            "window": self._window,
            "icon_path": self._icon_path,
            "on_show": self.show_window,
            "on_hide": self.hide_to_background,
            "on_quit": self.request_quit,
            "status_provider": self.status_summary,
        }
        if IS_MACOS:
            return _MacOSTrayBackend(**kwargs)
        if IS_WINDOWS:
            return _WindowsTrayBackend(**kwargs)
        return None

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def is_in_background(self) -> bool:
        with self._lock:
            return self._in_background

    @property
    def allow_quit(self) -> bool:
        with self._lock:
            return self._allow_quit

    def install(self) -> bool:
        if self._backend is None:
            return False
        ok = bool(self._backend.install())
        with self._lock:
            self._enabled = ok
        if ok:
            LOGGER.info("tray_installed platform=%s", sys.platform)
        else:
            LOGGER.warning("tray_install_unavailable platform=%s", sys.platform)
        return ok

    def status_summary(self) -> str:
        """Build a concise status string for the top-right / tray menu."""
        try:
            try:
                state = self._api.plugin_get_state(False)
            except TypeError:
                state = self._api.plugin_get_state()
        except Exception:
            state = None
        if isinstance(state, dict) and state.get("enabled"):
            pending = int(state.get("pending_count") or 0) + int(state.get("preparsed_count") or 0)
            if state.get("last_error"):
                return "收藏监控：异常，请打开查看"
            if pending > 0:
                return f"收藏监控：有 {pending} 条待处理"
            phase = str(state.get("monitor_phase") or "")
            label = str(state.get("monitor_label") or "").strip()
            if label:
                return f"收藏监控：{label}"
            if phase == "needs_folder" or (state.get("logged_in") and not state.get("selected_folder_id")):
                return "收藏监控：待选择收藏夹"
            if state.get("logged_in"):
                return "收藏监控：后台监控中"
            return "收藏监控：待登录抖音"
        with self._lock:
            in_bg = self._in_background
        return f"{APP_NAME} · {'后台运行中' if in_bg else '运行中'}"

    def handle_window_closing(self) -> bool | None:
        """pywebview ``window.events.closing`` callback.

        Returns ``False`` to cancel closing and tuck the app into background
        mode when the user presses the window close button (``×``). Returns
        ``None`` to allow normal closing when quitting explicitly or on OS
        termination.
        """
        with self._lock:
            allow_quit = self._allow_quit
            enabled = self._enabled
        if allow_quit:
            return None
        if not enabled or self._termination_checker():
            self._prepare_close(self._window, self._api)
            return None
        self.hide_to_background()
        return False

    def hide_to_background(self) -> None:
        with self._lock:
            if not self._enabled:
                return
            self._in_background = True
        LOGGER.info("window_hidden_to_background")
        if self._backend is not None:
            self._backend.apply_hide_to_background()

    def show_window(self) -> None:
        with self._lock:
            self._in_background = False
        LOGGER.info("window_restored_from_background")
        self.set_badge("")
        if self._backend is not None:
            self._backend.apply_show_window()
        else:
            show = getattr(self._window, "show", None)
            if callable(show):
                show()

    def set_badge(self, label: str, *, only_when_inactive: bool = False) -> None:
        if self._backend is None or not self.enabled:
            return
        self._backend.set_badge(label, only_when_inactive=only_when_inactive)

    def request_quit(self) -> None:
        """Fully quit the application from the tray / menu bar menu."""
        has_active_fn = getattr(self._api, "has_active_tasks", None)
        has_active = bool(callable(has_active_fn) and has_active_fn())
        has_results = bool(self._api.has_results())
        if has_active or has_results:
            prompt_msg = (
                "当前仍有进行中的解析、下载或取消收藏任务，是否确认退出？"
                if has_active
                else "现在已经有解析内容，是否确认退出？"
            )
            confirmed = True
            if self._backend is not None:
                confirmed = bool(
                    self._backend.confirm_quit_dialog(
                        prompt_msg,
                        "确认退出",
                        "取消",
                    )
                )
            if not confirmed:
                return
        with self._lock:
            self._allow_quit = True
            self._in_background = False
        # Confirmation already handled above; prevent duplicate native prompt.
        try:
            self._window.confirm_close = False
        except Exception:
            pass
        LOGGER.info("tray_quit_requested")
        self.cleanup()
        destroy = getattr(self._window, "destroy", None)
        if callable(destroy):
            destroy()
        wake = getattr(self._backend, "wake_event_loop", None)
        if callable(wake):
            wake()

    def cleanup(self) -> None:
        with self._lock:
            self._enabled = False
        if self._backend is not None:
            self._backend.cleanup()
