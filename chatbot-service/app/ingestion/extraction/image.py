"""Image extractor using the vision LLM, with image pre-processing.

Handles JPEG, PNG, and WebP uploads. Rotates EXIF-encoded phone photos upright,
scales oversized images down, converts unsupported modes (CMYK, 16-bit) to PNG,
then sends the image to the vision model for OCR + description.
"""
from __future__ import annotations

import asyncio
import base64
import logging
from io import BytesIO

from app.config import get_settings

logger = logging.getLogger(__name__)

# Formats sent as-is (when already the right size, mode, and no EXIF rotation).
# The media type each is labelled with and the pixel modes the vision API accepts.
# MPO is the multi-picture JPEG phones write; its first image is an ordinary JPEG.
_PASS_THROUGH = {
    "PNG": ("image/png", {"1", "L", "LA", "P", "RGB", "RGBA"}),
    "JPEG": ("image/jpeg", {"L", "RGB"}),
    "MPO": ("image/jpeg", {"L", "RGB"}),
}
_EXIF_ORIENTATION = 0x0112
_HIGH_BIT_DEPTH_MODES = {"I;16", "I;16L", "I;16B", "I;16N", "I", "F"}


def _eight_bit(img):
    """Scale 16-bit (or wider) grey values down to 8 bits.

    Converting such an image straight to RGB clips every value above 255,
    which turns a 16-bit scan solid white.
    """
    if img.mode not in _HIGH_BIT_DEPTH_MODES:
        return img
    return img.convert("F").point(lambda v: v * (1 / 256)).convert("L")


def _fit(img, max_side: int):
    """`img` itself if its long side is within `max_side`, else a scaled-down copy."""
    if max(img.size) <= max_side:
        return img
    img = img.copy()
    img.thumbnail((max_side, max_side))
    return img


def prepare_image(raw: bytes, max_side: int, quality: int) -> tuple[bytes, str]:
    """Return (image bytes, media type) ready for the vision model.

    - Rotates phone photos upright using EXIF orientation.
    - Scales images down to max_side on the long side.
    - PNG/JPEG that need neither transformation are returned exactly as uploaded
      (decoding and re-saving costs CPU and, for JPEG, quality).
    - Everything else (WebP, CMYK, 16-bit, animated) is re-encoded as PNG or JPEG.
    """
    from PIL import Image, ImageOps

    with Image.open(BytesIO(raw)) as img:
        original_format = img.format
        if original_format in _PASS_THROUGH:
            media_type, modes = _PASS_THROUGH[original_format]
            if (
                img.mode in modes
                and max(img.size) <= max_side
                and (original_format == "MPO" or getattr(img, "n_frames", 1) == 1)
                and img.getexif().get(_EXIF_ORIENTATION, 1) not in range(2, 9)
            ):
                img.load()
                return raw, media_type
        image = _fit(_eight_bit(ImageOps.exif_transpose(img)), max_side)
        out = BytesIO()
        if original_format in ("JPEG", "MPO"):
            image.convert("RGB").save(out, format="JPEG", quality=quality)
            return out.getvalue(), "image/jpeg"
        image.convert("RGBA" if "A" in image.getbands() else "RGB").save(out, format="PNG")
        return out.getvalue(), "image/png"


async def extract_image(raw: bytes, vision, suffix: str) -> str:
    """OCR + description of a standalone image via the configured vision LLM."""
    settings = get_settings()
    prepared, mime = await asyncio.to_thread(
        prepare_image, raw, settings.VISION_MAX_IMAGE_SIDE, settings.IMAGE_JPEG_QUALITY
    )
    return await vision.read_image(base64.b64encode(prepared).decode("utf-8"), mime)
