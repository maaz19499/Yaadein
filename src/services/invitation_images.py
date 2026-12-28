"""Turn an uploaded photo into what we store for an invitation.

Pure functions: no HTTP, no storage, no AWS. The router calls ``process_image`` and
then handles moderation and the upload, so every rule here can be unit-tested.

What comes out of ``process_image``:
- ``webp``: the file we store and serve. At most ``MAX_LONG_EDGE`` px on the long
  edge, never enlarged, with EXIF (GPS, camera) and colour profiles removed.
- ``jpeg``: a copy of the same picture for Rekognition, which only reads JPEG and
  PNG. It is small, so it stays well under Rekognition's 5 MB limit.
"""

import io
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
# Checked from the file header, before any pixels are decoded. Pillow's own bomb
# guard only trips far above this and warns first, so we set a lower limit ourselves.
MAX_PIXELS = 40_000_000
MAX_LONG_EDGE = 1200
WEBP_QUALITY = 85
JPEG_QUALITY = 85

# Decided from the file contents, never from the name or the client's content type.
# "MPO" is how Pillow reports the multi-picture JPEGs many phones write.
ALLOWED_FORMATS = frozenset({"JPEG", "MPO", "PNG", "WEBP"})

UNSUPPORTED_MESSAGE = "Please upload a JPEG, PNG or WebP photo."


class ImageRejected(Exception):
    """The upload cannot be used. The message is safe to show to the owner."""


@dataclass(frozen=True)
class ProcessedImage:
    webp: bytes
    jpeg: bytes
    width: int
    height: int


def _normalise(img: Image.Image) -> Image.Image:
    """Bring any mode we may meet to plain RGB, RGBA or L."""
    if img.mode in ("I;16", "I;16L", "I;16B", "I"):
        # 16-bit greyscale would otherwise turn into plain white on conversion.
        return img.point(lambda v: v * (1 / 256)).convert("L")
    if img.mode in ("L", "RGB", "RGBA"):
        return img
    if img.mode in ("LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        return img.convert("RGBA")
    # CMYK, palette and everything else.
    return img.convert("RGB")


def _flatten_on_white(img: Image.Image) -> Image.Image:
    if "A" not in img.getbands():
        return img.convert("RGB")
    background = Image.new("RGB", img.size, (255, 255, 255))
    background.paste(img, mask=img.getchannel("A"))
    return background


def process_image(data: bytes) -> ProcessedImage:
    """Validate and convert an uploaded photo. Raises ``ImageRejected``."""
    if not data:
        raise ImageRejected("The file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ImageRejected("The photo is too large (max 8 MB).")

    try:
        img = Image.open(io.BytesIO(data))
    except UnidentifiedImageError:
        raise ImageRejected(UNSUPPORTED_MESSAGE) from None
    except Exception:
        raise ImageRejected("This photo could not be read.") from None

    if img.format not in ALLOWED_FORMATS:
        raise ImageRejected(UNSUPPORTED_MESSAGE)

    width, height = img.size
    if width < 1 or height < 1 or width * height > MAX_PIXELS:
        raise ImageRejected("The photo has too many pixels. Please use a smaller one.")
    if img.format in ("PNG", "WEBP") and getattr(img, "n_frames", 1) > 1:
        raise ImageRejected("Animated images are not supported.")

    try:
        if img.format in ("JPEG", "MPO"):
            # Let the decoder shrink a large JPEG while reading it: far less memory.
            # Never goes below the target size.
            img.draft(None, (MAX_LONG_EDGE, MAX_LONG_EDGE))
        img.load()
        upright = ImageOps.exif_transpose(img) or img
        photo = _normalise(upright)
        photo.thumbnail((MAX_LONG_EDGE, MAX_LONG_EDGE), Image.Resampling.LANCZOS)

        webp = io.BytesIO()
        # No exif= or icc_profile= argument, so neither is written.
        photo.save(webp, format="WEBP", quality=WEBP_QUALITY)
        jpeg = io.BytesIO()
        _flatten_on_white(photo).save(jpeg, format="JPEG", quality=JPEG_QUALITY)
    except Exception:
        # Truncated or corrupt data, or a decoder error on hostile input.
        raise ImageRejected("This photo could not be read.") from None

    out_width, out_height = photo.size
    return ProcessedImage(
        webp=webp.getvalue(),
        jpeg=jpeg.getvalue(),
        width=out_width,
        height=out_height,
    )


def asset_object_key(invitation_id: object, asset_id: object) -> str:
    """Where a processed photo lives in R2."""
    return f"invitations/{invitation_id}/images/{asset_id}.webp"
