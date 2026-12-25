"""
src.wallpaper.win_engine
========================
Native hardware-accelerated video wallpaper engine for Windows (Windows 7 SP1 / 8 / 10 / 11).
Optimized for Intel Core i3-4005U with Intel HD Graphics 4400.

Features (aligned with Gemini 4 Neon architecture):
1. Custom Win32 Host Class (DesktopSuiteWin7MpvHost) with hbrBackground=None and WM_ERASEBKGND->1
   to eliminate gray/black GDI flickers.
2. Parent Window Clipping: Forces WS_CLIPCHILDREN | WS_CLIPSIBLINGS on Explorer's WorkerW so
   desktop icon redraws never paint over video.
3. Dual-Backend Resilient Pipeline: Tries --vo=gpu --gpu-context=d3d11 --d3d11-flip=no with
   instant fallback to --vo=direct3d (Direct3D 9Ex) for rock-solid stability and lower RAM usage.
4. Binary Compatibility Verification: Catches exit code 0xC0000139 (STATUS_ENTRYPOINT_NOT_FOUND)
   to notify user if an incompatible Windows 10+ mpv build is detected.
5. Dynamic IPC pipe (\\\\.\\pipe\\mpv-livewal-<uuid8>) and debug log redirection.
6. Clean static wallpaper restoration upon stop/kill.
"""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Optional
import uuid

from src.core.diagnostics import (
    get_log_dir,
    get_rate_limiter,
    log_win32_window_tree,
    read_log_tail,
)

log = logging.getLogger(__name__)

# --- 64-bit Safe Pointer Types ---
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
if hasattr(ctypes, "WINFUNCTYPE"):
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, LPARAM)
else:
    WNDPROC = None
    WNDENUMPROC = None

# --- Win32 Constants ---
GWL_STYLE = -16
GWL_EXSTYLE = -20

WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_CLIPSIBLINGS = 0x04000000
WS_CLIPCHILDREN = 0x02000000
WS_POPUP = 0x80000000
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_MAXIMIZEBOX = 0x00010000
WS_MINIMIZEBOX = 0x00020000

WS_EX_TRANSPARENT = 0x00000020
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOPARENTNOTIFY = 0x00000004
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

WM_ERASEBKGND = 0x0014
CS_OWNDC = 0x0020

HWND_TOP = 0
HWND_BOTTOM = 1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWNA = 8
LWA_ALPHA = 0x00000002

SMTO_NORMAL = 0x0000
SPI_GETCLIENTAREAANIMATION = 0x1042
SPI_SETCLIENTAREAANIMATION = 0x1043
SPI_SETDESKWALLPAPER = 0x0014
SPIF_SENDCHANGE = 0x0002

RDW_INVALIDATE = 0x0001
RDW_INTERNALPAINT = 0x0002
RDW_ERASE = 0x0004
RDW_ALLCHILDREN = 0x0080
RDW_UPDATENOW = 0x0100
RDW_FRAME = 0x0400

SM_CXSCREEN = 0
SM_CYSCREEN = 1

CLR_NONE = 0xFFFFFFFF
LVM_FIRST = 0x1000
LVM_SETBKCOLOR = LVM_FIRST + 1
LVM_SETTEXTBKCOLOR = LVM_FIRST + 38

STATUS_ENTRYPOINT_NOT_FOUND = 0xC0000139  # -1073741511 signed

# Win32 Ctypes 64-bit safety setup
if sys.platform == "win32":
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    gdi32 = ctypes.windll.gdi32
    try:
        dwmapi = ctypes.windll.dwmapi
    except Exception:
        dwmapi = None

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        ctypes.c_bool, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )
    user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), MONITORENUMPROC, wintypes.LPARAM]
    user32.EnumDisplayMonitors.restype = wintypes.BOOL
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
    user32.SetWindowRgn.restype = ctypes.c_int
    gdi32.CreateRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.CreateRectRgn.restype = wintypes.HRGN
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT

    user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t

    user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t

    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND

    user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowExW.restype = wintypes.HWND

    user32.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
    user32.SetParent.restype = wintypes.HWND

    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.UINT
    ]
    user32.SetWindowPos.restype = wintypes.BOOL

    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL

    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetClientRect.restype = wintypes.BOOL

    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
    user32.SystemParametersInfoW.restype = wintypes.BOOL

    user32.RedrawWindow.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
    user32.RedrawWindow.restype = wintypes.BOOL

    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.SendMessageW.restype = LRESULT

    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND, wintypes.UINT, WPARAM, LPARAM,
        wintypes.UINT, wintypes.UINT, ctypes.c_void_p
    ]
    user32.SendMessageTimeoutW.restype = LRESULT

    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL

    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    user32.EnumWindows.argtypes = [WNDENUMPROC, LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int

    user32.GetLayeredWindowAttributes.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.COLORREF),
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetLayeredWindowAttributes.restype = wintypes.BOOL

    user32.SetLayeredWindowAttributes.argtypes = [
        wintypes.HWND,
        wintypes.COLORREF,
        ctypes.c_ubyte,
        wintypes.DWORD,
    ]
    user32.SetLayeredWindowAttributes.restype = wintypes.BOOL

    _ole32 = ctypes.WinDLL("ole32")
    _ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _ole32.CoInitializeEx.restype = ctypes.c_long
    _ole32.CoUninitialize.argtypes = []
    _ole32.CoUninitialize.restype = None

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    def _com_guid(s: str) -> _GUID:
        u = uuid.UUID(s)
        return _GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))

    _ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _ole32.CoCreateInstance.restype = ctypes.c_long

    _CLSID_TaskbarList = _com_guid("{56FDF344-FD6D-11d0-958A-006097C9A090}")
    _IID_ITaskbarList = _com_guid("{56FDF342-FD6D-11d0-958A-006097C9A090}")

    def _com_vcall(obj_ptr, index, restype, *argtypes):
        vtable = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])
        return lambda *args: fn(obj_ptr, *args)

    def _delete_taskbar_tab(hwnd: int) -> bool:
        """Explicitly remove an HWND's button from Explorer's taskbar via ITaskbarList::DeleteTab."""
        if not hwnd:
            return False
        hr_init = _ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        rpc_e_changed_mode = -2147417850  # 0x80010106
        should_uninit = hr_init in (0, 1)
        if hr_init < 0 and hr_init != rpc_e_changed_mode:
            log.warning("ITaskbarList CoInitializeEx failed: 0x%08X", hr_init & 0xFFFFFFFF)
            return False
        taskbar_ptr = ctypes.c_void_p()
        try:
            hr = _ole32.CoCreateInstance(
                ctypes.byref(_CLSID_TaskbarList), None, 0x1,
                ctypes.byref(_IID_ITaskbarList), ctypes.byref(taskbar_ptr),
            )
            if hr < 0 or not taskbar_ptr.value:
                log.warning("CoCreateInstance(CLSID_TaskbarList) failed: 0x%08X", hr & 0xFFFFFFFF)
                return False
            hr_hr = _com_vcall(taskbar_ptr, 3, ctypes.c_long)()
            hr_del = _com_vcall(taskbar_ptr, 5, ctypes.c_long, wintypes.HWND)(hwnd)
            log.info(
                "ITaskbarList::DeleteTab(0x%X): HrInit=0x%08X DeleteTab=0x%08X",
                hwnd, hr_hr & 0xFFFFFFFF, hr_del & 0xFFFFFFFF,
            )
            return hr_hr >= 0 and hr_del >= 0
        except Exception as exc:
            log.warning("ITaskbarList::DeleteTab(0x%X) exception: %s", hwnd, exc)
            return False
        finally:
            if taskbar_ptr.value:
                try:
                    _com_vcall(taskbar_ptr, 2, wintypes.ULONG)()
                except Exception:
                    pass
            if should_uninit:
                _ole32.CoUninitialize()

    @WNDPROC
    def _host_wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_ERASEBKGND:
            return 1  # Suppress GDI background erasing to eliminate flicker
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    _HOST_CLASS_NAME = "DesktopSuiteWin7MpvHost"
    _HOST_CLASS_REGISTERED = False

    def _ensure_host_class_registered() -> None:
        global _HOST_CLASS_REGISTERED
        if _HOST_CLASS_REGISTERED:
            return

        hinstance = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = CS_OWNDC
        wc.lpfnWndProc = _host_wnd_proc
        wc.hInstance = hinstance
        wc.hbrBackground = None  # No brush -> zero GDI BTNFACE flash
        wc.lpszClassName = _HOST_CLASS_NAME

        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom and kernel32.GetLastError() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
            raise ctypes.WinError()
        _HOST_CLASS_REGISTERED = True


