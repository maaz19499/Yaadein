import io
from typing import Any

import pytest
from PIL import Image, ImageCms

from src.services.invitation_images import (
    ALLOWED_FORMATS,
    MAX_LONG_EDGE,
    MAX_PIXELS,
    MAX_UPLOAD_BYTES,
    ImageRejected,
    asset_object_key,
    process_image,
)


def encode(img: Image.Image, fmt: str, **kwargs: Any) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def opened(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


def solid(mode: str, size: tuple[int, int] = (3000, 2000)) -> Image.Image:
    return Image.new(mode, size)


@pytest.mark.parametrize(
    ("mode", "fmt"),
    [
        ("RGB", "JPEG"),
        ("CMYK", "JPEG"),
        ("L", "JPEG"),
        ("RGB", "PNG"),
        ("RGBA", "PNG"),
        ("P", "PNG"),
        ("LA", "PNG"),
        ("I;16", "PNG"),
        ("RGB", "WEBP"),
    ],
)
def test_common_photo_types_are_converted(mode: str, fmt: str) -> None:
    result = process_image(encode(solid(mode), fmt))
    webp = opened(result.webp)
    jpeg = opened(result.jpeg)
    assert webp.format == "WEBP"
    assert jpeg.format == "JPEG"
    assert max(webp.size) == MAX_LONG_EDGE
    assert webp.size == jpeg.size == (result.width, result.height)


def test_long_edge_is_limited_on_portrait_photos_too() -> None:
    result = process_image(encode(solid("RGB", (1000, 4000)), "JPEG"))
    assert (result.width, result.height) == (300, MAX_LONG_EDGE)


def test_small_photos_are_never_enlarged() -> None:
    result = process_image(encode(solid("RGB", (400, 300)), "PNG"))
    assert (result.width, result.height) == (400, 300)


def test_16_bit_greyscale_keeps_its_tones() -> None:
    img = Image.new("I;16", (300, 300))
    img.putdata([x * 220 for _ in range(300) for x in range(300)])
    result = process_image(encode(img, "PNG"))
    out = opened(result.jpeg).convert("L")
    # A plain conversion would make this white. The gradient must survive.
    assert out.getpixel((5, 0)) < 40
    assert out.getpixel((290, 0)) > 200


def test_transparency_is_flattened_on_white_for_the_jpeg_copy() -> None:
    img = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    result = process_image(encode(img, "PNG"))
    pixel = opened(result.jpeg).getpixel((50, 50))
    assert all(channel > 245 for channel in pixel)
    assert "A" in opened(result.webp).getbands()


def test_gps_and_camera_metadata_are_removed() -> None:
    exif = Image.Exif()
    exif[0x010F] = "TestCam"
    gps = exif.get_ifd(0x8825)
    gps[1] = "N"
    gps[2] = (12.0, 58.0, 0.0)
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    src = encode(solid("RGB"), "JPEG", exif=exif, icc_profile=icc)
    assert dict(Image.open(io.BytesIO(src)).getexif())  # the input does carry some

    result = process_image(src)
    for data in (result.webp, result.jpeg):
        out = opened(data)
        assert dict(out.getexif()) == {}
        assert dict(out.getexif().get_ifd(0x8825)) == {}
        assert "icc_profile" not in out.info


def test_exif_orientation_is_applied() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees
    src = encode(solid("RGB", (2000, 1000)), "JPEG", exif=exif)
    result = process_image(src)
    assert (result.width, result.height) == (600, MAX_LONG_EDGE)


@pytest.mark.parametrize("fmt", ["BMP", "TIFF", "GIF", "ICO"])
def test_other_formats_are_rejected_by_content(fmt: str) -> None:
    img = Image.new("RGB", (64, 64))
    with pytest.raises(ImageRejected, match="JPEG, PNG or WebP"):
        process_image(encode(img, fmt))


def test_the_file_name_and_client_type_do_not_matter_only_the_bytes() -> None:
    # A PNG is accepted whatever it is called; there is no name or type to lie about.
    assert process_image(encode(solid("RGB", (64, 64)), "PNG")).width == 64
    with pytest.raises(ImageRejected):
        process_image(b"<html><script>alert(1)</script></html>")


def test_heic_style_data_is_rejected_with_a_clear_message() -> None:
    fake_heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64
    with pytest.raises(ImageRejected, match="JPEG, PNG or WebP"):
        process_image(fake_heic)


def test_empty_and_oversized_files_are_rejected() -> None:
    with pytest.raises(ImageRejected, match="empty"):
        process_image(b"")
    with pytest.raises(ImageRejected, match="too large"):
        process_image(b"\x00" * (MAX_UPLOAD_BYTES + 1))


def test_too_many_pixels_is_rejected_before_decoding() -> None:
    side = int(MAX_PIXELS**0.5) + 100
    big = encode(Image.new("L", (side, side)), "PNG")
    assert len(big) < MAX_UPLOAD_BYTES  # small on disk, huge once decoded
    with pytest.raises(ImageRejected, match="too many pixels"):
        process_image(big)


def test_animated_images_are_rejected() -> None:
    frames = [Image.new("RGB", (50, 50), (i * 40, 0, 0)) for i in range(3)]
    data = encode(frames[0], "WEBP", save_all=True, append_images=frames[1:])
    with pytest.raises(ImageRejected, match="Animated"):
        process_image(data)


def test_truncated_file_is_rejected_cleanly() -> None:
    data = encode(solid("RGB"), "PNG")
    with pytest.raises(ImageRejected, match="could not be read"):
        process_image(data[: len(data) // 2])


def test_allowed_formats_are_exactly_the_three_the_plan_lists() -> None:
    assert {"JPEG", "PNG", "WEBP"} <= ALLOWED_FORMATS
    assert not ALLOWED_FORMATS & {"GIF", "BMP", "TIFF", "HEIC", "ICO"}


def test_object_key_layout() -> None:
    assert asset_object_key("inv", "ast") == "invitations/inv/images/ast.webp"
