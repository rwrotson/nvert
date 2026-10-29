from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from io import BytesIO

import pikepdf
import pytest
from pypdf.generic import (
    BooleanObject,
    ByteStringObject,
    DictionaryObject,
    NameObject,
    TextStringObject,
)

from nvert.services.pdf_v2 import (
    Invert,
    PaintSelector,
    RejectionCode,
    Replace,
    SetColor,
    TransformPolicy,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf_v2.appearance_syntax import (
    empty_default_appearance,
    parse_default_appearance,
    regenerates_appearances,
)
from nvert.services.pdf_v2.colors import ColorValue
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]


def _free_text(
    content_pdf: Build, appearance: str, *, rich: bool = False, ap: bool = False
) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    annotation = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name.FreeText,
        Rect=pikepdf.Array([0, 0, 50, 20]),
        Contents="Note",
        DA=pikepdf.String(appearance),
    )
    if rich:
        annotation.RC = "<body><p>Note</p></body>"
    if ap:
        form = pdf.make_stream(b"")
        form.Type = pikepdf.Name.XObject
        form.Subtype = pikepdf.Name.Form
        form.BBox = pikepdf.Array([0, 0, 50, 20])
        annotation.AP = pikepdf.Dictionary(N=form)
    pdf.pages[0].obj.Annots = pikepdf.Array([pdf.make_indirect(annotation)])
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("/Helv 12 Tf 0.2 g", "/Helv 12 Tf 0.8 g"),
        ("0.2 0.4 0.6 rg /Helv 12 Tf", "0.8 0.6 0.4 rg /Helv 12 Tf"),
    ],
)
def test_free_text_default_appearance_recolors_and_preserves_font(
    content_pdf: Build, before: str, after: str
) -> None:
    source = _free_text(content_pdf, before)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    assert plan.affected_pages == (0,)
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/DA"]

    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        annotation = pdf.pages[0].Annots[0]
        assert str(annotation.DA) == after
        assert str(annotation.Contents) == "Note"


def test_free_text_gray_can_become_rgb(content_pdf: Build) -> None:
    source = _free_text(content_pdf, "/Helv 12 Tf 0.2 g")
    plan = plan_bytes(source, SetColor((255, 0, 128)))
    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert str(pdf.pages[0].Annots[0].DA) == "/Helv 12 Tf 1 0 0.501961 rg"


def test_free_text_default_appearance_follows_text_selector(content_pdf: Build) -> None:
    source = _free_text(content_pdf, "/Helv 12 Tf 0.2 g")
    plan = plan_bytes(
        source,
        Invert(canvas="preserve"),
        TransformPolicy(selector=PaintSelector(text=False)),
    )
    assert plan.unchanged
    verify_transform(source, source, plan)


def test_free_text_default_appearance_without_color_match_is_unchanged(content_pdf: Build) -> None:
    source = _free_text(content_pdf, "/Helv 12 Tf 0.2 g")
    plan = plan_bytes(source, Replace((0, 0, 0), (255, 255, 255)))
    assert plan.unchanged
    verify_transform(source, source, plan)


def test_default_appearance_accepts_pdf_byte_string() -> None:
    parsed = parse_default_appearance(ByteStringObject(b"0.2 g /Helv 12 Tf"))
    assert parsed.fill == ColorValue("DeviceGray", (Decimal("0.2"),))
    assert parsed.explicit_fill
    assert parsed.render(lambda color: color) == b"0.2 g /Helv 12 Tf"


def test_a_font_without_a_fill_shows_black_and_gains_one() -> None:
    parsed = parse_default_appearance(TextStringObject(" /Helv 12 Tf "))
    white = ColorValue("DeviceGray", (Decimal(1),))
    assert parsed.fill == ColorValue("DeviceGray", (Decimal(0),))
    assert not parsed.explicit_fill
    assert parsed.changes(lambda _: white)
    assert parsed.render(lambda _: white) == b"/Helv 12 Tf 1 g"


def test_default_appearance_keeps_other_instructions_and_maps_every_color() -> None:
    parsed = parse_default_appearance(
        TextStringObject("0 G 0 g 0 Tc 100 Tz //Helvetica 12 Tf [0 0 1] r 0.2 0.4 0.6 rg")
    )
    assert parsed.fill == ColorValue("DeviceRGB", (Decimal("0.2"), Decimal("0.4"), Decimal("0.6")))
    rendered = parsed.render(lambda color: color.inverted())
    assert rendered == b"1 G 1 g 0 Tc 100 Tz / /Helvetica 12 Tf [0 0 1] r 0.8 0.6 0.4 rg"


@pytest.mark.parametrize("appearance", ["/Helv 12 Tf bad g", "/Helv 12 Tf 2 g", "[0 0 0] rg"])
def test_invalid_fill_operands_leave_the_initial_black(appearance: str) -> None:
    parsed = parse_default_appearance(TextStringObject(appearance))
    assert not parsed.explicit_fill
    assert parsed.render(lambda color: color.inverted()).endswith(b" 1 g")


