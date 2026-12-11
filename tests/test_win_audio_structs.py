"""
tests.test_win_audio_structs
============================
Verifies packed C memory layout for Win32 WAVEFORMATEX / WAVEFORMATEXTENSIBLE
and font GDI ctypes scoping (no UnboundLocalError).
"""

from __future__ import annotations

import ctypes
from pathlib import Path
import sys
import unittest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:
    import numpy as np
    _HAS_NUMPY = True
except ImportError:
    np = None
    _HAS_NUMPY = False


class TestWinAudioStructsAndFonts(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32" and _HAS_NUMPY, "Requires win32 + numpy")
    def test_waveformatextensible_packed_offsets(self):
        from src.canvas import win_audio

        self.assertEqual(ctypes.sizeof(win_audio.WAVEFORMATEX), 18)
        self.assertEqual(ctypes.sizeof(win_audio.WAVEFORMATEXTENSIBLE), 40)
        self.assertEqual(win_audio.WAVEFORMATEXTENSIBLE.Samples.offset, 18)
        self.assertEqual(win_audio.WAVEFORMATEXTENSIBLE.dwChannelMask.offset, 20)
        self.assertEqual(win_audio.WAVEFORMATEXTENSIBLE.SubFormat.offset, 24)

        # Simulate hardware 32-bit 48kHz stereo IEEE_FLOAT WAVEFORMATEXTENSIBLE bytes
        raw = bytearray(40)
        raw[0:2] = (0xFFFE).to_bytes(2, "little")     # wFormatTag
        raw[2:4] = (2).to_bytes(2, "little")          # nChannels
        raw[4:8] = (48000).to_bytes(4, "little")      # nSamplesPerSec
        raw[8:12] = (384000).to_bytes(4, "little")    # nAvgBytesPerSec
        raw[12:14] = (8).to_bytes(2, "little")        # nBlockAlign
        raw[14:16] = (32).to_bytes(2, "little")       # wBitsPerSample
        raw[16:18] = (22).to_bytes(2, "little")       # cbSize
        raw[18:20] = (32).to_bytes(2, "little")       # Samples.wValidBitsPerSample
        raw[20:24] = (3).to_bytes(4, "little")        # dwChannelMask (stereo)
        raw[24:40] = bytes(win_audio.KSDATAFORMAT_SUBTYPE_IEEE_FLOAT)

        ext = win_audio.WAVEFORMATEXTENSIBLE.from_buffer_copy(raw)
        self.assertEqual(ext.Format.wFormatTag, 0xFFFE)
        self.assertEqual(ext.Format.cbSize, 22)
        self.assertEqual(ext.Samples, 32)
        self.assertEqual(ext.dwChannelMask, 3)
        self.assertEqual(ext.SubFormat, win_audio.KSDATAFORMAT_SUBTYPE_IEEE_FLOAT)


try:
    import cairo as _cairo  # noqa: F401
    from PyQt5.QtGui import QImage, QPaintEvent, QPainter
    from PyQt5.QtWidgets import QApplication
    _HAS_CAIRO_QT = True
except Exception:
    _HAS_CAIRO_QT = False


class TestSharedCairoQtSurface(unittest.TestCase):
    @unittest.skipUnless(
        sys.platform == "win32" and _HAS_NUMPY and _HAS_CAIRO_QT,
        "Requires win32 + PyQt5 + cairo + numpy",
    )
    def test_shared_surface_preserves_cairo_strokes_across_clears(self):
        from src.core.win7_font_engine import BundledFontRegistry, SharedCairoQtSurface
        from src.themes.base import TimeData
        from src.themes.registry import OriginalCursiveTheme

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)

        surface = SharedCairoQtSurface(500, 120, BundledFontRegistry())
        try:
            theme = OriginalCursiveTheme()
            cfg = {
                "clock_color": "#FF0000",
                "date_color": "#D0D0D0",
                "visualizer_color": "#FF0000",
                "scale": 1.0,
                "visualizer_intensity": 0.65,
            }
            td = TimeData(is_24h=False)
            bars = np.ones(27, dtype=np.float32)

            def _render_once() -> None:
                surface.clear_transparent()
                ctx = surface.create_context()
                theme.draw_clock(ctx, 500, 120, cfg, td)
                theme.draw_visualizer(ctx, 500, 120, cfg, bars)

            for _ in range(3):
                _render_once()

            blit_img = surface.get_blit_qimage()
            self.assertEqual(int(blit_img.constBits()), surface._buf_addr)
            self.assertEqual(blit_img.pixelColor(0, 0).alpha(), 0)

            vis_px = blit_img.pixelColor(215, 108)
            self.assertGreater(vis_px.alpha(), 150)
            self.assertGreater(vis_px.red(), 150)
            self.assertEqual(vis_px.green(), 0)
            self.assertEqual(vis_px.blue(), 0)

            # Simulate WinCanvasWindow.paintEvent blitting onto a Qt surface, then re-render
            dest = QImage(500, 120, QImage.Format_ARGB32_Premultiplied)
            dest.fill(0)
            painter = QPainter(dest)
            try:
                painter.drawImage(0, 0, blit_img)
            finally:
                painter.end()
            del blit_img

            blitted_px = dest.pixelColor(215, 108)
            self.assertGreater(blitted_px.alpha(), 150)
            self.assertGreater(blitted_px.red(), 150)

            for _ in range(3):
                _render_once()
            blit_img2 = surface.get_blit_qimage()
            self.assertEqual(int(blit_img2.constBits()), surface._buf_addr)
            vis_px2 = blit_img2.pixelColor(215, 108)
            self.assertGreater(vis_px2.alpha(), 150)
            self.assertGreater(vis_px2.red(), 150)
            del blit_img2

            # Verify cached QFontMetricsF lookup + partial surface rect copy
            reg = surface.font_registry
            p1 = reg.resolve_qfont_with_metrics("Bebas Neue", 0, 0, 24.0)
            p2 = reg.resolve_qfont_with_metrics("Bebas Neue", 0, 0, 24.0)
            self.assertIs(p1, p2)
        finally:
            surface.dispose()

    @unittest.skipUnless(
        sys.platform == "win32" and _HAS_NUMPY and _HAS_CAIRO_QT,
        "Requires win32 + PyQt5 + cairo + numpy",
    )
    def test_win_canvas_static_cache_and_app_icon(self):
        from src.canvas.win_window import WinDesktopCanvasWindow
        from src.themes.registry import OriginalCursiveTheme
        from src.windows.app import load_app_icon

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)

        icon = load_app_icon()
        self.assertFalse(icon.isNull())
        self.assertGreaterEqual(len(icon.availableSizes()), 3)

        class _MemCfg:
            def __init__(self) -> None:
                self.data = {
                    "canvas.active_theme": "Original Cursive",
                    "canvas.clock_color": "#FF0000",
                    "canvas.date_color": "#D0D0D0",
                    "canvas.visualizer_color": "#FF0000",
                    "canvas.visualizer_intensity": 0.65,
                    "canvas.scale": 1.0,
                }

            def get(self, key: str, default=None):
                return self.data.get(key, default)

            def set(self, key: str, val) -> None:
                self.data[key] = val

            def save(self) -> None:
                pass

        class _DummyAudio:
            def __init__(self) -> None:
                import threading
                self.lock = threading.Lock()
                self.bars = np.zeros(27, dtype=np.float32)

        audio = _DummyAudio()
        win = WinDesktopCanvasWindow(_MemCfg(), OriginalCursiveTheme(), audio_stream=audio)
        try:
            win._timer.stop()
            win._on_tick()
            self.assertEqual(win._static_rebuilds, 1)
            win.paintEvent(QPaintEvent(win.rect()))
            first_paints = win._paint_count
            self.assertEqual(first_paints, 1)

            # Idle & silent tick should skip full repaints and never rebuild static text
            win._on_tick()
            self.assertEqual(win._static_rebuilds, 1)

            # Audio bars arriving should animate visualizer without rebuilding static text
            with audio.lock:
                audio.bars[:] = 1.0
            win._on_tick()
            self.assertEqual(win._static_rebuilds, 1)
            self.assertFalse(win._vis_dirty_rect.isEmpty())
            win.paintEvent(QPaintEvent(win._vis_dirty_rect))
            self.assertGreater(win._paint_count, first_paints)
            self.assertEqual(win._static_rebuilds, 1)

            blit = win._shared_surface.get_blit_qimage()
            bar_px = blit.pixelColor(683, 452)
            self.assertGreater(bar_px.alpha(), 150)
            self.assertGreater(bar_px.red(), 150)
            self.assertEqual(bar_px.green(), 0)
            self.assertEqual(bar_px.blue(), 0)
        finally:
            win.stop()
            app.processEvents()

    @unittest.skipUnless(
        sys.platform == "win32" and _HAS_NUMPY and _HAS_CAIRO_QT,
        "Requires win32 + PyQt5 + cairo + numpy",
    )
    def test_control_center_ui_unchopped_at_default_and_min_size(self):
        from src.themes.registry import REGISTRY
        from src.windows.app import load_app_icon
        from src.windows.control_center import ControlCenterWindow

        app = QApplication.instance() or QApplication([])
        icon = load_app_icon()

        class _MemCfg:
            def __init__(self) -> None:
                self.data = {
                    "wallpaper.video_path": "demo.mp4",
                    "wallpaper.shortcut": "Disabled",
                    "canvas.active_theme": "Original Cursive",
                }

            def get(self, key: str, default=None):
                return self.data.get(key, default)

            def set(self, key: str, val) -> None:
                self.data[key] = val

            def save(self) -> None:
                pass

        class _DummyEngine:
            def is_running(self) -> bool:
                return False

            def set_volume(self, _v):
                pass

            def set_speed(self, _s):
                pass

            def set_mute(self, _m):
                pass

        class _DummyCtrl:
            def __init__(self) -> None:
                self.cfg = _MemCfg()
                self.registry = REGISTRY
                self.engine = _DummyEngine()
                self.app_icon = icon
                self.canvas = None
                self.audio = type("_A", (), {"set_intensity": lambda *a: None})()

        win = ControlCenterWindow(_DummyCtrl())
        try:
            win.show()
            app.processEvents()
            self.assertFalse(win.windowIcon().isNull())

            for w, h in ((win.width(), win.height()), (460, 480)):
                win.resize(w, h)
                app.processEvents()
                for tab_btn in (win.btn_tab_wp, win.btn_tab_cv, win.btn_tab_app):
                    txt = tab_btn.text().replace("&&", "&")
                    needed_w = tab_btn.fontMetrics().horizontalAdvance(txt)
                    self.assertGreaterEqual(
                        tab_btn.width(),
                        needed_w + 16,
                        f"Tab {txt!r} chopped at {w}x{h}: btn_w={tab_btn.width()} < needed={needed_w + 16}",
                    )
                win.btn_tab_wp.click()
                app.processEvents()
                self.assertLessEqual(win.content_wp.width(), win.scroll_wp.viewport().width())
                self.assertLessEqual(win.content_wp.minimumSizeHint().width(), win.scroll_wp.viewport().width())

                win.btn_tab_cv.click()
                app.processEvents()
                self.assertLessEqual(win.content_cv.width(), win.scroll_cv.viewport().width())
                self.assertLessEqual(win.content_cv.minimumSizeHint().width(), win.scroll_cv.viewport().width())

                win.btn_tab_app.click()
                app.processEvents()
                self.assertLessEqual(win.content_app.width(), win.scroll_app.viewport().width())
                self.assertLessEqual(win.content_app.minimumSizeHint().width(), win.scroll_app.viewport().width())
        finally:
            win.close()
            app.processEvents()

    @unittest.skipUnless(
        sys.platform == "win32" and _HAS_NUMPY and _HAS_CAIRO_QT,
        "Requires win32 + PyQt5 + cairo + numpy",
    )
    def test_bundled_font_weights_and_text_drop_shadow(self):
        from PyQt5.QtGui import QFont, QFontInfo
        import cairo
        from src.core.win7_font_engine import BundledFontRegistry, SharedCairoQtSurface

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)

        reg = BundledFontRegistry()
        loaded = reg.load_fonts_from_directory(_ROOT / "assets" / "fonts")
        self.assertGreaterEqual(loaded, 10)

        self.assertIn(QFont.Normal, reg.available_weights.get("Montserrat", []))
        self.assertIn(QFont.Bold, reg.available_weights.get("Montserrat", []))
        self.assertIn(QFont.Normal, reg.available_weights.get("Cinzel", []))
        self.assertIn(QFont.Bold, reg.available_weights.get("Cinzel", []))
        self.assertIn(QFont.Bold, reg.available_weights.get("Orbitron", []))
        self.assertIn(QFont.Bold, reg.available_weights.get("Caveat", []))

        q_mont_norm = reg.resolve_qfont("Montserrat", cairo.FontSlant.NORMAL, cairo.FontWeight.NORMAL, 24.0)
        q_mont_bold = reg.resolve_qfont("Montserrat", cairo.FontSlant.NORMAL, cairo.FontWeight.BOLD, 24.0)
        q_orb_bold = reg.resolve_qfont("Orbitron", cairo.FontSlant.NORMAL, cairo.FontWeight.BOLD, 24.0)
        q_cinzel_norm = reg.resolve_qfont("Cinzel", cairo.FontSlant.NORMAL, cairo.FontWeight.NORMAL, 24.0)
        q_caveat_bold = reg.resolve_qfont("Caveat", cairo.FontSlant.NORMAL, cairo.FontWeight.BOLD, 24.0)

        self.assertEqual(QFontInfo(q_mont_norm).weight(), QFont.Normal)
        self.assertEqual(QFontInfo(q_mont_bold).weight(), QFont.Bold)
        self.assertGreater(QFontInfo(q_mont_bold).weight(), QFontInfo(q_mont_norm).weight())
        self.assertEqual(QFontInfo(q_orb_bold).weight(), QFont.Bold)
        self.assertEqual(QFontInfo(q_cinzel_norm).weight(), QFont.Normal)
        self.assertEqual(QFontInfo(q_caveat_bold).weight(), QFont.Bold)

        surface = SharedCairoQtSurface(160, 80, reg)
        try:
            # 1. With text_shadow=True, bright text leaves non-transparent dark shadow pixels
            surface.clear_transparent()
            ctx = surface.create_context(text_shadow=True)
            ctx.select_font_face("Montserrat", cairo.FontSlant.NORMAL, cairo.FontWeight.BOLD)
            ctx.set_font_size(40.0)
            ctx.set_source_rgba(1.0, 1.0, 1.0, 1.0)
            ctx.move_to(20.0, 50.0)
            ctx.show_text("II")
            img_shadow = surface.get_blit_qimage()

            shadow_dark_pixels = 0
            for x in range(15, 70):
                for y in range(15, 65):
                    col = img_shadow.pixelColor(x, y)
                    if col.alpha() > 10 and col.red() < 20 and col.green() < 20 and col.blue() < 20:
                        shadow_dark_pixels += 1
            self.assertGreater(shadow_dark_pixels, 0, "Expected dark drop-shadow edge pixels around bright text")

            # 2. With text_shadow=False, pure white text produces zero dark shadow pixels
            surface.clear_transparent()
            ctx_plain = surface.create_context(text_shadow=False)
            ctx_plain.select_font_face("Montserrat", cairo.FontSlant.NORMAL, cairo.FontWeight.BOLD)
            ctx_plain.set_font_size(40.0)
            ctx_plain.set_source_rgba(1.0, 1.0, 1.0, 1.0)
            ctx_plain.move_to(20.0, 50.0)
            ctx_plain.show_text("II")
            img_plain = surface.get_blit_qimage()

            plain_dark_pixels = 0
            for x in range(15, 70):
                for y in range(15, 65):
                    col = img_plain.pixelColor(x, y)
                    if col.alpha() > 10 and col.red() < 20 and col.green() < 20 and col.blue() < 20:
                        plain_dark_pixels += 1
            self.assertEqual(plain_dark_pixels, 0, "Expected zero dark shadow pixels when text_shadow=False")
        finally:
            surface.dispose()


if __name__ == "__main__":
    unittest.main()