class WinMpvIPC:
    """JSON-IPC client for mpv running on Windows via dynamic named pipe."""

    def __init__(self, pipe_path: str, timeout: float = 0.5) -> None:
        self.pipe_path = pipe_path
        self.timeout = timeout
        self._lock = threading.Lock()

    def send_command(self, cmd_list: list) -> Optional[dict]:
        payload = json.dumps({"command": cmd_list}) + "\n"
        with self._lock:
            try:
                with open(self.pipe_path, "r+b", buffering=0) as pipe:
                    pipe.write(payload.encode("utf-8"))
                    line = pipe.readline()
                    if line:
                        return json.loads(line.decode("utf-8", errors="replace"))
            except FileNotFoundError:
                return None
            except Exception as exc:
                allowed, suppressed = get_rate_limiter().check(f"ipc:{cmd_list[:1]}", interval=5.0)
                if allowed:
                    suffix = f" [suppressed {suppressed}]" if suppressed else ""
                    log.debug("WinMpvIPC.send_command(%s) error: %s%s", cmd_list, exc, suffix)
                return None
        return None

    def is_alive(self) -> bool:
        res = self.send_command(["get_property", "pause"])
        return res is not None and "data" in res

    def pause(self) -> bool:
        res = self.send_command(["set_property", "pause", True])
        return res is not None and res.get("error") == "success"

    def resume(self) -> bool:
        res = self.send_command(["set_property", "pause", False])
        return res is not None and res.get("error") == "success"

    def set_volume(self, vol: int) -> bool:
        res = self.send_command(["set_property", "volume", max(0, min(100, vol))])
        return res is not None and res.get("error") == "success"

    def set_mute(self, mute: bool) -> bool:
        res = self.send_command(["set_property", "mute", mute])
        return res is not None and res.get("error") == "success"

    def set_speed(self, speed: float) -> bool:
        res = self.send_command(["set_property", "speed", speed])
        return res is not None and res.get("error") == "success"


class WinAutoPauseWatcher:
    """
    Monitors active foreground window state on Windows to pause mpv when
    applications are maximized or fullscreen, saving GPU and battery.
    """

    def __init__(
        self,
        ipc: WinMpvIPC,
        mode: str = "focus",
        interval: float = 0.5,
        mpv_pid: Optional[int] = None,
        extra_ipcs: Optional[list[WinMpvIPC]] = None,
    ) -> None:
        self.ipc = ipc
        self.extra_ipcs: list[WinMpvIPC] = list(extra_ipcs or [])
        self.mode = mode
        self.interval = interval
        self.mpv_pid = mpv_pid
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._is_paused = False

    @staticmethod
    def _preferred_backends(win_ver: Optional[tuple[int, int]] = None) -> list[str]:
        """
        Return ordered mpv VO backends. On Windows 7 (<= 6.1), DXGI bitblt-model
        d3d11 swapchains fail to composite after cross-process SetParent into WorkerW #2
        (leaving COLOR_BTNFACE #F0F0F0), so prefer gpu-angle and D3D9Ex direct3d instead.
        """
        if win_ver is None:
            if hasattr(sys, "getwindowsversion"):
                v = sys.getwindowsversion()
                win_ver = (v.major, v.minor)
            else:
                win_ver = (10, 0)
        if win_ver <= (6, 1):
            return ["gpu-angle", "direct3d", "gpu-gl-win"]
        return ["gpu-d3d11", "gpu-angle", "gpu-gl-win", "direct3d"]

    def start(self) -> None:
        if self.mode == "off":
            log.info("WinAutoPauseWatcher disabled (mode=off)")
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="win-autopause")
        self._thread.start()
        log.info("WinAutoPauseWatcher started (mode=%s, interval=%.2fs)", self.mode, self.interval)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None
        log.info("WinAutoPauseWatcher stopped")

    def _should_pause_for_foreground(
        self,
        fg_pid: int,
        cls_name: str,
        fg_title: str,
        is_zoomed: bool,
        fg_rect: tuple[int, int, int, int],
        sw: int,
        sh: int,
    ) -> bool:
        """Determine whether mpv should pause given the current foreground window."""
        if fg_pid == os.getpid() or (self.mpv_pid and fg_pid == self.mpv_pid):
            return False
        if cls_name in (
            "Progman", "WorkerW", "Shell_TrayWnd",
            "TrayNotifyWnd", "MSTaskSwWClass", "MSTaskListWClass",
            "TaskListThumbnailWnd", "NotifyIconOverflowWindow",
            "DV2ControlHost", "TaskSwitcherWnd",
            "Qt5152QWindowToolSaveBits",
            "DesktopCanvasWindow", "DesktopSuiteWin7MpvHost", "mpv",
        ):
            return False
        if cls_name == "Button" and fg_title == "Start":
            return False
        if self.mode == "focus":
            return True
        if self.mode == "maximized":
            left, top, right, bottom = fg_rect
            is_fullscreen = left <= 0 and top <= 0 and right >= sw and bottom >= sh
            return is_zoomed or is_fullscreen
        return False

    def _loop(self) -> None:
        if sys.platform != "win32":
            return
        sw = user32.GetSystemMetrics(SM_CXSCREEN)
        sh = user32.GetSystemMetrics(SM_CYSCREEN)

        while not self._stop_event.is_set():
            try:
                hwnd = user32.GetForegroundWindow()
                if not hwnd:
                    time.sleep(self.interval)
                    continue

                # Don't pause when our own Control Center, Canvas, or mpv has focus
                fg_pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(fg_pid))
                cls_buf = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, cls_buf, 256)
                cls_name = cls_buf.value
                title_buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, title_buf, 256)
                fg_title = title_buf.value
                is_zoomed = False
                fg_rect = (0, 0, 0, 0)

                if self.mode == "maximized":
                    is_zoomed = bool(user32.IsZoomed(hwnd))
                    rect = wintypes.RECT()
                    user32.GetWindowRect(hwnd, ctypes.byref(rect))
                    fg_rect = (rect.left, rect.top, rect.right, rect.bottom)

                should_pause = self._should_pause_for_foreground(
                    fg_pid.value, cls_name, fg_title, is_zoomed, fg_rect, sw, sh,
                )

                if should_pause != self._is_paused:
                    log.info(
                        "WinAutoPauseWatcher -> %s (mode=%s, fg_hwnd=0x%X, pid=%d, cls=%r, title=%r, zoomed=%s, rect=%s)",
                        "PAUSE" if should_pause else "RESUME",
                        self.mode, int(hwnd), fg_pid.value, cls_name, fg_title, is_zoomed, fg_rect,
                    )
                    if should_pause:
                        self.ipc.pause()
                        for x_ipc in self.extra_ipcs:
                            x_ipc.pause()
                    else:
                        self.ipc.resume()
                        for x_ipc in self.extra_ipcs:
                            x_ipc.resume()
                    self._is_paused = should_pause
            except Exception as exc:
                allowed, suppressed = get_rate_limiter().check("autopause:err", interval=5.0)
                if allowed:
                    suffix = f" [suppressed {suppressed}]" if suppressed else ""
                    log.warning("WinAutoPauseWatcher error: %s%s", exc, suffix)

            time.sleep(self.interval)


