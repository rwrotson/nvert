from dataclasses import dataclass, field
from typing import Final, Literal

from nvert.services.pdf.colors import RGB8, ColorValue
from nvert.services.pdf.types import InspectionPolicy

_PATH_KINDS: Final[frozenset[str]] = frozenset({"path_fill", "path_stroke", "path_fill_stroke"})
TEXT_KINDS: Final[frozenset[str]] = frozenset({"text", "type3_text"})


def _check_rgb8(value: RGB8) -> None:
    if len(value) != 3 or any(type(item) is not int or not 0 <= item <= 255 for item in value):  # noqa: PLR2004 - RGB triplet bounds
        raise ValueError("colors must be three 8-bit channels")


type CanvasPolicy = Literal["invert", "preserve"]
type ImagePolicy = Literal["skip", "recolor"]
# How DeviceCMYK colors without a source profile convert: rejected, or by the ISO 32000 formula.
type CmykConversion = Literal["profile", "formula"]


@dataclass(frozen=True, slots=True)
class Invert:
    """Complement every selected paint color in encoded sRGB."""

    # "invert" paints a black canvas under pages without a proven explicit background.
    canvas: CanvasPolicy = "invert"

    def __post_init__(self) -> None:
        if self.canvas not in ("invert", "preserve"):
            raise ValueError("canvas policy must be 'invert' or 'preserve'")

    def apply(self, value: ColorValue) -> ColorValue:
        """Return the transformed color of a selected paint."""
        return value.inverted()


@dataclass(frozen=True, slots=True)
class Replace:
    """Replace selected paints whose 8-bit sRGB color matches the source color."""

    source: RGB8
    target: RGB8
    tolerance: int = 0

    def __post_init__(self) -> None:
        _check_rgb8(self.source)
        _check_rgb8(self.target)
        if type(self.tolerance) is not int or not 0 <= self.tolerance <= 255:  # noqa: PLR2004 - channel bound
            raise ValueError("tolerance must be between 0 and 255")

    def matches(self, value: ColorValue) -> bool:
        """Report whether a color is within the per-channel tolerance of the source."""
        return all(
            abs(actual - expected) <= self.tolerance
            for actual, expected in zip(value.srgb8(), self.source, strict=True)
        )

    def apply(self, value: ColorValue) -> ColorValue:
        """Return the replacement for a matching color, or the color itself."""
        if not self.matches(value):
            return value
        return ColorValue.from_rgb8(self.target, value.family)


@dataclass(frozen=True, slots=True)
class SetColor:
    """Assign one 8-bit sRGB color to every selected paint."""

    target: RGB8

    def __post_init__(self) -> None:
        _check_rgb8(self.target)

    def apply(self, value: ColorValue) -> ColorValue:
        """Return the target color in the paint's own family when it can express it."""
        return ColorValue.from_rgb8(self.target, value.family)


@dataclass(frozen=True, slots=True)
class Background:
    """Recolor a proven explicit page background, or add a canvas fill of this color."""

    color: RGB8

    def __post_init__(self) -> None:
        _check_rgb8(self.color)


type ColorOperation = Invert | Replace | SetColor | Background
# Operations that map each selected paint color on its own.
type PaintOperation = Invert | Replace | SetColor


@dataclass(frozen=True, slots=True)
class PaintSelector:
    """Select paint uses by kind; the default selects every paint."""

    paths: bool = True
    text: bool = True
    stencils: bool = True
    shadings: bool = True

    def selects(self, kind: str) -> bool:
        """Report whether a native paint kind is selected."""
        if kind in _PATH_KINDS:
            return self.paths
        if kind in TEXT_KINDS:
            return self.text
        if kind == "shading":
            return self.shadings
        return self.stencils


@dataclass(frozen=True, slots=True)
class TransformPolicy:
    """Bound a transformation and choose the paint uses it edits."""

    inspection: InspectionPolicy = field(default_factory=InspectionPolicy)
    selector: PaintSelector = field(default_factory=PaintSelector)
    images: ImagePolicy = "skip"
    pages: tuple[int, ...] | None = None
    allow_partial: bool = False
    max_pages_per_worker: int = 32
    # A CMYK ICC profile for DeviceCMYK colors without DefaultCMYK or an output intent.
    cmyk_profile: bytes | None = field(default=None, repr=False)
    cmyk_conversion: CmykConversion = "profile"

    def __post_init__(self) -> None:
        if self.images not in ("skip", "recolor"):
            raise ValueError("image policy must be 'skip' or 'recolor'")
        if self.pages is not None and (
            not self.pages
            or any(type(page) is not int or page < 0 for page in self.pages)
            or tuple(sorted(set(self.pages))) != self.pages
        ):
            raise ValueError("pages must be sorted unique zero-based indexes")
        if type(self.allow_partial) is not bool:
            raise ValueError("partial mode must be a boolean")
        if self.cmyk_profile is not None and type(self.cmyk_profile) is not bytes:
            raise ValueError("CMYK profile must be bytes")
        if self.cmyk_conversion not in ("profile", "formula"):
            raise ValueError("CMYK conversion must be 'profile' or 'formula'")
        if type(self.max_pages_per_worker) is not int or self.max_pages_per_worker <= 0:
            raise ValueError("worker page chunk must be a positive integer")
