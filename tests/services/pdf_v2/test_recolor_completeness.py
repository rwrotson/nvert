import zlib
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest
from pypdf import PdfReader
from pypdf.generic import DictionaryObject

from nvert.services.pdf_v2 import (
    Invert,
    PaintSelector,
    RejectionCode,
    Replace,
    TransformPlan,
    TransformPolicy,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf_v2.annotations import _rich_text_field
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.inline_syntax import has_end_word, inline_clear_codes
from nvert.services.pdf_v2.lzw import INLINE_MAX_CLEAR_CODES
from nvert.services.pdf_v2.verify_annotations import _rich_text_field as _verifier_rich_text_field
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]

_RECOLOR = TransformPolicy(images="recolor")


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )


def _image_page(*, alternates: bool = False, image_mask: bool | None = None) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(b"x")
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = image.Height = 1
    if image_mask:
        image.BitsPerComponent = 1
        image.ImageMask = True
    else:
        image.BitsPerComponent = 8
        image.ColorSpace = pikepdf.Name.DeviceGray
        if image_mask is not None:
            image.ImageMask = False
    if alternates:
        alternate = pdf.make_stream(b"y")
        alternate.Type = pikepdf.Name.XObject
        alternate.Subtype = pikepdf.Name.Image
        alternate.Width = alternate.Height = 1
        alternate.BitsPerComponent = 8
        alternate.ColorSpace = pikepdf.Name.DeviceGray
        image.Alternates = pikepdf.Array([pikepdf.Dictionary(Image=alternate)])
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"0.2 g 0 0 10 10 re f /Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    return output.getvalue()


def test_verifier_rejects_a_plan_that_omits_an_image_revision() -> None:
    source = _image_page()
    plan = plan_bytes(source, Invert(canvas="preserve"), _RECOLOR)
    assert not plan.rejected, plan.blockers
    assert plan.object_revisions
    omitted = replace(plan, object_revisions=())

    with pytest.raises(VerificationError, match="page image was not recolored"):
        verify_transform(source, _candidate(source, omitted), omitted)


def test_verifier_accepts_an_image_the_operation_leaves_unchanged() -> None:
    source = _image_page()
    plan = plan_bytes(source, Replace((51, 51, 51), (255, 0, 0)), _RECOLOR)
    assert not plan.rejected, plan.blockers
    assert not plan.object_revisions

    verify_transform(source, _candidate(source, plan), plan)


def test_image_with_alternates_blocks_recolor() -> None:
    plan = plan_bytes(_image_page(alternates=True), Invert(canvas="preserve"), _RECOLOR)

    assert any(
        blocker.code == RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM and "alternate" in blocker.message
        for blocker in plan.blockers
    )


def test_verifier_rejects_a_plan_that_omits_an_unrevised_inline_stream(
    content_pdf: Build,
) -> None:
    source = content_pdf(b"0.2 g 0 0 10 10 re f", b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), _RECOLOR)
    assert not plan.rejected, plan.blockers
    assert len(plan.revisions) == len(("paint", "inline image"))
    omitted = replace(plan, revisions=plan.revisions[:1])

    with pytest.raises(VerificationError, match="inline image pixels differ"):
        verify_transform(source, _candidate(source, omitted), omitted)


def test_recolor_that_would_create_an_ei_word_is_blocked(content_pdf: Build) -> None:
    samples = bytes(255 - value for value in b" EI ")
    assert not has_end_word(samples)
    source = content_pdf(b"BI /W 4 /H 1 /CS /G /BPC 8 ID " + samples + b" EI")

    plan = plan_bytes(source, Invert(canvas="preserve"), _RECOLOR)

    assert any("EI word" in blocker.message for blocker in plan.blockers)


def test_unchanged_inline_samples_keep_their_encoding(content_pdf: Build) -> None:
    encoded = zlib.compress(b"x", level=0)
    assert encoded != zlib.compress(b"x")
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl ID " + encoded + b" EI")

    plan = plan_bytes(source, Replace((51, 51, 51), (255, 0, 0)), _RECOLOR)

    assert not plan.rejected, plan.blockers
    assert plan.unchanged


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"EI x", True),
        (b"x EI", True),
        (b"x\nEI/", True),
        (b"xEI ", False),
        (b"x EIx", False),
        (b"x E I", False),
    ],
)
def test_end_word_detection(data: bytes, *, expected: bool) -> None:
    assert has_end_word(data) is expected


