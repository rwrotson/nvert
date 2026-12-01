from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Final

from nvert.services.pdf.colors import ColorValue, clamp
from nvert.services.pdf.errors import InspectionError, RejectionCode
from nvert.services.pdf.native import color_request, convert_profile_colors
from nvert.services.pdf.spaces import CMYK_FORMULA, CieSpec, Components
from nvert.services.pdf.types import InspectionPolicy, ObjectRef

# A written CIE-based color reproduces its screen target within a quarter of an 8-bit step, so
# an 8-bit target still quantizes exactly. Little CMS clips colors outside the gamut, so the round
# trip, not the range of the inverse result, decides whether a target is representable.
SCREEN_TOLERANCE: Final[Decimal] = Decimal("0.001")
_PLACES: Final[Decimal] = Decimal("0.000001")
# Colorant rounding can put a color for an in-gamut screen color slightly outside its range;
# the written value is clamped and must still pass the round-trip check. Relative to the range.
_GAMUT_SLACK: Final[Decimal] = Decimal("0.001")
_ONE: Final[Decimal] = Decimal(1)


@dataclass(frozen=True, slots=True)
class ColorProfile:
    """An embedded ICC profile that selected colors are converted through."""

    stream: ObjectRef
    channels: int
    sha256: str


@dataclass(frozen=True, slots=True)
class ProfileRejection:
    """Explain why colors of one CIE-based space cannot be converted."""

    code: RejectionCode
    message: str


def _decimal(value: float) -> Decimal:
    return Decimal(repr(value))


