import logging
from collections.abc import Sequence

import pikepdf

from nvert.services.color import invert_cmyk, invert_gray, invert_rgb

logger = logging.getLogger(__name__)

type Instruction = pikepdf.ContentStreamInstruction | pikepdf.ContentStreamInlineImage

# Device color operators and the number of numeric operands they consume.
_DEVICE_OPS: dict[str, int] = {"g": 1, "G": 1, "rg": 3, "RG": 3, "k": 4, "K": 4}

# Component counts of color spaces whose sc/SC/scn/SCN values can be inverted.
_CS_COMPONENTS: dict[str, int] = {
    "DeviceGray": 1,
    "DeviceRGB": 3,
    "DeviceCMYK": 4,
    "CalGray": 1,
    "CalRGB": 3,
    "Lab": 3,
}

_FILL_OPS: frozenset[str] = frozenset({"sc", "scn"})
_VARIABLE_OPS: frozenset[str] = frozenset({"sc", "SC", "scn", "SCN"})
_CS_OPS: frozenset[str] = frozenset({"cs", "CS"})

_GRAY, _RGB = 1, 3


def _num(v: float) -> pikepdf.Object:
    return pikepdf.Real(round(v, 5))


def _is_numeric(obj: pikepdf.Object) -> bool:
    try:
        float(obj)
    except TypeError, ValueError:
        return False
    return True


def _invert_components(values: list[float]) -> list[float]:
    if len(values) == _GRAY:
        return [invert_gray(values[0])]
    if len(values) == _RGB:
        return list(invert_rgb(values[0], values[1], values[2]))
    return list(invert_cmyk(values[0], values[1], values[2], values[3]))


class _ColorState:
    # Both color spaces start at DeviceGray for every content stream, as the PDF spec requires.
    def __init__(self) -> None:
        self.fill = "DeviceGray"
        self.stroke = "DeviceGray"

    def set(self, op: str, operands: list[pikepdf.Object]) -> None:
        if not operands:
            return
        name = str(operands[0]).lstrip("/")
        if op == "cs":
            self.fill = name
        else:
            self.stroke = name

    def active(self, op: str) -> str:
        return self.fill if op in _FILL_OPS else self.stroke


def _patch_device(
    operands: list[pikepdf.Object], operator: pikepdf.Operator
) -> list[pikepdf.Object]:
    n = _DEVICE_OPS[str(operator)]
    if len(operands) < n:
        logger.warning(
            "Operator %s expected %d operands, got %d; leaving unchanged",
            operator,
            n,
            len(operands),
        )
        return operands
    prefix, values = operands[:-n], [float(o) for o in operands[-n:]]
    return [*prefix, *(_num(v) for v in _invert_components(values))]


def _patch_variable(
    operands: list[pikepdf.Object], operator: pikepdf.Operator, cs: str
) -> list[pikepdf.Object]:
    # scn/SCN may end with a pattern name; only the numeric components are colors.
    trail = operands[-1:] if operands and not _is_numeric(operands[-1]) else []
    numbers = operands[: len(operands) - len(trail)]

    n = _CS_COMPONENTS.get(cs)
    if n is None or len(numbers) != n:
        logger.warning("Color space %r not supported in %s; leaving colors unchanged", cs, operator)
        return operands

    inverted = _invert_components([float(o) for o in numbers])
    return [*(_num(v) for v in inverted), *trail]


def _patch_operands(
    operands: list[pikepdf.Object], operator: pikepdf.Operator, state: _ColorState
) -> list[pikepdf.Object]:
    op = str(operator)
    if op in _CS_OPS:
        state.set(op, operands)
    elif op in _DEVICE_OPS:
        return _patch_device(operands, operator)
    elif op in _VARIABLE_OPS:
        return _patch_variable(operands, operator, state.active(op))
    return operands


def patch_content_stream(instructions: Sequence[Instruction]) -> list[Instruction]:
    """Return a copy of *instructions* with every supported color value inverted."""
    state = _ColorState()
    patched: list[Instruction] = []
    for instruction in instructions:
        if isinstance(instruction, pikepdf.ContentStreamInlineImage):
            patched.append(instruction)
            continue
        operands = _patch_operands(list(instruction.operands), instruction.operator, state)
        patched.append(pikepdf.ContentStreamInstruction(operands, instruction.operator))
    return patched
