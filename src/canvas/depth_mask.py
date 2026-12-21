"""
src.canvas.depth_mask
=====================
Stride-safe Cairo ``FORMAT_A8`` depth masking and live NumPy thresholding
for DesktopSuite's iOS/Android-style Depth Effect.

Design
------
* Renders occlusion directly inside the existing transparent overlay canvas
  via ``cairo.OPERATOR_DEST_OUT`` (zero extra OS windows, zero Z-order changes,
  and live ``mpv`` video shines straight through masked widget pixels).
* Explicitly computes 4-byte-aligned row strides using
  ``cairo.ImageSurface.format_stride_for_width(cairo.FORMAT_A8, width)`` so
  non-4-aligned resolutions such as ``1366x768`` never raise or shear.
* Retains a strong Python reference to the underlying contiguous ``uint8``
  NumPy buffer for the entire lifetime of the ``cairo.ImageSurface``.
* Caches both the resized ``float32`` depth map and the thresholded ``A8``
  surface so normal 25–30 FPS frames perform zero NumPy work when settings
  are unchanged.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Optional

import cairo
import numpy as np

log = logging.getLogger(__name__)

# Preview mask alpha while actively dragging a widget so the user can still
# see widgets positioned behind opaque foreground subjects.
DRAG_PREVIEW_ALPHA: float = 0.40

DEFAULT_DEPTH_CUTOFF: float = 128.0
DEFAULT_DEPTH_FEATHER: float = 8.0
DEFAULT_DEPTH_STRENGTH: float = 1.0
DEFAULT_DEPTH_INVERT: bool = False

def _float_opt(cfg: dict[str, Any], key: str, default: float) -> float:
    """Safely parse a float config option without treating 0 / 0.0 as missing."""
    val = cfg.get(key)
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default

def _resize_bilinear_f32(
    src: np.ndarray,
    target_width: int,
    target_height: int,
) -> np.ndarray:
    """Pure-NumPy bilinear resize of a 2D ``float32`` array to ``(H, W)``."""
    src_f32 = np.asarray(src, dtype=np.float32)
    if src_f32.ndim != 2:
        raise ValueError(f"Expected 2D depth array, got shape {src_f32.shape}")

    src_h, src_w = src_f32.shape
    if target_width <= 0 or target_height <= 0:
        raise ValueError(f"Invalid target dimensions: {target_width}x{target_height}")

    if src_h == target_height and src_w == target_width:
        return np.ascontiguousarray(src_f32, dtype=np.float32)

    if src_h == 1 and src_w == 1:
        return np.full((target_height, target_width), float(src_f32[0, 0]), dtype=np.float32)

    y_coords = np.linspace(0.0, max(src_h - 1, 0), target_height, dtype=np.float32)
    x_coords = np.linspace(0.0, max(src_w - 1, 0), target_width, dtype=np.float32)

    y0 = np.floor(y_coords).astype(np.int32)
    x0 = np.floor(x_coords).astype(np.int32)
    y1 = np.minimum(y0 + 1, src_h - 1)
    x1 = np.minimum(x0 + 1, src_w - 1)

    wy = (y_coords - y0)[:, None]
    wx = (x_coords - x0)[None, :]

    top = (
        src_f32[y0[:, None], x0[None, :]] * (1.0 - wx)
        + src_f32[y0[:, None], x1[None, :]] * wx
    )
    bot = (
        src_f32[y1[:, None], x0[None, :]] * (1.0 - wx)
        + src_f32[y1[:, None], x1[None, :]] * wx
    )
    out = top * (1.0 - wy) + bot * wy
    return np.ascontiguousarray(out, dtype=np.float32)

def _load_via_pil(path: Path, target_width: int, target_height: int) -> np.ndarray:
    """Load a depth map or foreground cutout PNG via Pillow."""
    from PIL import Image

    resample_ns = getattr(Image, "Resampling", Image)
    bilinear = getattr(resample_ns, "BILINEAR", 2)

    with Image.open(path) as img:
        mode = img.mode
        has_alpha = mode in ("RGBA", "LA", "PA") or (
            mode == "P" and "transparency" in img.info
        )

        if has_alpha:
            rgba = img.convert("RGBA")
            if rgba.size != (target_width, target_height):
                rgba = rgba.resize((target_width, target_height), resample=bilinear)
            arr = np.asarray(rgba, dtype=np.float32)
            alpha = arr[:, :, 3]
            if float(alpha.min()) < 250.0 and float(alpha.max()) > 5.0:
                # Transparent foreground cutout PNG: alpha directly encodes foreground mask.
                return np.ascontiguousarray(np.clip(alpha, 0.0, 255.0), dtype=np.float32)
            luma = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
            return np.ascontiguousarray(np.clip(luma, 0.0, 255.0), dtype=np.float32)

        if mode in ("I;16", "I;16L", "I;16B", "I", "F"):
            arr = np.asarray(img, dtype=np.float32)
            arr_max = float(np.max(arr)) if arr.size else 0.0
            arr_min = float(np.min(arr)) if arr.size else 0.0
            if arr_max > 255.0 or arr_min < 0.0:
                if arr_max <= 65535.0 and arr_min >= 0.0 and mode != "F":
                    arr = arr * (255.0 / 65535.0)
                elif arr_max > arr_min:
                    arr = (arr - arr_min) * (255.0 / (arr_max - arr_min))
                else:
                    arr = np.zeros_like(arr, dtype=np.float32)
            arr = _resize_bilinear_f32(arr, target_width, target_height)
            return np.ascontiguousarray(np.clip(arr, 0.0, 255.0), dtype=np.float32)

        gray = img.convert("L")
        if gray.size != (target_width, target_height):
            gray = gray.resize((target_width, target_height), resample=bilinear)
        arr = np.asarray(gray, dtype=np.float32)
        return np.ascontiguousarray(np.clip(arr, 0.0, 255.0), dtype=np.float32)

def _load_via_cairo_png(path: Path, target_width: int, target_height: int) -> np.ndarray:
    """Zero-dependency PNG fallback using PyCairo's built-in PNG decoder."""
    surf = cairo.ImageSurface.create_from_png(str(path))
    w = surf.get_width()
    h = surf.get_height()
    stride = surf.get_stride()
    fmt = surf.get_format()
    raw = np.frombuffer(surf.get_data(), dtype=np.uint8)

    if fmt == cairo.FORMAT_A8:
        depth = raw.reshape((h, stride))[:, :w].astype(np.float32)
    else:
        # Cairo ARGB32 / RGB24 on little-endian x86/x64 is BGRA in memory.
        px = raw.reshape((h, stride // 4, 4))[:, :w, :]
        b = px[:, :, 0].astype(np.float32)
        g = px[:, :, 1].astype(np.float32)
        r = px[:, :, 2].astype(np.float32)
        a = px[:, :, 3].astype(np.float32)
        if fmt == cairo.FORMAT_ARGB32 and float(a.min()) < 250.0 and float(a.max()) > 5.0:
            depth = a
        else:
            depth = 0.299 * r + 0.587 * g + 0.114 * b

    resized = _resize_bilinear_f32(depth, target_width, target_height)
    return np.ascontiguousarray(np.clip(resized, 0.0, 255.0), dtype=np.float32)

def load_depth_map(
    path: str | Path,
    target_width: int,
    target_height: int,
) -> np.ndarray:
    """
    Load a grayscale depth map or foreground alpha PNG from *path* and resize
    it to ``(target_height, target_width)`` as ``float32`` in ``[0.0, 255.0]``.
    """
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Depth mask file not found: {file_path}")

    try:
        return _load_via_pil(file_path, target_width, target_height)
    except ImportError:
        return _load_via_cairo_png(file_path, target_width, target_height)

def compute_threshold_mask(
    depth_map: np.ndarray,
    cutoff: float = DEFAULT_DEPTH_CUTOFF,
    feather: float = DEFAULT_DEPTH_FEATHER,
    invert: bool = DEFAULT_DEPTH_INVERT,
) -> np.ndarray:
    """
    Threshold a 2D depth map (``0..255``, higher = closer foreground) into an
    8-bit alpha mask (``uint8``, ``0..255``) with smooth linear feathering.

    Parameters
    ----------
    depth_map:
        2D array of depth values in ``[0, 255]``.
    cutoff:
        Depth threshold in ``[0, 255]``. Pixels above *cutoff* occlude widgets.
    feather:
        Half-width of the anti-aliased transition ramp around *cutoff*.
        Clamped to a minimum of ``0.5`` to avoid division by zero.
    invert:
        When ``True``, flips depth polarity (``255.0 - depth``) before thresholding.
    """
    d = np.asarray(depth_map, dtype=np.float32)
    if d.ndim != 2:
        raise ValueError(f"Expected 2D depth_map, got shape {d.shape}")

    if invert:
        d = 255.0 - d

    half = max(float(feather), 0.5)
    alpha = np.clip((d - float(cutoff) + half) / (2.0 * half), 0.0, 1.0)
    mask_u8 = np.rint(alpha * 255.0).astype(np.uint8)
    return np.ascontiguousarray(mask_u8, dtype=np.uint8)

class A8MaskSurface:
    """
    Stride-safe wrapper pairing a ``cairo.FORMAT_A8`` ``ImageSurface`` with its
    backing NumPy ``uint8`` buffer.

    Keeping ``self.buffer`` alive on this object guarantees Cairo never reads
    from freed memory, while ``format_stride_for_width`` ensures non-4-aligned
    widths (such as ``1366`` on ``1366x768`` displays) are padded cleanly.
    """

    def __init__(self, width: int, height: int, initial_mask: Optional[np.ndarray] = None) -> None:
        if width <= 0 or height <= 0:
            raise ValueError(f"Invalid A8MaskSurface dimensions: {width}x{height}")

        self.width: int = int(width)
        self.height: int = int(height)
        self.stride: int = int(
            cairo.ImageSurface.format_stride_for_width(cairo.FORMAT_A8, self.width)
        )
        if self.stride < self.width:
            raise ValueError(
                f"Cairo returned invalid A8 stride {self.stride} for width {self.width}"
            )

        # Zero-initialised contiguous buffer keeps trailing stride padding bytes at 0.
        self.buffer: np.ndarray = np.zeros(
            (self.height, self.stride), dtype=np.uint8, order="C"
        )
        self.surface: cairo.ImageSurface = cairo.ImageSurface.create_for_data(
            self.buffer,
            cairo.FORMAT_A8,
            self.width,
            self.height,
            self.stride,
        )

        if initial_mask is not None:
            self.update(initial_mask)

    def update(self, mask_u8: np.ndarray) -> None:
        """
        Copy a ``(height, width)`` ``uint8`` mask into the padded buffer in-place
        without reallocating the Cairo surface.
        """
        arr = np.asarray(mask_u8, dtype=np.uint8)
        if arr.shape != (self.height, self.width):
            raise ValueError(
                f"Mask shape {arr.shape} does not match surface {(self.height, self.width)}"
            )

        self.surface.flush()
        self.buffer[:, : self.width] = arr
        if self.stride > self.width:
            self.buffer[:, self.width :] = 0
        self.surface.mark_dirty()

    def dispose(self) -> None:
        """Release Cairo surface and backing buffer references."""
        if self.surface is not None:
            try:
                self.surface.finish()
            except Exception:
                pass
            self.surface = None  # type: ignore[assignment]
        self.buffer = None  # type: ignore[assignment]

def build_a8_surface(mask_u8: np.ndarray) -> A8MaskSurface:
    """
    Build a stride-safe :class:`A8MaskSurface` from a 2D ``(H, W)`` ``uint8``
    alpha mask.
    """
    arr = np.asarray(mask_u8, dtype=np.uint8)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D uint8 mask, got shape {arr.shape}")
    height, width = arr.shape
    return A8MaskSurface(width=width, height=height, initial_mask=arr)

def apply_depth_mask(
    ctx: Any,
    mask_surface: Optional[cairo.ImageSurface],
    strength: float = DEFAULT_DEPTH_STRENGTH,
    is_dragging: bool = False,
    drag_preview_alpha: float = DRAG_PREVIEW_ALPHA,
    clip_rect: Optional[tuple[int, int, int, int]] = None,
) -> bool:
    """
    Punch out foreground-occluded pixels from *ctx* using ``OPERATOR_DEST_OUT``.

    During active widget drags, the mask alpha is capped at *drag_preview_alpha*
    (default ``0.40``) so widgets remain visible while positioning behind subjects.

    Returns ``True`` if a masking pass was executed, ``False`` if skipped.
    """
    if mask_surface is None:
        return False

    clamped_strength = max(0.0, min(1.0, float(strength)))
    if is_dragging:
        preview = max(0.0, min(1.0, float(drag_preview_alpha)))
        eff_alpha = min(clamped_strength, preview)
    else:
        eff_alpha = clamped_strength

    if eff_alpha <= 0.0:
        return False

    ctx.save()
    try:
        if clip_rect is not None:
            cx, cy, cw, ch = clip_rect
            ctx.rectangle(cx, cy, cw, ch)
            ctx.clip()
        ctx.set_operator(cairo.OPERATOR_DEST_OUT)
        ctx.set_source_surface(mask_surface, 0, 0)
        ctx.paint_with_alpha(eff_alpha)
    finally:
        ctx.restore()
    return True

class DepthMaskManager:
    """
    Stateful cache managing depth-map loading, live NumPy thresholding, and
    stride-safe Cairo ``FORMAT_A8`` surface lifecycle for canvas windows.
    """

    def __init__(self, drag_preview_alpha: float = DRAG_PREVIEW_ALPHA) -> None:
        self.drag_preview_alpha: float = float(drag_preview_alpha)
        self._enabled: bool = False
        self._strength: float = DEFAULT_DEPTH_STRENGTH

        self._depth_f32: Optional[np.ndarray] = None
        self._a8_mask: Optional[A8MaskSurface] = None

        self._source_key: Optional[tuple] = None
        self._threshold_key: Optional[tuple] = None
        self._failed_source_key: Optional[tuple] = None

    @property
    def is_active(self) -> bool:
        """Return ``True`` when depth masking is enabled and a valid A8 surface is ready."""
        return (
            self._enabled
            and self._strength > 0.0
            and self._a8_mask is not None
            and self._a8_mask.surface is not None
        )

    @property
    def a8_mask(self) -> Optional[A8MaskSurface]:
        return self._a8_mask

    @property
    def surface(self) -> Optional[cairo.ImageSurface]:
        return self._a8_mask.surface if self._a8_mask is not None else None

    @property
    def strength(self) -> float:
        return self._strength

    def invalidate(self) -> None:
        """Force the next sync to re-stat/reload the disk mask and rebuild the A8 buffer."""
        self._source_key = None
        self._threshold_key = None
        self._failed_source_key = None

    def clear(self) -> None:
        """Release all cached depth arrays and Cairo resources."""
        self._enabled = False
        self._depth_f32 = None
        self._source_key = None
        self._threshold_key = None
        self._failed_source_key = None
        if self._a8_mask is not None:
            self._a8_mask.dispose()
            self._a8_mask = None

    def set_depth_array(
        self,
        depth_map: np.ndarray,
        *,
        width: Optional[int] = None,
        height: Optional[int] = None,
        cutoff: float = DEFAULT_DEPTH_CUTOFF,
        feather: float = DEFAULT_DEPTH_FEATHER,
        strength: float = DEFAULT_DEPTH_STRENGTH,
        invert: bool = DEFAULT_DEPTH_INVERT,
        enabled: bool = True,
    ) -> A8MaskSurface:
        """
        Directly supply an in-memory 2D depth map (useful for tests or
        generated depth maps) and build/update the stride-safe ``A8`` surface.
        """
        arr = np.asarray(depth_map, dtype=np.float32)
        if arr.ndim != 2:
            raise ValueError(f"Expected 2D depth array, got shape {arr.shape}")

        target_h = int(height) if height is not None else arr.shape[0]
        target_w = int(width) if width is not None else arr.shape[1]
        resized = _resize_bilinear_f32(arr, target_w, target_h)

        self._depth_f32 = resized
        self._enabled = bool(enabled)
        self._strength = max(0.0, min(1.0, float(strength)))
        self._source_key = ("memory", id(resized), target_w, target_h)
        self._failed_source_key = None

        self._rebuild_a8(
            width=target_w,
            height=target_h,
            cutoff=float(cutoff),
            feather=float(feather),
            invert=bool(invert),
        )
        assert self._a8_mask is not None
        return self._a8_mask

    def sync_from_config(
        self,
        ccfg: dict[str, Any],
        width: int,
        height: int,
    ) -> bool:
        """
        Synchronise internal caches with the current ``canvas`` config dict
        and canvas dimensions. Returns ``True`` if an active mask is ready.
        """
        enabled = bool(ccfg.get("depth_enabled", False))
        raw_path = str(ccfg.get("depth_mask_path") or "").strip()
        strength = max(0.0, min(1.0, _float_opt(ccfg, "depth_strength", DEFAULT_DEPTH_STRENGTH)))

        self._enabled = enabled
        self._strength = strength

        if not enabled or not raw_path or width <= 0 or height <= 0:
            return False

        cutoff = max(0.0, min(255.0, _float_opt(ccfg, "depth_cutoff", DEFAULT_DEPTH_CUTOFF)))
        feather = max(0.0, _float_opt(ccfg, "depth_feather", DEFAULT_DEPTH_FEATHER))
        invert = bool(ccfg.get("depth_invert", DEFAULT_DEPTH_INVERT))

        try:
            st = os.stat(raw_path)
            source_key = (os.path.abspath(raw_path), st.st_mtime_ns, st.st_size, int(width), int(height))
        except OSError as exc:
            miss_key = (raw_path, int(width), int(height))
            if self._failed_source_key != miss_key:
                self._failed_source_key = miss_key
                log.warning("DepthMaskManager: cannot access mask %r (%s)", raw_path, exc)
            self._depth_f32 = None
            self._source_key = None
            self._threshold_key = None
            return False

        if source_key != self._source_key:
            if source_key == self._failed_source_key:
                return False
            try:
                self._depth_f32 = load_depth_map(raw_path, int(width), int(height))
                self._source_key = source_key
                self._threshold_key = None
                self._failed_source_key = None
                log.info(
                    "DepthMaskManager: loaded depth map %r (%dx%d)",
                    raw_path, width, height,
                )
            except Exception as exc:
                self._failed_source_key = source_key
                self._depth_f32 = None
                self._source_key = None
                self._threshold_key = None
                log.warning("DepthMaskManager: failed to load %r: %s", raw_path, exc)
                return False

        if self._depth_f32 is None:
            return False

        threshold_key = (self._source_key, cutoff, feather, invert)
        if threshold_key != self._threshold_key or self._a8_mask is None:
            self._rebuild_a8(
                width=int(width),
                height=int(height),
                cutoff=cutoff,
                feather=feather,
                invert=invert,
            )
            self._threshold_key = threshold_key

        return self.is_active

    def _rebuild_a8(
        self,
        width: int,
        height: int,
        cutoff: float,
        feather: float,
        invert: bool,
    ) -> None:
        assert self._depth_f32 is not None
        mask_u8 = compute_threshold_mask(
            self._depth_f32,
            cutoff=cutoff,
            feather=feather,
            invert=invert,
        )
        if (
            self._a8_mask is None
            or self._a8_mask.width != width
            or self._a8_mask.height != height
        ):
            if self._a8_mask is not None:
                self._a8_mask.dispose()
            self._a8_mask = A8MaskSurface(width=width, height=height, initial_mask=mask_u8)
        else:
            self._a8_mask.update(mask_u8)

    def apply(
        self,
        ctx: Any,
        *,
        is_dragging: bool = False,
        clip_rect: Optional[tuple[int, int, int, int]] = None,
    ) -> bool:
        """Apply the active ``FORMAT_A8`` depth mask to *ctx* via ``OPERATOR_DEST_OUT``."""
        if not self.is_active or self._a8_mask is None:
            return False
        return apply_depth_mask(
            ctx,
            self._a8_mask.surface,
            strength=self._strength,
            is_dragging=is_dragging,
            drag_preview_alpha=self.drag_preview_alpha,
            clip_rect=clip_rect,
        )
