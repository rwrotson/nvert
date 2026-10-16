from decimal import Decimal

import pytest

from nvert.services.pdf_v2.colors import (
    ColorValue,
    channel,
    clamp,
    complement,
    format_number,
    parse_number,
    quantize,
)
from nvert.services.pdf_v2.operations import Invert, PaintSelector, Replace, TransformPolicy


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"0", Decimal(0)),
        (b"+.5", Decimal("0.5")),
        (b"5.", Decimal(5)),
        (b"-0", Decimal(0)),
        (b"0.333333333333333333", Decimal("0.333333333333333333")),
    ],
)
def test_parse_number_keeps_exact_pdf_values(raw: bytes, expected: Decimal) -> None:
    assert parse_number(raw) == expected


@pytest.mark.parametrize("raw", [b"", b".", b"1e5", b"--1", b"1.2.3", b"0x1", b"nan", b" 1"])
def test_parse_number_rejects_non_pdf_spellings(raw: bytes) -> None:
    with pytest.raises(ValueError, match="invalid PDF number"):
        parse_number(raw)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0", 0),
        ("1", 255),
        ("0.5", 128),
        ("0.498039", 127),
        ("0.49803922", 127),
        ("0.5000001", 128),
        ("-3", 0),
        ("7", 255),
    ],
)
def test_quantize_uses_floor_of_half_up(value: str, expected: int) -> None:
    assert quantize(Decimal(value)) == expected


def test_quantization_boundary_between_two_levels() -> None:
    boundary = Decimal("127.5") / 255

    assert quantize(boundary) == 128
    assert quantize(boundary - Decimal("1e-12")) == 127


def test_long_fraction_stays_below_the_first_quantization_boundary() -> None:
    below = Decimal("0.0019607843137254901960784313725")
    above = Decimal("0.001960784313725490196078431373")

    assert quantize(below) == 0
    assert quantize(above) == 1
    assert complement(below) == Decimal("0.9980392156862745098039215686275")


def test_clamp_and_complement_follow_device_ranges() -> None:
    assert clamp(Decimal("-0.1")) == 0
    assert clamp(Decimal("1.2")) == 1
    assert complement(Decimal("0.123")) == Decimal("0.877")
    assert complement(Decimal("1.5")) == 0
    assert complement(Decimal(-1)) == 1


@pytest.mark.parametrize("value", range(256))
def test_channel_round_trips_every_level(value: int) -> None:
    assert quantize(channel(value)) == value


def test_channel_rejects_out_of_range_levels() -> None:
    with pytest.raises(ValueError, match="between 0 and 255"):
        channel(256)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0", b"0"),
        ("-0", b"0"),
        ("0.0", b"0"),
        ("1.000", b"1"),
        ("0.50", b"0.5"),
        ("1E-7", b"0.0000001"),
        ("10", b"10"),
    ],
)
def test_format_number_writes_plain_reals(value: str, expected: bytes) -> None:
    assert format_number(Decimal(value)) == expected


def test_color_values_quantize_and_invert_by_family() -> None:
    gray = ColorValue("DeviceGray", (Decimal("0.25"),))
    rgb = ColorValue("DeviceRGB", (Decimal(1), Decimal("0.5"), Decimal(0)))

    assert gray.srgb8() == (64, 64, 64)
    assert rgb.srgb8() == (255, 128, 0)
    assert gray.inverted() == ColorValue("DeviceGray", (Decimal("0.75"),))
    assert rgb.inverted().operands() == b"0 0.5 1"
    assert ColorValue.black("DeviceRGB").operands() == b"0 0 0"
    with pytest.raises(ValueError, match="component count"):
        ColorValue("DeviceRGB", (Decimal(0),))


def test_color_from_rgb8_keeps_gray_only_for_neutral_targets() -> None:
    assert ColorValue.from_rgb8((51, 51, 51), "DeviceGray") == ColorValue(
        "DeviceGray", (Decimal("0.2"),)
    )
    assert ColorValue.from_rgb8((51, 51, 52), "DeviceGray").family == "DeviceRGB"
    assert ColorValue.from_rgb8((51, 51, 51), "DeviceRGB").family == "DeviceRGB"


def test_invert_complements_every_component() -> None:
    value = ColorValue("DeviceRGB", (Decimal("0.2"), Decimal("0.4"), Decimal("0.6")))

    assert Invert().apply(value).operands() == b"0.8 0.6 0.4"


def test_replace_matches_within_tolerance_only() -> None:
    near = ColorValue("DeviceRGB", (Decimal(1), Decimal(1) / 255, Decimal(0)))
    exact = Replace((255, 0, 0), (0, 0, 255))
    loose = Replace((255, 0, 0), (0, 0, 255), tolerance=1)

    assert exact.apply(near) == near
    assert loose.apply(near) == ColorValue("DeviceRGB", (Decimal(0), Decimal(0), Decimal(1)))
    assert not exact.matches(near)


@pytest.mark.parametrize(
    "arguments",
    [
        ((256, 0, 0), (0, 0, 0), 0),
        ((0, 0), (0, 0, 0), 0),
        ((0, 0, 0), (0, 0, -1), 0),
        ((0, 0, 0), (0, 0, 0), 256),
        ((0, 0, 0), (0, 0, 0), True),
    ],
)
def test_replace_validates_colors_and_tolerance(arguments: tuple[object, object, object]) -> None:
    with pytest.raises(ValueError, match=r"channels|tolerance"):
        Replace(*arguments)  # type: ignore[arg-type]


def test_paint_selector_selects_by_kind() -> None:
    selector = PaintSelector(paths=False, text=True, stencils=False)

    assert not selector.selects("path_fill_stroke")
    assert selector.selects("text")
    assert not selector.selects("stencil_mask")
    assert PaintSelector().selects("path_stroke")


def test_transform_policy_validates_worker_chunks() -> None:
    with pytest.raises(ValueError, match="chunk"):
        TransformPolicy(max_pages_per_worker=0)
