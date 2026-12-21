"""
tests.test_depth_effect
=======================
Headless unit tests for DesktopSuite's iOS/Android-style Depth Effect:

* 1366x768 non-4-aligned ``cairo.FORMAT_A8`` stride padding & zero shear
* ``OPERATOR_DEST_OUT`` masking, drag-preview alpha (~0.40), and edit handles
  drawn AFTER ``DEST_OUT`` remaining visible
* Live NumPy ``cutoff`` / ``feather`` / ``invert`` thresholding
* 32-bit float PFM parser (little-endian, big-endian, Pf/PF, comments, errors)
* Pure-NumPy Fast Guided Filter bounds, flat-region stability, and edge snapping
* Hash-based disk cache, ``MpvIPC.screenshot_to_file``, and ``da3-cli`` runner
"""

from __future__ import annotations

import gc
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import cairo
import numpy as np

# Ensure repository root is importable when executed directly.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.canvas.depth_mask import (
    A8MaskSurface,
    DRAG_PREVIEW_ALPHA,
    DepthMaskManager,
    apply_depth_mask,
    build_a8_surface,
    compute_threshold_mask,
)
from src.canvas.drag_controller import DragController
from src.core.config import ConfigManager
from src.wallpaper.depth_generator import (
    DepthCancelledError,
    DepthGenerator,
    DepthTimeoutError,
    box_filter_mean,
    build_da3_cli_command,
    compute_depth_cache_key,
    fast_guided_filter,
    normalize_depth_map,
    parse_pfm,
    run_da3_cli,
    save_depth_png,
    write_pfm,
)
from src.wallpaper.ipc import MpvIPC

def _surface_to_bgra(surface: cairo.ImageSurface) -> np.ndarray:
    """Return a ``(H, W, 4)`` uint8 BGRA view of a Cairo ARGB32 surface."""
    surface.flush()
    w = surface.get_width()
    h = surface.get_height()
    stride = surface.get_stride()
    raw = np.frombuffer(surface.get_data(), dtype=np.uint8)
    return raw.reshape((h, stride // 4, 4))[:, :w, :].copy()

class TestA8StrideAndMasking(unittest.TestCase):
    """Verify 1366x768 non-4-aligned FORMAT_A8 stride padding and DEST_OUT."""

    def test_1366x768_stride_padding_and_no_diagonal_shear(self) -> None:
        width, height = 1366, 768
        self.assertNotEqual(width % 4, 0)

        expected_stride = cairo.ImageSurface.format_stride_for_width(cairo.FORMAT_A8, width)
        self.assertGreater(expected_stride, width)
        self.assertEqual(expected_stride % 4, 0)

        # Build a sharp vertical stripe mask at x=1000 and right-most column x=1365.
        mask_u8 = np.zeros((height, width), dtype=np.uint8)
        mask_u8[:, 1000] = 255
        mask_u8[:, width - 1] = 255

        a8 = build_a8_surface(mask_u8)
        try:
            self.assertEqual(a8.stride, expected_stride)
            self.assertEqual(a8.surface.get_stride(), expected_stride)
            self.assertEqual(a8.buffer.shape, (height, expected_stride))
            # Padding bytes beyond width must stay strictly zeroed.
            self.assertTrue(np.all(a8.buffer[:, width:] == 0))

            # Ensure backing NumPy buffer reference survives GC.
            del mask_u8
            gc.collect()

            canvas = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
            ctx = cairo.Context(canvas)
            ctx.set_source_rgba(1.0, 1.0, 1.0, 1.0)
            ctx.paint()

            applied = apply_depth_mask(ctx, a8.surface, strength=1.0, is_dragging=False)
            self.assertTrue(applied)

            bgra = _surface_to_bgra(canvas)
            alpha = bgra[:, :, 3]

            # Every row must be punched out at the exact same X columns (no shear).
            for y in (0, 1, 384, height - 2, height - 1):
                self.assertEqual(int(alpha[y, 999]), 255, f"Row {y} x=999 unexpectedly masked")
                self.assertEqual(int(alpha[y, 1000]), 0, f"Row {y} x=1000 not masked")
                self.assertEqual(int(alpha[y, 1001]), 255, f"Row {y} x=1001 unexpectedly masked")
                self.assertEqual(int(alpha[y, width - 2]), 255, f"Row {y} x=1364 unexpectedly masked")
                self.assertEqual(int(alpha[y, width - 1]), 0, f"Row {y} x=1365 not masked")
        finally:
            a8.dispose()

    def test_drag_preview_alpha_and_edit_handles_after_dest_out(self) -> None:
        width, height = 320, 200
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp) / "config.json")
            drag = DragController(cfg)
            drag.components["clock"] = {"x": 40.0, "y": 40.0, "w": 120.0, "h": 60.0}

            self.assertFalse(drag.is_dragging())
            drag.set_edit_mode(True)
            hit_ev = type("Ev", (), {"button": 1, "x": 60.0, "y": 60.0})()
            self.assertTrue(drag.on_press(None, hit_ev))
            self.assertTrue(drag.is_dragging())
            self.assertEqual(drag.dragging_component, "clock")

            # Fully opaque foreground mask covering the entire canvas.
            full_mask = A8MaskSurface(width, height, np.full((height, width), 255, dtype=np.uint8))
            try:
                # 1) Dragging softens mask to DRAG_PREVIEW_ALPHA (~0.40), leaving widget alpha ~153.
                surf_drag = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
                ctx_drag = cairo.Context(surf_drag)
                ctx_drag.set_source_rgba(1.0, 1.0, 1.0, 1.0)
                ctx_drag.rectangle(40, 40, 120, 60)
                ctx_drag.fill()

                apply_depth_mask(
                    ctx_drag,
                    full_mask.surface,
                    strength=1.0,
                    is_dragging=drag.is_dragging(),
                )
                bgra_drag = _surface_to_bgra(surf_drag)
                expected_alpha = int(round(255 * (1.0 - DRAG_PREVIEW_ALPHA)))
                self.assertAlmostEqual(int(bgra_drag[70, 100, 3]), expected_alpha, delta=2)

                # 2) Not dragging erases widget completely, but handles drawn AFTER DEST_OUT stay opaque.
                drag.on_release(None, None)
                self.assertFalse(drag.is_dragging())

                surf_post = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
                ctx_post = cairo.Context(surf_post)
                ctx_post.set_source_rgba(1.0, 1.0, 1.0, 1.0)
                ctx_post.rectangle(40, 40, 120, 60)
                ctx_post.fill()

                apply_depth_mask(ctx_post, full_mask.surface, strength=1.0, is_dragging=False)
                drag.draw_overlay(ctx_post)

                bgra_post = _surface_to_bgra(surf_post)
                # Interior widget pixel is masked out to 0.
                self.assertEqual(int(bgra_post[70, 100, 3]), 0)
                # Top-left corner grab handle at (40, 40) remains bright & opaque.
                self.assertGreaterEqual(int(bgra_post[40, 40, 3]), 240)
            finally:
                full_mask.dispose()

