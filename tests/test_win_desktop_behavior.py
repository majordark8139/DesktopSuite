"""
tests.test_win_desktop_behavior
===============================
Unit tests for Windows desktop Z-order anchoring helpers (Aero Peek / Show Desktop),
WinWallpaperEngine command flags (--vo=gpu, --gpu-context=angle, no mpv 0.37+ --profile=fast),
and child/WorkerW window transparency styles.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


class _FakeUser32ZOrder:
    """Minimal stateful Win32 user32 stub modeling a top -> bottom HWND Z-order list."""

    def __init__(self, z_order: list[int], children: dict[int, dict[str, int]], progman: int = 0) -> None:
        self.z_order = list(z_order)
        self.children = dict(children)
        self.progman = progman

    def FindWindowExW(self, parent: int, child_after: int, cls_name: str, _title) -> int:
        if parent == 0 and cls_name == "WorkerW":
            worker_hwnds = [h for h in self.z_order if self.children.get(h, {}).get("_class") == "WorkerW"]
            if child_after == 0:
                return worker_hwnds[0] if worker_hwnds else 0
            if child_after in worker_hwnds:
                idx = worker_hwnds.index(child_after)
                return worker_hwnds[idx + 1] if idx + 1 < len(worker_hwnds) else 0
            return 0
        if parent != 0 and child_after == 0:
            return self.children.get(parent, {}).get(cls_name, 0)
        return 0

    def FindWindowW(self, cls_name: str, _title) -> int:
        if cls_name == "Progman":
            return self.progman
        return 0

    def GetWindow(self, hwnd: int, cmd: int) -> int:
        if hwnd not in self.z_order:
            return 0
        idx = self.z_order.index(hwnd)
        if cmd == 2:  # GW_HWNDNEXT
            return self.z_order[idx + 1] if idx + 1 < len(self.z_order) else 0
        if cmd == 3:  # GW_HWNDPREV
            return self.z_order[idx - 1] if idx > 0 else 0
        return 0


class TestAppConfigDefaults(unittest.TestCase):
    def test_app_tray_and_quit_shortcut_defaults(self):
        from src.core.config import ConfigManager, DEFAULTS

        self.assertIn("app", DEFAULTS)
        self.assertTrue(DEFAULTS["canvas"]["text_shadow"])
        self.assertTrue(DEFAULTS["app"]["close_to_tray"])
        self.assertFalse(DEFAULTS["app"]["minimize_to_tray"])
        self.assertFalse(DEFAULTS["app"]["start_minimized"])
        self.assertEqual(DEFAULTS["app"]["quit_shortcut"], "Disabled")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text('{"wallpaper": {"fps_limit": "24"}}', encoding="utf-8")
            mgr = ConfigManager(config_path=cfg_path)
            self.assertEqual(mgr.get("wallpaper.fps_limit"), "24")
            self.assertTrue(mgr.get("canvas.text_shadow"))
            self.assertTrue(mgr.get("app.close_to_tray"))
            self.assertFalse(mgr.get("app.minimize_to_tray"))
            self.assertEqual(mgr.get("app.quit_shortcut"), "Disabled")

    def test_bundled_fonts_are_static_with_expected_weights(self):
        import struct

        fonts_dir = _ROOT / "assets" / "fonts"
        weights: dict[str, int] = {}
        for font_file in sorted(fonts_dir.glob("*")):
            if font_file.suffix.lower() not in (".ttf", ".otf"):
                continue
            data = font_file.read_bytes()
            num_tables = struct.unpack(">H", data[4:6])[0]
            tables = {
                data[12 + i * 16 : 16 + i * 16].decode("latin1"): struct.unpack(
                    ">II", data[20 + i * 16 : 28 + i * 16]
                )
                for i in range(num_tables)
            }
            self.assertNotIn("fvar", tables, f"Variable font broke Qt FreeType weight selection: {font_file.name}")
            self.assertIn("OS/2", tables, f"Missing OS/2 table in {font_file.name}")
            weights[font_file.name] = struct.unpack(">H", data[tables["OS/2"][0] + 4 : tables["OS/2"][0] + 6])[0]

        self.assertEqual(weights["Montserrat-Light.ttf"], 300)
        self.assertEqual(weights["Montserrat-Regular.ttf"], 400)
        self.assertEqual(weights["Montserrat-Bold.ttf"], 700)
        self.assertEqual(weights["Orbitron-Bold.ttf"], 700)
        self.assertEqual(weights["Cinzel-Regular.ttf"], 400)
        self.assertEqual(weights["Cinzel-Bold.ttf"], 700)
        self.assertEqual(weights["Caveat-Bold.ttf"], 700)


class TestWinWallpaperEngineCommands(unittest.TestCase):
    def test_build_cmd_gpu_backends_mpv036_compatible_and_angle(self):
        from src.wallpaper.win_engine import WinWallpaperEngine

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("src.wallpaper.win_engine.get_log_dir", return_value=Path(tmp)):
                eng = WinWallpaperEngine()

        self.assertTrue(eng.stderr_log_path.endswith("mpv_stderr_latest.log"))

        for backend in ("gpu-d3d11", "gpu-angle", "gpu-gl-win"):
            cmd = eng._build_cmd(
                "mpv.exe", "DesktopSuiteBgMpv_test", "video.mp4",
                backend=backend, speed=1.0, volume=50, mute=True,
                fit_mode="fill", fps_limit="24", screen_w=1366, screen_h=768,
            )
            self.assertNotIn("--profile=fast", cmd, f"{backend} must omit mpv 0.37+ --profile=fast")
            self.assertIn("--vo=gpu", cmd)
            self.assertIn("--cursor-autohide=no", cmd)
            self.assertIn("--input-media-keys=no", cmd)
            self.assertIn("--msg-level=all=v", cmd)
            self.assertIn("--vf=fps=24", cmd)

        cmd_angle = eng._build_cmd(
            "mpv.exe", "t", "v.mp4", "gpu-angle",
            1.0, 50, True, "fill", "native", 1366, 768,
        )
        self.assertIn("--gpu-api=opengl", cmd_angle)
        self.assertIn("--gpu-context=angle", cmd_angle)
        self.assertIn("--hwdec=auto", cmd_angle)

        cmd_d3d = eng._build_cmd(
            "mpv.exe", "t", "v.mp4", "direct3d",
            1.0, 50, True, "fill", "native", 1366, 768,
        )
        self.assertIn("--vo=direct3d", cmd_d3d)
        self.assertIn("--hwdec=dxva2-copy", cmd_d3d)
        self.assertIn("--msg-level=all=warn,vo=v,hwdec=v", cmd_d3d)
        self.assertIn("--cursor-autohide=no", cmd_d3d)

    @unittest.skipUnless(sys.platform == "win32", "Windows style test")
    def test_apply_mpv_child_styles_enforces_transparent_noactivate_noparentnotify(self):
        from src.wallpaper import win_engine

        calls: dict[int, int] = {}
        fake_user32 = mock.MagicMock()
        fake_user32.GetWindowLongPtrW.side_effect = (
            lambda _h, idx: 0x14020000 | win_engine.WS_POPUP | win_engine.WS_CAPTION if idx == win_engine.GWL_STYLE else win_engine.WS_EX_APPWINDOW
        )
        fake_user32.SetWindowLongPtrW.side_effect = lambda _h, idx, val: calls.__setitem__(idx, val) or 1
        fake_kernel32 = mock.MagicMock()
        fake_kernel32.GetLastError.return_value = 0

        with mock.patch.object(win_engine, "user32", fake_user32), mock.patch.object(
            win_engine, "kernel32", fake_kernel32
        ):
            _os, new_st, _es, _oe, new_ex, _ee = win_engine.WinWallpaperEngine._apply_mpv_child_styles(
                0x1234, strip_visible=True
            )

        self.assertTrue(new_st & win_engine.WS_CHILD)
        self.assertFalse(new_st & (win_engine.WS_POPUP | win_engine.WS_CAPTION | win_engine.WS_MINIMIZEBOX | win_engine.WS_VISIBLE))
        self.assertTrue(new_ex & win_engine.WS_EX_TOOLWINDOW)
        self.assertTrue(new_ex & win_engine.WS_EX_NOACTIVATE)
        self.assertTrue(new_ex & win_engine.WS_EX_TRANSPARENT)
        self.assertTrue(new_ex & win_engine.WS_EX_NOPARENTNOTIFY)
        self.assertFalse(new_ex & win_engine.WS_EX_APPWINDOW)

    def test_start_terminates_timed_out_mpv_processes(self):
        import subprocess
        from src.wallpaper import win_engine

        spawned = []

        class _FakeProc:
            def __init__(self, pid: int) -> None:
                self.pid = pid
                self.killed = False
                self.waits = 0

            def poll(self):
                return -9 if self.killed else None

            def wait(self, timeout=None):
                self.waits += 1
                if not self.killed:
                    raise subprocess.TimeoutExpired(cmd="mpv", timeout=timeout or 0.4)
                return -9

            def kill(self):
                self.killed = True

        def _fake_popen(*_args, **_kwargs):
            p = _FakeProc(1000 + len(spawned))
            spawned.append(p)
            return p

        fake_clock = [0.0]

        def _fake_time():
            fake_clock[0] += 2.6
            return fake_clock[0]

        fake_user32 = mock.MagicMock()
        fake_user32.GetSystemMetrics.side_effect = [1366, 768]
        fake_user32.IsWindow.return_value = 0

        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "demo.mp4"
            vid.write_bytes(b"0")
            with mock.patch("src.wallpaper.win_engine.get_log_dir", return_value=Path(tmp)):
                eng = win_engine.WinWallpaperEngine()

            fake_sys = mock.MagicMock(wraps=sys)
            fake_sys.platform = "win32"

            with (
                mock.patch.object(win_engine, "sys", fake_sys),
                mock.patch.object(win_engine, "user32", fake_user32, create=True),
                mock.patch.object(eng, "find_mpv", return_value="mpv.exe"),
                mock.patch.object(eng, "ensure_workerw", return_value=0x1234),
                mock.patch.object(eng, "_find_mpv_window", return_value=0),
                mock.patch.object(eng, "refresh_desktop_wallpaper"),
                mock.patch("src.wallpaper.win_engine.subprocess.Popen", side_effect=_fake_popen),
                mock.patch("src.wallpaper.win_engine.time.time", side_effect=_fake_time),
                mock.patch("src.wallpaper.win_engine.time.sleep"),
            ):
                ok = eng.start(str(vid))

        self.assertFalse(ok)
        self.assertGreaterEqual(len(spawned), 3)
        self.assertTrue(all(p.killed for p in spawned), "All timed-out mpv processes must be killed")
        self.assertIsNone(eng._proc)

    def test_win7_skips_gpu_d3d11_and_autopause_ignores_start_button(self):
        from src.wallpaper.win_engine import WinAutoPauseWatcher, WinMpvIPC, WinWallpaperEngine

        win7_backends = WinWallpaperEngine._preferred_backends((6, 1))
        self.assertNotIn("gpu-d3d11", win7_backends)
        self.assertEqual(win7_backends[0], "gpu-angle")
        self.assertIn("direct3d", win7_backends)

        win10_backends = WinWallpaperEngine._preferred_backends((10, 0))
        self.assertEqual(win10_backends[0], "gpu-d3d11")

        watcher = WinAutoPauseWatcher(WinMpvIPC(r"\\.\pipe\dummy"), mode="focus")
        self.assertFalse(watcher._should_pause_for_foreground(4024, "Button", "Start", False, (0, 0, 0, 0), 1366, 768))
        self.assertFalse(watcher._should_pause_for_foreground(4024, "WorkerW", "", False, (0, 0, 1366, 768), 1366, 768))
        self.assertTrue(watcher._should_pause_for_foreground(9999, "Chrome_WidgetWin_1", "New Tab", False, (0, 0, 800, 600), 1366, 768))

    def test_multimonitor_targets_primary_all_and_span(self):
        from src.wallpaper.win_engine import WinWallpaperEngine

        # Extended layout: laptop 1366x768 on left (-1366,0), primary 1920x1080 on right (0,0)
        workerw_rect = (-1366, 0, 1920, 1080)
        client_size = (3286, 1080)
        sys_size = (1920, 1080)
        monitors = [
            (0, 0, 1920, 1080, True),
            (-1366, 0, 0, 768, False),
        ]

        t_pri, rgn_pri = WinWallpaperEngine._resolve_monitor_targets(
            workerw_rect, client_size, sys_size, display_mode="primary", monitors=monitors
        )
        self.assertEqual(t_pri, [(1366, 0, 1920, 1080, True)])
        self.assertTrue(rgn_pri)

        t_sec, rgn_sec = WinWallpaperEngine._resolve_monitor_targets(
            workerw_rect, client_size, sys_size, display_mode="secondary", monitors=monitors
        )
        self.assertEqual(t_sec, [(0, 0, 1366, 768, False)])
        self.assertTrue(rgn_sec)

        # Single monitor fallback for secondary mode
        t_sec_fb, rgn_sec_fb = WinWallpaperEngine._resolve_monitor_targets(
            (0, 0, 1366, 768), (1366, 768), (1366, 768), display_mode="secondary",
            monitors=[(0, 0, 1366, 768, True)],
        )
        self.assertEqual(t_sec_fb, [(0, 0, 1366, 768, True)])
        self.assertFalse(rgn_sec_fb)

        t_span, rgn_span = WinWallpaperEngine._resolve_monitor_targets(
            workerw_rect, client_size, sys_size, display_mode="span", monitors=monitors
        )
        self.assertEqual(t_span, [(0, 0, 3286, 1080, True)])
        self.assertFalse(rgn_span)

        t_all, rgn_all = WinWallpaperEngine._resolve_monitor_targets(
            workerw_rect, client_size, sys_size, display_mode="all", monitors=monitors
        )
        self.assertEqual(
            t_all,
            [(1366, 0, 1920, 1080, True), (0, 0, 1366, 768, False)],
        )
        self.assertFalse(rgn_all)


try:
    import cairo as _cairo  # noqa: F401
    import numpy as _np  # noqa: F401
    from PyQt5.QtWidgets import QApplication  # noqa: F401
    _HAS_CANVAS_STACK = True
except Exception:
    _HAS_CANVAS_STACK = False


class TestWinDesktopCanvasZOrderHelpers(unittest.TestCase):
    @unittest.skipUnless(_HAS_CANVAS_STACK, "Requires PyQt5 + cairo + numpy")
    def test_select_target_screen_geometry_matches_display_mode(self):
        from src.canvas.win_window import WinDesktopCanvasWindow

        pri = (0, 0, 1920, 1080)
        all_geos = [
            (0, 0, 1920, 1080, True),
            (-1366, 0, 1366, 768, False),
        ]
        self.assertEqual(
            WinDesktopCanvasWindow._select_target_screen_geometry("primary", pri, all_geos),
            (0, 0, 1920, 1080),
        )
        self.assertEqual(
            WinDesktopCanvasWindow._select_target_screen_geometry("secondary", pri, all_geos),
            (-1366, 0, 1366, 768),
        )
        # Single-monitor fallback for secondary mode
        self.assertEqual(
            WinDesktopCanvasWindow._select_target_screen_geometry(
                "secondary", (0, 0, 1366, 768), [(0, 0, 1366, 768, True)]
            ),
            (0, 0, 1366, 768),
        )
        # Span/all keep primary canvas
        self.assertEqual(
            WinDesktopCanvasWindow._select_target_screen_geometry("all", pri, all_geos),
            (0, 0, 1920, 1080),
        )
        self.assertEqual(
            WinDesktopCanvasWindow._select_target_screen_geometry("span", pri, all_geos),
            (0, 0, 1920, 1080),
        )

    @unittest.skipUnless(_HAS_CANVAS_STACK, "Requires PyQt5 + cairo + numpy")
    def test_mirror_screen_geometries_and_dest_rect(self):
        from src.canvas.win_window import WinDesktopCanvasWindow, WinMirrorCanvasWindow

        pri = (0, 0, 1920, 1080)
        all_geos = [
            (0, 0, 1920, 1080, True),
            (-1366, 0, 1366, 768, False),
        ]
        self.assertEqual(
            WinDesktopCanvasWindow._select_mirror_screen_geometries("all", pri, all_geos),
            [(-1366, 0, 1366, 768)],
        )
        for other in ("primary", "secondary", "span"):
            self.assertEqual(
                WinDesktopCanvasWindow._select_mirror_screen_geometries(other, pri, all_geos),
                [],
            )
        ox, oy, rw, rh = WinMirrorCanvasWindow._compute_dest_rect(1920, 1080, 1366, 768, "fill")
        self.assertAlmostEqual(rw, 1366.0, places=2)
        self.assertAlmostEqual(ox, 0.0, places=2)
        self.assertGreaterEqual(rh, 768.0)
        self.assertEqual(
            WinMirrorCanvasWindow._compute_dest_rect(1920, 1080, 1366, 768, "stretch"),
            (0.0, 0.0, 1366.0, 768.0),
        )
        fx, fy, fw, fh = WinMirrorCanvasWindow._compute_dest_rect(1920, 1080, 1366, 768, "fit")
        self.assertAlmostEqual(fh, 768.0, places=2)
        self.assertAlmostEqual(fy, 0.0, places=2)
        self.assertLessEqual(fw, 1366.0)

    @unittest.skipUnless(_HAS_CANVAS_STACK, "Requires PyQt5 + cairo + numpy")
    def test_zorder_anchor_and_place_skips_elevated_uipi_windows(self):
        from src.canvas.win_window import (
            _HWND_TOP,
            _find_desktop_anchor_hwnd,
            _is_window_above,
            _place_above_anchor,
        )

        # Typical Win7 Z-order: Taskbar(0x10) -> Chrome(0x20) -> AdminHWMonitor(0x25) -> Canvas(0x30) -> WorkerW#1(0x40) -> WorkerW#2(0x50) -> Progman(0x60)
        stub = _FakeUser32ZOrder(
            z_order=[0x10, 0x20, 0x25, 0x30, 0x40, 0x50, 0x60],
            children={
                0x40: {"_class": "WorkerW", "SHELLDLL_DefView": 0x41},
                0x50: {"_class": "WorkerW"},
            },
            progman=0x60,
        )
        fake_k32 = mock.MagicMock()

        def _set_pos(_hwnd, insert_after, _x, _y, _cx, _cy, _flags):
            if insert_after == 0x25:
                fake_k32.GetLastError.return_value = 5  # ERROR_ACCESS_DENIED (UIPI elevated)
                return 0
            fake_k32.GetLastError.return_value = 0
            return 1

        stub.SetWindowPos = _set_pos

        self.assertEqual(_find_desktop_anchor_hwnd(stub), 0x40)
        self.assertTrue(_is_window_above(0x30, 0x40, stub))
        self.assertFalse(_is_window_above(0x50, 0x40, stub))

        # Skipping Canvas(0x30) hits elevated 0x25 (err=5), then succeeds on Chrome(0x20)
        ok, used_after, err = _place_above_anchor(0x30, 0x40, 0x13, user32_lib=stub, kernel32_lib=fake_k32)
        self.assertTrue(ok)
        self.assertEqual(used_after, 0x20)
        self.assertEqual(err, 0)

        # If every prev rejects with err=5, falls back cleanly to _HWND_TOP
        stub_only_elevated = _FakeUser32ZOrder(
            z_order=[0x25, 0x40],
            children={0x40: {"_class": "WorkerW", "SHELLDLL_DefView": 0x41}},
            progman=0x60,
        )

        def _set_pos_fallback(_hwnd, insert_after, _x, _y, _cx, _cy, _flags):
            if insert_after == _HWND_TOP:
                fake_k32.GetLastError.return_value = 0
                return 1
            fake_k32.GetLastError.return_value = 5
            return 0

        stub_only_elevated.SetWindowPos = _set_pos_fallback
        ok_top, after_top, err_top = _place_above_anchor(
            0x30, 0x40, 0x13, user32_lib=stub_only_elevated, kernel32_lib=fake_k32
        )
        self.assertTrue(ok_top)
        self.assertEqual(after_top, _HWND_TOP)
        self.assertEqual(err_top, 0)

        # Fallback to Progman when no WorkerW hosts SHELLDLL_DefView
        stub_no_ww = _FakeUser32ZOrder(z_order=[0x10, 0x20, 0x60], children={}, progman=0x60)
        self.assertEqual(_find_desktop_anchor_hwnd(stub_no_ww), 0x60)

    @unittest.skipUnless(sys.platform == "win32" and _HAS_CANVAS_STACK, "Requires win32 + PyQt5 + cairo + numpy")
    def test_control_center_close_to_tray_and_app_settings_tab(self):
        from PyQt5.QtGui import QCloseEvent
        from PyQt5.QtWidgets import QApplication
        from src.themes.registry import REGISTRY
        from src.windows.control_center import ControlCenterWindow

        app = QApplication.instance() or QApplication([])

        class _MemCfg:
            def __init__(self) -> None:
                self.data = {
                    "wallpaper.video_path": "demo.mp4",
                    "wallpaper.shortcut": "Disabled",
                    "app.close_to_tray": True,
                    "app.minimize_to_tray": False,
                    "app.start_minimized": False,
                    "app.quit_shortcut": "Disabled",
                    "canvas.active_theme": "Original Cursive",
                }

            def get(self, key: str, default=None):
                return self.data.get(key, default)

            def set(self, key: str, val) -> None:
                self.data[key] = val

            def save(self) -> None:
                pass

        quit_calls = []

        class _TrayCtrl:
            def __init__(self) -> None:
                self.cfg = _MemCfg()
                self.registry = REGISTRY
                self.engine = type("_E", (), {"is_running": lambda *_: False, "set_volume": lambda *a: None, "set_speed": lambda *a: None, "set_mute": lambda *a: None})()
                self.app_icon = None
                self.canvas = None
                self.audio = type("_A", (), {"set_intensity": lambda *a: None})()

            def is_tray_available(self) -> bool:
                return True

            def notify_tray_hidden(self, _reason: str = "closed") -> None:
                pass

            def quit_app(self) -> None:
                quit_calls.append("quit")

        win = ControlCenterWindow(_TrayCtrl())
        try:
            win.show()
            app.processEvents()
            win.btn_tab_app.click()
            app.processEvents()
            self.assertEqual(win.stack.currentIndex(), 2)

            # With close_to_tray=True, X click ignores close, hides window, does NOT quit app
            ev = QCloseEvent()
            win.closeEvent(ev)
            self.assertFalse(ev.isAccepted())
            self.assertFalse(win.isVisible())
            self.assertEqual(quit_calls, [])

            # force_close bypasses close_to_tray for real shutdown
            win.force_close()
            self.assertTrue(win._allow_close)
        finally:
            if not win._allow_close:
                win.force_close()
            app.processEvents()

    @unittest.skipUnless(_HAS_CANVAS_STACK, "Requires PyQt5 + cairo + numpy")
    def test_configure_windows_autostart_uses_hkcu_run_and_cleans_vbs(self):
        from src.windows.control_center import (
            WIN_RUN_KEY,
            WIN_RUN_VALUE,
            configure_windows_autostart,
        )

        class _FakeWinreg:
            HKEY_CURRENT_USER = object()
            KEY_SET_VALUE = 0x0002
            REG_SZ = 1

            def __init__(self) -> None:
                self.values: dict[tuple[str, str], tuple[int, str]] = {}
                self.closed = 0

            def CreateKeyEx(self, _root, sub_key, _reserved, _access):
                return sub_key

            def SetValueEx(self, key, value_name, _reserved, reg_type, data):
                self.values[(key, value_name)] = (reg_type, data)

            def DeleteValue(self, key, value_name):
                if (key, value_name) not in self.values:
                    raise FileNotFoundError(value_name)
                del self.values[(key, value_name)]

            def CloseKey(self, _key):
                self.closed += 1

        fake_reg = _FakeWinreg()
        with tempfile.TemporaryDirectory() as tmp:
            startup_dir = Path(tmp)
            legacy_vbs = startup_dir / "DesktopSuite.vbs"
            legacy_vbs.write_text("legacy", encoding="utf-8")

            ok_on = configure_windows_autostart(
                True,
                winreg_mod=fake_reg,
                startup_dir=startup_dir,
                command='"C:\\Apps\\DesktopSuite.exe" --daemon',
            )
            self.assertTrue(ok_on)
            self.assertFalse(legacy_vbs.exists(), "Legacy .vbs script must be removed")
            self.assertEqual(
                fake_reg.values[(WIN_RUN_KEY, WIN_RUN_VALUE)],
                (_FakeWinreg.REG_SZ, '"C:\\Apps\\DesktopSuite.exe" --daemon'),
            )

            ok_off = configure_windows_autostart(
                False,
                winreg_mod=fake_reg,
                startup_dir=startup_dir,
            )
            self.assertTrue(ok_off)
            self.assertNotIn((WIN_RUN_KEY, WIN_RUN_VALUE), fake_reg.values)
            self.assertEqual(fake_reg.closed, 2)


if __name__ == "__main__":
    unittest.main()
