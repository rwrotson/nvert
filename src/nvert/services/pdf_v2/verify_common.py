from dataclasses import dataclass
from decimal import Decimal

from pypdf.generic import BooleanObject, StreamObject

from nvert.services.pdf_v2.entries import resolved_get
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.operations import Invert, PaintOperation, SetColor
from nvert.services.pdf_v2.spaces import Space, SpaceError
from nvert.services.pdf_v2.types import ObjectRef


def fail(message: str) -> VerificationError:
    """Build a paint-contract verification failure."""
    return VerificationError(message, check="paint_contract")


@dataclass(frozen=True, slots=True)
class PaintColor:
    """Represent a paint color as the verifier models it."""

    family: str
    components: tuple[Decimal, ...]
    # The resolved color space; None only for the showing text's color inside a glyph.
    space: Space | SpaceError | None = None
    # The tiling pattern that scn or SCN selected in a Pattern space.
    pattern: ObjectRef | None = None


def stencil_mask(xobject: StreamObject) -> bool:
    """Report whether an image XObject is a stencil mask."""
    mask = resolved_get(xobject, "/ImageMask")
    # pypdf's BooleanObject is truthy even when false; compare its value.
    return isinstance(mask, BooleanObject) and mask.value is True


def quantize8(value: Decimal) -> int:
    """Map a component to 8 bits with round-half-up."""
    numerator, denominator = min(max(value, Decimal(0)), Decimal(1)).as_integer_ratio()
    return (510 * numerator + denominator) // (2 * denominator)


def _srgb8(color: PaintColor) -> tuple[int, ...]:
    channels = tuple(quantize8(item) for item in color.components)
    return channels * 3 if color.family == "DeviceGray" else channels


def target_color(color: PaintColor, target: tuple[int, int, int]) -> PaintColor:
    """Express an 8-bit target in the paint's family when that family can hold it."""
    red, green, blue = target
    if color.family == "DeviceGray" and red == green == blue:
        return PaintColor("DeviceGray", (Decimal(red) / 255,))
    return PaintColor("DeviceRGB", tuple(Decimal(item) / 255 for item in (red, green, blue)))


def expected_color(color: PaintColor, operation: PaintOperation) -> PaintColor:
    """Return the color the operation requires for a selected paint."""
    if isinstance(operation, Invert):
        return PaintColor(
            color.family,
            tuple(Decimal(1) - min(max(item, Decimal(0)), Decimal(1)) for item in color.components),
        )
    if isinstance(operation, SetColor):
        return target_color(color, operation.target)
    actual = _srgb8(color)
    if any(abs(a - b) > operation.tolerance for a, b in zip(actual, operation.source, strict=True)):
        return color
    return target_color(color, operation.target)
