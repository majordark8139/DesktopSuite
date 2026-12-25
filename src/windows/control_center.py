"""
src.windows.control_center
==========================
Comprehensive PyQt5 Control Center GUI for DesktopSuite on Windows.
Replicates the full feature set and dark Catppuccin theme styling of the Linux GUI.
Includes global Windows hotkey integration (RegisterHotKey / WM_HOTKEY) for live wallpaper toggling/killing,
plus Depth Effect (iOS-style foreground occlusion) controls and on-demand ML depth map generation.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import os
import sys
from pathlib import Path
from typing import Any, Optional

from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QStackedWidget, QButtonGroup, QGroupBox, QPushButton, QLabel, QSlider,
    QCheckBox, QComboBox, QFileDialog, QColorDialog, QMessageBox,
    QScrollArea, QFrame, QSizePolicy,
)
from PyQt5.QtCore import Qt, QEvent, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QIcon, QPixmap, QPalette

from src.core.diagnostics import get_log_dir, get_rate_limiter
from src.wallpaper.depth_generator import (
    DEFAULT_MODEL_FILENAME,
    DEPTH_BIN_DIR,
    DEPTH_MODELS_DIR,
    DepthCancelledError,
    DepthGenerationJob,
    DepthGenerationResult,
    DepthGenerator,
    resolve_cli_binary,
)

log = logging.getLogger(__name__)

# Image extensions accepted directly as static frames if mpv is stopped.
_STATIC_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".webp"})

# Win32 Hotkey Modifiers
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312

HOTKEY_PRESETS = {
    "Win + W (Default)": (MOD_WIN | MOD_NOREPEAT, ord('W')),
    "Ctrl + Alt + W": (MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord('W')),
    "Ctrl + Shift + W": (MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, ord('W')),
    "Alt + W": (MOD_ALT | MOD_NOREPEAT, ord('W')),
    "F12": (MOD_NOREPEAT, 0x7B),  # VK_F12
    "Disabled": None,
}

QUIT_HOTKEY_PRESETS = {
    "Disabled": None,
    "Ctrl + Alt + Q": (MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord('Q')),
    "Ctrl + Shift + Q": (MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, ord('Q')),
    "Alt + Q": (MOD_ALT | MOD_NOREPEAT, ord('Q')),
    "Win + Shift + Q": (MOD_WIN | MOD_SHIFT | MOD_NOREPEAT, ord('Q')),
    "Ctrl + Alt + X": (MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord('X')),
}

_WIN_DARK_QSS = """
QMainWindow, QWidget#CentralWidget,
QWidget#tab_wp, QWidget#tab_cv, QWidget#tab_app,
QWidget#content_wp, QWidget#content_cv, QWidget#content_app {
    background-color: #1e1e2e;
    color: #cdd6f4;
    font-family: 'Segoe UI', Arial, sans-serif;
    font-size: 12px;
}
QScrollArea {
    border: none;
    background-color: #1e1e2e;
}
QScrollArea > QWidget {
    background-color: #1e1e2e;
    border: none;
}
QScrollBar:vertical {
    background-color: #181825;
    width: 8px;
    margin: 2px 0;
    border-radius: 4px;
}
QScrollBar::handle:vertical {
    background-color: #45475a;
    min-height: 28px;
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background-color: #89b4fa;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: none;
}
QFrame#TabContainer {
    border: 1px solid #313244;
    border-radius: 8px;
    background-color: #1e1e2e;
}
QPushButton[tabBtn="true"] {
    background-color: #181825;
    color: #a6adc8;
    padding: 9px 12px;
    font-size: 13px;
    font-weight: bold;
    border: none;
    border-bottom: 2px solid #313244;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
}
QPushButton[tabBtn="true"]:hover:!checked {
    background-color: #1f2232;
    color: #cdd6f4;
}
QPushButton[tabBtn="true"]:checked {
    background-color: #252839;
    color: #89b4fa;
    border-bottom: 3px solid #89b4fa;
}
QGroupBox {
    background-color: #252839;
    border-radius: 8px;
    margin-top: 12px;
    padding: 14px 10px 10px 10px;
    font-weight: bold;
    color: #89b4fa;
    border: 1px solid #363a4f;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0 6px;
    color: #89b4fa;
    font-size: 12px;
    font-weight: bold;
}
QPushButton {
    background-color: #313244;
    color: #cdd6f4;
    border-radius: 6px;
    padding: 7px 12px;
    font-weight: bold;
    border: 1px solid #45475a;
}
QPushButton:hover {
    background-color: #45475a;
    border-color: #585b70;
}
QPushButton:pressed {
    background-color: #585b70;
}
QSlider::groove:horizontal {
    height: 6px;
    background-color: #313244;
    border-radius: 3px;
}
QSlider::sub-page:horizontal {
    background-color: #89b4fa;
    border-radius: 3px;
}
QSlider::handle:horizontal {
    background-color: #cdd6f4;
    width: 14px;
    margin-top: -4px;
    margin-bottom: -4px;
    border-radius: 7px;
}
QSlider::handle:horizontal:hover {
    background-color: #89b4fa;
}
QComboBox {
    background-color: #313244;
    color: #cdd6f4;
    border-radius: 6px;
    padding: 5px 10px;
    border: 1px solid #45475a;
    min-height: 24px;
}
QComboBox:hover {
    border-color: #89b4fa;
}
QComboBox QAbstractItemView {
    background-color: #252839;
    color: #cdd6f4;
    selection-background-color: #89b4fa;
    selection-color: #1e1e2e;
    padding: 4px;
    border: 1px solid #45475a;
}
QCheckBox {
    color: #cdd6f4;
    spacing: 8px;
    font-weight: normal;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
    background-color: #313244;
    border: 1px solid #45475a;
}
QCheckBox::indicator:checked {
    background-color: #89b4fa;
    border-color: #89b4fa;
}
QLabel {
    color: #cdd6f4;
}
QLabel[role="field-label"] {
    color: #bac2de;
    font-weight: 600;
}
QLabel[role="value-badge"] {
    background-color: #1e1e2e;
    border: 1px solid #363a4f;
    border-radius: 4px;
    padding: 2px 6px;
    color: #89b4fa;
    font-weight: bold;
}
"""

WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WIN_RUN_VALUE = "DesktopSuite"

class _MpvScreenshotAdapter:
    """
    Normalizes ``screenshot_to_file(path, mode='window')`` across ``WinMpvIPC``
    and ``MpvIPC`` so DepthGenerator can grab 1:1 cropped frames on Windows.
    """

    def __init__(self, ipc: Any) -> None:
        self._ipc = ipc

    def screenshot_to_file(
        self,
        path: str | os.PathLike[str],
        mode: str = "window",
    ) -> bool:
        if self._ipc is None:
            return False
        if hasattr(self._ipc, "screenshot_to_file"):
            return bool(self._ipc.screenshot_to_file(path, mode=mode))
        dest = Path(os.fspath(path)).resolve()
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        if hasattr(self._ipc, "send_command"):
            res = self._ipc.send_command(["screenshot-to-file", str(dest), mode])
            return isinstance(res, dict) and res.get("error") == "success"
        return False

def get_windows_startup_dir() -> Path:
    """Return the Windows user startup directory."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"

def configure_windows_autostart(
    enabled: bool,
    winreg_mod: Any = None,
    startup_dir: Optional[Path] = None,
    command: Optional[str] = None,
) -> bool:
    """
    Configure Windows login autostart via HKCU\\...\\Run (REG_SZ) instead of
    dropping a WScript.Shell .vbs file into Startup, and remove any legacy .vbs.
    """
    legacy_vbs = (startup_dir or get_windows_startup_dir()) / "DesktopSuite.vbs"
    try:
        if legacy_vbs.is_file():
            legacy_vbs.unlink()
            log.info("Removed legacy startup script: %s", legacy_vbs)
    except Exception as exc:
        log.warning("Failed to remove legacy startup script %s: %s", legacy_vbs, exc)

    if winreg_mod is None:
        if sys.platform != "win32":
            return False
        import winreg as winreg_mod  # type: ignore[no-redef]

    if command is None:
        if getattr(sys, "frozen", False):
            command = f'"{sys.executable}" --daemon'
        else:
            main_py = Path(__file__).resolve().parent.parent / "main.py"
            command = f'"{sys.executable}" "{main_py}" --daemon'

    try:
        key = winreg_mod.CreateKeyEx(
            winreg_mod.HKEY_CURRENT_USER,
            WIN_RUN_KEY,
            0,
            winreg_mod.KEY_SET_VALUE,
        )
        try:
            if enabled:
                winreg_mod.SetValueEx(key, WIN_RUN_VALUE, 0, winreg_mod.REG_SZ, command)
                log.info("Enabled HKCU Run autostart: %s = %s", WIN_RUN_VALUE, command)
            else:
                try:
                    winreg_mod.DeleteValue(key, WIN_RUN_VALUE)
                    log.info("Removed HKCU Run autostart value: %s", WIN_RUN_VALUE)
                except FileNotFoundError:
                    pass
        finally:
            winreg_mod.CloseKey(key)
        return True
    except Exception as exc:
        log.warning("Failed to update HKCU Run autostart (enabled=%s): %s", enabled, exc)
        return False

