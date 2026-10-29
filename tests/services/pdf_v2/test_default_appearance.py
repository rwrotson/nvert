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
    assert parsed.font_name == b"/Helv"
    assert parsed.color_first
    assert parsed.render(parsed.color) == b"0.2 g /Helv 12 Tf"


def test_a_font_without_a_fill_shows_black_and_gains_one() -> None:
    parsed = parse_default_appearance(TextStringObject(" /Helv 12 Tf "))
    assert parsed.color == ColorValue("DeviceGray", (Decimal(0),))
    assert not parsed.color_first
    assert parsed.render(ColorValue("DeviceGray", (Decimal(1),))) == b"/Helv 12 Tf 1 g"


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
        (TextStringObject("/Helv 12 Tf 0.2"), "one font"),
        (TextStringObject("/Helv Tf 12 0.2 g"), "unsupported instructions"),
        (TextStringObject("Helv 12 Tf 0.2 g"), "font name"),
        (TextStringObject("/Helv -1 Tf 0.2 g"), "invalid operands"),
        (TextStringObject("/Helv bad Tf 0.2 g"), "invalid operands"),
        (TextStringObject("/Helv 12 Tf bad g"), "invalid operands"),
        (TextStringObject("/Helv 12 Tf 0.2 0.4 0.6 g"), "color operator"),
    ],
)
def test_default_appearance_rejects_invalid_program(raw: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_default_appearance(raw)


@pytest.mark.parametrize(
    "appearance",
    [
        "/Helv 12 Tf 0.2 0.4 0.6 k",
        "/Helv 12 Tf 0.2 g 0.4 g",
        "/Helv 12 Tf 2 g",
        "/Helv 12 Tf 0.2 G",
    ],
)
def test_unsupported_default_appearance_is_blocked(content_pdf: Build, appearance: str) -> None:
    source = _free_text(content_pdf, appearance)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


def test_free_text_with_rich_text_is_blocked(content_pdf: Build) -> None:
    source = _free_text(content_pdf, "/Helv 12 Tf 0.2 g", rich=True)
    plan = plan_bytes(source, Invert(canvas="preserve"))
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
    with pytest.raises(VerificationError, match="font or instruction order"):
        verify_transform(source, candidate, wrong)


def test_default_appearances_of_encrypted_documents_are_not_rewritten(content_pdf: Build) -> None:
    with pikepdf.open(BytesIO(_free_text(content_pdf, "/Helv 12 Tf 0.2 g"))) as pdf:
        output = BytesIO()
        pdf.save(output, encryption=pikepdf.Encryption(owner="owner", user="", R=6))

    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))

    assert [(item.code, item.message) for item in plan.blockers] == [
        (
            RejectionCode.UNSUPPORTED_ANNOTATION_COLOR,
            "default appearance strings of an encrypted document are not rewritten",
        )
    ]
