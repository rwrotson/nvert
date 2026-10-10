import pytest

from nvert.services.color import cmyk_to_rgb, invert_cmyk, invert_gray, invert_rgb, rgb_to_cmyk

EPS = 1e-6


@pytest.mark.parametrize(("value", "expected"), [(0.0, 1.0), (1.0, 0.0), (0.5, 0.5)])
def test_invert_gray(value: float, expected: float) -> None:
    assert invert_gray(value) == pytest.approx(expected)


@pytest.mark.parametrize("value", [0.0, 0.25, 0.5, 0.75, 1.0])
def test_invert_gray_twice_is_identity(value: float) -> None:
    assert invert_gray(invert_gray(value)) == pytest.approx(value)


def test_invert_rgb_inverts_each_component() -> None:
    assert invert_rgb(0.2, 0.5, 0.8) == pytest.approx((0.8, 0.5, 0.2))
    assert invert_rgb(0.0, 0.0, 0.0) == pytest.approx((1.0, 1.0, 1.0))


def test_invert_rgb_twice_is_identity() -> None:
    assert invert_rgb(*invert_rgb(0.1, 0.4, 0.9)) == pytest.approx((0.1, 0.4, 0.9))


@pytest.mark.parametrize(
    "cmyk",
    [(0.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), (1.0, 0.0, 0.0, 0.0), (0.2, 0.4, 0.6, 0.1)],
)
def test_cmyk_rgb_round_trip(cmyk: tuple[float, float, float, float]) -> None:
    # CMYK is not unique, so compare through RGB.
    rgb = cmyk_to_rgb(*cmyk)
    assert cmyk_to_rgb(*rgb_to_cmyk(*rgb)) == pytest.approx(rgb, abs=EPS)


def test_rgb_black_maps_to_pure_k() -> None:
    assert rgb_to_cmyk(0.0, 0.0, 0.0) == (0.0, 0.0, 0.0, 1.0)


@pytest.mark.parametrize(
    ("cmyk", "rgb"),
    [((0.0, 0.0, 0.0, 1.0), (1.0, 1.0, 1.0)), ((0.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.0))],
)
def test_invert_cmyk_swaps_black_and_white(
    cmyk: tuple[float, float, float, float], rgb: tuple[float, float, float]
) -> None:
    assert cmyk_to_rgb(*invert_cmyk(*cmyk)) == pytest.approx(rgb, abs=EPS)


def test_invert_cmyk_twice_is_identity() -> None:
    original = (0.1, 0.3, 0.5, 0.2)
    twice = invert_cmyk(*invert_cmyk(*original))
    assert cmyk_to_rgb(*twice) == pytest.approx(cmyk_to_rgb(*original), abs=EPS)


def test_invert_cmyk_stays_in_range() -> None:
    assert all(-EPS <= v <= 1.0 + EPS for v in invert_cmyk(0.2, 0.4, 0.6, 0.1))