class TestThresholding(unittest.TestCase):
    """Verify live cutoff / feather / invert NumPy thresholding."""

    def test_cutoff_feather_and_invert(self) -> None:
        ramp = np.arange(256, dtype=np.float32).reshape((1, 256))
        mask = compute_threshold_mask(ramp, cutoff=128.0, feather=10.0, invert=False)
        self.assertEqual(mask.dtype, np.uint8)
        self.assertEqual(mask.shape, (1, 256))

        # Strictly 0 well below cutoff - feather, 255 well above cutoff + feather.
        self.assertTrue(np.all(mask[0, :118] == 0))
        self.assertTrue(np.all(mask[0, 139:] == 255))
        # Midpoint at cutoff is ~128.
        self.assertIn(int(mask[0, 128]), (127, 128))
        # Transition is monotonically non-decreasing.
        self.assertTrue(np.all(np.diff(mask[0].astype(np.int32)) >= 0))

        # Zero feather clamps safely without NaN/div-by-zero.
        sharp = compute_threshold_mask(ramp, cutoff=100.0, feather=0.0, invert=False)
        self.assertEqual(int(sharp[0, 99]), 0)
        self.assertEqual(int(sharp[0, 101]), 255)

        # Invert flips polarity identically to thresholding (255 - depth).
        inv = compute_threshold_mask(ramp, cutoff=100.0, feather=8.0, invert=True)
        manual_inv = compute_threshold_mask(255.0 - ramp, cutoff=100.0, feather=8.0, invert=False)
        np.testing.assert_array_equal(inv, manual_inv)

    def test_depth_mask_manager_memory_update(self) -> None:
        mgr = DepthMaskManager()
        depth = np.linspace(0.0, 255.0, 1366, dtype=np.float32)[None, :].repeat(768, axis=0)
        a8 = mgr.set_depth_array(depth, cutoff=128.0, feather=6.0, strength=0.9, invert=False)
        self.assertTrue(mgr.is_active)
        self.assertEqual(a8.width, 1366)
        self.assertEqual(a8.height, 768)
        self.assertEqual(a8.stride % 4, 0)
        mgr.clear()
        self.assertFalse(mgr.is_active)