class ControlCenterWindow(QMainWindow):
    """
    Full-featured Control Center GUI for DesktopSuite on Windows.
    """

    HOTKEY_ID = 1001
    QUIT_HOTKEY_ID = 1002

    # Thread-safe Qt signals for background DepthGenerator updates.
    _depth_progress_sig = pyqtSignal(str, float)
    _depth_done_sig = pyqtSignal(object)
    _depth_error_sig = pyqtSignal(object)

    def __init__(self, controller: Any) -> None:
        super().__init__()
        self.ctrl = controller
        self.cfg = controller.cfg
        self._building = True
        self._allow_close = False
        self._current_hotkey = self.cfg.get("wallpaper.shortcut", "Win + W (Default)")
        self._current_quit_hotkey = self.cfg.get("app.quit_shortcut", "Disabled")
        self._cfg_dirty = False
        self._depth_generator = DepthGenerator()
        self._depth_job: Optional[DepthGenerationJob] = None

        self._depth_progress_sig.connect(self._on_depth_progress_ui)
        self._depth_done_sig.connect(self._on_depth_complete_ui)
        self._depth_error_sig.connect(self._on_depth_error_ui)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(300)
        self._save_timer.timeout.connect(self._flush_cfg_save)

        self.setWindowTitle("Desktop Suite Control Center")
        app_icon = getattr(controller, "app_icon", None)
        if app_icon is not None and not app_icon.isNull():
            self.setWindowIcon(app_icon)

        # Screen-aware responsive sizing: never overflows 1366x768 work area
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        if avail is not None:
            init_w = min(650, max(500, avail.width() - 120))
            init_h = min(690, max(480, avail.height() - 48))
            self.resize(init_w, init_h)
            self.move(
                avail.x() + max(0, (avail.width() - init_w) // 2),
                avail.y() + max(0, (avail.height() - init_h) // 2),
            )
        else:
            self.resize(640, 660)
        self.setMinimumSize(460, 460)
        self.setStyleSheet(_WIN_DARK_QSS)

        central = QWidget(self)
        central.setObjectName("CentralWidget")
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(0)

        # Crisp segmented header bar (prevents Win7 QTabBar left/right text clipping)
        tab_header = QHBoxLayout()
        tab_header.setContentsMargins(0, 0, 0, 0)
        tab_header.setSpacing(4)

        self.btn_tab_wp = QPushButton("Live Wallpaper")
        self.btn_tab_wp.setProperty("tabBtn", "true")
        self.btn_tab_wp.setCheckable(True)
        self.btn_tab_wp.setChecked(True)
        self.btn_tab_wp.setMinimumWidth(0)
        self.btn_tab_wp.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        self.btn_tab_cv = QPushButton("Clock && Canvas")
        self.btn_tab_cv.setProperty("tabBtn", "true")
        self.btn_tab_cv.setCheckable(True)
        self.btn_tab_cv.setMinimumWidth(0)
        self.btn_tab_cv.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        self.btn_tab_app = QPushButton("App Settings")
        self.btn_tab_app.setProperty("tabBtn", "true")
        self.btn_tab_app.setCheckable(True)
        self.btn_tab_app.setMinimumWidth(0)
        self.btn_tab_app.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        self._tab_group = QButtonGroup(self)
        self._tab_group.setExclusive(True)
        self._tab_group.addButton(self.btn_tab_wp, 0)
        self._tab_group.addButton(self.btn_tab_cv, 1)
        self._tab_group.addButton(self.btn_tab_app, 2)

        tab_header.addWidget(self.btn_tab_wp, 1)
        tab_header.addWidget(self.btn_tab_cv, 1)
        tab_header.addWidget(self.btn_tab_app, 1)
        main_layout.addLayout(tab_header)

        tab_container = QFrame()
        tab_container.setObjectName("TabContainer")
        container_layout = QVBoxLayout(tab_container)
        container_layout.setContentsMargins(2, 4, 2, 4)
        container_layout.setSpacing(0)

        self.stack = QStackedWidget()
        container_layout.addWidget(self.stack)
        main_layout.addWidget(tab_container, 1)

        # Page 0: Live Wallpaper
        tab_wp, self.scroll_wp, self.content_wp, layout_wp = self._make_scroll_page("wp")
        self._build_wallpaper_tab(layout_wp)
        self.stack.addWidget(tab_wp)

        # Page 1: Clock & Canvas Studio
        tab_cv, self.scroll_cv, self.content_cv, layout_cv = self._make_scroll_page("cv")
        self._build_canvas_tab(layout_cv)
        self.stack.addWidget(tab_cv)

        # Page 2: App Settings
        tab_app, self.scroll_app, self.content_app, layout_app = self._make_scroll_page("app")
        self._build_app_settings_tab(layout_app)
        self.stack.addWidget(tab_app)

        self.btn_tab_wp.clicked.connect(lambda: self.select_tab(0))
        self.btn_tab_cv.clicked.connect(lambda: self.select_tab(1))
        self.btn_tab_app.clicked.connect(lambda: self.select_tab(2))

        self._building = False
        self.sync_ui_states()
        self.register_hotkeys()
        log.info(
            "ControlCenterWindow initialized (hotkey=%r, quit_hotkey=%r, theme=%r, video=%r, size=%dx%d)",
            self._current_hotkey,
            self._current_quit_hotkey,
            self.cfg.get("canvas.active_theme"),
            self.cfg.get("wallpaper.video_path"),
            self.width(),
            self.height(),
        )

    def _make_scroll_page(self, suffix: str) -> tuple[QWidget, QScrollArea, QWidget, QVBoxLayout]:
        tab = QWidget()
        tab.setObjectName(f"tab_{suffix}")
        scroll = QScrollArea()
        scroll.setObjectName(f"scroll_{suffix}")
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidgetResizable(True)
        scroll.viewport().setStyleSheet("background-color: #1e1e2e; border: none;")
        content = QWidget()
        content.setObjectName(f"content_{suffix}")
        lay = QVBoxLayout(content)
        lay.setSpacing(8)
        lay.setContentsMargins(8, 4, 10, 10)
        scroll.setWidget(content)
        tab_lay = QVBoxLayout(tab)
        tab_lay.setContentsMargins(0, 0, 0, 0)
        tab_lay.addWidget(scroll)
        return tab, scroll, content, lay

    def select_tab(self, idx: int) -> None:
        idx = max(0, min(idx, 2))
        btn = self._tab_group.button(idx)
        if btn is not None:
            btn.setChecked(True)
        self.stack.setCurrentIndex(idx)
        labels = ("Live Wallpaper", "Clock & Canvas", "App Settings")
        if not self._building:
            log.info("UI Tab switched -> %r (index=%d)", labels[idx], idx)

    # -----------------------------------------------------------------------
    # Native Event Handling for Global Win32 Hotkeys
    # -----------------------------------------------------------------------

    def nativeEvent(self, eventType, message) -> tuple[bool, int]:
        if eventType in (b"windows_generic_MSG", "windows_generic_MSG"):
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY:
                    if msg.wParam == self.HOTKEY_ID:
                        self._on_global_hotkey_triggered()
                        return True, 0
                    if msg.wParam == self.QUIT_HOTKEY_ID:
                        self._on_quit_hotkey_triggered()
                        return True, 0
            except Exception as exc:
                allowed, suppressed = get_rate_limiter().check("ui:nativeEvent", interval=5.0)
                if allowed:
                    log.warning("nativeEvent MSG handling error (suppressed=%d): %s", suppressed, exc)
        return super().nativeEvent(eventType, message)

    def register_hotkeys(self) -> None:
        self._register_global_hotkey(self._current_hotkey)
        self._register_quit_hotkey(self._current_quit_hotkey)

    def _unregister_all_hotkeys(self) -> None:
        try:
            user32 = ctypes.windll.user32
            hwnd = int(self.winId())
            user32.UnregisterHotKey(hwnd, self.HOTKEY_ID)
            user32.UnregisterHotKey(hwnd, self.QUIT_HOTKEY_ID)
        except Exception:
            pass

    def _register_win32_hotkey(
        self,
        hotkey_id: int,
        hotkey_name: str,
        presets: dict[str, Any],
        cfg_key: str,
        status_label: QLabel,
        disabled_text: str,
        active_suffix: str,
        log_name: str,
    ) -> tuple[bool, str]:
        """Shared Win32 RegisterHotKey helper for wallpaper toggle & quit shortcuts."""
        try:
            user32 = ctypes.windll.user32
            hwnd = int(self.winId())
            user32.UnregisterHotKey(hwnd, hotkey_id)

            if hotkey_name not in presets or hotkey_name == "Disabled":
                status_label.setText(disabled_text)
                status_label.setStyleSheet("color: #a6adc8; font-weight: normal;")
                if not self._building:
                    self.cfg.set(cfg_key, "Disabled")
                    self.cfg.save()
                log.info("%s disabled", log_name)
                return False, "Disabled"

            params = presets[hotkey_name]
            if params is None:
                return False, "Disabled"

            mods, vk = params
            if user32.RegisterHotKey(hwnd, hotkey_id, mods, vk):
                if not self._building:
                    self.cfg.set(cfg_key, hotkey_name)
                    self.cfg.save()
                status_label.setText(f"● Active: {hotkey_name} ({active_suffix})")
                status_label.setStyleSheet("color: #a6e3a1; font-weight: bold;")
                log.info("Registered %s: %s", log_name, hotkey_name)
                return True, hotkey_name

            status_label.setText(f"⚠ Could not bind {hotkey_name} (in use by another app)")
            status_label.setStyleSheet("color: #fab387; font-weight: bold;")
            log.warning("Could not register %s %s (Win32 err=%s)", log_name, hotkey_name, ctypes.GetLastError())
            return False, hotkey_name
        except Exception as exc:
            log.warning("RegisterHotKey (%s) exception: %s", log_name, exc)
            return False, hotkey_name

    def _register_global_hotkey(self, hotkey_name: str) -> bool:
        ok, resolved = self._register_win32_hotkey(
            self.HOTKEY_ID,
            hotkey_name,
            HOTKEY_PRESETS,
            "wallpaper.shortcut",
            self.lbl_hk_status,
            "● Hotkey Disabled",
            "press anywhere to toggle/kill",
            "global toggle hotkey",
        )
        self._current_hotkey = resolved
        return ok

    def _register_quit_hotkey(self, hotkey_name: str) -> bool:
        ok, resolved = self._register_win32_hotkey(
            self.QUIT_HOTKEY_ID,
            hotkey_name,
            QUIT_HOTKEY_PRESETS,
            "app.quit_shortcut",
            self.lbl_quit_hk_status,
            "● Quit Hotkey Disabled",
            "press anywhere to exit DesktopSuite",
            "global quit hotkey",
        )
        self._current_quit_hotkey = resolved
        return ok

    def _on_global_hotkey_triggered(self) -> None:
        """Toggles wallpaper playback or kills active video engine on global shortcut press."""
        log.info("Global hotkey triggered: %s", self._current_hotkey)
        if self.ctrl.engine.is_running():
            self.ctrl.stop_wallpaper()
            log.info("Global hotkey: Stopped / killed live wallpaper")
        else:
            self.ctrl.start_wallpaper()
            log.info("Global hotkey: Started live wallpaper")
        self.sync_ui_states()

    def _on_quit_hotkey_triggered(self) -> None:
        """Exit DesktopSuite completely when the global quit hotkey is pressed."""
        log.info("Global quit hotkey triggered: %s -> quitting DesktopSuite", self._current_quit_hotkey)
        if hasattr(self.ctrl, "quit_app"):
            self.ctrl.quit_app()
        else:
            self.force_close()

    def showEvent(self, event) -> None:
        log.info("ControlCenterWindow.showEvent()")
        self.sync_ui_states()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        log.info("ControlCenterWindow.hideEvent()")
        super().hideEvent(event)

    def _hide_to_tray_on_minimize(self) -> None:
        if self._allow_close:
            return
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.hide()
        notify = getattr(self.ctrl, "notify_tray_hidden", None)
        if callable(notify):
            notify("minimized")
        log.info("ControlCenterWindow minimized to notification tray")

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.WindowStateChange:
            minimized = self.isMinimized()
            log.info("ControlCenterWindow state changed -> minimized=%s", minimized)
            tray_ok = bool(getattr(self.ctrl, "is_tray_available", lambda: False)())
            if (
                minimized
                and not self._allow_close
                and tray_ok
                and bool(self.cfg.get("app.minimize_to_tray", False))
            ):
                QTimer.singleShot(0, self._hide_to_tray_on_minimize)
        super().changeEvent(event)

    def _schedule_cfg_save(self) -> None:
        self._cfg_dirty = True
        self._save_timer.start()

    def _flush_cfg_save(self) -> None:
        if self._save_timer.isActive():
            self._save_timer.stop()
        if self._cfg_dirty:
            self.cfg.save()
            self._cfg_dirty = False

    def _make_field_label(self, text: str, width: int = 98) -> QLabel:
        lbl = QLabel(text)
        lbl.setProperty("role", "field-label")
        lbl.setFixedWidth(width)
        return lbl

    def _make_value_badge(self, text: str, width: int = 52) -> QLabel:
        lbl = QLabel(text)
        lbl.setProperty("role", "value-badge")
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setFixedWidth(width)
        return lbl

    def force_close(self) -> None:
        """Force real window shutdown during application exit (bypasses close-to-tray)."""
        self._allow_close = True
        if self._depth_job is not None and not self._depth_job.done:
            self._depth_job.cancel()
        try:
            self._flush_cfg_save()
        except Exception:
            pass
        self._unregister_all_hotkeys()
        self.close()
        self.deleteLater()

    def closeEvent(self, event) -> None:
        """Hide to notification tray when close_to_tray is enabled, otherwise quit cleanly."""
        try:
            self._flush_cfg_save()
        except Exception:
            pass

        tray_ok = bool(getattr(self.ctrl, "is_tray_available", lambda: False)())
        close_to_tray = bool(self.cfg.get("app.close_to_tray", True))

        if not self._allow_close and tray_ok and close_to_tray:
            log.info("ControlCenterWindow.closeEvent() -> hiding to notification tray (app.close_to_tray=True)")
            event.ignore()
            self.hide()
            notify = getattr(self.ctrl, "notify_tray_hidden", None)
            if callable(notify):
                notify("closed")
            return

        log.info("ControlCenterWindow.closeEvent() -> closing Control Center (allow_close=%s)", self._allow_close)
        if self._depth_job is not None and not self._depth_job.done:
            self._depth_job.cancel()
        self._unregister_all_hotkeys()
        event.accept()
        if not self._allow_close and hasattr(self.ctrl, "quit_app"):
            QTimer.singleShot(0, self.ctrl.quit_app)

    # -----------------------------------------------------------------------
    # Tab 1: Live Wallpaper
    # -----------------------------------------------------------------------

    def _build_wallpaper_tab(self, layout: QVBoxLayout) -> None:
        # 1. Engine Controls
        grp_eng = QGroupBox("Engine Controls")
        v_eng = QVBoxLayout(grp_eng)
        v_eng.setSpacing(10)

        h_status = QHBoxLayout()
        h_status.addWidget(QLabel("Status:"))
        self.lbl_status = QLabel(" Stopped ")
        self.lbl_status.setStyleSheet("background-color: #45475a; border-radius: 8px; padding: 3px 10px; color: #cdd6f4; font-weight: bold;")
        h_status.addWidget(self.lbl_status)
        h_status.addStretch()
        v_eng.addLayout(h_status)

        # Row 1: Primary Controls (Start, Stop, Restart)
        h_btns_row1 = QHBoxLayout()
        h_btns_row1.setSpacing(8)

        btn_start = QPushButton("▶  Start")
        btn_start.setMinimumWidth(0)
        btn_start.setStyleSheet("""
            QPushButton {
                background-color: #89b4fa;
                color: #11111b;
                border-radius: 6px;
                padding: 8px 10px;
                font-weight: bold;
                font-size: 13px;
                border: none;
            }
            QPushButton:hover {
                background-color: #b4befe;
            }
            QPushButton:pressed {
                background-color: #74c7ec;
            }
        """)
        btn_start.clicked.connect(self._on_start)

        btn_stop = QPushButton("■  Stop")
        btn_stop.setMinimumWidth(0)
        btn_stop.setStyleSheet("""
            QPushButton {
                background-color: #f38ba8;
                color: #11111b;
                border-radius: 6px;
                padding: 8px 10px;
                font-weight: bold;
                font-size: 13px;
                border: none;
            }
            QPushButton:hover {
                background-color: #f5c2e7;
            }
            QPushButton:pressed {
                background-color: #eba0ac;
            }
        """)
        btn_stop.clicked.connect(self._on_stop)

        btn_restart = QPushButton("↻  Restart")
        btn_restart.setMinimumWidth(0)
        btn_restart.setStyleSheet("""
            QPushButton {
                background-color: #fab387;
                color: #11111b;
                border-radius: 6px;
                padding: 8px 10px;
                font-weight: bold;
                font-size: 13px;
                border: none;
            }
            QPushButton:hover {
                background-color: #f9e2af;
            }
            QPushButton:pressed {
                background-color: #f5a97f;
            }
        """)
        btn_restart.clicked.connect(self._on_restart)

        h_btns_row1.addWidget(btn_start, 1)
        h_btns_row1.addWidget(btn_stop, 1)
        h_btns_row1.addWidget(btn_restart, 1)
        v_eng.addLayout(h_btns_row1)

        # Row 2: Secondary / Safety Controls (Pause / Resume, Kill Wallpaper)
        h_btns_row2 = QHBoxLayout()
        h_btns_row2.setSpacing(8)

        btn_pause = QPushButton("⏸  Pause / Resume")
        btn_pause.setMinimumWidth(0)
        btn_pause.setStyleSheet("""
            QPushButton {
                background-color: #313244;
                color: #cdd6f4;
                border-radius: 6px;
                padding: 8px 10px;
                font-weight: bold;
                font-size: 12px;
                border: 1px solid #45475a;
            }
            QPushButton:hover {
                background-color: #45475a;
                border-color: #585b70;
            }
            QPushButton:pressed {
                background-color: #585b70;
            }
        """)
        btn_pause.clicked.connect(self._on_pause)

        btn_kill = QPushButton("✕  Kill Wallpaper")
        btn_kill.setMinimumWidth(0)
        btn_kill.setStyleSheet("""
            QPushButton {
                background-color: #e53935;
                color: #ffffff;
                border-radius: 6px;
                padding: 8px 10px;
                font-weight: bold;
                font-size: 12px;
                border: none;
            }
            QPushButton:hover {
                background-color: #ef5350;
            }
            QPushButton:pressed {
                background-color: #c62828;
            }
        """)
        btn_kill.setToolTip("Force terminate mpv process immediately")
        btn_kill.clicked.connect(self._on_kill)

        h_btns_row2.addWidget(btn_pause, 1)
        h_btns_row2.addWidget(btn_kill, 1)
        v_eng.addLayout(h_btns_row2)

        h_file = QHBoxLayout()
        h_file.setSpacing(8)
        h_file.addWidget(self._make_field_label("Video File:"))
        cur_video = self.cfg.get("wallpaper.video_path") or ""
        video_display = Path(cur_video).name if cur_video else "None selected"
        self.lbl_file = QLabel(video_display)
        self.lbl_file.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lbl_file.setToolTip(str(cur_video))
        self.lbl_file.setStyleSheet("color: #a6adc8; font-style: italic;")
        btn_browse = QPushButton("Browse...")
        btn_browse.setStyleSheet("""
            QPushButton {
                background-color: #313244;
                color: #cdd6f4;
                border-radius: 6px;
                padding: 6px 14px;
                font-weight: bold;
                border: 1px solid #45475a;
            }
            QPushButton:hover {
                background-color: #45475a;
            }
        """)
        btn_browse.clicked.connect(self._on_browse)
        h_file.addWidget(self.lbl_file, 1)
        h_file.addWidget(btn_browse)
        v_eng.addLayout(h_file)

        layout.addWidget(grp_eng)

        # 2. Playback Tuning
        grp_pb = QGroupBox("Playback")
        v_pb = QVBoxLayout(grp_pb)
        v_pb.setSpacing(10)

        # Volume
        h_vol = QHBoxLayout()
        h_vol.setSpacing(8)
        vol_val = int(self.cfg.get("wallpaper.volume") or 50)
        self.lbl_vol_val = self._make_value_badge(f"{vol_val}%")
        h_vol.addWidget(self._make_field_label("Volume:"))
        sl_vol = QSlider(Qt.Horizontal)
        sl_vol.setRange(0, 100)
        sl_vol.setValue(vol_val)
        sl_vol.valueChanged.connect(self._on_volume_changed)
        sl_vol.sliderReleased.connect(lambda: (self._flush_cfg_save(), log.info("UI Slider released: volume=%d%%", sl_vol.value())))
        h_vol.addWidget(sl_vol, 1)
        h_vol.addWidget(self.lbl_vol_val)
        v_pb.addLayout(h_vol)

        # Speed
        h_spd = QHBoxLayout()
        h_spd.setSpacing(8)
        spd_val = float(self.cfg.get("wallpaper.playback_speed") or 1.0)
        self.lbl_spd_val = self._make_value_badge(f"{spd_val:.2f}x")
        h_spd.addWidget(self._make_field_label("Speed:"))
        sl_spd = QSlider(Qt.Horizontal)
        sl_spd.setRange(25, 200)
        sl_spd.setValue(int(spd_val * 100))
        sl_spd.valueChanged.connect(self._on_speed_changed)
        sl_spd.sliderReleased.connect(lambda: (self._flush_cfg_save(), log.info("UI Slider released: speed=%.2fx", sl_spd.value() / 100.0)))
        h_spd.addWidget(sl_spd, 1)
        h_spd.addWidget(self.lbl_spd_val)
        v_pb.addLayout(h_spd)

        # Mute
        chk_mute = QCheckBox("Mute Video Audio")
        chk_mute.setChecked(bool(self.cfg.get("wallpaper.mute", True)))
        chk_mute.toggled.connect(self._on_mute_changed)
        v_pb.addWidget(chk_mute)

        layout.addWidget(grp_pb)

        # 3. Global Hotkey / Shortcut Manager
        grp_hk = QGroupBox("Keyboard Shortcut && Global Hotkey")
        v_hk = QVBoxLayout(grp_hk)
        v_hk.setSpacing(8)

        lbl_hk_desc = QLabel("System-wide hotkey to toggle or kill live wallpaper from any application or game.")
        lbl_hk_desc.setWordWrap(True)
        lbl_hk_desc.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lbl_hk_desc.setStyleSheet("color: #a6adc8; font-size: 11px;")
        v_hk.addWidget(lbl_hk_desc)

        h_hk_sel = QHBoxLayout()
        h_hk_sel.setSpacing(8)
        h_hk_sel.addWidget(self._make_field_label("Toggle Hotkey:"))
        self.cb_hotkey = QComboBox()
        self.cb_hotkey.setMinimumWidth(0)
        for k in HOTKEY_PRESETS.keys():
            self.cb_hotkey.addItem(k)
        cur_hk = self.cfg.get("wallpaper.shortcut") or "Win + W (Default)"
        if cur_hk in HOTKEY_PRESETS:
            self.cb_hotkey.setCurrentText(cur_hk)
        h_hk_sel.addWidget(self.cb_hotkey, 1)
        v_hk.addLayout(h_hk_sel)

        h_hk_btns = QHBoxLayout()
        h_hk_btns.setSpacing(8)
        btn_bind_hk = QPushButton("Bind Hotkey")
        btn_bind_hk.setMinimumWidth(0)
        btn_bind_hk.setStyleSheet("""
            QPushButton {
                background-color: #89b4fa;
                color: #11111b;
                border-radius: 6px;
                padding: 7px 12px;
                font-weight: bold;
                border: none;
            }
            QPushButton:hover {
                background-color: #b4befe;
            }
        """)
        btn_bind_hk.clicked.connect(lambda: self._register_global_hotkey(self.cb_hotkey.currentText()))
        btn_remove_hk = QPushButton("Disable Hotkey")
        btn_remove_hk.setMinimumWidth(0)
        btn_remove_hk.setStyleSheet("""
            QPushButton {
                background-color: #313244;
                color: #cdd6f4;
                border-radius: 6px;
                padding: 7px 12px;
                font-weight: bold;
                border: 1px solid #45475a;
            }
            QPushButton:hover {
                background-color: #45475a;
            }
        """)
        btn_remove_hk.clicked.connect(lambda: (self.cb_hotkey.setCurrentText("Disabled"), self._register_global_hotkey("Disabled")))
        h_hk_btns.addWidget(btn_bind_hk, 1)
        h_hk_btns.addWidget(btn_remove_hk, 1)
        v_hk.addLayout(h_hk_btns)

        self.lbl_hk_status = QLabel("● Initializing global hotkey...")
        self.lbl_hk_status.setWordWrap(True)
        self.lbl_hk_status.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.lbl_hk_status.setStyleSheet("color: #a6adc8; font-size: 11px;")
        v_hk.addWidget(self.lbl_hk_status)

        layout.addWidget(grp_hk)

        # 4. Behaviour & System Integration
        grp_beh = QGroupBox("Behaviour && System")
        v_beh = QVBoxLayout(grp_beh)
        v_beh.setSpacing(10)

        # Fit Mode
        h_fit = QHBoxLayout()
        h_fit.setSpacing(8)
        h_fit.addWidget(self._make_field_label("Screen Fit:"))
        cb_fit = QComboBox()
        cb_fit.setMinimumWidth(0)
        cb_fit.addItems(["Fill (Zoom / Crop)", "Fit (Letterbox)", "Stretch"])
        fit_map = {"fill": 0, "fit": 1, "stretch": 2}
        cb_fit.setCurrentIndex(fit_map.get(self.cfg.get("wallpaper.fit_mode"), 0))
        cb_fit.currentIndexChanged.connect(lambda i: self._on_fit_changed(["fill", "fit", "stretch"][i]))
        h_fit.addWidget(cb_fit, 1)
        v_beh.addLayout(h_fit)

        # Display Mode (multi-monitor handling)
        h_disp = QHBoxLayout()
        h_disp.setSpacing(8)
        h_disp.addWidget(self._make_field_label("Display Mode:"))
        cb_disp = QComboBox()
        cb_disp.setMinimumWidth(0)
        cb_disp.addItems(["Primary Monitor", "Secondary Monitor", "All Monitors (Duplicate)", "Span All Monitors"])
        disp_map = {"primary": 0, "secondary": 1, "all": 2, "span": 3}
        cb_disp.setCurrentIndex(disp_map.get(self.cfg.get("wallpaper.display_mode", "primary"), 0))
        cb_disp.currentIndexChanged.connect(lambda i: self._on_display_mode_changed(["primary", "secondary", "all", "span"][i]))
        h_disp.addWidget(cb_disp, 1)
        v_beh.addLayout(h_disp)

        # Auto-Pause
        h_ap = QHBoxLayout()
        h_ap.setSpacing(8)
        h_ap.addWidget(self._make_field_label("Auto-Pause:"))
        cb_ap = QComboBox()
        cb_ap.setMinimumWidth(0)
        cb_ap.addItems(["Focus (Any App)", "Maximized Only", "Off"])
        ap_map = {"focus": 0, "maximized": 1, "off": 2}
        cb_ap.setCurrentIndex(ap_map.get(self.cfg.get("wallpaper.autopause"), 0))
        cb_ap.currentIndexChanged.connect(lambda i: self._on_ap_changed(["focus", "maximized", "off"][i]))
        h_ap.addWidget(cb_ap, 1)
        v_beh.addLayout(h_ap)

        # FPS Limiter
        h_fps = QHBoxLayout()
        h_fps.setSpacing(8)
        h_fps.addWidget(self._make_field_label("FPS Limiter:"))
        cb_fps = QComboBox()
        cb_fps.setMinimumWidth(0)
        cb_fps.addItems(["Native (Uncapped)", "30 FPS", "24 FPS"])
        fps_map = {"native": 0, "30": 1, "24": 2}
        cb_fps.setCurrentIndex(fps_map.get(self.cfg.get("wallpaper.fps_limit"), 0))
        cb_fps.currentIndexChanged.connect(lambda i: self._on_fps_changed(["native", "30", "24"][i]))
        h_fps.addWidget(cb_fps, 1)
        v_beh.addLayout(h_fps)

        layout.addWidget(grp_beh)
        layout.addStretch()

    # -----------------------------------------------------------------------
    # Tab 2: Clock & Canvas Studio
    # -----------------------------------------------------------------------

    def _build_canvas_tab(self, layout: QVBoxLayout) -> None:
        # 1. Theme Selector
        grp_th = QGroupBox("Visual Theme")
        v_th = QVBoxLayout(grp_th)
        h_th = QHBoxLayout()
        h_th.setSpacing(8)
        h_th.addWidget(self._make_field_label("Theme:"))
        self.cb_theme = QComboBox()
        self.cb_theme.setMinimumWidth(0)
        theme_names = self.ctrl.registry.names()
        self.cb_theme.addItems(theme_names)
        cur_th = self.cfg.get("canvas.active_theme") or "Mond Minimal"
        if cur_th in theme_names:
            self.cb_theme.setCurrentText(cur_th)
        self.cb_theme.currentTextChanged.connect(self._on_theme_changed)
        h_th.addWidget(self.cb_theme, 1)
        v_th.addLayout(h_th)
        layout.addWidget(grp_th)

        # 2. Components Visibility
        grp_cmp = QGroupBox("Components")
        v_cmp = QVBoxLayout(grp_cmp)
        v_cmp.setSpacing(8)

        chk_clk = QCheckBox("Show Clock")
        chk_clk.setChecked(bool(self.cfg.get("canvas.clock_enabled", True)))
        chk_clk.toggled.connect(lambda v: self._set_canvas_cfg("canvas.clock_enabled", v))
        v_cmp.addWidget(chk_clk)

        chk_dt = QCheckBox("Show Date")
        chk_dt.setChecked(bool(self.cfg.get("canvas.date_enabled", True)))
        chk_dt.toggled.connect(lambda v: self._set_canvas_cfg("canvas.date_enabled", v))
        v_cmp.addWidget(chk_dt)

        chk_vis = QCheckBox("Show Audio Visualizer")
        chk_vis.setChecked(bool(self.cfg.get("canvas.visualizer_enabled", True)))
        chk_vis.toggled.connect(lambda v: self._set_canvas_cfg("canvas.visualizer_enabled", v))
        v_cmp.addWidget(chk_vis)
        layout.addWidget(grp_cmp)

        # 3. Decoupled RGB Colors with Live Swatches
        grp_col = QGroupBox("Decoupled Component Colors")
        v_col = QVBoxLayout(grp_col)
        v_col.setSpacing(8)

        self.btn_col_clk = QPushButton()
        self._update_color_button(self.btn_col_clk, self.cfg.get("canvas.clock_color") or "#FFFFFF", "Clock Color")
        self.btn_col_clk.clicked.connect(lambda: self._pick_color("canvas.clock_color", self.btn_col_clk, "Clock Color"))
        v_col.addWidget(self.btn_col_clk)

        self.btn_col_dt = QPushButton()
        self._update_color_button(self.btn_col_dt, self.cfg.get("canvas.date_color") or "#D0D0D0", "Date Color")
        self.btn_col_dt.clicked.connect(lambda: self._pick_color("canvas.date_color", self.btn_col_dt, "Date Color"))
        v_col.addWidget(self.btn_col_dt)

        self.btn_col_vis = QPushButton()
        self._update_color_button(self.btn_col_vis, self.cfg.get("canvas.visualizer_color") or "#FFFFFF", "Visualizer Color")
        self.btn_col_vis.clicked.connect(lambda: self._pick_color("canvas.visualizer_color", self.btn_col_vis, "Visualizer Color"))
        v_col.addWidget(self.btn_col_vis)

        layout.addWidget(grp_col)

        # 4. Scaling, Opacity & Intensity
        grp_sc = QGroupBox("Scaling && Appearance")
        v_sc = QVBoxLayout(grp_sc)
        v_sc.setSpacing(10)

        # Background Opacity
        h_op = QHBoxLayout()
        h_op.setSpacing(8)
        h_op.addWidget(self._make_field_label("BG Opacity:"))
        op_val = float(self.cfg.get("canvas.background_opacity") or 0.0)
        self.lbl_op_val = self._make_value_badge(f"{int(op_val * 100)}%")
        sl_op = QSlider(Qt.Horizontal)
        sl_op.setRange(0, 100)
        sl_op.setValue(int(op_val * 100))
        sl_op.valueChanged.connect(self._on_opacity_changed)
        sl_op.sliderReleased.connect(lambda: (self._flush_cfg_save(), log.info("UI Slider released: background_opacity=%d%%", sl_op.value())))
        h_op.addWidget(sl_op, 1)
        h_op.addWidget(self.lbl_op_val)
        v_sc.addLayout(h_op)

        # Master Scale
        h_msc = QHBoxLayout()
        h_msc.setSpacing(8)
        h_msc.addWidget(self._make_field_label("Master Scale:"))
        msc_val = float(self.cfg.get("canvas.scale") or 1.0)
        self.lbl_msc_val = self._make_value_badge(f"{msc_val:.2f}x")
        sl_msc = QSlider(Qt.Horizontal)
        sl_msc.setRange(20, 400)
        sl_msc.setValue(max(20, min(400, int(round(msc_val * 100)))))
        sl_msc.valueChanged.connect(self._on_scale_changed)
        sl_msc.sliderReleased.connect(lambda: (self._flush_cfg_save(), log.info("UI Slider released: master_scale=%.2fx", sl_msc.value() / 100.0)))
        h_msc.addWidget(sl_msc, 1)
        h_msc.addWidget(self.lbl_msc_val)
        v_sc.addLayout(h_msc)

        # Visualizer Intensity
        h_int = QHBoxLayout()
        h_int.setSpacing(8)
        h_int.addWidget(self._make_field_label("Vis Intensity:"))
        int_val = float(self.cfg.get("canvas.visualizer_intensity") or 0.65)
        self.lbl_int_val = self._make_value_badge(f"{int(int_val * 100)}%")
        sl_int = QSlider(Qt.Horizontal)
        sl_int.setRange(10, 200)
        sl_int.setValue(int(int_val * 100))
        sl_int.valueChanged.connect(self._on_intensity_changed)
        sl_int.sliderReleased.connect(lambda: (self._flush_cfg_save(), log.info("UI Slider released: visualizer_intensity=%d%%", sl_int.value())))
        h_int.addWidget(sl_int, 1)
        h_int.addWidget(self.lbl_int_val)
        v_sc.addLayout(h_int)

        # Text Drop Shadow Toggle
        self.chk_text_shadow = QCheckBox("Text Drop Shadow")
        self.chk_text_shadow.setToolTip(
            "Adds a subtle dark drop shadow behind clock and date text for legibility over bright video frames"
        )
        self.chk_text_shadow.setChecked(bool(self.cfg.get("canvas.text_shadow", True)))
        self.chk_text_shadow.toggled.connect(lambda v: self._set_canvas_cfg("canvas.text_shadow", v))
        v_sc.addWidget(self.chk_text_shadow)

        # Independent Scales Toggle
        self.chk_ind = QCheckBox("Independent Element Scaling")
        self.chk_ind.setChecked(bool(self.cfg.get("canvas.independent_scales", False)))
        self.chk_ind.toggled.connect(self._on_independent_toggled)
        v_sc.addWidget(self.chk_ind)

        # Clock Scale Slider
        self.box_clk_sc = QWidget()
        h_csc = QHBoxLayout(self.box_clk_sc)
        h_csc.setContentsMargins(0, 0, 0, 0)
        h_csc.setSpacing(8)
        h_csc.addWidget(self._make_field_label("  Clock Scale:"))
        clk_sc = float(self.cfg.get("canvas.clock_scale") or 1.0)
        self.lbl_clk_sc = self._make_value_badge(f"{clk_sc:.2f}x")
        self.sl_clk_sc = QSlider(Qt.Horizontal)
        self.sl_clk_sc.setRange(20, 500)
        self.sl_clk_sc.setValue(max(20, min(500, int(round(clk_sc * 100)))))
        self.sl_clk_sc.valueChanged.connect(lambda v: self._on_elem_scale_changed("clock", v, self.lbl_clk_sc))
        self.sl_clk_sc.sliderReleased.connect(lambda: (self._flush_cfg_save(), log.info("UI Slider released: clock_scale=%.2fx", self.sl_clk_sc.value() / 100.0)))
        h_csc.addWidget(self.sl_clk_sc, 1)
        h_csc.addWidget(self.lbl_clk_sc)
        v_sc.addWidget(self.box_clk_sc)

        # Date Scale Slider
        self.box_dt_sc = QWidget()
        h_dsc = QHBoxLayout(self.box_dt_sc)
        h_dsc.setContentsMargins(0, 0, 0, 0)
        h_dsc.setSpacing(8)
        h_dsc.addWidget(self._make_field_label("  Date Scale:"))
        dt_sc = float(self.cfg.get("canvas.date_scale") or 1.0)
        self.lbl_dt_sc = self._make_value_badge(f"{dt_sc:.2f}x")
        self.sl_dt_sc = QSlider(Qt.Horizontal)
        self.sl_dt_sc.setRange(20, 500)
        self.sl_dt_sc.setValue(max(20, min(500, int(round(dt_sc * 100)))))
        self.sl_dt_sc.valueChanged.connect(lambda v: self._on_elem_scale_changed("date", v, self.lbl_dt_sc))
        self.sl_dt_sc.sliderReleased.connect(lambda: (self._flush_cfg_save(), log.info("UI Slider released: date_scale=%.2fx", self.sl_dt_sc.value() / 100.0)))
        h_dsc.addWidget(self.sl_dt_sc, 1)
        h_dsc.addWidget(self.lbl_dt_sc)
        v_sc.addWidget(self.box_dt_sc)

        # Visualizer Scale Slider
        self.box_vis_sc = QWidget()
        h_vsc = QHBoxLayout(self.box_vis_sc)
        h_vsc.setContentsMargins(0, 0, 0, 0)
        h_vsc.setSpacing(8)
        h_vsc.addWidget(self._make_field_label("  Vis Scale:"))
        vis_sc = float(self.cfg.get("canvas.visualizer_scale") or 1.0)
        self.lbl_vis_sc = self._make_value_badge(f"{vis_sc:.2f}x")
        self.sl_vis_sc = QSlider(Qt.Horizontal)
        self.sl_vis_sc.setRange(20, 500)
        self.sl_vis_sc.setValue(max(20, min(500, int(round(vis_sc * 100)))))
        self.sl_vis_sc.valueChanged.connect(lambda v: self._on_elem_scale_changed("visualizer", v, self.lbl_vis_sc))
        self.sl_vis_sc.sliderReleased.connect(lambda: (self._flush_cfg_save(), log.info("UI Slider released: visualizer_scale=%.2fx", self.sl_vis_sc.value() / 100.0)))
        h_vsc.addWidget(self.sl_vis_sc, 1)
        h_vsc.addWidget(self.lbl_vis_sc)
        v_sc.addWidget(self.box_vis_sc)

        self._update_independent_visibility(self.chk_ind.isChecked())
        layout.addWidget(grp_sc)

        # 5. Depth Effect (iOS / Android Foreground Occlusion)
        grp_depth = QGroupBox("Depth Effect (Foreground Occlusion)")
        v_depth = QVBoxLayout(grp_depth)
        v_depth.setSpacing(10)

        lbl_depth_desc = QLabel(
            "Tuck the clock, date, and audio visualizer cleanly behind mountains, cars, "
            "or foreground subjects using a cached depth map or custom PNG mask."
        )
        lbl_depth_desc.setWordWrap(True)
        lbl_depth_desc.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lbl_depth_desc.setStyleSheet("color: #a6adc8; font-size: 11px;")
        v_depth.addWidget(lbl_depth_desc)

        self.chk_depth_enabled = QCheckBox("Enable Depth Effect")
        self.chk_depth_enabled.setChecked(bool(self.cfg.get("canvas.depth_enabled", False)))
        self.chk_depth_enabled.toggled.connect(self._on_depth_enabled_toggled)
        v_depth.addWidget(self.chk_depth_enabled)

        h_dmask = QHBoxLayout()
        h_dmask.setSpacing(8)
        h_dmask.addWidget(self._make_field_label("Active Mask:"))
        cur_mask = str(self.cfg.get("canvas.depth_mask_path") or "")
        mask_display = Path(cur_mask).name if cur_mask else "None loaded"
        self.lbl_depth_mask = QLabel(mask_display)
        self.lbl_depth_mask.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lbl_depth_mask.setToolTip(cur_mask)
        self.lbl_depth_mask.setStyleSheet("color: #a6adc8; font-style: italic;")
        h_dmask.addWidget(self.lbl_depth_mask, 1)
        v_depth.addLayout(h_dmask)

        self.btn_depth_gen = QPushButton("✨  Generate Depth Map")
        self.btn_depth_gen.setMinimumWidth(0)
        self._apply_depth_gen_btn_style(running=False)
        self.btn_depth_gen.clicked.connect(self._on_generate_depth_clicked)
        v_depth.addWidget(self.btn_depth_gen)

        self.btn_depth_import = QPushButton("Import Custom Mask / Depth Map...")
        self.btn_depth_import.setMinimumWidth(0)
        self.btn_depth_import.clicked.connect(self._on_import_depth_mask)
        v_depth.addWidget(self.btn_depth_import)

        self.lbl_depth_status = QLabel("Ready — generate from active wallpaper or import any PNG mask.")
        self.lbl_depth_status.setWordWrap(True)
        self.lbl_depth_status.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.lbl_depth_status.setStyleSheet("color: #a6adc8; font-size: 11px;")
        v_depth.addWidget(self.lbl_depth_status)

        # Per-widget depth targets (default Clock only so Date/Visualizer stay visible over grass/hills)
        h_dtgt = QHBoxLayout()
        h_dtgt.setSpacing(10)
        h_dtgt.addWidget(self._make_field_label("Apply To:"))
        self.chk_depth_clock = QCheckBox("Clock")
        self.chk_depth_clock.setChecked(bool(self.cfg.get("canvas.depth_clock", True)))
        self.chk_depth_clock.toggled.connect(lambda v: self._set_canvas_cfg("canvas.depth_clock", v))
        self.chk_depth_date = QCheckBox("Date")
        self.chk_depth_date.setChecked(bool(self.cfg.get("canvas.depth_date", False)))
        self.chk_depth_date.toggled.connect(lambda v: self._set_canvas_cfg("canvas.depth_date", v))
        self.chk_depth_vis = QCheckBox("Vis")
        self.chk_depth_vis.setToolTip("Apply depth mask to the audio visualizer")
        self.chk_depth_vis.setChecked(bool(self.cfg.get("canvas.depth_visualizer", False)))
        self.chk_depth_vis.toggled.connect(lambda v: self._set_canvas_cfg("canvas.depth_visualizer", v))
        h_dtgt.addWidget(self.chk_depth_clock)
        h_dtgt.addWidget(self.chk_depth_date)
        h_dtgt.addWidget(self.chk_depth_vis)
        h_dtgt.addStretch()
        v_depth.addLayout(h_dtgt)

        # Depth Cutoff (0 - 255)
        raw_cutoff = self.cfg.get("canvas.depth_cutoff")
        cutoff_val = int(round(float(raw_cutoff))) if raw_cutoff is not None else 128
        cutoff_val = max(0, min(255, cutoff_val))
        h_cut = QHBoxLayout()
        h_cut.setSpacing(8)
        h_cut.addWidget(self._make_field_label("Depth Cutoff:"))
        self.lbl_depth_cutoff_val = self._make_value_badge(str(cutoff_val))
        self.sl_depth_cutoff = QSlider(Qt.Horizontal)
        self.sl_depth_cutoff.setRange(0, 255)
        self.sl_depth_cutoff.setToolTip("Low = tuck behind distant mountains/horizon; High = tuck only behind close subjects")
        self.sl_depth_cutoff.setValue(cutoff_val)
        self.sl_depth_cutoff.valueChanged.connect(self._on_depth_cutoff_changed)
        self.sl_depth_cutoff.sliderReleased.connect(
            lambda: (self._flush_cfg_save(), log.info("UI Slider released: depth_cutoff=%d", self.sl_depth_cutoff.value()))
        )
        h_cut.addWidget(self.sl_depth_cutoff, 1)
        h_cut.addWidget(self.lbl_depth_cutoff_val)
        v_depth.addLayout(h_cut)

        # Edge Feather (0 - 30)
        raw_feather = self.cfg.get("canvas.depth_feather")
        feather_val = int(round(float(raw_feather))) if raw_feather is not None else 6
        feather_val = max(0, min(30, feather_val))
        h_fea = QHBoxLayout()
        h_fea.setSpacing(8)
        h_fea.addWidget(self._make_field_label("Edge Feather:"))
        self.lbl_depth_feather_val = self._make_value_badge(f"{feather_val}px")
        self.sl_depth_feather = QSlider(Qt.Horizontal)
        self.sl_depth_feather.setRange(0, 30)
        self.sl_depth_feather.setValue(feather_val)
        self.sl_depth_feather.valueChanged.connect(self._on_depth_feather_changed)
        self.sl_depth_feather.sliderReleased.connect(
            lambda: (self._flush_cfg_save(), log.info("UI Slider released: depth_feather=%d", self.sl_depth_feather.value()))
        )
        h_fea.addWidget(self.sl_depth_feather, 1)
        h_fea.addWidget(self.lbl_depth_feather_val)
        v_depth.addLayout(h_fea)

        # Mask Strength (0 - 100%)
        raw_strength = self.cfg.get("canvas.depth_strength")
        strength_pct = int(round(float(raw_strength) * 100.0)) if raw_strength is not None else 100
        strength_pct = max(0, min(100, strength_pct))
        h_str = QHBoxLayout()
        h_str.setSpacing(8)
        h_str.addWidget(self._make_field_label("Mask Strength:"))
        self.lbl_depth_strength_val = self._make_value_badge(f"{strength_pct}%")
        self.sl_depth_strength = QSlider(Qt.Horizontal)
        self.sl_depth_strength.setRange(0, 100)
        self.sl_depth_strength.setValue(strength_pct)
        self.sl_depth_strength.valueChanged.connect(self._on_depth_strength_changed)
        self.sl_depth_strength.sliderReleased.connect(
            lambda: (self._flush_cfg_save(), log.info("UI Slider released: depth_strength=%d%%", self.sl_depth_strength.value()))
        )
        h_str.addWidget(self.sl_depth_strength, 1)
        h_str.addWidget(self.lbl_depth_strength_val)
        v_depth.addLayout(h_str)

        # Invert Depth
        self.chk_depth_invert = QCheckBox("Invert Depth Polarity")
        self.chk_depth_invert.setToolTip(
            "Flip near/far depth polarity if a depth map masks the background instead of the foreground"
        )
        self.chk_depth_invert.setChecked(bool(self.cfg.get("canvas.depth_invert", False)))
        self.chk_depth_invert.toggled.connect(lambda v: self._set_canvas_cfg("canvas.depth_invert", v))
        v_depth.addWidget(self.chk_depth_invert)

        layout.addWidget(grp_depth)

        # 6. Interactive Drag-and-Drop Positioning
        grp_drag = QGroupBox("Layout && Positioning")
        v_drag = QVBoxLayout(grp_drag)
        v_drag.setSpacing(10)

        lbl_drag_desc = QLabel("Unlock the canvas to drag Clock, Date, and Visualizer freely on the desktop. Lock to save positions.")
        lbl_drag_desc.setWordWrap(True)
        lbl_drag_desc.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lbl_drag_desc.setStyleSheet("color: #a6adc8; font-size: 11px;")
        v_drag.addWidget(lbl_drag_desc)

        h_drag_btns = QHBoxLayout()
        h_drag_btns.setSpacing(8)
        self.btn_drag = QPushButton("Unlock Drag Mode")
        self.btn_drag.setMinimumWidth(0)
        self.btn_drag.setStyleSheet("""
            QPushButton {
                background-color: #00acc1;
                color: #ffffff;
                font-weight: bold;
                padding: 9px 12px;
                border-radius: 6px;
                font-size: 13px;
                border: 1px solid #26c6da;
            }
            QPushButton:hover {
                background-color: #00bcd4;
            }
        """)
        self.btn_drag.clicked.connect(self._on_toggle_drag)

        btn_reset = QPushButton("↻  Reset Center Layout")
        btn_reset.setMinimumWidth(0)
        btn_reset.setStyleSheet("""
            QPushButton {
                background-color: #313244;
                color: #cdd6f4;
                font-weight: bold;
                padding: 9px 12px;
                border-radius: 6px;
                font-size: 12px;
                border: 1px solid #45475a;
            }
            QPushButton:hover {
                background-color: #45475a;
            }
        """)
        btn_reset.clicked.connect(self._on_reset_layout)

        h_drag_btns.addWidget(self.btn_drag, 1)
        h_drag_btns.addWidget(btn_reset, 1)
        v_drag.addLayout(h_drag_btns)

        layout.addWidget(grp_drag)
        layout.addStretch()

    # -----------------------------------------------------------------------
    # Tab 3: App Settings & Notification Tray
    # -----------------------------------------------------------------------

    def _build_app_settings_tab(self, layout: QVBoxLayout) -> None:
        # 1. Notification Tray & Window Behavior
        grp_tray = QGroupBox("Notification Tray && Window Behavior")
        v_tray = QVBoxLayout(grp_tray)
        v_tray.setSpacing(10)

        lbl_tray_desc = QLabel(
            "Keep DesktopSuite running silently in the Windows notification tray when closing or minimizing Control Center."
        )
        lbl_tray_desc.setWordWrap(True)
        lbl_tray_desc.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lbl_tray_desc.setStyleSheet("color: #a6adc8; font-size: 11px;")
        v_tray.addWidget(lbl_tray_desc)

        chk_close_tray = QCheckBox("Close (X) hides to notification tray")
        chk_close_tray.setChecked(bool(self.cfg.get("app.close_to_tray", True)))
        chk_close_tray.toggled.connect(lambda v: self._on_app_flag_toggled("app.close_to_tray", v))
        v_tray.addWidget(chk_close_tray)

        chk_min_tray = QCheckBox("Minimize (_) hides to notification tray")
        chk_min_tray.setChecked(bool(self.cfg.get("app.minimize_to_tray", False)))
        chk_min_tray.toggled.connect(lambda v: self._on_app_flag_toggled("app.minimize_to_tray", v))
        v_tray.addWidget(chk_min_tray)

        chk_start_min = QCheckBox("Start minimized in notification tray")
        chk_start_min.setChecked(bool(self.cfg.get("app.start_minimized", False)))
        chk_start_min.toggled.connect(lambda v: self._on_app_flag_toggled("app.start_minimized", v))
        v_tray.addWidget(chk_start_min)

        chk_auto = QCheckBox("Launch DesktopSuite on Windows Login")
        chk_auto.setChecked(bool(self.cfg.get("wallpaper.autostart", False)))
        chk_auto.toggled.connect(self._on_autostart_toggled)
        v_tray.addWidget(chk_auto)

        lbl_tray_hint = QLabel("Tip: Right-click the tray icon anytime for Pause/Restart controls or Exit DesktopSuite.")
        lbl_tray_hint.setWordWrap(True)
        lbl_tray_hint.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lbl_tray_hint.setStyleSheet("color: #89b4fa; font-size: 11px;")
        v_tray.addWidget(lbl_tray_hint)

        layout.addWidget(grp_tray)

        # 2. Global Quit App Shortcut
        grp_quit_hk = QGroupBox("Global Quit Application Shortcut")
        v_qhk = QVBoxLayout(grp_quit_hk)
        v_qhk.setSpacing(8)

        lbl_qhk_desc = QLabel(
            "System-wide shortcut to completely exit DesktopSuite (stops wallpaper, clock overlay, and tray icon)."
        )
        lbl_qhk_desc.setWordWrap(True)
        lbl_qhk_desc.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lbl_qhk_desc.setStyleSheet("color: #a6adc8; font-size: 11px;")
        v_qhk.addWidget(lbl_qhk_desc)

        h_qhk_sel = QHBoxLayout()
        h_qhk_sel.setSpacing(8)
        h_qhk_sel.addWidget(self._make_field_label("Quit Hotkey:"))
        self.cb_quit_hotkey = QComboBox()
        self.cb_quit_hotkey.setMinimumWidth(0)
        for k in QUIT_HOTKEY_PRESETS.keys():
            self.cb_quit_hotkey.addItem(k)
        cur_qhk = self.cfg.get("app.quit_shortcut") or "Disabled"
        if cur_qhk in QUIT_HOTKEY_PRESETS:
            self.cb_quit_hotkey.setCurrentText(cur_qhk)
        h_qhk_sel.addWidget(self.cb_quit_hotkey, 1)
        v_qhk.addLayout(h_qhk_sel)

        h_qhk_btns = QHBoxLayout()
        h_qhk_btns.setSpacing(8)
        btn_bind_qhk = QPushButton("Bind Quit Key")
        btn_bind_qhk.setMinimumWidth(0)
        btn_bind_qhk.setStyleSheet("""
            QPushButton {
                background-color: #89b4fa;
                color: #11111b;
                border-radius: 6px;
                padding: 7px 12px;
                font-weight: bold;
                border: none;
            }
            QPushButton:hover {
                background-color: #b4befe;
            }
        """)
        btn_bind_qhk.clicked.connect(lambda: self._register_quit_hotkey(self.cb_quit_hotkey.currentText()))

        btn_disable_qhk = QPushButton("Disable")
        btn_disable_qhk.setMinimumWidth(0)
        btn_disable_qhk.clicked.connect(
            lambda: (self.cb_quit_hotkey.setCurrentText("Disabled"), self._register_quit_hotkey("Disabled"))
        )

        h_qhk_btns.addWidget(btn_bind_qhk, 1)
        h_qhk_btns.addWidget(btn_disable_qhk, 1)
        v_qhk.addLayout(h_qhk_btns)

        self.lbl_quit_hk_status = QLabel("● Quit Hotkey Disabled")
        self.lbl_quit_hk_status.setWordWrap(True)
        self.lbl_quit_hk_status.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.lbl_quit_hk_status.setStyleSheet("color: #a6adc8; font-size: 11px;")
        v_qhk.addWidget(self.lbl_quit_hk_status)

        layout.addWidget(grp_quit_hk)

        # 3. Application Controls & Diagnostics
        grp_app_act = QGroupBox("Application Controls && Diagnostics")
        v_act = QVBoxLayout(grp_app_act)
        v_act.setSpacing(8)

        h_act_btns = QHBoxLayout()
        h_act_btns.setSpacing(8)

        btn_hide_tray = QPushButton("Hide to Tray")
        btn_hide_tray.setMinimumWidth(0)
        btn_hide_tray.clicked.connect(self._on_hide_to_tray_clicked)

        btn_open_logs = QPushButton("Open Logs Folder")
        btn_open_logs.setMinimumWidth(0)
        btn_open_logs.clicked.connect(self._on_open_logs_dir)

        btn_exit_app = QPushButton("✕  Exit DesktopSuite")
        btn_exit_app.setMinimumWidth(0)
        btn_exit_app.setStyleSheet("""
            QPushButton {
                background-color: #e53935;
                color: #ffffff;
                border-radius: 6px;
                padding: 8px 10px;
                font-weight: bold;
                border: none;
            }
            QPushButton:hover {
                background-color: #ef5350;
            }
        """)
        btn_exit_app.clicked.connect(self._on_quit_hotkey_triggered)

        h_act_btns.addWidget(btn_hide_tray, 1)
        h_act_btns.addWidget(btn_open_logs, 1)
        v_act.addLayout(h_act_btns)
        v_act.addWidget(btn_exit_app)

        layout.addWidget(grp_app_act)
        layout.addStretch()

    def _on_app_flag_toggled(self, key: str, enabled: bool) -> None:
        log.info("UI Change: %s=%s", key, enabled)
        self.cfg.set(key, enabled)
        self.cfg.save()

    def _on_hide_to_tray_clicked(self) -> None:
        tray_ok = bool(getattr(self.ctrl, "is_tray_available", lambda: False)())
        if tray_ok:
            log.info("UI Action: Hide to notification tray")
            self.hide()
            notify = getattr(self.ctrl, "notify_tray_hidden", None)
            if callable(notify):
                notify("minimized")
        else:
            log.info("UI Action: System tray unavailable -> minimizing window")
            self.showMinimized()

    def _on_open_logs_dir(self) -> None:
        log_dir = get_log_dir()
        log.info("UI Action: Open Logs Folder (%s)", log_dir)
        try:
            if sys.platform == "win32":
                os.startfile(str(log_dir))
        except Exception as exc:
            log.warning("Failed to open logs dir %s: %s", log_dir, exc)

    def sync_ui_states(self) -> None:
        """Keep status pill and drag toggle button synced with external/tray actions."""
        self._update_engine_status()
        editing = bool(getattr(self.ctrl, "canvas", None) and getattr(self.ctrl.canvas, "_edit_mode", False))
        self._apply_drag_btn_style(editing)

    # -----------------------------------------------------------------------
    # Depth Effect Helpers & Callbacks
    # -----------------------------------------------------------------------

    def _apply_depth_gen_btn_style(self, running: bool) -> None:
        if running:
            self.btn_depth_gen.setText("■  Cancel Generation")
            self.btn_depth_gen.setStyleSheet("""
                QPushButton {
                    background-color: #f38ba8;
                    color: #11111b;
                    border-radius: 6px;
                    padding: 7px 12px;
                    font-weight: bold;
                    border: none;
                }
                QPushButton:hover {
                    background-color: #f5c2e7;
                }
            """)
        else:
            self.btn_depth_gen.setText("✨  Generate Depth Map")
            self.btn_depth_gen.setStyleSheet("""
                QPushButton {
                    background-color: #89b4fa;
                    color: #11111b;
                    border-radius: 6px;
                    padding: 7px 12px;
                    font-weight: bold;
                    border: none;
                }
                QPushButton:hover {
                    background-color: #b4befe;
                }
            """)

    def _on_depth_enabled_toggled(self, enabled: bool) -> None:
        if self._building:
            return
        self._set_canvas_cfg("canvas.depth_enabled", enabled)

    def _on_depth_cutoff_changed(self, val: int) -> None:
        self.lbl_depth_cutoff_val.setText(str(val))
        if self._building:
            return
        allowed, _ = get_rate_limiter().check("ui:slider:depth_cutoff", interval=0.5)
        self._set_canvas_cfg("canvas.depth_cutoff", int(val), quiet=not allowed, defer_save=True)

    def _on_depth_feather_changed(self, val: int) -> None:
        self.lbl_depth_feather_val.setText(f"{val}px")
        if self._building:
            return
        allowed, _ = get_rate_limiter().check("ui:slider:depth_feather", interval=0.5)
        self._set_canvas_cfg("canvas.depth_feather", int(val), quiet=not allowed, defer_save=True)

    def _on_depth_strength_changed(self, val: int) -> None:
        self.lbl_depth_strength_val.setText(f"{val}%")
        if self._building:
            return
        strength = round(val / 100.0, 3)
        allowed, _ = get_rate_limiter().check("ui:slider:depth_strength", interval=0.5)
        self._set_canvas_cfg("canvas.depth_strength", strength, quiet=not allowed, defer_save=True)

    def _on_import_depth_mask(self) -> None:
        log.info("UI Action: Click Import Custom Mask / Depth Map")
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Depth Map or Foreground Mask Image",
            "",
            "Image Files (*.png *.jpg *.jpeg *.bmp *.webp);;All Files (*.*)",
        )
        if not path:
            log.info("UI Import Custom Mask cancelled")
            return

        log.info("UI Custom Depth Mask selected: %s", path)
        self.lbl_depth_mask.setText(Path(path).name)
        self.lbl_depth_mask.setToolTip(path)
        self.lbl_depth_status.setText(f"● Loaded custom mask: {Path(path).name}")
        self.lbl_depth_status.setStyleSheet("color: #a6e3a1; font-size: 11px;")

        self.cfg.set("canvas.depth_mask_path", path)
        self.cfg.set("canvas.depth_enabled", True)
        self.cfg.save()

        self._building = True
        self.chk_depth_enabled.setChecked(True)
        self._building = False
        self.ctrl.reload_canvas()

    def _resolve_win_mpv_ipc(self) -> Optional[_MpvScreenshotAdapter]:
        engine = self.ctrl.engine
        ipc = getattr(engine, "_ipc", None) or getattr(engine, "ipc", None)
        if ipc is None:
            try:
                import glob
                from src.wallpaper.win_engine import WinMpvIPC

                pipe_path = getattr(engine, "ipc_pipe_path", None)
                if not pipe_path:
                    pipes = sorted(glob.glob(r"\\.\pipe\mpv-livewal-*"))
                    pipe_path = pipes[0] if pipes else None
                if pipe_path:
                    ipc = WinMpvIPC(pipe_path)
            except Exception as exc:
                log.warning("Could not resolve WinMpvIPC: %s", exc)
                ipc = None
        if ipc is None:
            return None
        return _MpvScreenshotAdapter(ipc)

    def _on_generate_depth_clicked(self) -> None:
        if self._depth_job is not None and not self._depth_job.done:
            log.info("UI Action: Cancel Depth Map Generation")
            self._depth_job.cancel()
            self.lbl_depth_status.setText("Cancelling depth generation...")
            self.lbl_depth_status.setStyleSheet("color: #fab387; font-size: 11px;")
            return

        log.info("UI Action: Click Generate Depth Map")
        wp_path = str(self.cfg.get("wallpaper.video_path") or "")
        engine_running = bool(self.ctrl.engine.is_running())
        frame_path: Optional[str] = None
        mpv_ipc: Optional[_MpvScreenshotAdapter] = None

        if engine_running:
            mpv_ipc = self._resolve_win_mpv_ipc()
        elif wp_path and Path(wp_path).is_file() and Path(wp_path).suffix.lower() in _STATIC_IMAGE_EXTS:
            frame_path = wp_path
        else:
            QMessageBox.information(
                self,
                "Wallpaper Not Running",
                "Start your live wallpaper first so DesktopSuite can capture an exact 1:1 cropped frame "
                "from mpv, or use 'Import Custom Mask / Depth Map...' to load any PNG directly.",
            )
            return

        cli_ready = resolve_cli_binary(DEPTH_BIN_DIR) is not None
        model_ready = (DEPTH_MODELS_DIR / DEFAULT_MODEL_FILENAME).is_file()
        if not (cli_ready and model_ready):
            reply = QMessageBox.question(
                self,
                "Download Optional Depth Effect Add-on?",
                "Generating automatic depth maps requires the one-shot da3-cli binary and "
                f"{DEFAULT_MODEL_FILENAME} (~30 MB total).\n\n"
                "It runs once per wallpaper, caches the result to disk, and exits immediately "
                "(0% runtime overhead).\n\nDownload and generate now?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if reply != QMessageBox.Yes:
                log.info("User declined optional depth add-on download")
                return

        canvas = getattr(self.ctrl, "canvas", None)
        raw_w = getattr(canvas, "width", 1366)
        raw_h = getattr(canvas, "height", 768)
        canvas_w = int((raw_w() if callable(raw_w) else raw_w) or 1366)
        canvas_h = int((raw_h() if callable(raw_h) else raw_h) or 768)
        key_path = wp_path or frame_path or "live_wallpaper"

        self._apply_depth_gen_btn_style(running=True)
        self.btn_depth_import.setEnabled(False)
        self.lbl_depth_status.setText("Starting depth map generation...")
        self.lbl_depth_status.setStyleSheet("color: #89b4fa; font-size: 11px;")

        self._depth_job = self._depth_generator.generate_async(
            wallpaper_path=key_path,
            canvas_width=canvas_w,
            canvas_height=canvas_h,
            mpv_ipc=mpv_ipc,
            frame_path=frame_path,
            force=False,
            auto_download=True,
            on_progress=lambda stage, frac: self._depth_progress_sig.emit(stage, frac),
            on_complete=lambda res: self._depth_done_sig.emit(res),
            on_error=lambda exc: self._depth_error_sig.emit(exc),
        )

    def _on_depth_progress_ui(self, stage: str, frac: float) -> None:
        pct = int(round(max(0.0, min(1.0, frac)) * 100.0))
        self.lbl_depth_status.setText(f"{stage} ({pct}%)")
        self.lbl_depth_status.setStyleSheet("color: #89b4fa; font-size: 11px;")

    def _on_depth_complete_ui(self, res: DepthGenerationResult) -> None:
        self._apply_depth_gen_btn_style(running=False)
        self.btn_depth_import.setEnabled(True)
        self._depth_job = None

        mask_str = str(res.mask_path)
        self.lbl_depth_mask.setText(res.mask_path.name)
        self.lbl_depth_mask.setToolTip(mask_str)
        if res.from_cache:
            self.lbl_depth_status.setText("● Loaded cached depth map (0% inference cost)")
        else:
            self.lbl_depth_status.setText(f"● Depth map ready ({res.elapsed_s:.1f}s, cached to disk)")
        self.lbl_depth_status.setStyleSheet("color: #a6e3a1; font-size: 11px;")

        self.cfg.set("canvas.depth_mask_path", mask_str)
        self.cfg.set("canvas.depth_enabled", True)
        self.cfg.save()

        self._building = True
        self.chk_depth_enabled.setChecked(True)
        self._building = False
        self.ctrl.reload_canvas()
        log.info("Depth map applied: %s (cached=%s)", mask_str, res.from_cache)

    def _on_depth_error_ui(self, exc: BaseException) -> None:
        self._apply_depth_gen_btn_style(running=False)
        self.btn_depth_import.setEnabled(True)
        self._depth_job = None

        if isinstance(exc, DepthCancelledError):
            self.lbl_depth_status.setText("Depth map generation cancelled.")
            self.lbl_depth_status.setStyleSheet("color: #fab387; font-size: 11px;")
            log.info("Depth generation cancelled")
            return

        log.warning("Depth generation failed: %s", exc)
        self.lbl_depth_status.setText(f"⚠ Failed: {exc}")
        self.lbl_depth_status.setStyleSheet("color: #f38ba8; font-size: 11px;")
        QMessageBox.warning(
            self,
            "Depth Map Generation Failed",
            f"Could not generate depth map:\n\n{exc}\n\n"
            "You can still test Depth Effect anytime using 'Import Custom Mask / Depth Map...'.",
        )

    # -----------------------------------------------------------------------
    # Helper methods & Callbacks
    # -----------------------------------------------------------------------

    def _update_engine_status(self) -> None:
        if self.ctrl.engine.is_running():
            self.lbl_status.setText(" Active ")
            self.lbl_status.setStyleSheet("background-color: #a6e3a1; border-radius: 8px; padding: 3px 10px; color: #1e1e2e; font-weight: bold;")
        else:
            self.lbl_status.setText(" Stopped ")
            self.lbl_status.setStyleSheet("background-color: #45475a; border-radius: 8px; padding: 3px 10px; color: #cdd6f4; font-weight: bold;")

    def _on_start(self) -> None:
        log.info("UI Action: Click Start Wallpaper")
        cur_video = self.cfg.get("wallpaper.video_path") or ""
        if not cur_video or not Path(cur_video).is_file():
            self._on_browse()
            cur_video = self.cfg.get("wallpaper.video_path") or ""
            if not cur_video or not Path(cur_video).is_file():
                log.info("UI Action Start aborted: no valid video selected")
                return
        self.ctrl.start_wallpaper()
        self._update_engine_status()

    def _on_stop(self) -> None:
        log.info("UI Action: Click Stop Wallpaper")
        self.ctrl.stop_wallpaper()
        self._update_engine_status()

    def _on_kill(self) -> None:
        """Emergency kill wallpaper engine and stop any background mpv processes."""
        log.info("UI Action: Click Kill Wallpaper")
        self.ctrl.stop_wallpaper()
        try:
            import subprocess
            res = subprocess.run(["taskkill", "/F", "/IM", "mpv.exe"], capture_output=True, text=True, check=False)
            log.info("taskkill /F /IM mpv.exe rc=%d stdout=%r stderr=%r", res.returncode, res.stdout.strip(), res.stderr.strip())
        except Exception as exc:
            log.warning("taskkill error: %s", exc)
        self._update_engine_status()
        log.info("Killed wallpaper playback process")

    def _on_restart(self) -> None:
        log.info("UI Action: Click Restart Wallpaper")
        self.ctrl.restart_wallpaper()
        self._update_engine_status()

    def _on_pause(self) -> None:
        log.info("UI Action: Click Pause / Resume")
        ok = self.ctrl.engine.toggle_pause()
        log.info("UI Action Pause / Resume result=%s", ok)

    def _on_browse(self) -> None:
        log.info("UI Action: Click Browse Video")
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Wallpaper Video", "", "Video Files (*.mp4 *.mkv *.webm *.mov *.avi)"
        )
        if path:
            log.info("UI Video selected: %s", path)
            self.cfg.set("wallpaper.video_path", path)
            self.cfg.save()
            self.lbl_file.setText(Path(path).name)
            self.lbl_file.setToolTip(path)
        else:
            log.info("UI Browse Video cancelled")

    def _on_volume_changed(self, val: int) -> None:
        self.lbl_vol_val.setText(f"{val}%")
        self.cfg.set("wallpaper.volume", val)
        self._schedule_cfg_save()
        self.ctrl.engine.set_volume(val)
        allowed, _ = get_rate_limiter().check("ui:slider:vol", interval=0.5)
        if allowed:
            log.info("UI Change: wallpaper.volume=%d%%", val)

    def _on_speed_changed(self, val: int) -> None:
        speed = val / 100.0
        self.lbl_spd_val.setText(f"{speed:.2f}x")
        self.cfg.set("wallpaper.playback_speed", speed)
        self._schedule_cfg_save()
        self.ctrl.engine.set_speed(speed)
        allowed, _ = get_rate_limiter().check("ui:slider:spd", interval=0.5)
        if allowed:
            log.info("UI Change: wallpaper.playback_speed=%.2fx", speed)

    def _on_mute_changed(self, val: bool) -> None:
        log.info("UI Change: wallpaper.mute=%s", val)
        self.cfg.set("wallpaper.mute", val)
        self.cfg.save()
        self.ctrl.engine.set_mute(val)

    def _on_fit_changed(self, val: str) -> None:
        log.info("UI Change: wallpaper.fit_mode=%r", val)
        self.cfg.set("wallpaper.fit_mode", val)
        self.cfg.save()

    def _on_display_mode_changed(self, val: str) -> None:
        log.info("UI Change: wallpaper.display_mode=%r", val)
        self.cfg.set("wallpaper.display_mode", val)
        self.cfg.save()
        if self.ctrl.canvas is not None:
            self.ctrl.canvas.sync_screen_geometry()
        if self.ctrl.engine.is_running():
            self.ctrl.restart_wallpaper()

    def _on_ap_changed(self, val: str) -> None:
        log.info("UI Change: wallpaper.autopause=%r", val)
        self.cfg.set("wallpaper.autopause", val)
        self.cfg.save()

    def _on_fps_changed(self, val: str) -> None:
        log.info("UI Change: wallpaper.fps_limit=%r", val)
        self.cfg.set("wallpaper.fps_limit", val)
        self.cfg.save()

    def _on_autostart_toggled(self, enabled: bool) -> None:
        log.info("UI Change: wallpaper.autostart=%s", enabled)
        self.cfg.set("wallpaper.autostart", enabled)
        self.cfg.save()
        configure_windows_autostart(enabled)

    def _on_theme_changed(self, name: str) -> None:
        log.info("UI Change: canvas.active_theme=%r", name)
        self.ctrl.apply_theme(name)

    def _set_canvas_cfg(self, key: str, val: Any, quiet: bool = False, defer_save: bool = False) -> None:
        if not quiet:
            log.info("UI Change: %s=%r", key, val)
        self.cfg.set(key, val)
        if defer_save:
            self._schedule_cfg_save()
        else:
            self.cfg.save()
        self.ctrl.reload_canvas()

    def _on_opacity_changed(self, val: int) -> None:
        opacity = val / 100.0
        self.lbl_op_val.setText(f"{val}%")
        allowed, _ = get_rate_limiter().check("ui:slider:op", interval=0.5)
        self._set_canvas_cfg("canvas.background_opacity", opacity, quiet=not allowed, defer_save=True)

    def _on_scale_changed(self, val: int) -> None:
        scale = val / 100.0
        self.lbl_msc_val.setText(f"{scale:.2f}x")
        allowed, _ = get_rate_limiter().check("ui:slider:scale", interval=0.5)
        self._set_canvas_cfg("canvas.scale", scale, quiet=not allowed, defer_save=True)

    def _on_intensity_changed(self, val: int) -> None:
        intensity = val / 100.0
        self.lbl_int_val.setText(f"{val}%")
        self.ctrl.audio.set_intensity(intensity)
        allowed, _ = get_rate_limiter().check("ui:slider:intensity", interval=0.5)
        self._set_canvas_cfg("canvas.visualizer_intensity", intensity, quiet=not allowed, defer_save=True)

    def _on_independent_toggled(self, checked: bool) -> None:
        self._update_independent_visibility(checked)
        self._set_canvas_cfg("canvas.independent_scales", checked)

    def _update_independent_visibility(self, visible: bool) -> None:
        self.box_clk_sc.setVisible(visible)
        self.box_dt_sc.setVisible(visible)
        self.box_vis_sc.setVisible(visible)

    def _on_elem_scale_changed(self, elem: str, val: int, label: QLabel) -> None:
        scale = val / 100.0
        label.setText(f"{scale:.2f}x")
        allowed, _ = get_rate_limiter().check(f"ui:slider:{elem}_scale", interval=0.5)
        self._set_canvas_cfg(f"canvas.{elem}_scale", scale, quiet=not allowed, defer_save=True)

    def _update_color_button(self, btn: QPushButton, hex_col: str, title: str) -> None:
        btn.setText(f"  {title}:  {hex_col}")
        btn.setStyleSheet(f"""
            QPushButton {{
                background-color: #252839;
                color: #cdd6f4;
                border: 2px solid {hex_col};
                border-radius: 6px;
                padding: 7px 12px;
                text-align: left;
                font-weight: bold;
            }}
            QPushButton:hover {{
                background-color: #313244;
            }}
        """)

    def _pick_color(self, key: str, btn: QPushButton, title: str) -> None:
        cur_hex = self.cfg.get(key) or "#FFFFFF"
        log.info("UI Action: Open color picker for %s (current=%s)", key, cur_hex)
        col = QColorDialog.getColor(QColor(cur_hex), self, f"Select {title}")
        if col.isValid():
            new_hex = col.name().upper()
            log.info("UI Color chosen: %s -> %s", key, new_hex)
            self._update_color_button(btn, new_hex, title)
            self._set_canvas_cfg(key, new_hex)
        else:
            log.info("UI Color picker cancelled for %s", key)

    def _apply_drag_btn_style(self, editing: bool) -> None:
        if editing:
            self.btn_drag.setText("Lock Positions (Save)")
            self.btn_drag.setObjectName("btn-lock")
            self.btn_drag.setStyleSheet("background-color: #e53935; color: white; font-weight: bold; padding: 9px 12px; border-radius: 6px;")
        else:
            self.btn_drag.setText("Unlock Drag Mode")
            self.btn_drag.setObjectName("btn-unlock")
            self.btn_drag.setStyleSheet("background-color: #00acc1; color: white; font-weight: bold; padding: 9px 12px; border-radius: 6px; border: 1px solid #26c6da;")

    def _on_toggle_drag(self) -> None:
        editing = self.ctrl.toggle_canvas_edit_mode()
        log.info("UI Action: Toggle Drag Mode -> editing=%s", editing)
        self._apply_drag_btn_style(editing)

    def _on_reset_layout(self) -> None:
        log.info("UI Action: Click Reset Center Layout")
        sw = self.ctrl.canvas.width if self.ctrl.canvas else 1366
        sh = self.ctrl.canvas.height if self.ctrl.canvas else 768
        cx = (sw - 430) // 2
        self.cfg.set("positions.clock", {"x": cx, "y": int(sh * 0.35)})
        self.cfg.set("positions.date", {"x": cx, "y": int(sh * 0.48)})
        self.cfg.set("positions.visualizer", {"x": cx, "y": int(sh * 0.55)})
        self.cfg.save()
        self.ctrl.reload_canvas()

def create_control_center(ctrl: Any) -> ControlCenterWindow:
    return ControlCenterWindow(ctrl)