class WinWallpaperEngine:
    """
    Windows Live Wallpaper Engine embedding mpv into desktop background.
    Uses a sacrificial child host window attached to WorkerW with custom WndProc,
    parent WS_CLIPCHILDREN clipping, and dual-backend fallback (d3d11 -> direct3d).
    """

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._ipc: Optional[WinMpvIPC] = None
        self._extra_mpvs: list[tuple[subprocess.Popen, WinMpvIPC, int, str]] = []
        self._autopause: Optional[WinAutoPauseWatcher] = None
        self.mpv_hwnd: Optional[int] = None
        self.host_hwnd: Optional[int] = None
        self._worker_hwnd: Optional[int] = None
        self._worker_orig_exstyle: Optional[int] = None
        self._worker_rgn_applied: bool = False
        self._defview_parent_hwnd: Optional[int] = None
        self._progman_hwnd: Optional[int] = None
        self.ipc_pipe_path: Optional[str] = None
        self.last_error_message: str = ""
        self.log_path = str(get_log_dir() / "mpv_latest.log")
        self.stderr_log_path = str(get_log_dir() / "mpv_stderr_latest.log")
        atexit.register(self.stop)

    # -----------------------------------------------------------------------
    # 1. MPV Discovery
    # -----------------------------------------------------------------------
    @staticmethod
    def find_mpv() -> Optional[str]:
        """Locate mpv executable in assets/bin, PATH, or common install locations."""
        candidates = []
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            candidates.append(exe_dir / "assets" / "bin" / "mpv.exe")
            candidates.append(exe_dir / "_internal" / "assets" / "bin" / "mpv.exe")
            if hasattr(sys, "_MEIPASS"):
                candidates.append(Path(sys._MEIPASS) / "assets" / "bin" / "mpv.exe")
        candidates.append(Path(__file__).resolve().parent.parent.parent / "assets" / "bin" / "mpv.exe")
        candidates.append(Path.cwd() / "assets" / "bin" / "mpv.exe")

        for c in candidates:
            if c.is_file():
                return str(c)

        which = shutil.which("mpv") or shutil.which("mpv.exe")
        if which:
            return which

        for candidate in [
            r"C:\Program Files\mpv\mpv.exe",
            r"C:\tools\mpv\mpv.exe",
            r"C:\mpv\mpv.exe",
        ]:
            if os.path.isfile(candidate):
                return candidate
        return None

    # -----------------------------------------------------------------------
    # 2. Windows 7 Aero (DWM) Detection
    # -----------------------------------------------------------------------
    @staticmethod
    def is_dwm_aero_enabled() -> bool:
        if sys.platform != "win32" or dwmapi is None:
            return True
        enabled = wintypes.BOOL(False)
        try:
            hr = dwmapi.DwmIsCompositionEnabled(ctypes.byref(enabled))
            return (hr == 0) and bool(enabled.value)
        except Exception:
            return True

    # -----------------------------------------------------------------------
    # 3. WorkerW Discovery & Layer Splitting (Targeting WorkerW #2 on Windows 7)
    # -----------------------------------------------------------------------
    def ensure_workerw(self) -> int:
        """
        Locates WorkerW #2 on Windows 7 SP1 (the empty sibling immediately behind
        WorkerW #1 holding SHELLDLL_DefView).
        Ensures client area animation is active so Explorer creates WorkerW #2,
        sends 0x052C to Progman, and sets desktop icon transparency (SysListView32).
        """
        if sys.platform != "win32":
            return 0

        dwm_active = self.is_dwm_aero_enabled()
        log.info("ensure_workerw(): DWM composition enabled = %s", dwm_active)

        # 1. Ensure Windows 7 Client-Area Animation is enabled before 0x052C
        anim_enabled = wintypes.BOOL(0)
        user32.SystemParametersInfoW(SPI_GETCLIENTAREAANIMATION, 0, ctypes.byref(anim_enabled), 0)
        log.info("ensure_workerw(): SPI_GETCLIENTAREAANIMATION initial = %s", bool(anim_enabled.value))
        if not anim_enabled.value:
            log.info("Enabling Windows 7 client area animation (SPI_SETCLIENTAREAANIMATION)")
            set_ok = user32.SystemParametersInfoW(SPI_SETCLIENTAREAANIMATION, 0, ctypes.c_void_p(1), 0)
            log.info("SPI_SETCLIENTAREAANIMATION returned %s (err=%d)", bool(set_ok), kernel32.GetLastError())

        log_win32_window_tree("before 0x052C", log)

        # 2. Trigger Explorer to split Progman -> WorkerW #1 + WorkerW #2
        self._progman_hwnd = user32.FindWindowW("Progman", None)
        log.info("ensure_workerw(): Progman hwnd = 0x%X", self._progman_hwnd or 0)
        result = ctypes.c_ulong(0)
        sm1 = user32.SendMessageTimeoutW(self._progman_hwnd, 0x052C, 0x0D, 0x01, SMTO_NORMAL, 1000, ctypes.byref(result))
        err1 = kernel32.GetLastError()
        sm2 = user32.SendMessageTimeoutW(self._progman_hwnd, 0x052C, 0x00, 0x00, SMTO_NORMAL, 1000, ctypes.byref(result))
        err2 = kernel32.GetLastError()
        log.info(
            "ensure_workerw(): 0x052C(0x0D,0x01)->ret=%s err=%d | 0x052C(0x00,0x00)->ret=%s err=%d | out=%s",
            sm1, err1, sm2, err2, result.value,
        )

        log_win32_window_tree("after 0x052C", log)

        # 3. Enumerate top-level windows to find WorkerW #1, then grab WorkerW #2 behind it
        workerw_defview = 0
        workerw_target = 0

        def _enum_cb(top_hwnd, _lparam):
            nonlocal workerw_defview, workerw_target
            defview = user32.FindWindowExW(top_hwnd, 0, "SHELLDLL_DefView", None)
            if defview:
                workerw_defview = top_hwnd
                # Grab the sibling WorkerW immediately BEHIND WorkerW #1
                workerw_target = user32.FindWindowExW(0, top_hwnd, "WorkerW", None)
                return False
            return True

        cb = WNDENUMPROC(_enum_cb)
        user32.EnumWindows(cb, 0)
        log.info(
            "ensure_workerw(): workerw_defview=0x%X, next_WorkerW=0x%X",
            workerw_defview or 0, workerw_target or 0,
        )

        # Ensure Desktop Icon transparency (SysListView32) on WorkerW #1
        if workerw_defview:
            shell_view = user32.FindWindowExW(workerw_defview, 0, "SHELLDLL_DefView", None)
            if shell_view:
                listview = user32.FindWindowExW(shell_view, 0, "SysListView32", None)
                log.info(
                    "ensure_workerw(): SHELLDLL_DefView=0x%X, SysListView32=0x%X",
                    shell_view or 0, listview or 0,
                )
                if listview:
                    user32.SendMessageW(listview, LVM_SETBKCOLOR, 0, CLR_NONE)
                    user32.SendMessageW(listview, LVM_SETTEXTBKCOLOR, 0, CLR_NONE)
                    user32.RedrawWindow(listview, None, None, RDW_INVALIDATE | RDW_ERASE)
        else:
            # Also check if SHELLDLL_DefView lives directly inside Progman
            prog_defview = user32.FindWindowExW(self._progman_hwnd, 0, "SHELLDLL_DefView", None) if self._progman_hwnd else 0
            log.warning(
                "ensure_workerw(): No top-level WorkerW hosting SHELLDLL_DefView! Progman->SHELLDLL_DefView=0x%X",
                prog_defview or 0,
            )

        # 4. Find WorkerW #2 (the top-level WorkerW sibling positioned AFTER workerw_defview)
        target_workerw = user32.FindWindowExW(0, workerw_defview, "WorkerW", None)
        self._worker_orig_exstyle = None

        if target_workerw and user32.IsWindow(target_workerw):
            log.info(f"Successfully isolated Desktop Wallpaper Target WorkerW #2: {hex(target_workerw)}")
            # Apply WS_CLIPCHILDREN | WS_CLIPSIBLINGS to target_workerw
            style = user32.GetWindowLongPtrW(target_workerw, GWL_STYLE)
            new_style = style | WS_CLIPCHILDREN | WS_CLIPSIBLINGS
            if new_style != style:
                user32.SetWindowLongPtrW(target_workerw, GWL_STYLE, new_style)

            # Win7 Explorer sets WS_EX_LAYERED | WS_EX_TRANSPARENT on WorkerW #2 for fade transitions;
            # strip WS_EX_LAYERED so children aren't hidden at 0 alpha, while keeping WS_EX_TRANSPARENT
            # so WorkerW #2 remains completely transparent to mouse/taskbar hit-testing.
            exstyle = user32.GetWindowLongPtrW(target_workerw, GWL_EXSTYLE)
            if exstyle & WS_EX_LAYERED:
                cr_key = wintypes.COLORREF(0)
                b_alpha = ctypes.c_ubyte(0)
                dw_flags = wintypes.DWORD(0)
                lwa_ok = user32.GetLayeredWindowAttributes(
                    target_workerw, ctypes.byref(cr_key), ctypes.byref(b_alpha), ctypes.byref(dw_flags)
                )
                log.info(
                    "WorkerW #2 prior layered state: ok=%s key=0x%08X alpha=%d flags=0x%X",
                    bool(lwa_ok), cr_key.value, b_alpha.value, dw_flags.value,
                )

            desired_exstyle = (exstyle & ~WS_EX_LAYERED) | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT
            if desired_exstyle != exstyle:
                self._worker_orig_exstyle = exstyle
                user32.SetWindowLongPtrW(target_workerw, GWL_EXSTYLE, desired_exstyle)

            wrect = wintypes.RECT()
            user32.GetWindowRect(target_workerw, ctypes.byref(wrect))
            swp_flags = SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW
            if (wrect.right - wrect.left) <= 0 or (wrect.bottom - wrect.top) <= 0:
                sw = user32.GetSystemMetrics(SM_CXSCREEN)
                sh = user32.GetSystemMetrics(SM_CYSCREEN)
                user32.SetWindowPos(target_workerw, 0, 0, 0, sw, sh, swp_flags)
            else:
                user32.SetWindowPos(target_workerw, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | swp_flags)

            sw_res = user32.ShowWindow(target_workerw, SW_SHOWNA)
            verify_exstyle = user32.GetWindowLongPtrW(target_workerw, GWL_EXSTYLE)
            if verify_exstyle & WS_EX_LAYERED:
                slwa_ok = user32.SetLayeredWindowAttributes(target_workerw, 0, 255, LWA_ALPHA)
                log.warning(
                    "WorkerW #2 retained WS_EX_LAYERED (verify_ex=0x%08X); SetLayeredWindowAttributes(alpha=255)=%s err=%d",
                    verify_exstyle & 0xFFFFFFFF, bool(slwa_ok), kernel32.GetLastError(),
                )
                if (
                    not slwa_ok
                    and self._progman_hwnd
                    and user32.IsWindow(self._progman_hwnd)
                    and not user32.FindWindowExW(self._progman_hwnd, 0, "SHELLDLL_DefView", None)
                ):
                    log.warning(
                        "WorkerW #2 cannot be made opaque; falling back cleanly to Progman=0x%X",
                        self._progman_hwnd,
                    )
                    prog_style = user32.GetWindowLongPtrW(self._progman_hwnd, GWL_STYLE)
                    user32.SetWindowLongPtrW(
                        self._progman_hwnd, GWL_STYLE, prog_style | WS_CLIPCHILDREN | WS_CLIPSIBLINGS
                    )
                    user32.SetWindowPos(
                        self._progman_hwnd, 0, 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                    )
                    self._worker_orig_exstyle = None
                    self._worker_hwnd = self._progman_hwnd
                    self._defview_parent_hwnd = workerw_defview
                    return self._progman_hwnd

            user32.GetWindowRect(target_workerw, ctypes.byref(wrect))
            user32.RedrawWindow(
                target_workerw, None, None,
                RDW_INVALIDATE | RDW_ERASE | RDW_FRAME | RDW_UPDATENOW | RDW_ALLCHILDREN,
            )
            log.info(
                "WorkerW #2 configured: style=0x%08X->0x%08X, ex=0x%08X->0x%08X, ShowWindow=%s, visible=%s, rect=(%d,%d,%d,%d)",
                style & 0xFFFFFFFF, new_style & 0xFFFFFFFF,
                exstyle & 0xFFFFFFFF, verify_exstyle & 0xFFFFFFFF,
                bool(sw_res), bool(user32.IsWindowVisible(target_workerw)),
                wrect.left, wrect.top, wrect.right, wrect.bottom,
            )
            self._worker_hwnd = target_workerw
            self._defview_parent_hwnd = workerw_defview
            return target_workerw
        else:
            log.warning(
                "WorkerW #2 sibling not found; falling back safely to Progman=0x%X (never touching Taskbar).",
                self._progman_hwnd or 0,
            )
            self._worker_hwnd = self._progman_hwnd
            self._defview_parent_hwnd = workerw_defview
            return self._progman_hwnd

    # -----------------------------------------------------------------------
    # 4. Start / Stop / Restart Control (Top-Level Spawn + WorkerW #2 Reparenting)
    # -----------------------------------------------------------------------
    def is_running(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        return False

    _GPU_COMMON_FLAGS = [
        "--vo=gpu",
        "--hwdec-codecs=all",
        "--scale=bilinear",
        "--cscale=bilinear",
        "--dscale=bilinear",
        "--correct-downscaling=no",
        "--linear-downscaling=no",
        "--deband=no",
        "--dither-depth=no",
    ]
    _GPU_BACKEND_FLAGS = {
        "gpu-d3d11": [
            "--gpu-api=d3d11",
            "--gpu-context=d3d11",
            "--d3d11-flip=no",          # Mandatory on Windows 7 DXGI 1.2
            "--d3d11-sync-interval=1",
            "--hwdec=auto",             # Tries d3d11va / d3d11va-copy / dxva2-copy cleanly on Win7
            *_GPU_COMMON_FLAGS,
        ],
        "gpu-angle": [
            "--gpu-api=opengl",
            "--gpu-context=angle",
            "--hwdec=auto",             # Tries dxva2 zero-copy / dxva2-copy via ANGLE D3D
            *_GPU_COMMON_FLAGS,
        ],
        "gpu-gl-win": [
            "--gpu-api=opengl",
            "--gpu-context=win",
            "--hwdec=auto",             # Tries dxva2 (WGL DX interop) / dxva2-copy
            *_GPU_COMMON_FLAGS,
        ],
    }

    def _build_cmd(
        self,
        mpv_bin: str,
        mpv_title: str,
        video_path: str,
        backend: str,
        speed: float,
        volume: int,
        mute: bool,
        fit_mode: str,
        fps_limit: str,
        screen_w: int = 0,
        screen_h: int = 0,
        pipe_path: Optional[str] = None,
        log_path: Optional[str] = None,
        pos_x: int = 0,
        pos_y: int = 0,
    ) -> list[str]:
        eff_pipe = pipe_path if pipe_path is not None else self.ipc_pipe_path
        eff_log = log_path if log_path is not None else self.log_path
        if backend in self._GPU_BACKEND_FLAGS:
            vo_flags = list(self._GPU_BACKEND_FLAGS[backend])
            msg_level = "all=v"  # Capture full GPU context / hwdec init diagnostics cleanly
        else:
            # Proven Direct3D 9Ex + dxva2-copy safety net
            vo_flags = [
                "--vo=direct3d",
                "--hwdec=dxva2-copy",
                "--sws-scaler=fast-bilinear",
            ]
            msg_level = "all=warn,vo=v,hwdec=v"

        cmd = [
            mpv_bin,
            f"--title={mpv_title}",
            *vo_flags,
            "--no-config",
            "--load-scripts=no",
            "--no-sub",
            "--loop-file=inf",
            "--cache=no",
            "--demuxer-max-bytes=15M",
            "--no-osc",
            "--no-osd-bar",
            "--no-border",
            "--force-window=immediate",
            "--no-taskbar-progress",
            "--no-window-dragging",
            "--no-input-default-bindings",
            "--no-input-cursor",
            "--cursor-autohide=no",
            "--input-media-keys=no",
            "--keep-open=yes",
            f"--speed={speed:.2f}",
            f"--volume={volume}",
            f"--input-ipc-server={eff_pipe}",
            f"--log-file={eff_log}",
            f"--msg-level={msg_level}",
        ]
        if screen_w > 0 and screen_h > 0:
            cmd.append(f"--geometry={screen_w}x{screen_h}+{pos_x}+{pos_y}")
        if mute:
            cmd.append("--no-audio")
        if fit_mode == "fill":
            cmd.append("--panscan=1.0")
        elif fit_mode == "fit":
            cmd.append("--panscan=0.0")
        elif fit_mode == "stretch":
            cmd.append("--keepaspect=no")
        if fps_limit != "native":
            cmd.append(f"--vf=fps={fps_limit}")

        cmd.append(str(video_path))
        return cmd

    @staticmethod
    def _preferred_backends(win_ver: Optional[tuple[int, int]] = None) -> list[str]:
        """
        Return ordered mpv VO backends. On Windows 7 (<= 6.1), DXGI bitblt-model
        d3d11 swapchains fail to composite after cross-process SetParent into WorkerW #2
        (leaving COLOR_BTNFACE #F0F0F0), so prefer gpu-angle and D3D9Ex direct3d instead.
        """
        if win_ver is None:
            if hasattr(sys, "getwindowsversion"):
                v = sys.getwindowsversion()
                win_ver = (v.major, v.minor)
            else:
                win_ver = (10, 0)
        if win_ver <= (6, 1):
            return ["gpu-angle", "direct3d", "gpu-gl-win"]
        return ["gpu-d3d11", "gpu-angle", "gpu-gl-win", "direct3d"]

    @staticmethod
    def _enumerate_monitors_win32(sys_w: int, sys_h: int) -> list[tuple[int, int, int, int, bool]]:
        """Return list of (left, top, right, bottom, is_primary) monitor rects."""
        monitors: list[tuple[int, int, int, int, bool]] = []
        if sys.platform == "win32" and hasattr(user32, "EnumDisplayMonitors"):
            try:
                def _cb(hmon, _hdc, _lprc, _lp):
                    info = MONITORINFOEXW()
                    info.cbSize = ctypes.sizeof(MONITORINFOEXW)
                    if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                        r = info.rcMonitor
                        is_pri = bool(info.dwFlags & 1)
                        monitors.append((int(r.left), int(r.top), int(r.right), int(r.bottom), is_pri))
                    return True

                cb = MONITORENUMPROC(_cb)
                user32.EnumDisplayMonitors(0, None, cb, 0)
            except Exception as exc:
                log.warning("EnumDisplayMonitors failed: %s", exc)
        if not monitors:
            monitors.append((0, 0, sys_w, sys_h, True))
        monitors.sort(key=lambda m: (not m[4], m[0], m[1]))
        return monitors

    @classmethod
    def _resolve_monitor_targets(
        cls,
        workerw_rect: tuple[int, int, int, int],
        client_size: tuple[int, int],
        sys_size: tuple[int, int],
        display_mode: str = "primary",
        monitors: Optional[list[tuple[int, int, int, int, bool]]] = None,
    ) -> tuple[list[tuple[int, int, int, int, bool]], bool]:
        """
        Compute ``(rel_x, rel_y, w, h, is_primary)`` child placements inside ``WorkerW #2``
        and whether ``SetWindowRgn`` should clip ``WorkerW #2`` to avoid #F0F0F0 gray bleed
        on unused monitors.
        """
        wl, wt, wr, wb = workerw_rect
        ww = wr - wl
        wh = wb - wt
        cw, ch = client_size
        sw, sh = sys_size
        mode = (display_mode or "primary").strip().lower()
        if mode not in ("primary", "secondary", "all", "span"):
            mode = "primary"

        # If WorkerW rect is unavailable (e.g. unit-test mocks), fall back cleanly to (0,0,max(cw,sw),max(ch,sh)).
        if ww <= 0 or wh <= 0:
            fw = max(cw, sw)
            fh = max(ch, sh)
            return [(0, 0, fw, fh, True)], False

        if mode == "span":
            return [(0, 0, max(cw, ww, sw), max(ch, wh, sh), True)], False

        if mode == "secondary":
            mons = monitors if monitors is not None else cls._enumerate_monitors_win32(sw, sh)
            sec_mons = [m for m in mons if not m[4]]
            if sec_mons:
                ml, mt, mr, mb, _is_p = sec_mons[0]
                mw = mr - ml
                mh = mb - mt
                if mw > 0 and mh > 0:
                    rel_x = ml - wl
                    rel_y = mt - wt
                    apply_rgn = (ww > mw) or (wh > mh) or (rel_x != 0) or (rel_y != 0)
                    return [(rel_x, rel_y, mw, mh, False)], apply_rgn
            # Single monitor connected: fall through gracefully to primary.

        if mode == "all":
            mons = monitors if monitors is not None else cls._enumerate_monitors_win32(sw, sh)
            targets: list[tuple[int, int, int, int, bool]] = []
            for ml, mt, mr, mb, is_pri in mons:
                mw = mr - ml
                mh = mb - mt
                if mw > 0 and mh > 0:
                    targets.append((ml - wl, mt - wt, mw, mh, is_pri))
            if targets:
                return targets, False

        # Default: "primary" — always fits 1:1 on the primary monitor (0,0,sw,sh).
        rel_x = -wl
        rel_y = -wt
        apply_rgn = (ww > sw) or (wh > sh) or (wl != 0) or (wt != 0)
        return [(rel_x, rel_y, sw, sh, True)], apply_rgn

    def _apply_workerw_region(
        self, workerw_target: int, target: Optional[tuple[int, int, int, int]]
    ) -> None:
        """Clip WorkerW #2 to a single monitor rect or clear the region (None)."""
        if sys.platform != "win32" or not workerw_target or not user32.IsWindow(workerw_target):
            return
        try:
            if target is None:
                if self._worker_rgn_applied:
                    user32.SetWindowRgn(workerw_target, None, True)
                    self._worker_rgn_applied = False
                    log.info("Cleared WorkerW #2 window region (hwnd=0x%X)", workerw_target)
            else:
                tx, ty, tw, th = target
                hrgn = gdi32.CreateRectRgn(tx, ty, tx + tw, ty + th)
                if hrgn:
                    if user32.SetWindowRgn(workerw_target, hrgn, True):
                        self._worker_rgn_applied = True
                        log.info(
                            "Clipped WorkerW #2 region to primary monitor (%d,%d,%d,%d) so secondary monitors keep static wallpaper",
                            tx, ty, tx + tw, ty + th,
                        )
                    else:
                        gdi32.DeleteObject(hrgn)
        except Exception as exc:
            log.warning("_apply_workerw_region failed: %s", exc)

    def _spawn_secondary_monitor_mpv(
        self,
        mpv_bin: str,
        workerw_target: int,
        backend: str,
        video_path: str,
        speed: float,
        fit_mode: str,
        fps_limit: str,
        target: tuple[int, int, int, int],
        index: int,
    ) -> Optional[tuple[subprocess.Popen, WinMpvIPC, int, str]]:
        tx, ty, tw, th = target
        unique_id = uuid.uuid4().hex[:8]
        mpv_title = f"DesktopSuiteBgMpv_{unique_id}_m{index}"
        pipe_path = rf"\\.\pipe\mpv-livewal-{unique_id}"
        sec_log = str(get_log_dir() / f"mpv_mon{index}_latest.log")
        ipc = WinMpvIPC(pipe_path)
        cmd = self._build_cmd(
            mpv_bin, mpv_title, video_path, backend,
            speed, 0, True, fit_mode, fps_limit,
            screen_w=tw, screen_h=th, pipe_path=pipe_path, log_path=sec_log,
            pos_x=tx, pos_y=ty,
        )
        log.info("Spawning secondary monitor #%d mpv (%dx%d at %d,%d, backend=%s)", index, tw, th, tx, ty, backend)
        try:
            proc = subprocess.Popen(
                cmd,
                creationflags=0x08000000,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            log.warning("Failed to spawn secondary monitor mpv #%d: %s", index, exc)
            return None

        hwnd = 0
        start_poll = time.time()
        while time.time() - start_poll < 5.0:
            if proc.poll() is not None:
                break
            found = self._find_mpv_window(proc.pid, mpv_title)
            if found:
                hwnd = found
                break
            time.sleep(0.01)

        if not hwnd or proc.poll() is not None:
            self._terminate_proc(proc, ipc)
            return None

        try:
            user32.ShowWindow(hwnd, SW_HIDE)
            _delete_taskbar_tab(hwnd)
            if backend.startswith("gpu-"):
                v_start = time.time()
                while time.time() - v_start < 2.5 and proc.poll() is None:
                    res_vo = ipc.send_command(["get_property", "vo-configured"])
                    if res_vo and res_vo.get("data"):
                        break
                    time.sleep(0.03)
                ipc.send_command(["set_property", "msg-level", "all=warn,vo=v,hwdec=v"])
            self._apply_mpv_child_styles(hwnd, strip_visible=True)
            user32.SetParent(hwnd, workerw_target)
            _delete_taskbar_tab(hwnd)
            user32.SetWindowPos(
                hwnd, 0, tx, ty, tw, th,
                SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW,
            )
            user32.ShowWindow(hwnd, SW_SHOWNA)
            self._scrub_mpv_taskbar_windows(proc.pid, hwnd, workerw_target, tw, th, pos_x=tx, pos_y=ty)
            log.info("Secondary monitor #%d mpv 0x%X placed at (%d,%d %dx%d) (PID %d)", index, hwnd, tx, ty, tw, th, proc.pid)
            return (proc, ipc, hwnd, pipe_path)
        except Exception as exc:
            log.warning("Failed to reparent secondary monitor mpv #%d: %s", index, exc)
            self._terminate_proc(proc, ipc)
            if user32.IsWindow(hwnd):
                user32.DestroyWindow(hwnd)
            return None

    def start(
        self,
        video_path: str,
        speed: float = 1.0,
        volume: int = 50,
        mute: bool = True,
        fit_mode: str = "fill",
        fps_limit: str = "native",
        autopause: str = "maximized",
        display_mode: str = "primary",
    ) -> bool:
        self.stop(restore_wallpaper=False)

        mpv_bin = self.find_mpv()
        if not mpv_bin:
            self.last_error_message = "mpv.exe binary not found. Please ensure assets/bin/mpv.exe is present."
            log.error(self.last_error_message)
            return False

        if not Path(video_path).is_file():
            self.last_error_message = f"Wallpaper video not found: {video_path}"
            log.error(self.last_error_message)
            return False

        if sys.platform != "win32":
            log.warning("WinWallpaperEngine invoked on non-Windows platform")
            return False

        log.info(
            "WinWallpaperEngine.start(video=%r, speed=%.2f, volume=%d, mute=%s, fit=%s, fps=%s, autopause=%s, mpv_log=%s)",
            video_path, speed, volume, mute, fit_mode, fps_limit, autopause, self.log_path,
        )

        workerw_target = self.ensure_workerw()
        if not workerw_target:
            self.last_error_message = "Failed to locate Explorer desktop WorkerW target window."
            log.error(self.last_error_message)
            return False

        rect = wintypes.RECT()
        user32.GetClientRect(workerw_target, ctypes.byref(rect))
        wrect = wintypes.RECT()
        user32.GetWindowRect(workerw_target, ctypes.byref(wrect))
        sys_w = user32.GetSystemMetrics(SM_CXSCREEN)
        sys_h = user32.GetSystemMetrics(SM_CYSCREEN)
        targets, apply_rgn = self._resolve_monitor_targets(
            workerw_rect=(wrect.left, wrect.top, wrect.right, wrect.bottom),
            client_size=(rect.right - rect.left, rect.bottom - rect.top),
            sys_size=(sys_w, sys_h),
            display_mode=display_mode,
        )
        pos_x, pos_y, screen_w, screen_h, _is_pri = targets[0]
        self._apply_workerw_region(workerw_target, (pos_x, pos_y, screen_w, screen_h) if apply_rgn else None)
        log.info(
            "Target container hwnd=0x%X client=(%dx%d) wrect=(%d,%d,%d,%d) primary=(%dx%d) mode=%r -> primary_target=(%d,%d %dx%d) rgn=%s total_targets=%d",
            workerw_target, rect.right - rect.left, rect.bottom - rect.top,
            wrect.left, wrect.top, wrect.right, wrect.bottom,
            sys_w, sys_h, display_mode, pos_x, pos_y, screen_w, screen_h, apply_rgn, len(targets),
        )

        backends = self._preferred_backends()

        for backend in backends:
            unique_id = uuid.uuid4().hex[:8]
            mpv_title = f"DesktopSuiteBgMpv_{unique_id}"
            self.ipc_pipe_path = rf"\\.\pipe\mpv-livewal-{unique_id}"
            self._ipc = WinMpvIPC(self.ipc_pipe_path)

            cmd = self._build_cmd(
                mpv_bin, mpv_title, video_path, backend,
                speed, volume, mute, fit_mode, fps_limit,
                screen_w=screen_w, screen_h=screen_h,
                pipe_path=self.ipc_pipe_path, log_path=self.log_path,
                pos_x=pos_x, pos_y=pos_y,
            )
            log.info("Spawning mpv backend=%s: %s", backend, cmd)

            err_fh = None
            try:
                try:
                    err_fh = open(self.stderr_log_path, "wb")
                except OSError:
                    err_fh = None
                self._proc = subprocess.Popen(
                    cmd,
                    creationflags=0x08000000,  # CREATE_NO_WINDOW
                    stdin=subprocess.DEVNULL,
                    stdout=err_fh if err_fh is not None else subprocess.DEVNULL,
                    stderr=err_fh if err_fh is not None else subprocess.DEVNULL,
                )
            except Exception as exc:
                log.exception("Failed to spawn mpv process (backend=%s): %s", backend, exc)
                continue
            finally:
                if err_fh is not None:
                    try:
                        err_fh.close()
                    except Exception:
                        pass

            log.info("Spawned mpv PID=%d (backend=%s, title=%r)", self._proc.pid, backend, mpv_title)

            # Poll fast (10ms) for mpv top-level window creation (up to 5.0 seconds for cold/AV-scanned startup)
            mpv_hwnd = 0
            start_poll = time.time()
            while time.time() - start_poll < 5.0:
                if self._proc.poll() is not None:
                    break
                found = self._find_mpv_window(self._proc.pid, mpv_title)
                if found:
                    mpv_hwnd = found
                    break
                time.sleep(0.01)

            elapsed_poll = time.time() - start_poll
            log.info(
                "mpv window poll finished in %.2fs: hwnd=0x%X, proc.poll()=%s",
                elapsed_poll, mpv_hwnd or 0, self._proc.poll(),
            )

            if mpv_hwnd and self._proc.poll() is None:
                try:
                    # Hide while top-level and strip taskbar button BEFORE VO settle & reparent
                    user32.ShowWindow(mpv_hwnd, SW_HIDE)
                    _delete_taskbar_tab(mpv_hwnd)

                    # For zero-copy/shader --vo=gpu backends, ensure swapchain/GL context & HW decoder
                    # initialize cleanly in-process before reparenting into WorkerW #2.
                    if backend.startswith("gpu-"):
                        vo_ok = False
                        cur_vo = None
                        hw_cur = None
                        vo_ready_at = None
                        verify_start = time.time()
                        while time.time() - verify_start < 3.0 and self._proc.poll() is None:
                            res_vo = self._ipc.send_command(["get_property", "vo-configured"])
                            res_cvo = self._ipc.send_command(["get_property", "current-vo"])
                            res_hw = self._ipc.send_command(["get_property", "hwdec-current"])
                            vo_ok = bool(res_vo and res_vo.get("data"))
                            cur_vo = res_cvo.get("data") if res_cvo else None
                            hw_cur = res_hw.get("data") if res_hw else None
                            if vo_ok:
                                if vo_ready_at is None:
                                    vo_ready_at = time.time()
                                if (hw_cur and str(hw_cur).lower() not in ("no", "none")) or (
                                    time.time() - vo_ready_at >= 0.75
                                ):
                                    break
                            time.sleep(0.025)

                        log.info(
                            "Pre-reparent GPU verify (%s in %.2fs): vo-configured=%s current-vo=%r hwdec-current=%r",
                            backend, time.time() - verify_start, vo_ok, cur_vo, hw_cur,
                        )
                        hw_active = bool(hw_cur) and str(hw_cur).lower() not in ("no", "none")
                        if not vo_ok or not hw_active:
                            log.warning(
                                "Backend %s did not activate HW-accelerated gpu VO (vo=%s, hwdec=%r); trying next backend",
                                backend, vo_ok, hw_cur,
                            )
                            stderr_tail = read_log_tail(self.stderr_log_path, max_lines=40)
                            mpv_tail = read_log_tail(self.log_path, max_lines=50)
                            log.warning("mpv stderr (%s) after %s:\n%s", self.stderr_log_path, backend, stderr_tail)
                            log.warning("mpv log tail (%s) after %s:\n%s", self.log_path, backend, mpv_tail)
                            self._terminate_proc(self._proc, self._ipc)
                            self._proc = None
                            self._ipc = None
                            if user32.IsWindow(mpv_hwnd):
                                user32.DestroyWindow(mpv_hwnd)
                            continue
                        # Reduce runtime verbosity once GPU pipeline is confirmed healthy
                        self._ipc.send_command(["set_property", "msg-level", "all=warn,vo=v,hwdec=v"])

                    old_style, new_style, err_style, old_exstyle, new_exstyle, err_exstyle = (
                        self._apply_mpv_child_styles(mpv_hwnd, strip_visible=True)
                    )

                    # 3. Reparent into WorkerW #2 while still hidden
                    prev_parent = user32.SetParent(mpv_hwnd, workerw_target)
                    err_parent = kernel32.GetLastError()
                    _delete_taskbar_tab(mpv_hwnd)

                    # 4. Position, size, and show without activating
                    swp_ok = user32.SetWindowPos(
                        mpv_hwnd, 0, pos_x, pos_y, screen_w, screen_h,
                        SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW
                    )
                    err_swp = kernel32.GetLastError()
                    user32.ShowWindow(mpv_hwnd, SW_SHOWNA)
                    # Purge any Explorer shell-hook taskbar entry queued during creation/show
                    self._scrub_mpv_taskbar_windows(
                        self._proc.pid, mpv_hwnd, workerw_target, screen_w, screen_h,
                        pos_x=pos_x, pos_y=pos_y,
                    )

                    actual_parent = user32.GetParent(mpv_hwnd)
                    actual_vis = bool(user32.IsWindowVisible(mpv_hwnd))
                    mrect = wintypes.RECT()
                    user32.GetWindowRect(mpv_hwnd, ctypes.byref(mrect))

                    log.info(
                        "Reparent metrics: style=0x%08X->0x%08X(err=%d), ex=0x%08X->0x%08X(err=%d), "
                        "SetParent prev=0x%X actual_parent=0x%X(err=%d), SetWindowPos=%s(err=%d), "
                        "vis=%s, rect=(%d,%d,%d,%d)",
                        old_style & 0xFFFFFFFF, new_style & 0xFFFFFFFF, err_style,
                        old_exstyle & 0xFFFFFFFF, new_exstyle & 0xFFFFFFFF, err_exstyle,
                        prev_parent or 0, actual_parent or 0, err_parent,
                        bool(swp_ok), err_swp, actual_vis,
                        mrect.left, mrect.top, mrect.right, mrect.bottom,
                    )

                    self.mpv_hwnd = mpv_hwnd
                    self.host_hwnd = mpv_hwnd
                    log.info(
                        "mpv window 0x%X successfully reparented into container (0x%X) on backend %s (PID %s)",
                        mpv_hwnd, workerw_target, backend, self._proc.pid
                    )
                    log_win32_window_tree(f"after reparent ({backend})", log)

                    # Spawn independent muted mpv instances for secondary monitors in "all" mode
                    extra_ipcs: list[WinMpvIPC] = []
                    if len(targets) > 1:
                        for idx, (tx, ty, tw, th, _is_p) in enumerate(targets[1:], start=1):
                            sec = self._spawn_secondary_monitor_mpv(
                                mpv_bin, workerw_target, backend, video_path,
                                speed, fit_mode, fps_limit, (tx, ty, tw, th), idx,
                            )
                            if sec is not None:
                                self._extra_mpvs.append(sec)
                                extra_ipcs.append(sec[1])

                    self._autopause = WinAutoPauseWatcher(
                        self._ipc, mode=autopause, mpv_pid=self._proc.pid, extra_ipcs=extra_ipcs,
                    )
                    self._autopause.start()
                    self._start_health_probe(
                        self._proc, self._ipc, mpv_hwnd, workerw_target, screen_w, screen_h, backend,
                        pos_x=pos_x, pos_y=pos_y,
                    )
                    return True
                except Exception as exc:
                    log.exception("Failed to reparent mpv window: %s", exc)

            # Process exited or failed window creation/reparenting — terminate before next backend
            proc_before = self._proc
            rc = self._terminate_proc(proc_before, self._ipc)
            self._proc = None
            self._ipc = None
            if mpv_hwnd and user32.IsWindow(mpv_hwnd):
                user32.DestroyWindow(mpv_hwnd)
            self._destroy_mpv_window()

            stderr_tail = read_log_tail(self.stderr_log_path, max_lines=40)
            mpv_tail = read_log_tail(self.log_path, max_lines=50)
            log.warning("mpv stderr (%s) after backend=%s failure:\n%s", self.stderr_log_path, backend, stderr_tail)
            log.warning("mpv tail (%s) after backend=%s failure:\n%s", self.log_path, backend, mpv_tail)

            if rc is not None:
                unsigned_rc = rc & 0xFFFFFFFF
                if unsigned_rc == STATUS_ENTRYPOINT_NOT_FOUND:
                    self.last_error_message = (
                        "mpv.exe is incompatible with Windows 7 (STATUS_ENTRYPOINT_NOT_FOUND 0xC0000139). "
                        "Use the bundled Windows 7 compatible mpv build (2023-08-27 / 2023-09-17)."
                    )
                    log.error(self.last_error_message)
                    return False
                log.warning("Backend %s failed with exit code %s (0x%08X); trying fallback...", backend, rc, unsigned_rc)

        self.last_error_message = f"mpv failed to initialize video output. Check {self.log_path}"
        log.error(self.last_error_message)
        self.stop(restore_wallpaper=True)
        return False

    @staticmethod
    def _apply_mpv_child_styles(
        hwnd: int, strip_visible: bool = False
    ) -> tuple[int, int, int, int, int, int]:
        """Strip popup/frame/appwindow styles and enforce click/hover-transparent child styles."""
        old_style = user32.GetWindowLongPtrW(hwnd, GWL_STYLE)
        strip_mask = WS_POPUP | WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
        if strip_visible:
            strip_mask |= WS_VISIBLE
        new_style = (old_style & ~strip_mask) | WS_CHILD | WS_CLIPSIBLINGS
        if new_style != old_style:
            user32.SetWindowLongPtrW(hwnd, GWL_STYLE, new_style)
        err_style = kernel32.GetLastError()

        old_exstyle = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        new_exstyle = (
            (old_exstyle & ~WS_EX_APPWINDOW)
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
            | WS_EX_TRANSPARENT
            | WS_EX_NOPARENTNOTIFY
        )
        if new_exstyle != old_exstyle:
            user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, new_exstyle)
        err_exstyle = kernel32.GetLastError()
        return old_style, new_style, err_style, old_exstyle, new_exstyle, err_exstyle

    def _scrub_mpv_taskbar_windows(
        self,
        pid: int,
        main_hwnd: int,
        workerw_target: int,
        screen_w: int,
        screen_h: int,
        pos_x: int = 0,
        pos_y: int = 0,
    ) -> list[str]:
        """
        Ensure neither `main_hwnd` nor any auxiliary top-level window owned by `pid`
        holds a Windows taskbar button or non-child/appwindow style.
        """
        if sys.platform != "win32":
            return []

        found_top: list[str] = []
        _delete_taskbar_tab(main_hwnd)

        def _enum_mpv_cb(hwnd, _lparam):
            win_pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if win_pid.value != pid:
                return True
            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls_buf, 128)
            st = user32.GetWindowLongPtrW(hwnd, GWL_STYLE)
            ex = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
            vis = bool(user32.IsWindowVisible(hwnd))
            par = user32.GetParent(hwnd) or 0
            found_top.append(
                f"hwnd=0x{hwnd:X}(cls={cls_buf.value!r},vis={vis},par=0x{par:X},"
                f"st=0x{st & 0xFFFFFFFF:08X},ex=0x{ex & 0xFFFFFFFF:08X})"
            )
            if hwnd == main_hwnd:
                self._apply_mpv_child_styles(hwnd, strip_visible=False)
                if par != workerw_target:
                    user32.SetParent(hwnd, workerw_target)
                    user32.SetWindowPos(
                        hwnd, 0, pos_x, pos_y, screen_w, screen_h,
                        SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW,
                    )
            else:
                # Any secondary top-level window created by mpv must never sit in the taskbar
                if vis or not (ex & WS_EX_TOOLWINDOW) or (ex & WS_EX_APPWINDOW):
                    user32.SetWindowLongPtrW(
                        hwnd, GWL_EXSTYLE, (ex & ~WS_EX_APPWINDOW) | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
                    )
                    if vis:
                        user32.ShowWindow(hwnd, SW_HIDE)
            _delete_taskbar_tab(hwnd)
            return True

        try:
            cb = WNDENUMPROC(_enum_mpv_cb)
            user32.EnumWindows(cb, 0)
        except Exception as exc:
            log.debug("EnumWindows taskbar scrub error (pid=%d): %s", pid, exc)
        return found_top

    def _start_health_probe(
        self,
        proc: subprocess.Popen,
        ipc: WinMpvIPC,
        mpv_hwnd: int,
        workerw_target: int,
        screen_w: int,
        screen_h: int,
        backend: str,
        pos_x: int = 0,
        pos_y: int = 0,
    ) -> None:
        """Schedule non-blocking post-launch scrubs (removing delayed taskbar tabs) and health probes."""
        def _probe():
            props = [
                "pause", "core-idle", "vo-configured", "current-vo",
                "hwdec-current", "video-params/w", "video-params/h", "time-pos", "eof-reached",
            ]
            # Early intervals flush Explorer's async HSHELL_WINDOWCREATED & mpv's vo_w32_config;
            # later intervals inspect live IPC state.
            schedule_steps = (
                (0.20, False),
                (0.45, False),
                (0.85, True),
                (1.50, False),
                (2.00, True),
            )
            elapsed = 0.0
            for wait_dt, run_ipc in schedule_steps:
                time.sleep(wait_dt)
                elapsed += wait_dt
                if self._proc is not proc:
                    return
                rc = proc.poll()
                if rc is not None:
                    log.warning("mpv exited unexpectedly (rc=%s). Tail:\n%s", rc, read_log_tail(self.log_path, 30))
                    return

                scrubbed = self._scrub_mpv_taskbar_windows(
                    proc.pid, mpv_hwnd, workerw_target, screen_w, screen_h, pos_x=pos_x, pos_y=pos_y
                )
                if not run_ipc:
                    continue

                win_ok = bool(user32.IsWindow(mpv_hwnd))
                win_vis = bool(user32.IsWindowVisible(mpv_hwnd)) if win_ok else False
                parent_hwnd = user32.GetParent(mpv_hwnd) if win_ok else 0
                st_cur = user32.GetWindowLongPtrW(mpv_hwnd, GWL_STYLE) & 0xFFFFFFFF if win_ok else 0
                ex_cur = user32.GetWindowLongPtrW(mpv_hwnd, GWL_EXSTYLE) & 0xFFFFFFFF if win_ok else 0
                mrect = wintypes.RECT()
                if win_ok:
                    user32.GetWindowRect(mpv_hwnd, ctypes.byref(mrect))
                state = {}
                for p in props:
                    res = ipc.send_command(["get_property", p])
                    state[p] = res.get("data") if res else None
                log.info(
                    "mpv health probe (+%.1fs, backend=%s, pid=%d, rc=%s): "
                    "IsWindow=%s vis=%s parent=0x%X st=0x%08X ex=0x%08X rect=(%d,%d,%d,%d) top_wins=%s ipc=%s",
                    elapsed, backend, proc.pid, rc, win_ok, win_vis, parent_hwnd or 0,
                    st_cur, ex_cur, mrect.left, mrect.top, mrect.right, mrect.bottom,
                    scrubbed, state,
                )

        threading.Thread(target=_probe, daemon=True, name="mpv-health-probe").start()

    @staticmethod
    def _find_mpv_window(pid: int, mpv_title: str) -> int:
        """Locate mpv's top-level window by exact title, falling back to PID + class 'mpv'."""
        if sys.platform != "win32":
            return 0
        found = user32.FindWindowW(None, mpv_title)
        if found and user32.IsWindow(found):
            return int(found)
        if WNDENUMPROC is None:
            return 0

        matched = 0

        def _enum_cb(hwnd, _lparam):
            nonlocal matched
            win_pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if win_pid.value != pid:
                return True
            cls_buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls_buf, 64)
            if cls_buf.value != "mpv":
                return True
            title_buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title_buf, 256)
            if title_buf.value in (mpv_title, "mpv"):
                matched = int(hwnd)
                return False
            return True

        try:
            cb = WNDENUMPROC(_enum_cb)
            user32.EnumWindows(cb, 0)
        except Exception:
            pass
        return matched

    @staticmethod
    def _terminate_proc(
        proc: Optional[subprocess.Popen],
        ipc: Optional[WinMpvIPC] = None,
    ) -> Optional[int]:
        """Gracefully quit an mpv subprocess via IPC, force-killing if it stays alive."""
        if proc is None:
            return None
        pid = getattr(proc, "pid", None)
        rc = proc.poll()
        if rc is None:
            if ipc is not None:
                try:
                    ipc.send_command(["quit"])
                except Exception:
                    pass
            try:
                rc = proc.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                log.info("mpv PID=%s did not quit cleanly via IPC; force-killing", pid)
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    rc = proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    rc = proc.poll()
        return rc

    def _destroy_mpv_window(self) -> None:
        if sys.platform == "win32" and self.mpv_hwnd and user32.IsWindow(self.mpv_hwnd):
            user32.DestroyWindow(self.mpv_hwnd)
        self.mpv_hwnd = None
        self.host_hwnd = None

    def stop(self, restore_wallpaper: bool = True) -> None:
        """
        Cleanly terminates mpv, destroys mpv child window, and restores desktop wallpaper.
        """
        log.info(
            "WinWallpaperEngine.stop(restore_wallpaper=%s, has_proc=%s, mpv_hwnd=0x%X)",
            restore_wallpaper, self._proc is not None, self.mpv_hwnd or 0,
        )
        if self._autopause:
            self._autopause.stop()
            self._autopause = None

        if self._extra_mpvs:
            for x_proc, x_ipc, x_hwnd, _x_pipe in self._extra_mpvs:
                try:
                    self._terminate_proc(x_proc, x_ipc)
                    if sys.platform == "win32" and x_hwnd and user32.IsWindow(x_hwnd):
                        user32.DestroyWindow(x_hwnd)
                except Exception:
                    pass
            self._extra_mpvs.clear()

        if self._proc is not None:
            pid = self._proc.pid
            rc = self._terminate_proc(self._proc, self._ipc)
            log.info("mpv PID=%d stopped (exit_code=%s)", pid, rc)
            self._proc = None

        self._ipc = None
        self.ipc_pipe_path = None
        self._destroy_mpv_window()

        if restore_wallpaper and sys.platform == "win32":
            self.refresh_desktop_wallpaper()

    def restart(
        self,
        video_path: str,
        speed: float = 1.0,
        volume: int = 50,
        mute: bool = True,
        fit_mode: str = "fill",
        fps_limit: str = "native",
        autopause: str = "maximized",
        display_mode: str = "primary",
    ) -> bool:
        self.stop(restore_wallpaper=False)
        return self.start(video_path, speed, volume, mute, fit_mode, fps_limit, autopause, display_mode)

    def refresh_desktop_wallpaper(self) -> None:
        """Repaint the static desktop wallpaper and force repaint of WorkerW windows and Progman."""
        if sys.platform != "win32":
            return
        try:
            if self._worker_rgn_applied and self._worker_hwnd and user32.IsWindow(self._worker_hwnd):
                user32.SetWindowRgn(self._worker_hwnd, None, True)
                self._worker_rgn_applied = False
            if (
                self._worker_orig_exstyle is not None
                and self._worker_hwnd
                and user32.IsWindow(self._worker_hwnd)
            ):
                user32.SetWindowLongPtrW(self._worker_hwnd, GWL_EXSTYLE, self._worker_orig_exstyle)
                user32.SetWindowPos(
                    self._worker_hwnd, 0, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                )
                self._worker_orig_exstyle = None

            user32.SystemParametersInfoW(SPI_SETDESKWALLPAPER, 0, None, SPIF_SENDCHANGE)
            flags = RDW_ERASE | RDW_INVALIDATE | RDW_INTERNALPAINT | RDW_ALLCHILDREN | RDW_UPDATENOW | RDW_FRAME
            for hwnd in (self._worker_hwnd, self._defview_parent_hwnd, self._progman_hwnd):
                if hwnd and user32.IsWindow(hwnd):
                    user32.RedrawWindow(hwnd, None, None, flags)
            log.debug("Refreshed static desktop wallpaper")
        except Exception as exc:
            log.warning("refresh_desktop_wallpaper error: %s", exc)

    def toggle_pause(self) -> bool:
        if not self._ipc or not self._ipc.is_alive():
            log.warning("toggle_pause: mpv IPC not alive")
            return False
        res = self._ipc.send_command(["get_property", "pause"])
        if res and "data" in res:
            is_paused = bool(res["data"])
            ok = self._ipc.resume() if is_paused else self._ipc.pause()
            for _p, x_ipc, _h, _pp in self._extra_mpvs:
                if is_paused:
                    x_ipc.resume()
                else:
                    x_ipc.pause()
            log.info("toggle_pause: %s -> %s (ok=%s)", "RESUMED" if is_paused else "PAUSED", not is_paused, ok)
            return ok
        return False

    def set_volume(self, vol: int) -> None:
        if self._ipc:
            ok = self._ipc.set_volume(vol)
            log.debug("set_volume(%d) -> ok=%s", vol, ok)

    def set_speed(self, speed: float) -> None:
        if self._ipc:
            ok = self._ipc.set_speed(speed)
            for _p, x_ipc, _h, _pp in self._extra_mpvs:
                x_ipc.set_speed(speed)
            log.debug("set_speed(%.2f) -> ok=%s", speed, ok)

    def set_mute(self, mute: bool) -> None:
        if self._ipc:
            ok = self._ipc.set_mute(mute)
            log.info("set_mute(%s) -> ok=%s", mute, ok)