class TestPFMParser(unittest.TestCase):
    """Verify 32-bit float PFM parsing and error handling."""

    def test_roundtrip_grayscale_little_and_big_endian(self) -> None:
        original = np.array(
            [
                [0.0, 0.25, 0.5, 1.0],
                [2.5, 5.0, 7.5, 10.0],
                [100.0, 200.0, 300.0, 400.0],
            ],
            dtype=np.float32,
        )
        with tempfile.TemporaryDirectory() as tmp:
            for le in (True, False):
                p = Path(tmp) / f"gray_{'le' if le else 'be'}.pfm"
                write_pfm(p, original, little_endian=le)
                parsed = parse_pfm(p)
                self.assertEqual(parsed.dtype, np.float32)
                self.assertEqual(parsed.shape, original.shape)
                np.testing.assert_allclose(parsed, original, rtol=0, atol=1e-6)
                # Confirm top row did not get swapped with bottom row.
                self.assertAlmostEqual(float(parsed[0, 0]), 0.0)
                self.assertAlmostEqual(float(parsed[-1, -1]), 400.0)

    def test_roundtrip_rgb_and_comments_crlf(self) -> None:
        rgb = np.arange(2 * 3 * 3, dtype=np.float32).reshape((2, 3, 3))
        flipped = np.ascontiguousarray(np.flipud(rgb), dtype="<f4")
        header = b"PF\r\n# generated by da3-cli\r\n3 2\r\n-1.0\r\n"
        parsed = parse_pfm(header + flipped.tobytes())
        self.assertEqual(parsed.shape, (2, 3, 3))
        np.testing.assert_allclose(parsed, rgb, rtol=0, atol=1e-6)

    def test_malformed_pfm_raises(self) -> None:
        with self.assertRaises(ValueError):
            parse_pfm(b"P5\n2 2\n-1.0\n" + b"\x00" * 16)
        with self.assertRaises(ValueError):
            parse_pfm(b"Pf\n0 2\n-1.0\n")
        with self.assertRaises(ValueError):
            parse_pfm(b"Pf\n2 2\n0.0\n" + b"\x00" * 16)
        with self.assertRaises(ValueError):
            parse_pfm(b"Pf\n2 2\n-1.0\n" + b"\x00" * 8)  # truncated

    def test_normalize_depth_map_handles_nan_and_outliers(self) -> None:
        raw = np.linspace(0.0, 100.0, 100, dtype=np.float32).reshape((10, 10))
        raw[0, 0] = np.nan
        raw[0, 1] = np.inf
        norm = normalize_depth_map(raw)
        self.assertTrue(np.all(np.isfinite(norm)))
        self.assertGreaterEqual(float(norm.min()), 0.0)
        self.assertLessEqual(float(norm.max()), 1.0)

class TestFastGuidedFilter(unittest.TestCase):
    """Verify pure-NumPy integral-image box filter and Fast Guided Filter."""

    def test_box_filter_mean_constant_has_no_border_darkening(self) -> None:
        const = np.full((37, 53), 0.75, dtype=np.float64)
        out = box_filter_mean(const, radius=7)
        np.testing.assert_allclose(out, 0.75, rtol=0, atol=1e-12)

    def test_guided_filter_bounds_and_flat_stability(self) -> None:
        rng = np.random.default_rng(42)
        guide = rng.uniform(0.0, 1.0, size=(67, 113)).astype(np.float32)
        src = rng.uniform(0.2, 0.8, size=(67, 113)).astype(np.float32)

        filtered = fast_guided_filter(guide, src, radius=8, eps=1e-3, subsample=2)
        self.assertEqual(filtered.shape, (67, 113))
        self.assertEqual(filtered.dtype, np.float32)
        self.assertTrue(np.all(np.isfinite(filtered)))
        self.assertGreaterEqual(float(filtered.min()), float(src.min()) - 1e-6)
        self.assertLessEqual(float(filtered.max()), float(src.max()) + 1e-6)

        # Flat guide + flat source must remain finite and exact.
        flat_g = np.full((32, 32), 0.5, dtype=np.float32)
        flat_p = np.full((32, 32), 0.3, dtype=np.float32)
        flat_out = fast_guided_filter(flat_g, flat_p, radius=4, eps=1e-6, subsample=2)
        self.assertTrue(np.all(np.isfinite(flat_out)))
        np.testing.assert_allclose(flat_out, 0.3, rtol=0, atol=1e-5)

    def test_guided_filter_snaps_soft_depth_to_sharp_guide_edge(self) -> None:
        h, w = 64, 128
        guide = np.zeros((h, w), dtype=np.float32)
        guide[:, 64:] = 1.0  # crisp vertical ridge at x=64

        # Blurry ramp depth centered at x=64 (transition spread over 32 px).
        x = np.arange(w, dtype=np.float32)
        blurry_depth = np.clip((x - 48.0) / 32.0, 0.0, 1.0)[None, :].repeat(h, axis=0)

        refined = fast_guided_filter(
            guide,
            blurry_depth,
            radius=12,
            eps=1e-4,
            subsample=1,
            clip_range=(0.0, 1.0),
        )
        # Edge jump across x=63 -> x=64 should be much sharper than blurry input.
        raw_jump = float(blurry_depth[32, 64] - blurry_depth[32, 63])
        refined_jump = float(refined[32, 64] - refined[32, 63])
        self.assertGreater(refined_jump, raw_jump * 5.0)
        self.assertGreaterEqual(float(refined.min()), 0.0)
        self.assertLessEqual(float(refined.max()), 1.0)