@dataclass(slots=True)
class ScreenTable:
    """Convert colors of CIE-based spaces to equivalent screen colors and back."""

    policy: InspectionPolicy
    rejections: dict[CieSpec, ProfileRejection] = field(default_factory=dict)
    # Decoded profile data of ICC specs.
    _data: dict[CieSpec, bytes] = field(default_factory=dict)
    _screen: dict[tuple[CieSpec, Components], ColorValue] = field(default_factory=dict)
    _encoded: dict[tuple[CieSpec, ColorValue], Components] = field(default_factory=dict)

    def load(
        self, colors: Mapping[CieSpec, Iterable[Components]], data: Mapping[CieSpec, bytes]
    ) -> None:
        """Convert every listed color of each space in one worker call."""
        self._data.update(data)
        conversions: dict[CieSpec, list[Components]] = {}
        for spec, values in colors.items():
            if any(len(value) != spec.channels for value in values):
                raise InspectionError(
                    RejectionCode.PARSER_DISAGREEMENT, "color component count differs"
                )
            clamped = {spec.clamp(value) for value in values}
            pending = sorted(value for value in clamped if (spec, value) not in self._screen)
            if pending:
                conversions[spec] = pending
        for spec, inputs, values in self._convert(conversions, to_screen=True):
            for value, screen in zip(inputs, values, strict=True):
                self._screen[(spec, value)] = ColorValue(
                    spec.screen_family, tuple(clamp(item) for item in screen)
                )

    def _convert(
        self, requests: Mapping[CieSpec, list[Components]], *, to_screen: bool
    ) -> list[tuple[CieSpec, list[Components], list[Components]]]:
        """Convert colors; a failed forward conversion rejects its space.

        A failed inverse conversion, such as a profile without a BToA table, only leaves its
        targets unencoded.
        """
        specs = [
            spec for spec, values in requests.items() if spec not in self.rejections and values
        ]
        converted: list[tuple[CieSpec, list[Components], list[Components]]] = []
        if CMYK_FORMULA in specs:
            specs.remove(CMYK_FORMULA)
            convert = formula_screen if to_screen else formula_cmyk
            inputs = requests[CMYK_FORMULA]
            converted.append((CMYK_FORMULA, inputs, [convert(value) for value in inputs]))
        results = convert_profile_colors(
            [
                color_request(
                    self._data.get(spec, b""),
                    spec.kind,
                    spec.channels,
                    spec.parameters,
                    to_screen=to_screen,
                    values=[tuple(float(item) for item in value) for value in requests[spec]],
                )
                for spec in specs
            ],
            self.policy,
        )
        for spec, result in zip(specs, results, strict=True):
            if result.rejection:
                code, _, message = result.rejection.partition(":")
                if to_screen:
                    self.rejections[spec] = ProfileRejection(RejectionCode(code), message.strip())
                continue
            values = [tuple(_decimal(item) for item in value) for value in result.values]
            converted.append((spec, requests[spec], values))
        return converted

    def screen(self, spec: CieSpec, components: Components) -> ColorValue | None:
        """Return the equivalent screen color of a loaded color, or None if its space failed."""
        if spec in self.rejections:
            return None
        return self._screen[(spec, spec.clamp(components))]

    def prepare(
        self,
        targets: Mapping[CieSpec, Iterable[ColorValue]],
        data: Mapping[CieSpec, bytes] | None = None,
    ) -> None:
        """Encode screen targets in their spaces and check each written encoding."""
        self._data.update(data or {})
        pending: dict[CieSpec, list[Components]] = {}
        for spec, values in targets.items():
            new = {
                value.components
                for value in values
                if value.family == spec.screen_family and (spec, value) not in self._encoded
            }
            if new:
                pending[spec] = sorted(new)
        self._check(self._inverse(pending))

    def _inverse(
        self, pending: Mapping[CieSpec, list[Components]]
    ) -> dict[CieSpec, list[tuple[Components, Components]]]:
        """Pair each target with source components rounded for writing, when in range."""
        pairs: dict[CieSpec, list[tuple[Components, Components]]] = defaultdict(list)
        for spec, targets, values in self._convert(pending, to_screen=False):
            for target, encoded in zip(targets, values, strict=True):
                written = _written(spec, encoded)
                if written is not None:
                    pairs[spec].append((target, written))
        return pairs

    def _check(self, pairs: Mapping[CieSpec, list[tuple[Components, Components]]]) -> None:
        """Accept a written encoding only when its screen color reproduces the target."""
        requests = {spec: [written for _, written in items] for spec, items in pairs.items()}
        for spec, _, values in self._convert(requests, to_screen=True):
            for (target, written), screen in zip(pairs[spec], values, strict=True):
                if all(
                    abs(actual - expected) <= SCREEN_TOLERANCE
                    for actual, expected in zip(screen, target, strict=True)
                ):
                    self._encoded[(spec, ColorValue(spec.screen_family, target))] = written

    def encode(self, spec: CieSpec, target: ColorValue) -> Components | None:
        """Return source components whose screen color is the target, or None."""
        return self._encoded.get((spec, target))


def formula_screen(cmyk: Components) -> Components:
    """Return the RGB color of DeviceCMYK under the ISO 32000 conversion formula."""
    cyan, magenta, yellow, black = cmyk
    return tuple(_ONE - min(_ONE, value + black) for value in (cyan, magenta, yellow))


def formula_cmyk(rgb: Components) -> Components:
    """Return DeviceCMYK that shows an RGB color under the formula, with full gray removal."""
    brightest = max(rgb)
    return (*(brightest - value for value in rgb), _ONE - brightest)


def _written(spec: CieSpec, encoded: Components) -> Components | None:
    """Round in-range source components to the places written into content."""
    values = list(encoded)
    bounds = spec.bounds()
    if any(
        value < low - _GAMUT_SLACK * (high - low) or value > high + _GAMUT_SLACK * (high - low)
        for value, (low, high) in zip(values, bounds, strict=True)
    ):
        return None
    clamped = spec.clamp(tuple(values))
    return tuple(item.quantize(_PLACES, ROUND_HALF_EVEN).normalize() for item in clamped)


def profile_of(spec: CieSpec) -> ColorProfile | None:
    """Return the embedded ICC profile of an ICC spec."""
    if spec.stream is None:
        return None
    return ColorProfile(spec.stream, spec.channels, spec.sha256)
