"""
src.wallpaper.depth_generator
=============================
One-shot ML depth-map generation, edge refinement, disk caching, and
on-demand add-on management for DesktopSuite's Depth Effect.

Architecture
------------
* **Zero runtime ML bloat:** ``da3-cli`` (``localai-org/depth-anything.cpp``)
  and its quantized GGUF model are downloaded on demand to
  ``<config_dir>/depth_addon/`` and invoked once per wallpaper as a short-lived
  subprocess. All inference RAM is returned to the OS as soon as ``da3-cli``
  exits.
* **32-bit float PFM ingestion:** Reads raw ``.pfm`` float depth maps so
  smooth sky/mountain gradients avoid 8-bit quantization banding.
* **Pure-NumPy Fast Guided Filter:** Uses separable integral-image
  (``np.cumsum``) box filters to snap upsampled depth boundaries onto the
  full-resolution ``mpv`` screenshot edges without requiring OpenCV.
* **Hash-based disk cache:** Stores refined 8-bit grayscale depth PNGs under
  ``<config_dir>/depth_masks/<sha256>.png``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable, Optional
import urllib.error
import urllib.request
import zipfile

import numpy as np

from src.canvas.depth_mask import _resize_bilinear_f32
from src.core.config import CONFIG_DIR

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Filesystem layout & default model / binary URLs
# ---------------------------------------------------------------------------

DEPTH_MASKS_DIR: Path = CONFIG_DIR / "depth_masks"
DEPTH_ADDON_DIR: Path = CONFIG_DIR / "depth_addon"
DEPTH_BIN_DIR: Path = DEPTH_ADDON_DIR / "bin"
DEPTH_MODELS_DIR: Path = DEPTH_ADDON_DIR / "models"

HF_REPO_BASE: str = "https://huggingface.co/mudler/depth-anything.cpp-gguf/resolve/main"
DEFAULT_MODEL_FILENAME: str = "depth-anything2-small-q8_0.gguf"
DEFAULT_MODEL_URL: str = f"{HF_REPO_BASE}/{DEFAULT_MODEL_FILENAME}"

MODEL_CATALOG: dict[str, str] = {
    "depth-anything2-small-q8_0.gguf": f"{HF_REPO_BASE}/depth-anything2-small-q8_0.gguf",
    "depth-anything2-small-q4_k.gguf": f"{HF_REPO_BASE}/depth-anything2-small-q4_k.gguf",
    "depth-anything2-small-f16.gguf": f"{HF_REPO_BASE}/depth-anything2-small-f16.gguf",
    "da3-small-q8_0.gguf": f"{HF_REPO_BASE}/da3-small-q8_0.gguf",
}

DEFAULT_CLI_RELEASE_BASE: str = (
    "https://github.com/majordark8139/DesktopSuite/releases/latest/download"
)
DEFAULT_CLI_WIN7_URL: str = f"{DEFAULT_CLI_RELEASE_BASE}/da3-cli-win7-x64.exe"
DEFAULT_CLI_LINUX_URL: str = f"{DEFAULT_CLI_RELEASE_BASE}/da3-cli-linux-x64"

DEFAULT_GUIDED_RADIUS: int = 12
DEFAULT_GUIDED_EPS: float = 1e-3
DEFAULT_GUIDED_SUBSAMPLE: int = 4
DEFAULT_DEPTH_GAMMA: float = 0.42
DEFAULT_CLI_TIMEOUT_S: float = 120.0
DEFAULT_DOWNLOAD_TIMEOUT_S: float = 30.0
_DOWNLOAD_CHUNK_BYTES: int = 65536

# ---------------------------------------------------------------------------
# Exceptions & data structures
# ---------------------------------------------------------------------------

class DepthGenerationError(RuntimeError):
    """Base error raised during depth map generation or refinement."""

class DepthCancelledError(DepthGenerationError):
    """Raised when an in-flight download or inference subprocess is cancelled."""

class DepthTimeoutError(DepthGenerationError):
    """Raised when ``da3-cli`` exceeds the configured timeout."""

class DepthAddonMissingError(DepthGenerationError):
    """Raised when ``da3-cli`` or the GGUF model is absent and auto-download is off."""

@dataclass(frozen=True)
class DepthGenerationResult:
    """Result returned by :meth:`DepthGenerator.generate_depth_mask`."""

    mask_path: Path
    from_cache: bool
    width: int
    height: int
    elapsed_s: float
    cache_key: str

ProgressCallback = Callable[[str, float], None]
ByteProgressCallback = Callable[[int, Optional[int]], None]

# ---------------------------------------------------------------------------
# (a) 32-bit float PFM parser & writer
# ---------------------------------------------------------------------------

def parse_pfm(source: str | os.PathLike[str] | bytes | bytearray) -> np.ndarray:
    """
    Parse a 32-bit float Portable FloatMap (``.pfm``) file or byte buffer.

    Supports both grayscale (``Pf``, returning shape ``(H, W)``) and RGB
    (``PF``, returning shape ``(H, W, 3)``), handles both little-endian
    (``scale < 0``) and big-endian (``scale > 0``) byte orders, ignores
    optional ``#`` comment lines in the header, and flips PFM's bottom-to-top
    row order into standard top-to-bottom image orientation.

    Returns
    -------
    np.ndarray
        Contiguous ``float32`` array in top-to-bottom row order.
    """
    if isinstance(source, (bytes, bytearray, memoryview)):
        raw = bytes(source)
    else:
        raw = Path(source).read_bytes()

    n = len(raw)
    pos = 0

    def _read_line() -> bytes:
        nonlocal pos
        if pos >= n:
            raise ValueError("Unexpected EOF while reading PFM header")
        nl = raw.find(b"\n", pos)
        if nl == -1:
            raise ValueError("Malformed PFM header: missing newline")
        line = raw[pos:nl]
        pos = nl + 1
        if line.endswith(b"\r"):
            line = line[:-1]
        return line

    def _read_non_comment_line() -> bytes:
        while True:
            line = _read_line().strip()
            if not line or line.startswith(b"#"):
                continue
            return line

    magic = _read_non_comment_line()
    if magic == b"PF":
        channels = 3
    elif magic == b"Pf":
        channels = 1
    else:
        raise ValueError(f"Invalid PFM magic header: {magic!r} (expected b'Pf' or b'PF')")

    # Read width, height, and endianness/scale factor across 1–3 header lines.
    tokens: list[bytes] = []
    while len(tokens) < 3:
        line = _read_non_comment_line()
        # Strip inline comments if present.
        comment_idx = line.find(b"#")
        if comment_idx != -1:
            line = line[:comment_idx].strip()
        if line:
            tokens.extend(line.split())

    if len(tokens) != 3:
        raise ValueError(f"Malformed PFM header tokens: {tokens!r}")

    try:
        width = int(tokens[0])
        height = int(tokens[1])
        scale = float(tokens[2])
    except ValueError as exc:
        raise ValueError(f"Invalid PFM dimensions/scale tokens: {tokens!r}") from exc

    if width <= 0 or height <= 0:
        raise ValueError(f"PFM dimensions must be positive, got {width}x{height}")
    if not np.isfinite(scale) or scale == 0.0:
        raise ValueError(f"PFM scale must be finite and non-zero, got {scale!r}")

    dtype = np.dtype("<f4") if scale < 0.0 else np.dtype(">f4")
    expected_floats = width * height * channels
    expected_bytes = expected_floats * 4
    payload = raw[pos:]
    if len(payload) < expected_bytes:
        raise ValueError(
            f"Truncated PFM payload: expected {expected_bytes} bytes "
            f"({width}x{height}x{channels} float32), got {len(payload)}"
        )

    arr = np.frombuffer(payload[:expected_bytes], dtype=dtype).astype(np.float32, copy=True)
    if channels == 3:
        arr = arr.reshape((height, width, 3))
    else:
        arr = arr.reshape((height, width))

    # PFM stores scanlines bottom-to-top; flip to standard top-to-bottom order.
    arr = np.flipud(arr)
    return np.ascontiguousarray(arr, dtype=np.float32)

def write_pfm(
    dest: str | os.PathLike[str],
    data: np.ndarray,
    *,
    little_endian: bool = True,
    scale: float = 1.0,
) -> Path:
    """
    Write a 2D ``(H, W)`` or 3D ``(H, W, 3)`` float array as a valid PFM file.
    """
    arr = np.asarray(data, dtype=np.float32)
    if arr.ndim == 2:
        magic = b"Pf"
        height, width = arr.shape
    elif arr.ndim == 3 and arr.shape[2] == 3:
        magic = b"PF"
        height, width, _ = arr.shape
    else:
        raise ValueError(f"PFM expects (H, W) or (H, W, 3) array, got {arr.shape}")

    if scale <= 0.0 or not np.isfinite(scale):
        raise ValueError(f"PFM scale magnitude must be finite and > 0, got {scale}")

    signed_scale = -abs(float(scale)) if little_endian else abs(float(scale))
    dtype = np.dtype("<f4") if little_endian else np.dtype(">f4")

    # Convert top-to-bottom image array to PFM's bottom-to-top scanline order.
    flipped = np.ascontiguousarray(np.flipud(arr), dtype=dtype)
    header = f"{magic.decode('ascii')}\n{width} {height}\n{signed_scale:.6f}\n".encode("ascii")

    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_bytes(header + flipped.tobytes())
    return dest_path

def normalize_depth_map(
    depth: np.ndarray,
    *,
    p_low: float = 1.0,
    p_high: float = 99.0,
    invert: bool = False,
) -> np.ndarray:
    """
    Normalize a raw 2D/3D float depth array into contiguous ``float32`` in
    ``[0.0, 1.0]`` using robust percentile clipping (default 1st–99th).

    Non-finite values (NaN / ±Inf) are sanitized safely before scaling.
    """
    arr = np.asarray(depth, dtype=np.float32)
    if arr.ndim == 3:
        if arr.shape[2] >= 3:
            arr = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
        else:
            arr = arr[:, :, 0]
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D or 3D depth map, got shape {arr.shape}")

    finite_mask = np.isfinite(arr)
    if not np.any(finite_mask):
        return np.zeros(arr.shape, dtype=np.float32)

    finite_vals = arr[finite_mask]
    f_min = float(np.min(finite_vals))
    f_max = float(np.max(finite_vals))
    clean = np.where(finite_mask, arr, f_min).astype(np.float32, copy=False)

    lo = float(np.percentile(finite_vals, p_low))
    hi = float(np.percentile(finite_vals, p_high))
    if not np.isfinite(lo) or not np.isfinite(hi) or hi <= lo:
        lo, hi = f_min, f_max

    if hi > lo:
        norm = np.clip((clean - lo) / (hi - lo), 0.0, 1.0)
    else:
        norm = np.zeros_like(clean, dtype=np.float32)

    if invert:
        norm = 1.0 - norm

    return np.ascontiguousarray(norm, dtype=np.float32)

# ---------------------------------------------------------------------------
# (b) Pure-NumPy Fast Guided Filter (integral-image np.cumsum box filters)
# ---------------------------------------------------------------------------

def box_filter_sum(img: np.ndarray, radius: int) -> np.ndarray:
    """
    Exact 2D sliding-window sum using separable ``np.cumsum`` integral images.

    Uses ``float64`` accumulators internally to avoid precision loss on large
    frames (e.g. ``1366x768`` or ``1920x1080``).
    """
    arr = np.asarray(img, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D array for box_filter_sum, got shape {arr.shape}")
    if radius < 0:
        raise ValueError(f"radius must be >= 0, got {radius}")

    h, w = arr.shape
    if h == 0 or w == 0 or radius == 0:
        return arr.copy()

    y_idx = np.arange(h)
    x_idx = np.arange(w)
    y0 = np.maximum(0, y_idx - radius)
    y1 = np.minimum(h, y_idx + radius + 1)
    x0 = np.maximum(0, x_idx - radius)
    x1 = np.minimum(w, x_idx + radius + 1)

    cs_y = np.zeros((h + 1, w), dtype=np.float64)
    np.cumsum(arr, axis=0, out=cs_y[1:, :])
    sum_y = cs_y[y1, :] - cs_y[y0, :]

    cs_x = np.zeros((h, w + 1), dtype=np.float64)
    np.cumsum(sum_y, axis=1, out=cs_x[:, 1:])
    return cs_x[:, x1] - cs_x[:, x0]

def box_filter_mean(img: np.ndarray, radius: int) -> np.ndarray:
    """
    Exact 2D local window mean via ``np.cumsum`` integral images with
    border-exact pixel counts (no edge darkening).
    """
    arr = np.asarray(img, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D array for box_filter_mean, got shape {arr.shape}")
    if radius < 0:
        raise ValueError(f"radius must be >= 0, got {radius}")

    h, w = arr.shape
    if h == 0 or w == 0 or radius == 0:
        return arr.copy()

    y_idx = np.arange(h)
    x_idx = np.arange(w)
    y0 = np.maximum(0, y_idx - radius)
    y1 = np.minimum(h, y_idx + radius + 1)
    x0 = np.maximum(0, x_idx - radius)
    x1 = np.minimum(w, x_idx + radius + 1)

    counts = (y1 - y0)[:, None].astype(np.float64) * (x1 - x0)[None, :].astype(np.float64)
    return box_filter_sum(arr, radius) / counts

def _resize_bilinear_f64(src: np.ndarray, target_width: int, target_height: int) -> np.ndarray:
    """Pure-NumPy bilinear resize in ``float64`` for guided-filter coefficient grids."""
    arr = np.asarray(src, dtype=np.float64)
    src_h, src_w = arr.shape
    if src_h == target_height and src_w == target_width:
        return np.ascontiguousarray(arr, dtype=np.float64)
    if src_h == 1 and src_w == 1:
        return np.full((target_height, target_width), float(arr[0, 0]), dtype=np.float64)

    y_coords = np.linspace(0.0, max(src_h - 1, 0), target_height, dtype=np.float64)
    x_coords = np.linspace(0.0, max(src_w - 1, 0), target_width, dtype=np.float64)
    y0 = np.floor(y_coords).astype(np.int32)
    x0 = np.floor(x_coords).astype(np.int32)
    y1 = np.minimum(y0 + 1, src_h - 1)
    x1 = np.minimum(x0 + 1, src_w - 1)

    wy = (y_coords - y0)[:, None]
    wx = (x_coords - x0)[None, :]

    top = arr[y0[:, None], x0[None, :]] * (1.0 - wx) + arr[y0[:, None], x1[None, :]] * wx
    bot = arr[y1[:, None], x0[None, :]] * (1.0 - wx) + arr[y1[:, None], x1[None, :]] * wx
    return np.ascontiguousarray(top * (1.0 - wy) + bot * wy, dtype=np.float64)

def fast_guided_filter(
    guide: np.ndarray,
    src: np.ndarray,
    radius: int = DEFAULT_GUIDED_RADIUS,
    eps: float = DEFAULT_GUIDED_EPS,
    subsample: int = DEFAULT_GUIDED_SUBSAMPLE,
    clip_range: Optional[tuple[float, float]] = None,
) -> np.ndarray:
    """
    Pure-NumPy Fast Guided Filter (He & Sun, 2015) using integral-image
    ``np.cumsum`` box filters.

    Aligns soft edges in *src* (e.g. an upsampled depth map) to sharp luminance
    edges in *guide* (the full-resolution wallpaper screenshot).

    Parameters
    ----------
    guide:
        2D grayscale ``(H, W)`` or 3D RGB ``(H, W, 3)`` guide image. Values in
        ``[0, 255]`` are automatically normalized to ``[0, 1]`` internally.
    src:
        2D ``(H, W)`` source depth map to refine (resized to match *guide* if
        dimensions differ).
    radius:
        Window radius in full-resolution pixels (default ``12``).
    eps:
        Regularization parameter controlling edge preservation (default ``1e-3``).
    subsample:
        Subsampling ratio ``s >= 1`` for Fast Guided Filtering (default ``4``).
        Automatically falls back to ``1`` on small images.
    clip_range:
        Optional ``(lo, hi)`` clamp for the output. Defaults to
        ``(min(src), max(src))`` so output never overshoots input bounds.

    Returns
    -------
    np.ndarray
        Refined ``(H, W)`` contiguous ``float32`` array.
    """
    g = np.asarray(guide, dtype=np.float64)
    if g.ndim == 3:
        if g.shape[2] >= 3:
            g = 0.299 * g[:, :, 0] + 0.587 * g[:, :, 1] + 0.114 * g[:, :, 2]
        else:
            g = g[:, :, 0]
    if g.ndim != 2:
        raise ValueError(f"Expected 2D or 3D guide image, got shape {g.shape}")

    p = np.asarray(src, dtype=np.float64)
    if p.ndim != 2:
        raise ValueError(f"Expected 2D source depth map, got shape {p.shape}")

    h, w = g.shape
    if h == 0 or w == 0:
        raise ValueError(f"Guide image cannot be empty: {g.shape}")

    if p.shape != (h, w):
        p = _resize_bilinear_f64(p, w, h)

    # Sanitize non-finite values.
    g = np.nan_to_num(g, nan=0.0, posinf=1.0, neginf=0.0)
    p = np.nan_to_num(p, nan=0.0, posinf=1.0, neginf=0.0)

    # Normalize guide luminance into [0, 1] so eps is scale-consistent.
    g_max = float(np.max(g))
    g_min = float(np.min(g))
    if g_max > 1.0 or g_min < 0.0:
        if g_min >= 0.0 and g_max <= 255.0:
            g_norm = g / 255.0
        elif g_max > g_min:
            g_norm = (g - g_min) / (g_max - g_min)
        else:
            g_norm = np.zeros_like(g)
    else:
        g_norm = g

    r = max(1, int(radius))
    reg = max(float(eps), 1e-12)
    s = max(1, int(subsample))

    if s > 1 and min(h, w) >= s * 4:
        sub_h = max(1, h // s)
        sub_w = max(1, w // s)
        g_sub = _resize_bilinear_f64(g_norm, sub_w, sub_h)
        p_sub = _resize_bilinear_f64(p, sub_w, sub_h)
        r_sub = max(1, int(round(r / s)))
    else:
        g_sub = g_norm
        p_sub = p
        r_sub = r

    mean_i = box_filter_mean(g_sub, r_sub)
    mean_p = box_filter_mean(p_sub, r_sub)
    mean_ip = box_filter_mean(g_sub * p_sub, r_sub)
    cov_ip = mean_ip - mean_i * mean_p

    mean_ii = box_filter_mean(g_sub * g_sub, r_sub)
    var_i = np.maximum(0.0, mean_ii - mean_i * mean_i)

    a = cov_ip / (var_i + reg)
    b = mean_p - a * mean_i

    mean_a = box_filter_mean(a, r_sub)
    mean_b = box_filter_mean(b, r_sub)

    if mean_a.shape != (h, w):
        mean_a = _resize_bilinear_f64(mean_a, w, h)
        mean_b = _resize_bilinear_f64(mean_b, w, h)

    q = mean_a * g_norm + mean_b

    if clip_range is not None:
        lo, hi = float(clip_range[0]), float(clip_range[1])
    else:
        lo, hi = float(np.min(p)), float(np.max(p))
    q = np.clip(q, lo, hi)
    return np.ascontiguousarray(q, dtype=np.float32)

# ---------------------------------------------------------------------------
# Image I/O helpers (Pillow with zero-dep PyCairo PNG fallback)
# ---------------------------------------------------------------------------

def load_guide_luminance(
    path: str | os.PathLike[str],
    target_width: int,
    target_height: int,
) -> np.ndarray:
    """
    Load an image from *path* as a ``(target_height, target_width)`` ``float32``
    luminance array in ``[0.0, 1.0]`` for use as the guided-filter edge guide.
    """
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Guide frame not found: {file_path}")

    try:
        from PIL import Image

        resample_ns = getattr(Image, "Resampling", Image)
        bilinear = getattr(resample_ns, "BILINEAR", 2)
        with Image.open(file_path) as img:
            gray = img.convert("L")
            if gray.size != (target_width, target_height):
                gray = gray.resize((target_width, target_height), resample=bilinear)
            arr = np.asarray(gray, dtype=np.float32) / 255.0
            return np.ascontiguousarray(np.clip(arr, 0.0, 1.0), dtype=np.float32)
    except ImportError:
        import cairo

        surf = cairo.ImageSurface.create_from_png(str(file_path))
        w = surf.get_width()
        h = surf.get_height()
        stride = surf.get_stride()
        fmt = surf.get_format()
        raw = np.frombuffer(surf.get_data(), dtype=np.uint8)
        if fmt == cairo.FORMAT_A8:
            luma = raw.reshape((h, stride))[:, :w].astype(np.float32) / 255.0
        else:
            px = raw.reshape((h, stride // 4, 4))[:, :w, :]
            luma = (
                0.299 * px[:, :, 2].astype(np.float32)
                + 0.587 * px[:, :, 1].astype(np.float32)
                + 0.114 * px[:, :, 0].astype(np.float32)
            ) / 255.0
        resized = _resize_bilinear_f32(luma, target_width, target_height)
        return np.ascontiguousarray(np.clip(resized, 0.0, 1.0), dtype=np.float32)

def save_depth_png(depth_map: np.ndarray, dest_path: str | os.PathLike[str]) -> Path:
    """
    Atomically write a 2D depth map (``[0, 1]`` float or ``[0, 255]`` uint8)
    to *dest_path* as an 8-bit grayscale PNG.
    """
    arr = np.asarray(depth_map)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D depth map, got shape {arr.shape}")

    if arr.dtype == np.uint8:
        u8 = np.ascontiguousarray(arr, dtype=np.uint8)
    else:
        f = np.asarray(arr, dtype=np.float32)
        if f.size and float(np.nanmax(f)) <= 1.0001 and float(np.nanmin(f)) >= -0.0001:
            u8 = np.rint(np.clip(f, 0.0, 1.0) * 255.0).astype(np.uint8)
        else:
            u8 = np.rint(np.clip(f, 0.0, 255.0)).astype(np.uint8)
        u8 = np.ascontiguousarray(u8, dtype=np.uint8)

    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".depth_tmp_", suffix=".png")
    os.close(fd)

    try:
        try:
            from PIL import Image

            Image.fromarray(u8, mode="L").save(tmp_name, format="PNG", optimize=False)
        except ImportError:
            import cairo

            h, w = u8.shape
            stride = cairo.ImageSurface.format_stride_for_width(cairo.FORMAT_RGB24, w)
            buf = np.zeros((h, stride), dtype=np.uint8)
            px = buf[:, : w * 4].reshape((h, w, 4))
            px[:, :, 0] = u8
            px[:, :, 1] = u8
            px[:, :, 2] = u8
            px[:, :, 3] = 255
            surf = cairo.ImageSurface.create_for_data(buf, cairo.FORMAT_RGB24, w, h, stride)
            surf.write_to_png(tmp_name)
            surf.finish()

        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    return dest

# ---------------------------------------------------------------------------
# (c) Hash-based disk cache under <config_dir>/depth_masks/<sha256>.png
# ---------------------------------------------------------------------------

def compute_depth_cache_key(
    wallpaper_path: str | os.PathLike[str],
    canvas_width: int,
    canvas_height: int,
    *,
    mtime_ns: Optional[int] = None,
    file_size: Optional[int] = None,
    model_id: str = DEFAULT_MODEL_FILENAME,
) -> str:
    """
    Compute a deterministic SHA-256 hex digest identifying a wallpaper frame
    at a specific canvas resolution and model.
    """
    raw_str = os.fspath(wallpaper_path)
    abs_path = os.path.abspath(raw_str) if raw_str else ""

    if mtime_ns is None or file_size is None:
        try:
            st = os.stat(abs_path)
            if mtime_ns is None:
                mtime_ns = st.st_mtime_ns
            if file_size is None:
                file_size = st.st_size
        except OSError:
            mtime_ns = 0 if mtime_ns is None else mtime_ns
            file_size = 0 if file_size is None else file_size

    key_material = (
        f"v2|{abs_path}|{int(mtime_ns)}|{int(file_size)}|"
        f"{int(canvas_width)}x{int(canvas_height)}|{model_id}"
    )
    return hashlib.sha256(key_material.encode("utf-8")).hexdigest()

def get_cached_mask_path(
    wallpaper_path: str | os.PathLike[str],
    canvas_width: int,
    canvas_height: int,
    *,
    cache_dir: Path = DEPTH_MASKS_DIR,
    mtime_ns: Optional[int] = None,
    file_size: Optional[int] = None,
    model_id: str = DEFAULT_MODEL_FILENAME,
) -> Path:
    """Return ``<cache_dir>/<sha256>.png`` for the given wallpaper & canvas size."""
    digest = compute_depth_cache_key(
        wallpaper_path,
        canvas_width,
        canvas_height,
        mtime_ns=mtime_ns,
        file_size=file_size,
        model_id=model_id,
    )
    return Path(cache_dir) / f"{digest}.png"

def lookup_cached_mask(
    wallpaper_path: str | os.PathLike[str],
    canvas_width: int,
    canvas_height: int,
    *,
    cache_dir: Path = DEPTH_MASKS_DIR,
    mtime_ns: Optional[int] = None,
    file_size: Optional[int] = None,
    model_id: str = DEFAULT_MODEL_FILENAME,
) -> Optional[Path]:
    """Return the cached mask ``Path`` if it exists and is non-empty, else ``None``."""
    candidate = get_cached_mask_path(
        wallpaper_path,
        canvas_width,
        canvas_height,
        cache_dir=cache_dir,
        mtime_ns=mtime_ns,
        file_size=file_size,
        model_id=model_id,
    )
    try:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    except OSError:
        pass
    return None

# ---------------------------------------------------------------------------
# (d) On-demand downloader for da3-cli & Depth-Anything-V2-Small GGUF
# ---------------------------------------------------------------------------

def get_cli_binary_name(platform_name: Optional[str] = None) -> str:
    plat = platform_name or sys.platform
    return "da3-cli.exe" if plat == "win32" else "da3-cli"

def get_default_cli_url(platform_name: Optional[str] = None) -> str:
    env_override = os.environ.get("DESKTOPSUITE_DA3_CLI_URL", "").strip()
    if env_override:
        return env_override
    plat = platform_name or sys.platform
    return DEFAULT_CLI_WIN7_URL if plat == "win32" else DEFAULT_CLI_LINUX_URL

def get_default_model_url(model_filename: str = DEFAULT_MODEL_FILENAME) -> str:
    env_override = os.environ.get("DESKTOPSUITE_DEPTH_MODEL_URL", "").strip()
    if env_override:
        return env_override
    return MODEL_CATALOG.get(model_filename, f"{HF_REPO_BASE}/{model_filename}")

def resolve_cli_binary(
    bin_dir: Path = DEPTH_BIN_DIR,
    platform_name: Optional[str] = None,
) -> Optional[Path]:
    """Locate ``da3-cli`` / ``da3-cli.exe`` in addon bin dir or system ``PATH``."""
    exe_name = get_cli_binary_name(platform_name)
    local_candidate = Path(bin_dir) / exe_name
    if local_candidate.is_file() and local_candidate.stat().st_size > 0:
        return local_candidate

    found_on_path = shutil.which(exe_name)
    if found_on_path:
        return Path(found_on_path)
    return None

def download_file(
    url: str,
    dest_path: str | os.PathLike[str],
    *,
    cancel_event: Optional[threading.Event] = None,
    on_progress: Optional[ByteProgressCallback] = None,
    expected_sha256: Optional[str] = None,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT_S,
) -> Path:
    """
    Stream *url* to *dest_path* atomically with progress and cancellation support.
    """
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    if cancel_event is not None and cancel_event.is_set():
        raise DepthCancelledError("Download cancelled before start")

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "DesktopSuite-DepthAddon/1.0"},
    )

    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".dl_", suffix=".part")
    os.close(fd)
    hasher = hashlib.sha256() if expected_sha256 else None

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_len = resp.headers.get("Content-Length")
            total_bytes: Optional[int] = int(raw_len) if raw_len and raw_len.isdigit() else None
            downloaded = 0

            with open(tmp_name, "wb") as fh:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DepthCancelledError(f"Download cancelled: {url}")

                    chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    fh.write(chunk)
                    if hasher is not None:
                        hasher.update(chunk)
                    downloaded += len(chunk)
                    if on_progress is not None:
                        on_progress(downloaded, total_bytes)

        if hasher is not None:
            actual = hasher.hexdigest().lower()
            expected = expected_sha256.strip().lower()
            if actual != expected:
                raise DepthGenerationError(
                    f"SHA-256 mismatch for {dest.name}: expected {expected}, got {actual}"
                )

        os.replace(tmp_name, dest)
        return dest
    except DepthCancelledError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    except (urllib.error.URLError, OSError) as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise DepthGenerationError(f"Failed to download {url}: {exc}") from exc
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

def _extract_cli_from_archive(archive_path: Path, dest_exe: Path) -> None:
    """Extract ``da3-cli`` / ``da3-cli.exe`` from a downloaded ``.zip`` or ``.tar.gz``."""
    target_name = dest_exe.name.lower()

    if archive_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                if not member.is_dir() and Path(member.filename).name.lower() == target_name:
                    with zf.open(member, "r") as src_f, open(dest_exe, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
                    return
        raise DepthGenerationError(f"Archive {archive_path.name} did not contain {dest_exe.name}")

    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            if member.isfile() and Path(member.name).name.lower() == target_name:
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                with extracted, open(dest_exe, "wb") as dst_f:
                    shutil.copyfileobj(extracted, dst_f)
                return
    raise DepthGenerationError(f"Archive {archive_path.name} did not contain {dest_exe.name}")

def ensure_cli_binary(
    *,
    bin_dir: Path = DEPTH_BIN_DIR,
    cli_url: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    on_progress: Optional[ByteProgressCallback] = None,
    expected_sha256: Optional[str] = None,
    auto_download: bool = True,
    platform_name: Optional[str] = None,
) -> Path:
    """
    Return the local ``da3-cli`` / ``da3-cli.exe`` path, downloading it on
    demand if missing and *auto_download* is ``True``.
    """
    existing = resolve_cli_binary(bin_dir=bin_dir, platform_name=platform_name)
    if existing is not None:
        return existing

    if not auto_download:
        raise DepthAddonMissingError(
            f"{get_cli_binary_name(platform_name)} not found in {bin_dir} or PATH"
        )

    url = cli_url or get_default_cli_url(platform_name)
    exe_name = get_cli_binary_name(platform_name)
    dest_exe = Path(bin_dir) / exe_name
    dest_exe.parent.mkdir(parents=True, exist_ok=True)

    lower_url = url.lower().split("?", 1)[0]
    is_archive = lower_url.endswith((".zip", ".tar.gz", ".tgz", ".tar.xz"))

    if is_archive:
        suffix = ".zip" if lower_url.endswith(".zip") else ".tar.gz"
        tmp_archive = dest_exe.parent / f".{exe_name}_download{suffix}"
        try:
            download_file(
                url,
                tmp_archive,
                cancel_event=cancel_event,
                on_progress=on_progress,
                expected_sha256=expected_sha256,
            )
            _extract_cli_from_archive(tmp_archive, dest_exe)
        finally:
            try:
                tmp_archive.unlink()
            except OSError:
                pass
    else:
        download_file(
            url,
            dest_exe,
            cancel_event=cancel_event,
            on_progress=on_progress,
            expected_sha256=expected_sha256,
        )

    if (platform_name or sys.platform) != "win32":
        mode = dest_exe.stat().st_mode
        dest_exe.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    log.info("Depth addon CLI ready: %s", dest_exe)
    return dest_exe

def ensure_depth_model(
    *,
    models_dir: Path = DEPTH_MODELS_DIR,
    model_filename: str = DEFAULT_MODEL_FILENAME,
    model_url: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    on_progress: Optional[ByteProgressCallback] = None,
    expected_sha256: Optional[str] = None,
    auto_download: bool = True,
) -> Path:
    """
    Return the local Depth-Anything-V2-Small GGUF path, downloading it on
    demand from ``huggingface.co/mudler/depth-anything.cpp-gguf`` if absent.
    """
    dest_model = Path(models_dir) / model_filename
    if dest_model.is_file() and dest_model.stat().st_size > 0:
        return dest_model

    if not auto_download:
        raise DepthAddonMissingError(f"Depth model {model_filename!r} not found in {models_dir}")

    url = model_url or get_default_model_url(model_filename)
    log.info("Downloading depth model %s from %s", model_filename, url)
    download_file(
        url,
        dest_model,
        cancel_event=cancel_event,
        on_progress=on_progress,
        expected_sha256=expected_sha256,
    )
    log.info("Depth model ready: %s", dest_model)
    return dest_model

# ---------------------------------------------------------------------------
# (e) Subprocess runner with cancellation & timeout
# ---------------------------------------------------------------------------

def build_da3_cli_command(
    cli_path: str | os.PathLike[str],
    model_path: str | os.PathLike[str],
    input_path: str | os.PathLike[str],
    pfm_path: str | os.PathLike[str],
) -> list[str]:
    """Construct the canonical ``da3-cli depth`` argv list."""
    return [
        os.fspath(cli_path),
        "depth",
        "--model",
        os.fspath(model_path),
        "--input",
        os.fspath(input_path),
        "--pfm",
        os.fspath(pfm_path),
    ]

def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    """Force-terminate *proc* cleanly across Windows and POSIX."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
            return
        except subprocess.TimeoutExpired:
            pass
        proc.kill()
        proc.wait(timeout=2.0)
    except OSError:
        pass

