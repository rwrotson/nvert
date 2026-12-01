from collections.abc import Callable
from dataclasses import dataclass, field
from typing import override

import pytest

from nvert.services.pdf import Invert, TransformPolicy, plan_bytes
from nvert.services.pdf import decode as decode_module
from nvert.services.pdf import images as planner_images
from nvert.services.pdf.colors import ColorFamily, ColorValue, channel, quantize
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.images import recolor_samples

type Build = Callable[..., bytes]

_RECOLOR = TransformPolicy(images="recolor")


@dataclass(frozen=True)
class _CountingInvert(Invert):
    calls: list[ColorValue] = field(default_factory=list)

    @override
    def apply(self, value: ColorValue) -> ColorValue:
        self.calls.append(value)
        return super().apply(value)


def _per_pixel(data: bytes, family: ColorFamily) -> bytes:
    channels = 1 if family == "DeviceGray" else 3
    output = bytearray()
    for offset in range(0, len(data), channels):
        color = ColorValue(
            family, tuple(channel(item) for item in data[offset : offset + channels])
        )
        output.extend(quantize(item) for item in color.inverted().components)
    return bytes(output)


@pytest.mark.parametrize(
    ("family", "data"),
    [
        ("DeviceGray", bytes((0, 7, 255, 7, 0)) * 50),
        ("DeviceRGB", bytes((1, 2, 3, 200, 100, 0, 1, 2, 3)) * 50),
    ],
)
def test_sample_recolor_applies_the_operation_once_per_distinct_color(
    family: ColorFamily, data: bytes
) -> None:
    operation = _CountingInvert(canvas="preserve")

    assert recolor_samples(data, family, operation) == _per_pixel(data, family)
    assert len(operation.calls) == len({*operation.calls})
    assert len(operation.calls) == (3 if family == "DeviceGray" else 2)


def test_plan_opens_one_independent_decoder(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[IndependentContentDecoder] = []
    original: Callable[..., None] = IndependentContentDecoder.__init__

    def counting(self: IndependentContentDecoder, *args: object, **kwargs: object) -> None:
        opened.append(self)
        original(self, *args, **kwargs)

    monkeypatch.setattr(decode_module.IndependentContentDecoder, "__init__", counting)
    source = content_pdf(b"0.2 g 0 0 1 1 re f BI /W 1 /H 1 /CS /G /BPC 8 ID x EI")

    plan = plan_bytes(source, Invert(canvas="preserve"), _RECOLOR)

    assert not plan.rejected, plan.blockers
    assert len(opened) == 1


def test_mask_roles_are_not_scanned_without_image_xobjects(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*args: object) -> set[object]:
        raise AssertionError("mask roles scanned")

    monkeypatch.setattr(planner_images, "_mask_roles", unexpected)

    plan = plan_bytes(content_pdf(b"0.2 g 0 0 1 1 re f"), Invert(canvas="preserve"), _RECOLOR)

    assert not plan.rejected, plan.blockers