def test_empty_defaults_and_false_regeneration_flags_are_recognized() -> None:
    assert empty_default_appearance(TextStringObject(" \n"))
    assert not empty_default_appearance(TextStringObject("/Helv 12 Tf"))
    assert not regenerates_appearances(DictionaryObject())
    flag = NameObject("/NeedAppearances")
    assert not regenerates_appearances(DictionaryObject({flag: BooleanObject(value=False)}))
    assert regenerates_appearances(DictionaryObject({flag: BooleanObject(value=True)}))
    assert regenerates_appearances(DictionaryObject({flag: NameObject("/Yes")}))


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (42, "direct PDF string"),
        (ByteStringObject(b" " * 4097), "supported length"),
        (TextStringObject("/Helv 12 Tf 0.2"), "ends with operands"),
        (TextStringObject("/Helv 12 Tf (x) Tj"), "unsupported token"),
        (TextStringObject("/CS0 cs 1 sc /Helv 12 Tf"), "color operator"),
        (TextStringObject("/Helv 12 Tf 0.2 0.4 0.6 0 k"), "source profile"),
    ],
)
def test_default_appearance_rejects_invalid_program(raw: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_default_appearance(raw)


def test_cmyk_default_appearance_is_blocked(content_pdf: Build) -> None:
    source = _free_text(content_pdf, "/Helv 12 Tf 0.2 0.4 0.6 0 k")
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


@pytest.mark.parametrize(
    "appearance", ["/Helv 12 Tf 0.2 g 0.4 g", "/Helv 12 Tf 2 g", "/Helv 12 Tf 0.2 G", "0 Tf 0 g"]
)
def test_tolerated_default_appearances_recolor(content_pdf: Build, appearance: str) -> None:
    source = _free_text(content_pdf, appearance)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)


def test_free_text_rich_text_gains_an_inverted_default_color(content_pdf: Build) -> None:
    source = _free_text(content_pdf, "/Helv 12 Tf 0.2 g", rich=True)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        annotation = pdf.pages[0].Annots[0]
        assert str(annotation.DS) == "color:#FFFFFF"
        assert str(annotation.RC) == "<body><p>Note</p></body>"


def test_free_text_rich_text_colors_are_recolored(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(_free_text(content_pdf, "/Helv 12 Tf 0.2 g")))
    annotation = pdf.pages[0].Annots[0]
    annotation.RC = (
        '<body style="color:#336699"><p><span style="color:rgb(0,0,0)">N</span></p></body>'
    )
    annotation.DS = "font: Helvetica 12pt; color:#FF0000"
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as updated:
        annotation = updated.pages[0].Annots[0]
        assert str(annotation.DS) == "font: Helvetica 12pt; color:#00FFFF"
        assert "color:#CC9966" in str(annotation.RC)
        assert "color:#FFFFFF" in str(annotation.RC)


@pytest.mark.parametrize(
    ("entry", "value"),
    [
        ("RC", '<body style="background-color:#fff"/>'),
        ("RC", '<body style="color:red"/>'),
        ("RC", "<!DOCTYPE x><body/>"),
        ("RC", "<body>"),
        ("DS", "color:blue"),
    ],
)
def test_unsupported_rich_text_is_blocked(content_pdf: Build, entry: str, value: str) -> None:
    pdf = pikepdf.open(BytesIO(_free_text(content_pdf, "/Helv 12 Tf 0.2 g")))
    pdf.pages[0].Annots[0][f"/{entry}"] = pikepdf.String(value)
    output = BytesIO()
    pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


def test_free_text_defaults_recolor_with_its_appearance(content_pdf: Build) -> None:
    source = _free_text(content_pdf, "/Helv 12 Tf 0.2 g", ap=True)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)


def test_default_appearance_contract_rejects_font_change(content_pdf: Build) -> None:
    source = _free_text(content_pdf, "/Helv 12 Tf 0.2 g")
    plan = plan_bytes(source, Invert(canvas="preserve"))
    wrong = replace(
        plan,
        object_revisions=(
            replace(
                plan.object_revisions[0], entries=(("/DA", b"<2f463220313220546620302e382067>"),)
            ),
        ),
    )
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )
    with pytest.raises(VerificationError, match="changed its instructions"):
        verify_transform(source, candidate, wrong)


def test_default_appearances_of_encrypted_documents_are_encrypted(content_pdf: Build) -> None:
    with pikepdf.open(BytesIO(_free_text(content_pdf, "/Helv 12 Tf 0.2 g"))) as pdf:
        output = BytesIO()
        pdf.save(output, encryption=pikepdf.Encryption(owner="owner", user="", R=6))
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    assert b"/Helv 12 Tf 0.8 g" not in candidate[len(source) :]
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert str(pdf.pages[0].Annots[0].DA) == "/Helv 12 Tf 0.8 g"