def run_da3_cli(
    cli_path: str | os.PathLike[str],
    model_path: str | os.PathLike[str],
    input_path: str | os.PathLike[str],
    pfm_path: str | os.PathLike[str],
    *,
    timeout: float = DEFAULT_CLI_TIMEOUT_S,
    cancel_event: Optional[threading.Event] = None,
    poll_interval: float = 0.05,
) -> Path:
    """
    Execute ``da3-cli depth --model <model.gguf> --input <frame.png> --pfm <raw.pfm>``
    with cooperative cancellation and hard timeout enforcement.

    All inference RAM is freed by the OS as soon as the subprocess exits.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise DepthCancelledError("da3-cli invocation cancelled before launch")

    cmd = build_da3_cli_command(cli_path, model_path, input_path, pfm_path)
    out_pfm = Path(pfm_path)
    out_pfm.parent.mkdir(parents=True, exist_ok=True)

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    log.info("Running one-shot depth inference: %s", cmd)

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise DepthGenerationError(f"Failed to launch da3-cli ({cli_path}): {exc}") from exc

    deadline = time.monotonic() + max(0.1, float(timeout))
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []

    def _drain(stream: Any, sink: list[bytes]) -> None:
        try:
            if stream is not None:
                sink.append(stream.read())
        except OSError:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
    t_out.start()
    t_err.start()

    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                break

            if cancel_event is not None and cancel_event.is_set():
                _terminate_process(proc)
                raise DepthCancelledError("Depth inference cancelled by user")

            if time.monotonic() >= deadline:
                _terminate_process(proc)
                raise DepthTimeoutError(
                    f"da3-cli timed out after {timeout:.1f}s"
                )

            time.sleep(poll_interval)
    finally:
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)

    if proc.returncode != 0:
        err_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
        out_text = b"".join(stdout_chunks).decode("utf-8", errors="replace").strip()
        detail = err_text or out_text or f"exit code {proc.returncode}"
        raise DepthGenerationError(f"da3-cli failed (rc={proc.returncode}): {detail}")

    if not out_pfm.is_file() or out_pfm.stat().st_size == 0:
        raise DepthGenerationError(f"da3-cli succeeded but produced no PFM output at {out_pfm}")

    return out_pfm

async def run_da3_cli_async(
    cli_path: str | os.PathLike[str],
    model_path: str | os.PathLike[str],
    input_path: str | os.PathLike[str],
    pfm_path: str | os.PathLike[str],
    *,
    timeout: float = DEFAULT_CLI_TIMEOUT_S,
    cancel_event: Optional[threading.Event] = None,
) -> Path:
    """Asyncio wrapper around :func:`run_da3_cli` supporting ``asyncio.CancelledError``."""
    internal_cancel = cancel_event or threading.Event()
    loop = asyncio.get_running_loop()

    fut = loop.run_in_executor(
        None,
        lambda: run_da3_cli(
            cli_path,
            model_path,
            input_path,
            pfm_path,
            timeout=timeout,
            cancel_event=internal_cancel,
        ),
    )
    try:
        return await fut
    except asyncio.CancelledError:
        internal_cancel.set()
        try:
            await asyncio.shield(fut)
        except Exception:
            pass
        raise

# ---------------------------------------------------------------------------
# High-level async job handle & DepthGenerator orchestrator
# ---------------------------------------------------------------------------

class DepthGenerationJob:
    """
    Handle for a background depth-map generation task (suitable for GTK / Qt
    UIs that must stay responsive while downloading or running ``da3-cli``).
    """

    def __init__(self, cancel_event: threading.Event, thread: threading.Thread) -> None:
        self._cancel_event = cancel_event
        self._thread = thread
        self._done = threading.Event()
        self._result: Optional[DepthGenerationResult] = None
        self._error: Optional[BaseException] = None

    def _finish(
        self,
        result: Optional[DepthGenerationResult] = None,
        error: Optional[BaseException] = None,
    ) -> None:
        self._result = result
        self._error = error
        self._done.set()

    def cancel(self) -> None:
        """Request cancellation of the active download or ``da3-cli`` subprocess."""
        self._cancel_event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def wait(self, timeout: Optional[float] = None) -> DepthGenerationResult:
        """Block until the job completes and return the result (or re-raise error)."""
        if not self._done.wait(timeout=timeout):
            raise DepthTimeoutError("Timed out waiting for depth generation job")
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result

class DepthGenerator:
    """
    End-to-end depth-map pipeline:
    ``mpv screenshot → cache lookup → da3-cli (PFM) → Fast Guided Filter → cached PNG``.
    """

    def __init__(
        self,
        *,
        cache_dir: Path = DEPTH_MASKS_DIR,
        bin_dir: Path = DEPTH_BIN_DIR,
        models_dir: Path = DEPTH_MODELS_DIR,
        model_filename: str = DEFAULT_MODEL_FILENAME,
        cli_url: Optional[str] = None,
        model_url: Optional[str] = None,
        guided_radius: int = DEFAULT_GUIDED_RADIUS,
        guided_eps: float = DEFAULT_GUIDED_EPS,
        guided_subsample: int = DEFAULT_GUIDED_SUBSAMPLE,
        timeout: float = DEFAULT_CLI_TIMEOUT_S,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.bin_dir = Path(bin_dir)
        self.models_dir = Path(models_dir)
        self.model_filename = model_filename
        self.cli_url = cli_url
        self.model_url = model_url
        self.guided_radius = int(guided_radius)
        self.guided_eps = float(guided_eps)
        self.guided_subsample = int(guided_subsample)
        self.timeout = float(timeout)

    def refine_pfm_to_png(
        self,
        pfm_path: str | os.PathLike[str],
        guide_frame_path: str | os.PathLike[str],
        dest_png_path: str | os.PathLike[str],
        canvas_width: int,
        canvas_height: int,
        *,
        invert_raw: bool = False,
    ) -> Path:
        """
        Parse *pfm_path*, normalize to ``[0, 1]``, upsample to canvas dimensions,
        apply pure-NumPy Fast Guided Filtering using *guide_frame_path*, and
        write the refined 8-bit grayscale depth PNG atomically to *dest_png_path*.
        """
        raw_depth = parse_pfm(pfm_path)
        norm_depth = normalize_depth_map(raw_depth, invert=invert_raw)
        upsampled = _resize_bilinear_f32(norm_depth, int(canvas_width), int(canvas_height))
        guide = load_guide_luminance(guide_frame_path, int(canvas_width), int(canvas_height))
        refined = fast_guided_filter(
            guide,
            upsampled,
            radius=self.guided_radius,
            eps=self.guided_eps,
            subsample=self.guided_subsample,
            clip_range=(0.0, 1.0),
        )
        # Non-linear gamma stretch spreads distant mountains/horizons across a
        # usable range of the 0-255 Depth Cutoff slider instead of cramming them into 1-5.
        curved = np.power(np.clip(refined, 0.0, 1.0), DEFAULT_DEPTH_GAMMA).astype(np.float32)
        return save_depth_png(curved, dest_png_path)

    def generate_depth_mask(
        self,
        wallpaper_path: str | os.PathLike[str],
        canvas_width: int,
        canvas_height: int,
        *,
        mpv_ipc: Any = None,
        frame_path: Optional[str | os.PathLike[str]] = None,
        force: bool = False,
        auto_download: bool = True,
        invert_raw: bool = False,
        cancel_event: Optional[threading.Event] = None,
        on_progress: Optional[ProgressCallback] = None,
    ) -> DepthGenerationResult:
        """
        Generate (or return cached) refined depth PNG for *wallpaper_path*.

        If *frame_path* is omitted, *mpv_ipc* is used to grab a 1:1 window
        screenshot via ``screenshot_to_file(tmp, mode="window")``.
        """
        t0 = time.monotonic()
        width = int(canvas_width)
        height = int(canvas_height)
        cache_key = compute_depth_cache_key(
            wallpaper_path,
            width,
            height,
            model_id=self.model_filename,
        )
        cached_path = self.cache_dir / f"{cache_key}.png"

        def _report(stage: str, frac: float) -> None:
            if on_progress is not None:
                try:
                    on_progress(stage, max(0.0, min(1.0, float(frac))))
                except Exception:
                    pass

        if not force and cached_path.is_file() and cached_path.stat().st_size > 0:
            _report("Cached depth map ready", 1.0)
            return DepthGenerationResult(
                mask_path=cached_path,
                from_cache=True,
                width=width,
                height=height,
                elapsed_s=time.monotonic() - t0,
                cache_key=cache_key,
            )

        if cancel_event is not None and cancel_event.is_set():
            raise DepthCancelledError("Depth generation cancelled")

        # 1 — Ensure CLI binary and GGUF model are available.
        _report("Checking depth add-on binary", 0.05)
        cli_path = ensure_cli_binary(
            bin_dir=self.bin_dir,
            cli_url=self.cli_url,
            cancel_event=cancel_event,
            auto_download=auto_download,
            on_progress=lambda d, tot: _report(
                "Downloading da3-cli",
                0.05 + 0.15 * (d / tot if tot else 0.5),
            ),
        )

        _report("Checking depth model weights", 0.20)
        model_path = ensure_depth_model(
            models_dir=self.models_dir,
            model_filename=self.model_filename,
            model_url=self.model_url,
            cancel_event=cancel_event,
            auto_download=auto_download,
            on_progress=lambda d, tot: _report(
                f"Downloading {self.model_filename}",
                0.20 + 0.30 * (d / tot if tot else 0.5),
            ),
        )

        # 2 — Capture 1:1 cropped frame from mpv (or use provided frame_path).
        tmp_dir = Path(tempfile.mkdtemp(prefix="desktopsuite_depth_"))
        try:
            if frame_path is not None:
                active_frame = Path(frame_path)
                if not active_frame.is_file():
                    raise DepthGenerationError(f"Provided frame does not exist: {active_frame}")
            else:
                if mpv_ipc is None:
                    raise DepthGenerationError(
                        "Either frame_path or mpv_ipc must be provided to capture the wallpaper frame"
                    )
                _report("Capturing clean wallpaper frame from mpv", 0.52)
                active_frame = tmp_dir / "mpv_frame.png"
                # Use mode="video" so overlapping OS windows (Control Center, taskbar,
                # and the clock overlay itself) never contaminate the depth map.
                if not mpv_ipc.screenshot_to_file(active_frame, mode="video"):
                    raise DepthGenerationError("mpv screenshot-to-file command failed")
                if not active_frame.is_file() or active_frame.stat().st_size == 0:
                    raise DepthGenerationError(
                        f"mpv screenshot-to-file did not produce {active_frame}"
                    )

            if cancel_event is not None and cancel_event.is_set():
                raise DepthCancelledError("Depth generation cancelled")

            # 3 — One-shot da3-cli subprocess inference to 32-bit float PFM.
            _report("Running ML depth inference (da3-cli)", 0.60)
            raw_pfm = tmp_dir / "raw_depth.pfm"
            run_da3_cli(
                cli_path,
                model_path,
                active_frame,
                raw_pfm,
                timeout=self.timeout,
                cancel_event=cancel_event,
            )

            if cancel_event is not None and cancel_event.is_set():
                raise DepthCancelledError("Depth generation cancelled")

            # 4 — Fast Guided Filter edge-snap + atomic cache PNG write.
            _report("Refining edges with Fast Guided Filter", 0.88)
            self.refine_pfm_to_png(
                raw_pfm,
                active_frame,
                cached_path,
                width,
                height,
                invert_raw=invert_raw,
            )

            _report("Depth map ready", 1.0)
            return DepthGenerationResult(
                mask_path=cached_path,
                from_cache=False,
                width=width,
                height=height,
                elapsed_s=time.monotonic() - t0,
                cache_key=cache_key,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def generate_async(
        self,
        wallpaper_path: str | os.PathLike[str],
        canvas_width: int,
        canvas_height: int,
        *,
        mpv_ipc: Any = None,
        frame_path: Optional[str | os.PathLike[str]] = None,
        force: bool = False,
        auto_download: bool = True,
        invert_raw: bool = False,
        on_progress: Optional[ProgressCallback] = None,
        on_complete: Optional[Callable[[DepthGenerationResult], None]] = None,
        on_error: Optional[Callable[[BaseException], None]] = None,
    ) -> DepthGenerationJob:
        """
        Launch :meth:`generate_depth_mask` on a background daemon thread and
        return a cancellable :class:`DepthGenerationJob` handle.
        """
        cancel_event = threading.Event()
        job_holder: list[DepthGenerationJob] = []

        def _worker() -> None:
            try:
                res = self.generate_depth_mask(
                    wallpaper_path,
                    canvas_width,
                    canvas_height,
                    mpv_ipc=mpv_ipc,
                    frame_path=frame_path,
                    force=force,
                    auto_download=auto_download,
                    invert_raw=invert_raw,
                    cancel_event=cancel_event,
                    on_progress=on_progress,
                )
                job_holder[0]._finish(result=res)
                if on_complete is not None:
                    on_complete(res)
            except BaseException as exc:
                job_holder[0]._finish(error=exc)
                if on_error is not None:
                    on_error(exc)

        thread = threading.Thread(
            target=_worker,
            name="DesktopSuite-DepthGenerator",
            daemon=True,
        )
        job = DepthGenerationJob(cancel_event=cancel_event, thread=thread)
        job_holder.append(job)
        thread.start()
        return job
