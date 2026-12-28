"""Unit tests for cross-platform background mode & tray/menu-bar controller."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import desktop
from platform_support import IS_MACOS
from tray_support import BackgroundTrayController, _MacOSTrayBackend, _WindowsTrayBackend


class _FakeTrayBackend:
    def __init__(self, *, install_ok: bool = True, confirm_result: bool = True) -> None:
        self.install_ok = install_ok
        self.confirm_result = confirm_result
        self.installed = False
        self.hide_calls = 0
        self.show_calls = 0
        self.cleanup_calls = 0
        self.wake_calls = 0
        self.ensure_visible_calls = 0
        self.badges: list[tuple[str, bool]] = []
        self.confirm_calls: list[tuple[str, str, str]] = []

    def install(self) -> bool:
        self.installed = self.install_ok
        return self.install_ok

    def ensure_visible(self) -> None:
        self.ensure_visible_calls += 1

    def apply_hide_to_background(self) -> None:
        self.hide_calls += 1

    def apply_show_window(self) -> None:
        self.show_calls += 1

    def set_badge(self, label: str, *, only_when_inactive: bool = False) -> None:
        self.badges.append((label, only_when_inactive))

    def confirm_quit_dialog(self, message: str, quit_label: str, cancel_label: str) -> bool:
        self.confirm_calls.append((message, quit_label, cancel_label))
        return self.confirm_result

    def wake_event_loop(self) -> None:
        self.wake_calls += 1

    def cleanup(self) -> None:
        self.cleanup_calls += 1
        self.installed = False


class BackgroundTrayTests(unittest.TestCase):
    def _make_controller(
        self,
        *,
        install_ok: bool = True,
        confirm_result: bool = True,
        has_results: bool = False,
        plugin_state: dict | None = None,
        terminating: bool = False,
    ):
        window = MagicMock(confirm_close=False)
        api = MagicMock()
        api.has_results.return_value = has_results
        api.has_active_tasks.return_value = False
        api.plugin_get_state.return_value = plugin_state or {"enabled": False}
        backend = _FakeTrayBackend(install_ok=install_ok, confirm_result=confirm_result)
        prepare_close = MagicMock(side_effect=lambda w, a: setattr(w, "confirm_close", a.has_results()))
        controller = BackgroundTrayController(
            window=window,
            api=api,
            icon_path=Path("/tmp/fake-icon.png"),
            prepare_close=prepare_close,
            backend=backend,
            termination_checker=lambda: terminating,
        )
        return controller, backend, window, api, prepare_close

    def test_close_button_hides_to_background_and_cancels_close(self):
        ctrl, backend, window, _api, prepare_close = self._make_controller()
        self.assertTrue(ctrl.install())
        self.assertTrue(ctrl.enabled)

        # Pressing window X hides to background and returns False (cancel close).
        result = ctrl.handle_window_closing()
        self.assertIs(result, False)
        self.assertTrue(ctrl.is_in_background)
        self.assertEqual(backend.hide_calls, 1)
        prepare_close.assert_not_called()

        # Restoring from top-right / tray icon brings window back and clears badge.
        ctrl.show_window()
        self.assertFalse(ctrl.is_in_background)
        self.assertEqual(backend.show_calls, 1)
        self.assertEqual(backend.badges[-1], ("", False))

    def test_degrades_to_normal_close_when_tray_unavailable(self):
        ctrl, backend, window, _api, prepare_close = self._make_controller(
            install_ok=False,
            has_results=True,
        )
        self.assertFalse(ctrl.install())
        self.assertFalse(ctrl.enabled)

        result = ctrl.handle_window_closing()
        self.assertIsNone(result)
        self.assertEqual(backend.hide_calls, 0)
        prepare_close.assert_called_once()
        self.assertTrue(window.confirm_close)

    def test_system_or_cmd_q_termination_allows_normal_close(self):
        ctrl, backend, window, _api, prepare_close = self._make_controller(
            has_results=True,
            terminating=True,
        )
        self.assertTrue(ctrl.install())

        result = ctrl.handle_window_closing()
        self.assertIsNone(result)
        self.assertEqual(backend.hide_calls, 0)
        prepare_close.assert_called_once()
        self.assertTrue(window.confirm_close)

    def test_request_quit_prompts_when_results_exist_and_aborts_on_cancel(self):
        ctrl, backend, window, _api, _prepare_close = self._make_controller(
            has_results=True,
            confirm_result=False,
        )
        self.assertTrue(ctrl.install())
        ctrl.hide_to_background()

        ctrl.request_quit()
        self.assertEqual(len(backend.confirm_calls), 1)
        self.assertFalse(ctrl.allow_quit)
        self.assertTrue(ctrl.is_in_background)
        self.assertEqual(backend.cleanup_calls, 0)
        window.destroy.assert_not_called()

    def test_request_quit_cleans_up_and_prevents_duplicate_windows_confirm(self):
        ctrl, backend, window, _api, prepare_close = self._make_controller(
            has_results=True,
            confirm_result=True,
        )
        self.assertTrue(ctrl.install())
        ctrl.hide_to_background()

        ctrl.request_quit()
        self.assertEqual(len(backend.confirm_calls), 1)
        self.assertTrue(ctrl.allow_quit)
        self.assertFalse(window.confirm_close)
        self.assertEqual(backend.cleanup_calls, 1)
        self.assertEqual(backend.wake_calls, 1)
        window.destroy.assert_called_once()

        # Simulate Windows FormClosing firing during window.destroy(): must allow
        # close without re-running _prepare_close (which would double-prompt).
        self.assertIsNone(ctrl.handle_window_closing())
        prepare_close.assert_not_called()
        self.assertFalse(window.confirm_close)

    def test_status_summary_reflects_plugin_and_background_state(self):
        ctrl, _backend, _window, api, _prepare = self._make_controller(
            plugin_state={"enabled": True, "logged_in": True, "selected_folder_id": "__all__", "pending_count": 2, "preparsed_count": 1}
        )
        self.assertEqual(ctrl.status_summary(), "收藏监控：有 3 条待处理")

        api.plugin_get_state.return_value = {
            "enabled": True,
            "logged_in": True,
            "selected_folder_id": "",
            "monitor_phase": "needs_folder",
            "monitor_label": "已开启 · 请选择要监控的收藏夹",
            "pending_count": 0,
            "preparsed_count": 0,
        }
        self.assertEqual(ctrl.status_summary(), "收藏监控：已开启 · 请选择要监控的收藏夹")

        api.plugin_get_state.return_value = {
            "enabled": True,
            "logged_in": True,
            "selected_folder_id": "__all__",
            "pending_count": 0,
            "preparsed_count": 0,
        }
        self.assertEqual(ctrl.status_summary(), "收藏监控：后台监控中")

        api.plugin_get_state.return_value = {
            "enabled": True,
            "logged_in": True,
            "selected_folder_id": "__all__",
            "last_error": "登录态过期",
            "pending_count": 0,
            "preparsed_count": 0,
        }
        self.assertEqual(ctrl.status_summary(), "收藏监控：异常，请打开查看")

        api.plugin_get_state.return_value = {"enabled": True, "logged_in": False, "pending_count": 0, "preparsed_count": 0}
        self.assertEqual(ctrl.status_summary(), "收藏监控：待登录抖音")

        api.plugin_get_state.return_value = {"enabled": False}
        self.assertTrue(ctrl.install())
        self.assertIn("运行中", ctrl.status_summary())
        ctrl.hide_to_background()
        self.assertIn("后台运行中", ctrl.status_summary())

    def test_request_quit_prompts_when_active_tasks_running_even_without_results(self):
        ctrl, backend, window, api, _prepare = self._make_controller(
            has_results=False,
            confirm_result=False,
        )
        api.has_active_tasks.return_value = True
        self.assertTrue(ctrl.install())
        ctrl.request_quit()
        self.assertEqual(len(backend.confirm_calls), 1)
        self.assertIn("进行中", backend.confirm_calls[0][0])
        self.assertFalse(ctrl.allow_quit)
        window.destroy.assert_not_called()

    def test_schedule_dock_badge_propagates_to_main_tray(self):
        ctrl, backend, _window, _api, _prepare = self._make_controller()
        self.assertTrue(ctrl.install())
        with patch.object(desktop, "_MAIN_TRAY", ctrl):
            desktop._schedule_dock_badge("4", only_when_inactive=True)
        self.assertIn(("4", True), backend.badges)

    def test_ensure_ready_installs_once_then_reasserts_visibility(self):
        ctrl, backend, _window, _api, _prepare = self._make_controller()
        self.assertTrue(ctrl.ensure_ready())
        self.assertTrue(ctrl.enabled)
        self.assertEqual(backend.ensure_visible_calls, 0)

        self.assertTrue(ctrl.ensure_ready())
        self.assertEqual(backend.ensure_visible_calls, 1)

    def test_close_button_installs_tray_lazily_if_not_yet_ready(self):
        ctrl, backend, _window, _api, prepare_close = self._make_controller()
        # Simulate user pressing X before shown/loaded finished installing tray.
        self.assertFalse(ctrl.enabled)
        result = ctrl.handle_window_closing()
        self.assertIs(result, False)
        self.assertTrue(ctrl.enabled)
        self.assertTrue(ctrl.is_in_background)
        self.assertEqual(backend.hide_calls, 1)
        prepare_close.assert_not_called()

    def test_windows_tray_backend_uses_method_invoker_and_deferred_hide(self):
        import sys
        from types import SimpleNamespace

        class _FakeEvent:
            def __init__(self) -> None:
                self.handlers = []

            def __iadd__(self, fn):
                self.handlers.append(fn)
                return self

        class _FakeMenuItems(list):
            def Add(self, item):
                self.append(item)

        class _FakeMenu:
            def __init__(self) -> None:
                self.Items = _FakeMenuItems()
                self.Opening = _FakeEvent()

            def Dispose(self) -> None:
                pass

        class _FakeMenuItem:
            def __init__(self, text: str) -> None:
                self.Text = text
                self.Enabled = True
                self.Click = _FakeEvent()

        class _FakeNotifyIcon:
            def __init__(self) -> None:
                self.Icon = None
                self.Text = ""
                self.ContextMenuStrip = None
                self.Visible = False
                self.MouseClick = _FakeEvent()
                self.DoubleClick = _FakeEvent()

            def Dispose(self) -> None:
                pass

        invoker_calls: list[str] = []
        begin_invoke_queue: list = []

        def _method_invoker(fn):
            invoker_calls.append("MethodInvoker")
            return fn

        fake_winforms = SimpleNamespace(
            MethodInvoker=_method_invoker,
            ContextMenuStrip=_FakeMenu,
            ToolStripMenuItem=_FakeMenuItem,
            ToolStripSeparator=lambda: object(),
            NotifyIcon=_FakeNotifyIcon,
            MouseButtons=SimpleNamespace(Left="Left", Right="Right"),
            FormWindowState=SimpleNamespace(Minimized=1, Normal=0),
        )
        fake_drawing = SimpleNamespace(
            Icon=MagicMock(side_effect=OSError("missing")),
            SystemIcons=SimpleNamespace(Application="SYSTEM_APP_ICON"),
        )
        fake_system = SimpleNamespace(
            Drawing=fake_drawing,
            Windows=SimpleNamespace(Forms=fake_winforms),
        )

        class _FakeForm:
            InvokeRequired = True
            Icon = None
            WindowState = 0
            TopMost = False
            ShowInTaskbar = True

            def __init__(self) -> None:
                self.hide_calls = 0
                self.show_calls = 0
                self.activate_calls = 0
                self.show_in_taskbar_mutations = 0

            def __setattr__(self, name, value):
                if name == "ShowInTaskbar" and "show_in_taskbar_mutations" in self.__dict__:
                    self.__dict__["show_in_taskbar_mutations"] += 1
                super().__setattr__(name, value)

            def Invoke(self, delegate):
                delegate()

            def BeginInvoke(self, delegate):
                begin_invoke_queue.append(delegate)

            def Hide(self):
                self.hide_calls += 1

            def Show(self):
                self.show_calls += 1

            def Activate(self):
                self.activate_calls += 1

        form = _FakeForm()
        window = SimpleNamespace(native=form)
        show_events: list[int] = []
        quit_events: list[int] = []
        backend = _WindowsTrayBackend(
            window=window,
            icon_path=Path("/nonexistent/AppIcon.ico"),
            on_show=lambda: show_events.append(1),
            on_hide=lambda: None,
            on_quit=lambda: quit_events.append(1),
            status_provider=lambda: "收藏监控：后台监控中",
        )
        with patch.dict(
            sys.modules,
            {
                "System": fake_system,
                "System.Drawing": fake_drawing,
                "System.Windows": fake_system.Windows,
                "System.Windows.Forms": fake_winforms,
            },
        ):
            self.assertTrue(backend.install())
            self.assertTrue(invoker_calls)
            self.assertIsNotNone(backend._notify_icon)
            self.assertTrue(backend._notify_icon.Visible)
            self.assertEqual(backend._notify_icon.Icon, "SYSTEM_APP_ICON")

            # Clicking X defers Form.Hide() via BeginInvoke without mutating ShowInTaskbar.
            backend.apply_hide_to_background()
            self.assertEqual(form.hide_calls, 0)
            self.assertEqual(len(begin_invoke_queue), 1)
            begin_invoke_queue.pop(0)()
            self.assertEqual(form.hide_calls, 1)
            self.assertEqual(form.show_in_taskbar_mutations, 0)
            self.assertTrue(backend._notify_icon.Visible)

            # Left-clicking tray icon restores window; right-click menu Quit invokes on_quit.
            backend._notify_icon.MouseClick.handlers[0](None, SimpleNamespace(Button="Left"))
            self.assertEqual(len(show_events), 1)
            quit_item = backend._context_menu.Items[-1]
            quit_item.Click.handlers[0](None, None)
            self.assertEqual(len(quit_events), 1)

            backend.apply_show_window()
            self.assertEqual(form.show_calls, 1)
            self.assertEqual(form.activate_calls, 1)
            self.assertEqual(form.show_in_taskbar_mutations, 0)

    def test_apply_dock_badge_skips_dock_tile_while_in_background(self):
        import sys
        from types import SimpleNamespace

        ctrl, _backend, _window, _api, _prepare = self._make_controller()
        self.assertTrue(ctrl.install())
        ctrl.hide_to_background()
        fake_dock_tile = MagicMock()
        fake_app = MagicMock(isActive=MagicMock(return_value=False))
        fake_app.dockTile.return_value = fake_dock_tile
        fake_appkit = SimpleNamespace(
            NSApplication=SimpleNamespace(sharedApplication=MagicMock(return_value=fake_app))
        )
        with patch.object(desktop, "_MAIN_TRAY", ctrl):
            with patch.dict(sys.modules, {"AppKit": fake_appkit}):
                desktop._apply_dock_badge("3", only_when_inactive=True)
        fake_appkit.NSApplication.sharedApplication.assert_not_called()
        fake_dock_tile.setBadgeLabel_.assert_not_called()

    @unittest.skipUnless(IS_MACOS, "macOS AppKit status bar test")
    def test_macos_status_bar_backend_installs_reopen_delegate_and_recovers(self):
        import AppKit
        import Foundation

        class _OrigDelegate(AppKit.NSObject):
            def applicationShouldTerminate_(self, app):
                self._terminated_called = True
                return Foundation.NO

            def applicationSupportsSecureRestorableState_(self, app):
                return Foundation.YES

        app = AppKit.NSApplication.sharedApplication()
        prev_delegate = app.delegate()
        orig_delegate = _OrigDelegate.alloc().init()
        orig_delegate._terminated_called = False
        app.setDelegate_(orig_delegate)

        fake_native = MagicMock()
        fake_native.isVisible.return_value = False
        fake_native.isMiniaturized.return_value = False
        fake_window = MagicMock(native=fake_native)
        show_calls: list[int] = []
        icon_path = Path(__file__).resolve().parents[1] / "assets" / "app-icon-macos.png"
        backend = _MacOSTrayBackend(
            window=fake_window,
            icon_path=icon_path,
            on_show=lambda: show_calls.append(1),
            on_hide=lambda: None,
            on_quit=lambda: None,
            status_provider=lambda: "收藏监控：后台监控中",
        )
        try:
            self.assertTrue(backend.install())
            self.assertIsNotNone(backend._status_item)
            self.assertEqual(backend._status_item.autosaveName(), "ShortVideoPickerStatusItem")
            self.assertTrue(backend._status_item.isVisible())
            self.assertIs(app.delegate(), backend._app_delegate_proxy)
            button = backend._status_item.button()
            self.assertIsNotNone(button)
            self.assertIsNotNone(button.image())
            self.assertEqual(button.image().size().width, 18.0)
            backend._refresh_menu_state()
            self.assertEqual(backend._status_menu_item.title(), "收藏监控：后台监控中")
            menu_titles = [
                str(backend._menu.itemAtIndex_(i).title())
                for i in range(backend._menu.numberOfItems())
                if not backend._menu.itemAtIndex_(i).isSeparatorItem()
            ]
            self.assertNotIn("收起到后台", menu_titles)
            self.assertEqual(menu_titles[0], "显示主窗口")
            self.assertEqual(menu_titles[-1], "退出程序")
            backend.set_badge("2")
            self.assertEqual(button.title(), " 2")
            backend.set_badge("")
            self.assertEqual(button.title(), "")

            # Reopen (clicking Dock icon or relaunching .app) must restore the window.
            reopen_res = backend._app_delegate_proxy.applicationShouldHandleReopen_hasVisibleWindows_(
                app, False
            )
            self.assertTrue(bool(reopen_res))
            self.assertEqual(len(show_calls), 1)

            # Termination must forward cleanly to the wrapped delegate.
            term_res = backend._app_delegate_proxy.applicationShouldTerminate_(app)
            self.assertEqual(term_res, Foundation.NO)
            self.assertTrue(orig_delegate._terminated_called)

            # Active + Regular policy + hidden non-minimized window must self-recover.
            app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
            backend._app_delegate_proxy.applicationDidBecomeActive_(None)
            self.assertEqual(len(show_calls), 2)

            # Do NOT hijack when a modal quit prompt is open or window is minimized.
            backend._modal_prompt_active = True
            backend._app_delegate_proxy.applicationDidBecomeActive_(None)
            self.assertEqual(len(show_calls), 2)
            backend._modal_prompt_active = False
            fake_native.isMiniaturized.return_value = True
            backend._app_delegate_proxy.applicationDidBecomeActive_(None)
            self.assertEqual(len(show_calls), 2)

            # Left-click restores window; right-click attaches menu and menuDidClose detaches it.
            self.assertIsNone(backend._status_item.menu())
            left_event = SimpleNamespace(
                type=lambda: AppKit.NSEventTypeLeftMouseUp,
                modifierFlags=lambda: 0,
            )
            with patch.object(backend, "_shared_app", return_value=SimpleNamespace(currentEvent=lambda: left_event)):
                backend._delegate.statusBarClicked_(button)
            self.assertEqual(len(show_calls), 3)

            right_event = SimpleNamespace(
                type=lambda: AppKit.NSEventTypeRightMouseUp,
                modifierFlags=lambda: 0,
            )
            with (
                patch.object(backend, "_shared_app", return_value=SimpleNamespace(currentEvent=lambda: right_event)),
                patch.object(backend, "_popup_menu_on_main") as popup_mock,
            ):
                backend._delegate.statusBarClicked_(button)
            popup_mock.assert_called_once()
            backend._status_item.setMenu_(backend._menu)
            backend._delegate.menuDidClose_(backend._menu)
            self.assertIsNone(backend._status_item.menu())

            # Losing the status item is healed by ensure_visible().
            AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(backend._status_item)
            backend._status_item = None
            backend.ensure_visible()
            self.assertIsNotNone(backend._status_item)
        finally:
            backend.cleanup()
            app.setDelegate_(prev_delegate)
        self.assertIsNone(backend._status_item)
        self.assertIsNone(backend._app_delegate_proxy)


if __name__ == "__main__":
    unittest.main()
