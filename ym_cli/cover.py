"""3D/2D terminal cover art renderer in HD half-blocks and colored ASCII."""

from __future__ import annotations

import hashlib
import io
import math
from typing import Optional

import numpy as np
from PIL import Image, ImageEnhance


ASCII_RAMP = " .:-=+*#%@"

# Last-frame cache so static covers don't re-resample 28 times/sec
_COVER_CACHE_KEY: Optional[tuple] = None
_COVER_CACHE_LINES: list[str] = []


def make_fallback_cover(seed_text: str, size: int = 128) -> Image.Image:
    """Generate a vibrant procedural vinyl/gradient cover when no cover art is available."""
    digest = hashlib.md5(seed_text.encode("utf-8", errors="ignore")).digest()
    c1 = np.array([60 + digest[0] % 160, 40 + digest[1] % 140, 120 + digest[2] % 135], dtype=np.float32)
    c2 = np.array([20 + digest[3] % 100, 120 + digest[4] % 135, 80 + digest[5] % 160], dtype=np.float32)

    y, x = np.mgrid[0:size, 0:size].astype(np.float32)
    nx = (x - size / 2.0) / (size / 2.0)
    ny = (y - size / 2.0) / (size / 2.0)
    r = np.sqrt(nx * nx + ny * ny)
    theta = np.arctan2(ny, nx)

    t = np.clip(0.5 + 0.5 * np.sin(theta * 2.0 + r * 3.5), 0.0, 1.0)[..., None]
    rgb = c1 * (1.0 - t) + c2 * t

    # Subtle vinyl grooves
    grooves = 0.85 + 0.15 * np.sin(r * 45.0)
    rgb = np.clip(rgb * grooves[..., None], 0, 255).astype(np.uint8)
    return Image.fromarray(rgb, mode="RGB")


def load_cover_image(image_bytes: Optional[bytes], seed_text: str = "ym-cli") -> Image.Image:
    if image_bytes:
        try:
            return Image.open(io.BytesIO(image_bytes)).convert("RGB")
        except Exception:
            pass
    return make_fallback_cover(seed_text)


def _resample_cover(img: Image.Image, px_w: int, px_h: int, enhance: bool) -> np.ndarray:
    """High-quality Lanczos downscale with subtle crispness/vibrance boost."""
    if img.mode != "RGB":
        img = img.convert("RGB")
    resized = img.resize((px_w, px_h), Image.Resampling.LANCZOS)
    if enhance:
        resized = ImageEnhance.Contrast(resized).enhance(1.06)
        resized = ImageEnhance.Color(resized).enhance(1.08)
        resized = ImageEnhance.Sharpness(resized).enhance(1.22)
    return np.asarray(resized, dtype=np.float32)


def render_cover(
    img: Image.Image,
    width: int,
    height: int,
    mode: str = "hd",
    spin_3d: bool = False,
    angle: float = 0.0,
    circular: bool = False,
) -> list[str]:
    """Render cover image into `height` ANSI lines of visible width `width`."""
    global _COVER_CACHE_KEY, _COVER_CACHE_LINES

    width = max(8, width)
    height = max(4, height)

    quant_angle = round(angle, 3) if spin_3d else 0.0
    cache_key = (id(img), img.size, width, height, mode, spin_3d, quant_angle, circular)
    if cache_key == _COVER_CACHE_KEY and _COVER_CACHE_LINES:
        return _COVER_CACHE_LINES

    px_h = height * 2 if mode == "hd" else height
    px_w = width

    arr = _resample_cover(img, px_w, px_h, enhance=(mode == "hd"))

    # Anti-aliased alpha mask (1.0 = opaque, 0.0 = transparent)
    alpha = np.ones((px_h, px_w), dtype=np.float32)
    if circular:
        yy, xx = np.mgrid[0:px_h, 0:px_w].astype(np.float32)
        cx = (px_w - 1) / 2.0
        cy = (px_h - 1) / 2.0
        rx = max(1.0, px_w / 2.0)
        ry = max(1.0, px_h / 2.0)
        dist = np.sqrt(((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2)
        aa = 2.0 / max(2.0, min(px_w, px_h))
        alpha = np.clip((0.98 - dist) / aa, 0.0, 1.0)

    # Optional 3D Y-axis rotation projection
    if spin_3d:
        cos_a = math.cos(angle)
        scale_x = abs(cos_a)
        shade = 0.42 + 0.58 * scale_x
        out_arr = np.zeros_like(arr)
        out_alpha = np.zeros_like(alpha)

        proj_w = max(2, int(round(px_w * scale_x)))
        x_start = (px_w - proj_w) // 2
        src_x = np.linspace(0, px_w - 1, proj_w).astype(np.int32)
        if cos_a < 0:
            src_x = src_x[::-1]

        out_arr[:, x_start : x_start + proj_w, :] = arr[:, src_x, :] * shade
        out_alpha[:, x_start : x_start + proj_w] = alpha[:, src_x]

        # Highlight edge when nearly perpendicular
        if proj_w <= 6:
            out_arr[:, x_start : x_start + proj_w, :] = np.clip(
                out_arr[:, x_start : x_start + proj_w, :] + 70.0, 0, 255
            )
        arr = out_arr
        alpha = out_alpha

    # Softly blend partially-transparent AA edges against dark background, keep < 0.15 transparent
    mask = alpha >= 0.15
    arr = arr * alpha[..., None]
    arr_u8 = np.clip(arr, 0, 255).astype(np.uint8)
    lines: list[str] = []

    if mode == "hd":
        for row in range(height):
            y_top = row * 2
            y_bot = y_top + 1
            parts: list[str] = []
            for col in range(px_w):
                m_top = mask[y_top, col]
                m_bot = mask[y_bot, col]
                if not m_top and not m_bot:
                    parts.append("\x1b[0m ")
                elif m_top and m_bot:
                    r1, g1, b1 = arr_u8[y_top, col]
                    r2, g2, b2 = arr_u8[y_bot, col]
                    parts.append(f"\x1b[38;2;{r1};{g1};{b1};48;2;{r2};{g2};{b2}m▀")
                elif m_top:
                    r1, g1, b1 = arr_u8[y_top, col]
                    parts.append(f"\x1b[0;38;2;{r1};{g1};{b1}m▀")
                else:
                    r2, g2, b2 = arr_u8[y_bot, col]
                    parts.append(f"\x1b[0;38;2;{r2};{g2};{b2}m▄")
            parts.append("\x1b[0m")
            lines.append("".join(parts))
    else:
        ramp_len = len(ASCII_RAMP) - 1
        for row in range(height):
            parts = []
            for col in range(px_w):
                if not mask[row, col]:
                    parts.append(" ")
                    continue
                r, g, b = arr_u8[row, col]
                lum = (0.299 * r + 0.587 * g + 0.114 * b) / 255.0
                ch = ASCII_RAMP[int(lum * ramp_len)]
                parts.append(f"\x1b[38;2;{r};{g};{b}m{ch}")
            parts.append("\x1b[0m")
            lines.append("".join(parts))

    _COVER_CACHE_KEY = cache_key
    _COVER_CACHE_LINES = lines
    return lines
