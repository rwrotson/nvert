from collections.abc import Callable

import pikepdf
import pytest

from nvert.services.modes import ImageMode
from nvert.services.pdf.images import patch_image

type ImageFactory = Callable[..., pikepdf.Stream]


def _decode(image: pikepdf.Stream) -> list[float] | None:
    decode = image.get("/Decode")
    return None if decode is None else [float(v) for v in decode]


@pytest.fixture
def pdf() -> pikepdf.Pdf:
    return pikepdf.new()


def test_skip_leaves_image_unchanged(pdf: pikepdf.Pdf, make_image: ImageFactory) -> None:
    image = make_image(pdf, bytes([100] * 4), width=2, height=2)
    patch_image(image, ImageMode.skip)
    assert image.read_bytes() == bytes([100] * 4)
    assert _decode(image) is None


@pytest.mark.parametrize(
    ("color_space", "components"),
    [("/DeviceGray", 1), ("/DeviceRGB", 3), ("/DeviceCMYK", 4), ("/Lab", 3)],
)
def test_decode_sets_flipped_default_range(
    pdf: pikepdf.Pdf, make_image: ImageFactory, color_space: str, components: int
) -> None:
    image = make_image(pdf, b"", width=1, height=1, color_space=color_space)
    patch_image(image, ImageMode.decode)
    assert _decode(image) == [1.0, 0.0] * components


def test_decode_flips_existing_array(pdf: pikepdf.Pdf, make_image: ImageFactory) -> None:
    image = make_image(pdf, b"", width=1, height=1)
    image.Decode = pikepdf.Array([0.2, 0.8])
    patch_image(image, ImageMode.decode)
    assert _decode(image) == pytest.approx([0.8, 0.2])


def test_decode_twice_restores_default_range(pdf: pikepdf.Pdf, make_image: ImageFactory) -> None:
    image = make_image(pdf, b"", width=1, height=1, color_space="/DeviceRGB")
    patch_image(image, ImageMode.decode)
    patch_image(image, ImageMode.decode)
    assert _decode(image) == [0.0, 1.0] * 3


def test_decode_skips_odd_length_array(pdf: pikepdf.Pdf, make_image: ImageFactory) -> None:
    image = make_image(pdf, b"", width=1, height=1)
    image.Decode = pikepdf.Array([0, 1, 0])
    patch_image(image, ImageMode.decode)
    assert _decode(image) == [0.0, 1.0, 0.0]


def test_decode_uses_icc_component_count(pdf: pikepdf.Pdf, make_image: ImageFactory) -> None:
    image = make_image(pdf, b"", width=1, height=1, color_space=None)
    icc = pikepdf.Stream(pdf, b"")
    icc.N = 3
    image.ColorSpace = pikepdf.Array([pikepdf.Name.ICCBased, icc])
    patch_image(image, ImageMode.decode)
    assert _decode(image) == [1.0, 0.0] * 3


@pytest.mark.parametrize(
    "color_space",
    [
        None,
        pikepdf.Name("/Unknown"),
        pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 1, b"\x00" * 6]),
        pikepdf.Array([pikepdf.Name.CalRGB, pikepdf.Dictionary()]),
    ],
)
def test_decode_skips_unsupported_color_space(
    pdf: pikepdf.Pdf, make_image: ImageFactory, color_space: pikepdf.Object | None
) -> None:
    image = make_image(pdf, b"", width=1, height=1, color_space=None)
    if color_space is not None:
        image.ColorSpace = color_space
    patch_image(image, ImageMode.decode)
    assert _decode(image) is None


def test_decode_skips_icc_without_component_count(
    pdf: pikepdf.Pdf, make_image: ImageFactory
) -> None:
    image = make_image(pdf, b"", width=1, height=1, color_space=None)
    image.ColorSpace = pikepdf.Array([pikepdf.Name.ICCBased, pikepdf.Stream(pdf, b"")])
    patch_image(image, ImageMode.decode)
    assert _decode(image) is None


@pytest.mark.parametrize("mode", [ImageMode.decode, ImageMode.pixels])
def test_image_mask_is_left_alone(
    pdf: pikepdf.Pdf, make_image: ImageFactory, mode: ImageMode
) -> None:
    data = bytes([0b10101010] * 4)
    image = make_image(pdf, data, width=8, height=4, color_space=None, bpc=1)
    image.ImageMask = True
    patch_image(image, mode)
    assert _decode(image) is None
    assert image.read_bytes() == data


@pytest.mark.parametrize(
    ("bpc", "data", "expected"),
    [
        (8, bytes([0, 100, 200, 255]), bytes([255, 155, 55, 0])),
        (16, bytes([0xFF, 0x00, 0x00, 0xFF]), bytes([0x00, 0xFF, 0xFF, 0x00])),
        (1, bytes([0b10101010, 0b11110000]), bytes([0b01010101, 0b00001111])),
    ],
)
def test_pixels_inverts_samples(
    pdf: pikepdf.Pdf, make_image: ImageFactory, bpc: int, data: bytes, expected: bytes
) -> None:
    image = make_image(pdf, data, width=2, height=1, bpc=bpc)
    patch_image(image, ImageMode.pixels)
    assert image.read_bytes() == expected


def test_pixels_twice_is_identity(pdf: pikepdf.Pdf, make_image: ImageFactory) -> None:
    data = bytes([10, 50, 128, 200])
    image = make_image(pdf, data, width=4, height=1)
    patch_image(image, ImageMode.pixels)
    patch_image(image, ImageMode.pixels)
    assert image.read_bytes() == data


@pytest.mark.parametrize("bpc", [None, 4])
def test_pixels_skips_missing_or_unsupported_depth(
    pdf: pikepdf.Pdf, make_image: ImageFactory, bpc: int | None
) -> None:
    data = bytes([100] * 4)
    image = make_image(pdf, data, width=4, height=1, bpc=bpc)
    patch_image(image, ImageMode.pixels)
    assert image.read_bytes() == data


def test_pixels_falls_back_to_decode_for_undecodable_stream(
    pdf: pikepdf.Pdf, make_image: ImageFactory
) -> None:
    data = b"\xff\xd8 not really a jpeg"
    image = make_image(pdf, b"", width=1, height=1)
    image.write(data, filter=pikepdf.Name.DCTDecode)
    patch_image(image, ImageMode.pixels)
    assert image.read_raw_bytes() == data
    assert _decode(image) == [1.0, 0.0]
