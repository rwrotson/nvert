import pytest

from nvert.services.pdf_v2.appearance_syntax import parse_appearance


def test_appearance_parser_keeps_independent_paint_geometry() -> None:
    program = parse_appearance(b"q 0.2 g 0 0 1 1 re f 0.3 0.4 0.5 RG 0 0 m 1 1 l S Q")

    assert len(program.paints) == 2
    assert program.paints[0].geometry == (b"0", b"0", b"1", b"1", b"re")
    assert program.paints[1].geometry == (b"0", b"0", b"m", b"1", b"1", b"l")
    assert program.render((program.paints[0].color.inverted(), program.paints[1].color)) == (
        b"q 0.8 g 0 0 1 1 re f 0.3 0.4 0.5 RG 0 0 m 1 1 l S Q"
    )


def test_appearance_parser_accepts_sixteen_paints() -> None:
    paint = b"0.2 g 0 0 1 1 re f"
    program = parse_appearance(b" ".join([paint] * 16))

    assert len(program.paints) == 16
    assert program.render(tuple(item.color for item in program.paints)) == b" ".join([paint] * 16)


@pytest.mark.parametrize(
    "content",
    [
        b"0.2 g 0 0 1 1 re 0.2 0.2 0.6 0.6 re f*",
        b"0.2 G 0 0 m 0 1 1 1 1 0 c 1 -1 0 -1 0 0 c h S",
        b"0.2 G 0 0 m 1 0 l 1 1 l s",
        b"0.2 g 0 0 m 1 0 l 1 1 l h f",
    ],
)
def test_appearance_parser_accepts_closed_paths_and_curves(content: bytes) -> None:
    program = parse_appearance(content)

    rendered = program.render(tuple(paint.color.inverted() for paint in program.paints))
    assert rendered.endswith(program.paints[0].geometry[-1] + b" " + program.paints[0].paint)
    operator = b"G" if program.paints[0].paint in (b"S", b"s") else b"g"
    assert b"0.8 " + operator in rendered


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"q Q",
        b"0.2 g 0 0 1 1 re f ",
        b"0.2  g 0 0 1 1 re f",
        b"0.2 g 0 0 1 1 re f 0.3 G 0 0 1 1 re",
        b"0.2 g 0 0 1 1 re f q 0.3 G 0 0 1 1 re S Q",
        b"0.2 g 0 0 1 1 re f 0.3 G 0 0 1 1 re S q",
        b"0.2 g 0 0 1 1 re f S",
        b"0.2 g 0 0 1 1 re S",
        b"0.2 G 0 0 m 1 1 l f",
        b"0.2 g 0 0 1 1 l S",
        b"0.2 G 0 0 m 1 1 re S",
        b"0.2 g 0 0 m 1 1 l f",
        b"0.2 G 0 0 m 1 1 c S",
        b"0.2 G 0 0 m h S",
        b"0.2 g 0 0 1 1 re 2 2 3 3 re h f*",
        b"0.2 G 0 0 m 1 1 l h h S",
        b"0.2 g 0 0 1 1 re B",
        b"0.2 G 0 0 m" + b" 1 1 l" * 17 + b" S",
        b"0.2 G a 0 1 1 re S",
        b"nan G 0 0 1 1 re S",
        b"1.2 G 0 0 1 1 re S",
        b"0.2 G 0 0 1 1 re S 0.4 rg 0 0 1 1 re f",
        b" ".join([b"0.2 g 0 0 1 1 re f"] * 17),
    ],
)
def test_appearance_parser_rejects_ambiguous_paints(content: bytes) -> None:
    with pytest.raises(ValueError, match="appearance"):
        parse_appearance(content)


def test_appearance_parser_rejects_missing_render_color() -> None:
    program = parse_appearance(b"0.2 g 0 0 1 1 re f")

    with pytest.raises(ValueError, match="color count"):
        program.render(())
