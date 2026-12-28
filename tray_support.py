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
import time
from typing import Any

from app_logging import configure_logging
from platform_support import APP_NAME, IS_MACOS, IS_WINDOWS

LOGGER = configure_logging("tray")

_MACOS_DELEGATE_CLS: Any = None
_MACOS_APP_DELEGATE_CLS: Any = None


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

        def menuDidClose_(self, menu: Any) -> None:
            controller = getattr(self, "_controller", None)
            if controller is not None:
                try:
                    controller._detach_menu_on_main()
                except Exception:
                    LOGGER.debug("macos_tray_menu_detach_failed", exc_info=True)

        def statusBarClicked_(self, sender: Any) -> None:
            controller = getattr(self, "_controller", None)
            if controller is not None:
                try:
                    controller._handle_status_bar_click()
                except Exception:
                    LOGGER.warning("macos_tray_click_failed", exc_info=True)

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


def _get_macos_app_delegate_class() -> Any:
    """Lazily define an NSApplicationDelegate proxy for Dock/reopen & wake recovery.

    pywebview's built-in ``BrowserView.AppDelegate`` does not implement
    ``applicationShouldHandleReopen:hasVisibleWindows:``. Without it, clicking
    the Dock icon or relaunching the ``.app`` while hidden in the background
    (or minimized) does nothing and leaves the window unreachable.
    """
    global _MACOS_APP_DELEGATE_CLS
    if _MACOS_APP_DELEGATE_CLS is not None:
        return _MACOS_APP_DELEGATE_CLS

    import AppKit
    import Foundation
    import objc

    try:
        protocols = [objc.protocolNamed("NSApplicationDelegate")]
    except Exception:
        protocols = []

    class _ShortVideoPickerAppDelegate(AppKit.NSObject, protocols=protocols):
        def applicationShouldHandleReopen_hasVisibleWindows_(
            self, app: Any, has_visible_windows: bool
        ) -> bool:
            controller = getattr(self, "_controller", None)
            if controller is not None:
                try:
                    controller._handle_macos_reopen(bool(has_visible_windows))
                except Exception:
                    LOGGER.warning("macos_reopen_handler_failed", exc_info=True)
            return Foundation.YES

        def applicationDidBecomeActive_(self, notification: Any) -> None:
            controller = getattr(self, "_controller", None)
            if controller is not None:
                try:
                    controller._handle_macos_did_become_active()
                except Exception:
                    LOGGER.debug("macos_did_become_active_handler_failed", exc_info=True)
            orig = getattr(self, "_original", None)
            if orig is not None and orig.respondsToSelector_("applicationDidBecomeActive:"):
                orig.applicationDidBecomeActive_(notification)

        def applicationShouldTerminate_(self, app: Any) -> Any:
            orig = getattr(self, "_original", None)
            if orig is not None and orig.respondsToSelector_("applicationShouldTerminate:"):
                return orig.applicationShouldTerminate_(app)
            return getattr(AppKit, "NSTerminateNow", 1)

        def applicationSupportsSecureRestorableState_(self, app: Any) -> bool:
            orig = getattr(self, "_original", None)
            if orig is not None and orig.respondsToSelector_(
                "applicationSupportsSecureRestorableState:"
            ):
                return orig.applicationSupportsSecureRestorableState_(app)
            return Foundation.YES

        def systemDidWake_(self, notification: Any) -> None:
            controller = getattr(self, "_controller", None)
            if controller is not None:
                try:
                    controller._handle_macos_environment_change("wake")
                except Exception:
                    LOGGER.debug("macos_wake_handler_failed", exc_info=True)

        def screenParametersChanged_(self, notification: Any) -> None:
            controller = getattr(self, "_controller", None)
            if controller is not None:
                try:
                    controller._handle_macos_environment_change("screen_change")
                except Exception:
                    LOGGER.debug("macos_screen_change_handler_failed", exc_info=True)

    _MACOS_APP_DELEGATE_CLS = _ShortVideoPickerAppDelegate
    return _MACOS_APP_DELEGATE_CLS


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
        on_installed: Callable[[], None] | None = None,
    ) -> None:
        self._window = window
        self._icon_path = Path(icon_path)
        self._on_show = on_show
        self._on_hide = on_hide
        self._on_quit = on_quit
        self._status_provider = status_provider
        self._on_installed = on_installed
        self._status_item: Any = None
        self._icon_image: Any = None
        self._delegate: Any = None
        self._menu: Any = None
        self._show_item: Any = None
        self._hide_item: Any = None
        self._status_menu_item: Any = None
        self._app_delegate_proxy: Any = None
        self._orig_app_delegate: Any = None
        self._observers_registered = False
        self._in_background = False
        self._hiding_in_progress = False
        self._modal_prompt_active = False
        self._installed = False
        self._last_badge = ""
        self._last_env_check_monotonic = 0.0

    @staticmethod
    def _shared_app(AppKit: Any) -> Any:
        try:
            app = AppKit.NSApplication.sharedApplication()
            if app is not None:
                return app
        except Exception:
            pass
        try:
            return AppKit.NSApp()
        except Exception:
            return None

    def _create_status_item_on_main(self, AppKit: Any) -> bool:
        if self._status_item is not None:
            try:
                AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(self._status_item)
            except Exception:
                pass
            self._status_item = None

        status_bar = AppKit.NSStatusBar.systemStatusBar()
        item = status_bar.statusItemWithLength_(AppKit.NSVariableStatusItemLength)
        if hasattr(item, "setAutosaveName_"):
            try:
                item.setAutosaveName_("ShortVideoPickerStatusItem")
            except Exception:
                pass
        if hasattr(item, "setBehavior_"):
            try:
                item.setBehavior_(0)
            except Exception:
                pass
        if hasattr(item, "setVisible_"):
            try:
                item.setVisible_(True)
            except Exception:
                pass

        button = item.button()
        if button is not None:
            image = self._icon_image
            if image is None and self._icon_path.is_file():
                image = self._load_scaled_tray_image(AppKit)
                if image is not None:
                    self._icon_image = image
            if image is not None:
                button.setImage_(image)
                button.setImagePosition_(getattr(AppKit, "NSImageLeft", 2))
                if self._last_badge:
                    button.setTitle_(f" {self._last_badge}")
            else:
                button.setTitle_("视")
            button.setToolTip_(APP_NAME)

        if self._delegate is None:
            delegate_cls = _get_macos_delegate_class()
            delegate = delegate_cls.alloc().init()
            delegate._controller = self
            self._delegate = delegate

        if button is not None:
            button.setTarget_(self._delegate)
            button.setAction_("statusBarClicked:")
            left_up = getattr(AppKit, "NSEventMaskLeftMouseUp", 1 << 2)
            right_up = getattr(AppKit, "NSEventMaskRightMouseUp", 1 << 4)
            button.sendActionOn_(left_up | right_up)

        if self._menu is None:
            menu = AppKit.NSMenu.alloc().init()
            menu.setAutoenablesItems_(False)
            menu.setDelegate_(self._delegate)

            show_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "显示主窗口", "showWindow:", ""
            )
            show_item.setTarget_(self._delegate)
            menu.addItem_(show_item)

            hide_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "收起到后台", "hideWindow:", ""
            )
            hide_item.setTarget_(self._delegate)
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
            quit_item.setTarget_(self._delegate)
            menu.addItem_(quit_item)

            self._menu = menu
            self._show_item = show_item
            self._hide_item = hide_item
            self._status_menu_item = status_item_row

        # Keep menu detached until right-click so left-click directly restores the window.
        item.setMenu_(None)
        self._status_item = item
        return True

    def _load_scaled_tray_image(self, AppKit: Any) -> Any:
        """Load a crisp 36x36 (@2x Retina, 18pt) NSImage for the macOS menu bar."""
        image = None
        try:
            from io import BytesIO
            from PIL import Image
            import Foundation

            with Image.open(self._icon_path) as raw:
                rgba = raw.convert("RGBA")
                resized = rgba.resize((36, 36), Image.Resampling.LANCZOS)
                buf = BytesIO()
                resized.save(buf, format="PNG")
                png_bytes = buf.getvalue()
            ns_data = Foundation.NSData.dataWithBytes_length_(png_bytes, len(png_bytes))
            image = AppKit.NSImage.alloc().initWithData_(ns_data)
        except Exception:
            image = None
        if image is None:
            try:
                image = AppKit.NSImage.alloc().initWithContentsOfFile_(str(self._icon_path))
            except Exception:
                image = None
        if image is not None:
            image.setSize_(AppKit.NSMakeSize(18.0, 18.0))
            image.setTemplate_(False)
        return image

    def _popup_menu_on_main(self) -> None:
        if self._status_item is None or self._menu is None:
            return
        self._refresh_menu_state()
        button = self._status_item.button()
        if button is not None:
            try:
                import AppKit

                if self._menu.respondsToSelector_("popUpMenuPositioningItem:atLocation:inView:"):
                    point = AppKit.NSMakePoint(0.0, button.bounds().size.height + 4.0)
                    self._menu.popUpMenuPositioningItem_atLocation_inView_(None, point, button)
                    return
            except Exception:
                LOGGER.debug("macos_tray_popup_fallback", exc_info=True)
            self._status_item.setMenu_(self._menu)
            button.performClick_(None)
        else:
            self._status_item.setMenu_(None)

    def _detach_menu_on_main(self) -> None:
        if self._status_item is not None:
            try:
                self._status_item.setMenu_(None)
            except Exception:
                pass

    def _handle_status_bar_click(self) -> None:
        try:
            import AppKit
        except Exception:
            self.show_window()
            return
        app = self._shared_app(AppKit)
        event = app.currentEvent() if app is not None else None
        is_right_click = False
        if event is not None:
            etype = event.type()
            right_types = {
                getattr(AppKit, "NSEventTypeRightMouseUp", 4),
                getattr(AppKit, "NSEventTypeRightMouseDown", 3),
            }
            ctrl_flag = getattr(AppKit, "NSEventModifierFlagControl", 1 << 18)
            is_right_click = (etype in right_types) or bool(event.modifierFlags() & ctrl_flag)
        if is_right_click:
            self._popup_menu_on_main()
        else:
            self.show_window()

    def _install_app_delegate_and_observers_on_main(self, AppKit: Any) -> None:
        app = self._shared_app(AppKit)
        if app is None:
            return
        try:
            import Foundation
        except Exception:
            Foundation = None

        if self._app_delegate_proxy is None:
            proxy_cls = _get_macos_app_delegate_class()
            proxy = proxy_cls.alloc().init()
            proxy._controller = self
            proxy._original = None
            self._app_delegate_proxy = proxy

        current_delegate = app.delegate()
        if current_delegate is not self._app_delegate_proxy:
            self._orig_app_delegate = current_delegate
            self._app_delegate_proxy._original = current_delegate
            app.setDelegate_(self._app_delegate_proxy)
            LOGGER.info(
                "macos_app_delegate_wrapped has_original=%s",
                current_delegate is not None,
            )

        if not self._observers_registered:
            try:
                ws = AppKit.NSWorkspace.sharedWorkspace()
                if ws is not None:
                    ws.notificationCenter().addObserver_selector_name_object_(
                        self._app_delegate_proxy,
                        "systemDidWake:",
                        AppKit.NSWorkspaceDidWakeNotification,
                        None,
                    )
                if Foundation is not None:
                    Foundation.NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
                        self._app_delegate_proxy,
                        "screenParametersChanged:",
                        AppKit.NSApplicationDidChangeScreenParametersNotification,
                        None,
                    )
                self._observers_registered = True
            except Exception:
                LOGGER.debug("macos_tray_observers_setup_failed", exc_info=True)

    def _ensure_status_item_visible_on_main(self, AppKit: Any) -> None:
        self._install_app_delegate_and_observers_on_main(AppKit)
        if self._status_item is None:
            LOGGER.info("macos_tray_status_item_recreating reason=missing")
            self._create_status_item_on_main(AppKit)
            return
        try:
            button = self._status_item.button()
        except Exception:
            button = None
        if button is None:
            LOGGER.info("macos_tray_status_item_recreating reason=no_button")
            self._create_status_item_on_main(AppKit)
            return
        try:
            if hasattr(self._status_item, "isVisible") and not self._status_item.isVisible():
                LOGGER.info("macos_tray_status_item_reasserting_visible")
                self._status_item.setVisible_(True)
                if not self._status_item.isVisible():
                    LOGGER.info("macos_tray_status_item_recreating reason=still_hidden")
                    self._create_status_item_on_main(AppKit)
            elif hasattr(self._status_item, "setVisible_"):
                self._status_item.setVisible_(True)
        except Exception:
            LOGGER.debug("macos_tray_reassert_visible_failed", exc_info=True)

    def install(self) -> bool:
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            LOGGER.warning("macos_tray_import_failed", exc_info=True)
            return False

        if self._installed and self._status_item is not None:
            self.ensure_visible()
            return True

        ready = threading.Event()
        outcome = {"ok": False}

        def _setup() -> None:
            try:
                if self._status_item is None:
                    self._create_status_item_on_main(AppKit)
                else:
                    self._ensure_status_item_visible_on_main(AppKit)
                self._install_app_delegate_and_observers_on_main(AppKit)
                self._installed = True
                outcome["ok"] = True
                if callable(self._on_installed):
                    self._on_installed()
            except Exception:
                LOGGER.warning("macos_tray_setup_failed", exc_info=True)
            finally:
                ready.set()

        try:
            if AppKit.NSThread.isMainThread():
                _setup()
            else:
                AppHelper.callAfter(_setup)
                ready.wait(timeout=10.0)
        except Exception:
            LOGGER.warning("macos_tray_dispatch_failed", exc_info=True)
            return False
        return outcome["ok"] or self._installed

    def ensure_visible(self) -> None:
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            return

        def _check() -> None:
            try:
                self._ensure_status_item_visible_on_main(AppKit)
            except Exception:
                LOGGER.debug("macos_tray_ensure_visible_failed", exc_info=True)

        try:
            if AppKit.NSThread.isMainThread():
                _check()
            else:
                AppHelper.callAfter(_check)
        except Exception:
            return

    def _handle_macos_reopen(self, has_visible_windows: bool) -> None:
        LOGGER.info(
            "macos_app_reopen has_visible_windows=%s in_background=%s",
            has_visible_windows,
            self._in_background,
        )
        try:
            import AppKit

            self._ensure_status_item_visible_on_main(AppKit)
        except Exception:
            pass
        self._on_show()

    def _handle_macos_did_become_active(self) -> None:
        if self._modal_prompt_active or self._hiding_in_progress:
            return
        try:
            import AppKit
        except Exception:
            return
        app = self._shared_app(AppKit)
        ns_window = getattr(self._window, "native", None)
        if app is None or ns_window is None:
            return
        regular = getattr(AppKit, "NSApplicationActivationPolicyRegular", 0)
        try:
            is_regular = app.activationPolicy() == regular
            win_visible = bool(ns_window.isVisible())
            win_minimized = bool(ns_window.isMiniaturized())
        except Exception:
            return
        if is_regular and not win_visible and not win_minimized:
            LOGGER.info(
                "macos_active_with_hidden_window_recovering in_background=%s",
                self._in_background,
            )
            self._on_show()

    def _handle_macos_environment_change(self, reason: str) -> None:
        now = time.monotonic()
        if reason != "wake" and (now - self._last_env_check_monotonic) < 0.8:
            return
        self._last_env_check_monotonic = now
        LOGGER.info("macos_tray_environment_change reason=%s", reason)
        self.ensure_visible()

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
        self._hiding_in_progress = True
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            self._hiding_in_progress = False
            return

        accessory = getattr(AppKit, "NSApplicationActivationPolicyAccessory", 1)

        def _post_hide_verify() -> None:
            if not self._in_background:
                return
            try:
                app = self._shared_app(AppKit)
                if app is not None:
                    if hasattr(app, "isHidden") and app.isHidden():
                        app.unhideWithoutActivation()
                    if app.activationPolicy() != accessory:
                        app.deactivate()
                        ok = bool(app.setActivationPolicy_(accessory))
                        LOGGER.info(
                            "macos_hide_policy_retry ok=%s policy=%s",
                            ok,
                            app.activationPolicy(),
                        )
                self._ensure_status_item_visible_on_main(AppKit)
            except Exception:
                LOGGER.debug("macos_hide_policy_retry_failed", exc_info=True)

        def _hide() -> None:
            try:
                if not self._in_background:
                    return
                ns_window = getattr(self._window, "native", None)
                if ns_window is not None:
                    fullscreen_mask = getattr(AppKit, "NSWindowStyleMaskFullScreen", 1 << 14)
                    if ns_window.styleMask() & fullscreen_mask:
                        ns_window.toggleFullScreen_(None)
                    ns_window.orderOut_(None)
                app = self._shared_app(AppKit)
                if app is not None:
                    # Do NOT call app.hide_(None): on macOS 26/27 leaving
                    # NSApp in isHidden=True while switching to Accessory
                    # suppresses the NSStatusItem in the menu bar.
                    app.deactivate()
                    ok = bool(app.setActivationPolicy_(accessory))
                    if hasattr(app, "isHidden") and app.isHidden():
                        app.unhideWithoutActivation()
                    policy = app.activationPolicy()
                    LOGGER.info(
                        "macos_hide_to_background_applied ok=%s policy=%s",
                        ok,
                        policy,
                    )
                self._ensure_status_item_visible_on_main(AppKit)
                AppHelper.callLater(0.15, _post_hide_verify)
            except Exception:
                LOGGER.warning("macos_hide_to_background_failed", exc_info=True)
            finally:
                self._hiding_in_progress = False

        # Always defer to the next run-loop tick so a synchronous windowShouldClose_
        # callback finishes returning NO before we orderOut_ and switch policy.
        AppHelper.callAfter(_hide)

    def apply_show_window(self) -> None:
        self._in_background = False
        self._hiding_in_progress = False
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except Exception:
            return

        def _raise_front() -> None:
            if self._in_background:
                return
            try:
                ns_window = getattr(self._window, "native", None)
                if ns_window is not None:
                    if ns_window.isMiniaturized():
                        ns_window.deminiaturize_(None)
                    ns_window.orderFrontRegardless()
                    ns_window.makeKeyAndOrderFront_(None)
                app = self._shared_app(AppKit)
                if app is not None:
                    app.unhide_(None)
                    app.activateIgnoringOtherApps_(True)
                    try:
                        app.dockTile().setBadgeLabel_(None)
                    except Exception:
                        pass
            except Exception:
                LOGGER.debug("macos_raise_window_failed", exc_info=True)

        def _show() -> None:
            try:
                app = self._shared_app(AppKit)
                if app is not None:
                    regular = getattr(AppKit, "NSApplicationActivationPolicyRegular", 0)
                    app.setActivationPolicy_(regular)
                self._ensure_status_item_visible_on_main(AppKit)
                _raise_front()
                # Re-activate after one run-loop tick because switching from
                # Accessory -> Regular policy completes asynchronously in AppKit.
                AppHelper.callLater(0.08, _raise_front)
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
                app = self._shared_app(AppKit)
                if only_when_inactive and not self._in_background and app is not None and app.isActive():
                    return
                cleaned = str(label or "").strip()
                self._last_badge = cleaned
                if self._status_item is not None:
                    button = self._status_item.button()
                    if button is not None:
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
            self._modal_prompt_active = True
            try:
                app = self._shared_app(AppKit)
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
                self._modal_prompt_active = False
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
                app = self._shared_app(AppKit)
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
        if not self._installed and self._status_item is None and self._app_delegate_proxy is None:
            return
        try:
            import AppKit
            import Foundation
            from PyObjCTools import AppHelper
        except Exception:
            return

        def _remove() -> None:
            try:
                if self._app_delegate_proxy is not None:
                    if self._observers_registered:
                        try:
                            ws = AppKit.NSWorkspace.sharedWorkspace()
                            if ws is not None:
                                ws.notificationCenter().removeObserver_(self._app_delegate_proxy)
                        except Exception:
                            pass
                        try:
                            Foundation.NSNotificationCenter.defaultCenter().removeObserver_(
                                self._app_delegate_proxy
                            )
                        except Exception:
                            pass
                        self._observers_registered = False
                    app = self._shared_app(AppKit)
                    if app is not None and app.delegate() is self._app_delegate_proxy:
                        app.setDelegate_(self._orig_app_delegate)
                    self._app_delegate_proxy._controller = None
                    self._app_delegate_proxy._original = None
                    self._app_delegate_proxy = None
                    self._orig_app_delegate = None
                if self._status_item is not None:
                    AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(self._status_item)
                    self._status_item = None
                self._icon_image = None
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
        on_installed: Callable[[], None] | None = None,
    ) -> None:
        self._window = window
        self._icon_path = Path(icon_path)
        self._on_show = on_show
        self._on_hide = on_hide
        self._on_quit = on_quit
        self._status_provider = status_provider
        self._on_installed = on_installed
        self._notify_icon: Any = None
        self._context_menu: Any = None
        self._status_item: Any = None
        self._hide_item: Any = None
        self._in_background = False
        self._installed = False

    @staticmethod
    def _ensure_winforms_loaded() -> tuple[Any, Any]:
        try:
            import clr

            for assembly in ("System.Windows.Forms", "System.Drawing"):
                try:
                    clr.AddReference(assembly)
                except Exception:
                    pass
        except Exception:
            pass
        import System.Drawing as Drawing
        import System.Windows.Forms as WinForms

        return Drawing, WinForms

    @staticmethod
    def _build_ui_delegate(WinForms: Any, fn: Callable[[], None]) -> Any:
        # Prefer the non-generic WinForms.MethodInvoker delegate over System.Action
        # because System.Action has 17 generic overloads in pythonnet 3.x that can
        # raise TypeError during Form.Invoke / Form.BeginInvoke.
        invoker = getattr(WinForms, "MethodInvoker", None)
        if invoker is not None:
            return invoker(fn)
        from System import Func, Type

        return Func[Type](fn)

    def _invoke_ui(self, fn: Callable[[], None], *, async_call: bool = False) -> bool:
        form = getattr(self._window, "native", None)
        if form is None:
            return False
        try:
            _Drawing, WinForms = self._ensure_winforms_loaded()
            if async_call:
                begin_invoke = getattr(form, "BeginInvoke", None)
                if callable(begin_invoke):
                    begin_invoke(self._build_ui_delegate(WinForms, fn))
                    return True
            if getattr(form, "InvokeRequired", False):
                form.Invoke(self._build_ui_delegate(WinForms, fn))
            else:
                fn()
            return True
        except Exception:
            LOGGER.warning("windows_tray_invoke_failed", exc_info=True)
            return False

    def install(self) -> bool:
        if self._installed and self._notify_icon is not None:
            self.ensure_visible()
            return True
        try:
            Drawing, WinForms = self._ensure_winforms_loaded()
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
                icon_loaded = False
                if self._icon_path.is_file():
                    try:
                        notify.Icon = Drawing.Icon(str(self._icon_path))
                        icon_loaded = True
                    except Exception:
                        LOGGER.debug("windows_tray_icon_file_load_failed", exc_info=True)
                if not icon_loaded:
                    form = getattr(self._window, "native", None)
                    if form is not None and getattr(form, "Icon", None) is not None:
                        notify.Icon = form.Icon
                        icon_loaded = True
                if not icon_loaded:
                    sys_icons = getattr(Drawing, "SystemIcons", None)
                    if sys_icons is not None and getattr(sys_icons, "Application", None) is not None:
                        notify.Icon = sys_icons.Application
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
                if callable(self._on_installed):
                    self._on_installed()
            except Exception:
                LOGGER.warning("windows_tray_setup_failed", exc_info=True)

        self._invoke_ui(_setup)
        return outcome["ok"]

    def ensure_visible(self) -> None:
        def _show_icon() -> None:
            if self._notify_icon is not None:
                try:
                    self._notify_icon.Visible = True
                except Exception:
                    return

        self._invoke_ui(_show_icon)

    def apply_hide_to_background(self) -> None:
        self._in_background = True

        def _hide() -> None:
            if not self._in_background:
                return
            form = getattr(self._window, "native", None)
            if form is None:
                return
            try:
                # Form.Hide() removes the centered taskbar button immediately on
                # Windows 10/11 without mutating ShowInTaskbar (which forces
                # WinForms RecreateHandle and can break a hosted WebView2 control).
                form.Hide()
                if self._notify_icon is not None:
                    self._notify_icon.Visible = True
                LOGGER.info("windows_hide_to_background_applied")
            except Exception:
                LOGGER.warning("windows_hide_to_background_failed", exc_info=True)

        # Defer to the next WinForms message-loop tick so FormClosing finishes
        # setting args.Cancel = True before Hide() runs.
        self._invoke_ui(_hide, async_call=True)

    def apply_show_window(self) -> None:
        self._in_background = False

        def _show() -> None:
            if self._in_background:
                return
            form = getattr(self._window, "native", None)
            if form is None:
                return
            try:
                _Drawing, WinForms = self._ensure_winforms_loaded()

                if form.WindowState == WinForms.FormWindowState.Minimized:
                    form.WindowState = WinForms.FormWindowState.Normal
                form.Show()
                form.Activate()
                # Toggle TopMost briefly so Windows foreground focus lock yields.
                prev_top = bool(getattr(form, "TopMost", False))
                form.TopMost = True
                form.TopMost = prev_top
                if self._notify_icon is not None:
                    self._notify_icon.Visible = True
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
            "on_installed": self._mark_installed,
        }
        if IS_MACOS:
            return _MacOSTrayBackend(**kwargs)
        if IS_WINDOWS:
            return _WindowsTrayBackend(**kwargs)
        return None

    def _mark_installed(self) -> None:
        with self._lock:
            self._enabled = True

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

    def ensure_ready(self) -> bool:
        """Idempotently install the tray icon or re-assert its visibility."""
        if self._backend is None:
            return False
        if not self.enabled:
            return self.install()
        ensure_visible = getattr(self._backend, "ensure_visible", None)
        if callable(ensure_visible):
            ensure_visible()
        return True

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
        if self._termination_checker():
            self._prepare_close(self._window, self._api)
            return None
        if not enabled:
            enabled = self.ensure_ready()
        if not enabled:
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
