from collections.abc import Sequence

import pikepdf
import pytest

from nvert.services.color import cmyk_to_rgb
from nvert.services.pdf.content import Instruction, patch_content_stream

type Operand = float | str


def _operand(value: Operand) -> pikepdf.Object:
    return pikepdf.Name(value) if isinstance(value, str) else pikepdf.Real(round(value, 5))


def _instr(operands: Sequence[Operand], op: str) -> pikepdf.ContentStreamInstruction:
    return pikepdf.ContentStreamInstruction([_operand(v) for v in operands], pikepdf.Operator(op))


def _operands(instruction: Instruction) -> list[pikepdf.Object]:
    assert isinstance(instruction, pikepdf.ContentStreamInstruction)
    return list(instruction.operands)


def _floats(instruction: Instruction) -> list[float]:
    return [float(o) for o in _operands(instruction)]


@pytest.mark.parametrize(
    ("op", "values", "expected"),
    [
        ("g", [0.2], [0.8]),
        ("G", [0.0], [1.0]),
        ("rg", [0.2, 0.5, 0.8], [0.8, 0.5, 0.2]),
        ("RG", [1.0, 0.0, 0.0], [0.0, 1.0, 1.0]),
    ],
)
def test_device_operators_are_inverted(op: str, values: list[float], expected: list[float]) -> None:
    [result] = patch_content_stream([_instr(values, op)])
    assert str(result.operator) == op
    assert _floats(result) == pytest.approx(expected, abs=1e-5)


@pytest.mark.parametrize("op", ["k", "K"])
def test_cmyk_black_becomes_white(op: str) -> None:
    [result] = patch_content_stream([_instr([0.0, 0.0, 0.0, 1.0], op)])
    c, m, y, k = _floats(result)
    assert cmyk_to_rgb(c, m, y, k) == pytest.approx((1.0, 1.0, 1.0), abs=1e-4)


def test_device_operator_with_too_few_operands_is_unchanged() -> None:
    [result] = patch_content_stream([_instr([0.2, 0.4], "rg")])
    assert _floats(result) == pytest.approx([0.2, 0.4])


def test_non_color_operator_passes_through() -> None:
    [result] = patch_content_stream([_instr([], "BT")])
    assert str(result.operator) == "BT"


def test_inline_image_passes_through() -> None:
    pdf = pikepdf.new()
    stream = pikepdf.Stream(pdf, b"BI /W 1 /H 1 /CS /G /BPC 8 ID \x80 EI")
    [inline_image] = pikepdf.parse_content_stream(stream)
    [result] = patch_content_stream([inline_image])
    assert result is inline_image


def test_double_inversion_is_identity() -> None:
    twice = patch_content_stream(patch_content_stream([_instr([0.3, 0.6, 0.9], "rg")]))
    assert _floats(twice[0]) == pytest.approx([0.3, 0.6, 0.9], abs=1e-4)


def test_fill_color_space_defaults_to_gray() -> None:
    [result] = patch_content_stream([_instr([0.3], "sc")])
    assert _floats(result) == pytest.approx([0.7], abs=1e-5)


def test_cs_sets_fill_color_space() -> None:
    result = patch_content_stream([_instr(["/DeviceRGB"], "cs"), _instr([0.8, 0.2, 0.5], "sc")])
    assert _floats(result[1]) == pytest.approx([0.2, 0.8, 0.5], abs=1e-5)


def test_stroke_color_space_is_tracked_separately() -> None:
    result = patch_content_stream(
        [
            _instr(["/DeviceRGB"], "cs"),
            _instr(["/DeviceCMYK"], "CS"),
            _instr([0.3], "SC"),
            _instr([0.0, 0.0, 0.0, 1.0], "SCN"),
        ]
    )
    # SC with one value does not match the four-component stroke space.
    assert _floats(result[2]) == pytest.approx([0.3])
    c, m, y, k = _floats(result[3])
    assert cmyk_to_rgb(c, m, y, k) == pytest.approx((1.0, 1.0, 1.0), abs=1e-4)


def test_cs_without_operands_keeps_state() -> None:
    result = patch_content_stream([_instr([], "cs"), _instr([0.25], "sc")])
    assert _floats(result[1]) == pytest.approx([0.75], abs=1e-5)


def test_unsupported_color_space_is_unchanged() -> None:
    result = patch_content_stream([_instr(["/Separation"], "cs"), _instr([0.5], "sc")])
    assert _floats(result[1]) == pytest.approx([0.5])


def test_scn_keeps_trailing_pattern_name() -> None:
    result = patch_content_stream(
        [_instr(["/DeviceRGB"], "cs"), _instr([0.4, 0.6, 0.8, "/P1"], "scn")]
    )
    operands = _operands(result[1])
    assert str(operands[-1]) == "/P1"
    assert [float(o) for o in operands[:3]] == pytest.approx([0.6, 0.4, 0.2], abs=1e-5)


def test_pattern_without_components_is_unchanged() -> None:
    result = patch_content_stream([_instr(["/Pattern"], "cs"), _instr(["/P1"], "scn")])
    assert [str(o) for o in _operands(result[1])] == ["/P1"]