class TestCacheIPCAndRunner(unittest.TestCase):
    """Verify hash caching, mpv IPC screenshot_to_file, and da3-cli runner."""

    def test_cache_key_deterministic_and_dimension_sensitive(self) -> None:
        k1 = compute_depth_cache_key("/wallpapers/fuji.mp4", 1366, 768, mtime_ns=12345, file_size=999)
        k2 = compute_depth_cache_key("/wallpapers/fuji.mp4", 1366, 768, mtime_ns=12345, file_size=999)
        k3 = compute_depth_cache_key("/wallpapers/fuji.mp4", 1920, 1080, mtime_ns=12345, file_size=999)
        self.assertEqual(len(k1), 64)
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)

    def test_mpv_ipc_screenshot_to_file(self) -> None:
        ipc = MpvIPC(socket_path="/tmp/nonexistent-test.sock")
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "sub" / "frame.png"
            with mock.patch.object(ipc, "send_command", return_value={"error": "success"}) as m_send:
                ok = ipc.screenshot_to_file(out_path, mode="window")
                self.assertTrue(ok)
                self.assertTrue(out_path.parent.is_dir())
                args, kwargs = m_send.call_args
                self.assertEqual(args[0], ["screenshot-to-file", str(out_path.resolve()), "window"])
                self.assertGreaterEqual(kwargs["timeout"], 5.0)

            with self.assertRaises(ValueError):
                ipc.screenshot_to_file(out_path, mode="invalid-mode")

    def test_da3_cli_command_and_cancel_timeout(self) -> None:
        cmd = build_da3_cli_command("da3-cli", "m.gguf", "in.png", "out.pfm")
        self.assertEqual(
            cmd,
            ["da3-cli", "depth", "--model", "m.gguf", "--input", "in.png", "--pfm", "out.pfm"],
        )

        # Pre-set cancellation raises immediately without spawning.
        ev = threading.Event()
        ev.set()
        with self.assertRaises(DepthCancelledError):
            run_da3_cli("da3-cli", "m.gguf", "in.png", "out.pfm", cancel_event=ev)

        # Timeout enforcement with a mocked Popen that never exits until killed.
        class _HangingProc:
            def __init__(self) -> None:
                self.returncode: int | None = None
                self.stdout = None
                self.stderr = None
                self.killed = False

            def poll(self) -> int | None:
                return self.returncode

            def terminate(self) -> None:
                self.killed = True
                self.returncode = -15

            def kill(self) -> None:
                self.killed = True
                self.returncode = -9

            def wait(self, timeout: float | None = None) -> int:
                return self.returncode if self.returncode is not None else -9

        hanging = _HangingProc()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("subprocess.Popen", return_value=hanging):
                with self.assertRaises(DepthTimeoutError):
                    run_da3_cli(
                        "da3-cli",
                        "m.gguf",
                        "in.png",
                        Path(tmp) / "out.pfm",
                        timeout=0.1,
                        poll_interval=0.02,
                    )
                self.assertTrue(hanging.killed)

    def test_end_to_end_generator_cache_hit_and_refinement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            frame_png = tmp_dir / "frame.png"
            fake_cli = tmp_dir / "bin" / ("da3-cli.exe" if sys.platform == "win32" else "da3-cli")
            fake_model = tmp_dir / "models" / "depth-anything2-small-q8_0.gguf"
            fake_cli.parent.mkdir(parents=True, exist_ok=True)
            fake_model.parent.mkdir(parents=True, exist_ok=True)
            fake_cli.write_bytes(b"stub")
            fake_model.write_bytes(b"gguf")

            # Create a 64x36 sharp guide image.
            guide_u8 = np.zeros((36, 64), dtype=np.uint8)
            guide_u8[:, 32:] = 255
            save_depth_png(guide_u8, frame_png)

            def _fake_run_da3(_cli, _model, _inp, pfm_path, **_kw):
                x = np.linspace(0.0, 1.0, 32, dtype=np.float32)[None, :].repeat(18, axis=0)
                return write_pfm(pfm_path, x, little_endian=True)

            gen = DepthGenerator(
                cache_dir=tmp_dir / "depth_masks",
                bin_dir=fake_cli.parent,
                models_dir=fake_model.parent,
                guided_radius=4,
                guided_subsample=1,
            )

            with mock.patch("src.wallpaper.depth_generator.run_da3_cli", side_effect=_fake_run_da3) as m_run:
                r1 = gen.generate_depth_mask(
                    frame_png,
                    64,
                    36,
                    frame_path=frame_png,
                    auto_download=False,
                )
                self.assertFalse(r1.from_cache)
                self.assertTrue(r1.mask_path.is_file())
                self.assertEqual(m_run.call_count, 1)

                # Second call must return immediately from hash disk cache.
                r2 = gen.generate_depth_mask(
                    frame_png,
                    64,
                    36,
                    frame_path=frame_png,
                    auto_download=False,
                )
                self.assertTrue(r2.from_cache)
                self.assertEqual(r2.mask_path, r1.mask_path)
                self.assertEqual(m_run.call_count, 1)

    def test_depth_generator_uses_video_mode_and_gamma_spread(self) -> None:
        from src.core.config import DEFAULTS
        from src.wallpaper.depth_generator import DEFAULT_DEPTH_GAMMA

        canvas_defaults = DEFAULTS["canvas"]
        self.assertTrue(canvas_defaults["depth_clock"])
        self.assertFalse(canvas_defaults["depth_date"])
        self.assertFalse(canvas_defaults["depth_visualizer"])
        self.assertLess(DEFAULT_DEPTH_GAMMA, 0.6)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            fake_cli = tmp_dir / "bin" / ("da3-cli.exe" if sys.platform == "win32" else "da3-cli")
            fake_model = tmp_dir / "models" / "depth-anything2-small-q8_0.gguf"
            fake_cli.parent.mkdir(parents=True, exist_ok=True)
            fake_model.parent.mkdir(parents=True, exist_ok=True)
            fake_cli.write_bytes(b"stub")
            fake_model.write_bytes(b"gguf")

            guide_u8 = np.zeros((32, 32), dtype=np.uint8)
            guide_u8[16:, :] = 255
            captured_modes: list[str] = []

            class _FakeIpc:
                def screenshot_to_file(self, path, mode="video"):
                    captured_modes.append(mode)
                    save_depth_png(guide_u8, path)
                    return True

            def _fake_run_da3(_cli, _model, _inp, pfm_path, **_kw):
                arr = np.linspace(0.0, 1.0, 32, dtype=np.float32)[:, None].repeat(32, axis=1)
                return write_pfm(pfm_path, arr, little_endian=True)

            gen = DepthGenerator(
                cache_dir=tmp_dir / "depth_masks",
                bin_dir=fake_cli.parent,
                models_dir=fake_model.parent,
                guided_radius=2,
                guided_subsample=1,
            )
            with mock.patch("src.wallpaper.depth_generator.run_da3_cli", side_effect=_fake_run_da3):
                res = gen.generate_depth_mask(
                    tmp_dir / "live.mp4", 32, 32, mpv_ipc=_FakeIpc(), auto_download=False
                )
            self.assertEqual(captured_modes, ["video"])
            self.assertTrue(res.mask_path.is_file())

    @unittest.skipUnless(sys.platform == "win32", "Requires Windows canvas module")
    def test_win_component_cfg_clears_independent_flags(self) -> None:
        from src.canvas.win_window import WinDesktopCanvasWindow

        raw = {
            "scale": 1.7,
            "independent_scales": True,
            "clock_scale": 1.74,
            "date_scale": 0.5,
            "visualizer_scale": 2.0,
        }
        out = WinDesktopCanvasWindow._make_component_cfg(raw, 1.7 * 1.74)
        self.assertAlmostEqual(out["scale"], 1.7 * 1.74)
        self.assertFalse(out["independent_scales"])
        self.assertEqual(out["clock_scale"], 1.0)
        self.assertEqual(out["date_scale"], 1.0)
        self.assertEqual(out["visualizer_scale"], 1.0)

if __name__ == "__main__":
    unittest.main(verbosity=2)