def test_inline_clear_code_limit_never_exceeds_the_native_scanner() -> None:
    assert inline_clear_codes(INLINE_MAX_CLEAR_CODES * 2) == INLINE_MAX_CLEAR_CODES
    assert inline_clear_codes(3) == 3


def _rich_widget(content_pdf: Build, alteration: str, content: bytes = b"") -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(content)))
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 50, 20]),
            FT=pikepdf.Name.Tx,
            T="Name",
            V="Ada",
            DA=pikepdf.String("/Helv 12 Tf 0.2 g"),
        )
    )
    if alteration == "flag":
        widget.Ff = 1 << 25
    elif alteration == "value":
        widget.RV = pikepdf.String("<body>Ada</body>")
    else:
        widget.DS = pikepdf.String("color:#333333")
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]))
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize(
    ("alteration", "entries", "style"),
    [
        ("flag", ["/DA"], None),
        ("value", ["/DS", "/DA"], "color:#FFFFFF"),
        ("style", ["/DS", "/DA"], "color:#CCCCCC"),
    ],
)
def test_rich_text_widget_recolors_with_its_default_appearance(
    content_pdf: Build, alteration: str, entries: list[str], style: str | None
) -> None:
    source = _rich_widget(content_pdf, alteration)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == entries
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        assert (str(widget.DS) if "/DS" in widget else None) == style


def test_inherited_rich_text_blocks_widget_default_appearance(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(_rich_widget(content_pdf, "flag")))
    widget = pdf.pages[0].Annots[0]
    parent = pdf.make_indirect(
        pikepdf.Dictionary(FT=pikepdf.Name.Tx, T="Root", DS=pikepdf.String("color:#333333"))
    )
    parent.Kids = pikepdf.Array([widget])
    widget.Parent = parent
    del widget["/FT"]
    del widget["/T"]
    del widget["/Ff"]
    pdf.Root.AcroForm.Fields = pikepdf.Array([parent])
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))

    assert [blocker.message for blocker in plan.blockers] == [
        "widget text uses inherited rich text"
    ]


def test_image_with_explicit_false_image_mask_recolors() -> None:
    source = _image_page(image_mask=False)
    plan = plan_bytes(source, Invert(canvas="preserve"), _RECOLOR)
    assert not plan.rejected, plan.blockers
    assert plan.object_revisions

    verify_transform(source, _candidate(source, plan), plan)


def test_stencil_mask_keeps_its_samples_under_recolor() -> None:
    source = _image_page(image_mask=True)
    plan = plan_bytes(source, Invert(canvas="preserve"), _RECOLOR)
    assert not plan.rejected, plan.blockers
    assert not plan.object_revisions

    verify_transform(source, _candidate(source, plan), plan)


def test_verifier_rejects_rich_text_default_appearance(content_pdf: Build) -> None:
    source = _rich_widget(content_pdf, "flag", b"0.2 g 0 0 10 10 re f")
    paths_only = TransformPolicy(selector=PaintSelector(text=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), paths_only)
    assert not plan.rejected, plan.blockers
    forced = replace(plan, selector=PaintSelector())

    with pytest.raises(VerificationError, match="annotation color"):
        verify_transform(source, _candidate(source, forced), forced)


def _field_chain(parent: str) -> DictionaryObject:
    pdf = pikepdf.new()
    widget = pdf.make_indirect(pikepdf.Dictionary(FT=pikepdf.Name.Tx))
    widget.Parent = widget if parent == "cycle" else pdf.make_indirect(pikepdf.Array([1]))
    pdf.Root.Field = widget
    output = BytesIO()
    pdf.save(output)
    root = PdfReader(BytesIO(output.getvalue())).trailer["/Root"]
    assert isinstance(root, DictionaryObject)
    node = root["/Field"]
    assert isinstance(node, DictionaryObject)
    return node


@pytest.mark.parametrize("helper", [_rich_text_field, _verifier_rich_text_field])
@pytest.mark.parametrize(("parent", "expected"), [("array", False), ("cycle", True)])
def test_rich_text_lookup_stops_at_invalid_or_unbounded_parents(
    helper: Callable[[DictionaryObject], bool], parent: str, *, expected: bool
) -> None:
    assert helper(_field_chain(parent)) is expected
