import pytest

from nvert.services.pdf_v2.appearances import parse_appearance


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
