from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Literal

import pikepdf
import pytest
from pyhanko.pdf_utils import generic

from nvert.services.pdf import (
    Background,
    DocumentInventory,
    Invert,
    PageCanvas,
    Replace,
    TransformPlan,
    TransformPolicy,
    apply_transform,
    inspect_bytes,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf import planner as planner_module
from nvert.services.pdf import writer as writer_module
from nvert.services.pdf.background import canvas_failure, covers
from nvert.services.pdf.errors import RejectionCode, VerificationError, WriterError
from nvert.services.pdf.native import NativeInterpretation, interpret_document
from nvert.services.pdf.types import ObjectRef, PageGeometry, PageGroup, ResourceIsolation
from nvert.services.pdf.verify import _original_streams, _page_changes
from nvert.services.pdf.writer import append_content_batch_revision

type Builder = Callable[[pikepdf.Pdf], pikepdf.Dictionary]

_GRAY: tuple[int, int, int] = (242, 242, 242)
_PRESERVE = Invert(canvas="preserve")
# pypdf's content parser reads numbers of about 45 bytes; seven of these scales reach 1e280.
_HUGE = b"1" + b"0" * 40
_HUGE_CM = _HUGE + b".0 0 0 " + _HUGE + b".0 0 0 cm "


def _pdf(
    *contents: bytes,
    resources: Builder | None = None,
    page: Mapping[str, object] | None = None,
    structure: bool = False,
    encryption: pikepdf.Encryption | None = None,
    pages: int = 1,
) -> bytes:
    pdf = pikepdf.new()
    shared = resources(pdf) if resources is not None else pikepdf.Dictionary()
    for _ in range(pages):
        node = pdf.add_blank_page(page_size=(100, 100)).obj
        node.Resources = shared
        if contents:
            node.Contents = pikepdf.Array([pdf.make_stream(item) for item in contents])
        elif "/Contents" in node:
            del node.Contents
        for key, value in (page or {}).items():
            node[key] = value
    if structure:
        pdf.Root.StructTreeRoot = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot)
        )
        pdf.Root.MarkInfo = pikepdf.Dictionary(Marked=True)
    output = BytesIO()
    pdf.save(output, encryption=encryption or False)
    return output.getvalue()


def _form(content: bytes, **entries: object) -> Builder:
    def build(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(content, Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
        for key, value in {"BBox": pikepdf.Array([0, 0, 100, 100]), **entries}.items():
            form[f"/{key}"] = value
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))

    return build


def _state(**entries: object) -> Builder:
    def build(_: pikepdf.Pdf) -> pikepdf.Dictionary:
        state = pikepdf.Dictionary({f"/{key}": value for key, value in entries.items()})
        return pikepdf.Dictionary(ExtGState=pikepdf.Dictionary(S=state))

    return build


def _blend(mode: object) -> Builder:
    def build(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        # Inversion swaps blend modes only through indirect ExtGState dictionaries.
        state = pdf.make_indirect(pikepdf.Dictionary(BM=mode))
        return pikepdf.Dictionary(ExtGState=pikepdf.Dictionary(S=state))

    return build


def _image(**entries: object) -> Builder:
    def build(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = pdf.make_stream(
            b"\xff",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=1,
            Height=1,
            BitsPerComponent=8,
            ColorSpace=pikepdf.Name.DeviceGray,
            **entries,
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    return build


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source,
        plan.input_sha256,
        plan.revisions,
        isolation=plan.isolation,
        canvases=plan.canvases,
        object_revisions=plan.object_revisions,
    )


def _verified(source: bytes, plan: TransformPlan) -> bytes:
    assert not plan.rejected, plan.blockers
    candidate = source if plan.unchanged else _candidate(source, plan)
    verify_transform(source, candidate, plan)
    return candidate


def _kind(source: bytes) -> str:
    return plan_bytes(source, _PRESERVE).backgrounds[0].kind


def _codes(plan: TransformPlan) -> list[RejectionCode]:
    return [blocker.code for blocker in plan.blockers]


_TRANSFER = pikepdf.Dictionary(
    FunctionType=2,
    Domain=pikepdf.Array([0, 1]),
    C0=pikepdf.Array([0]),
    C1=pikepdf.Array([1]),
    N=2,
)


@pytest.mark.parametrize("operation", [Invert(), Background(_GRAY)])
def test_color_edits_reject_nonidentity_transfer(operation: Invert | Background) -> None:
    source = _pdf(b"/S gs 0.25 g 0 0 100 100 re f", resources=_state(TR2=_TRANSFER))
    plan = plan_bytes(source, operation)
    assert _codes(plan) == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]
    assert plan.blockers[0].page_index == 0


@pytest.mark.parametrize(
    ("content", "entries"),
    [
        (b"/S gs 0.25 g 0 0 100 100 re f", {"TR": _TRANSFER, "TR2": pikepdf.Name.Default}),
        (b"/S gs 0.25 g 0 0 100 100 re f", {"TR": pikepdf.Name.Identity}),
        (b"q /S gs Q 0.25 g 0 0 100 100 re f", {"TR": _TRANSFER}),
    ],
)
def test_color_edits_accept_identity_and_restored_transfer(
    content: bytes, entries: dict[str, object]
) -> None:
    source = _pdf(content, resources=_state(**entries))
    assert _verified(source, plan_bytes(source, Invert())) != source


def test_transfer_function_is_inherited_by_a_form() -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        result = _form(b"0.25 g 0 0 100 100 re f")(pdf)
        result.ExtGState = pikepdf.Dictionary(S=pikepdf.Dictionary(TR=_TRANSFER))
        return result

    source = _pdf(b"/S gs /Fm Do", resources=resources)
    plan = plan_bytes(source, Invert())
    assert _codes(plan) == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]


def test_partial_transform_skips_transfer_function_page() -> None:
    with pikepdf.open(
        BytesIO(_pdf(b"0.25 g 0 0 100 100 re f", resources=_state(TR=_TRANSFER), pages=2))
    ) as pdf:
        pdf.pages[1].Contents = pdf.make_stream(b"/S gs 0.25 g 0 0 100 100 re f")
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(), TransformPolicy(allow_partial=True))
    assert plan.skipped_pages == (1,)
    assert [item.code for item in plan.skipped_blockers] == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]
    assert _verified(source, plan) != source


def test_independent_verifier_rejects_a_transfer_function_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(b"/S gs 0.25 g 0 0 100 100 re f", resources=_state(TR2=_TRANSFER))

    def omit_transfer(
        data: bytes, inventory: DocumentInventory, policy: TransformPolicy
    ) -> NativeInterpretation:
        interpreted = interpret_document(data, inventory, policy)
        return replace(
            interpreted,
            pages=tuple(
                replace(
                    page,
                    paints=tuple(replace(paint, transfer_function=False) for paint in page.paints),
                )
                for page in interpreted.pages
            ),
        )

    monkeypatch.setattr(planner_module, "interpret_document", omit_transfer)
    plan = plan_bytes(source, Invert())
    assert not plan.rejected
    with pytest.raises(VerificationError, match="unsupported transfer function"):
        verify_transform(source, _candidate(source, plan), plan)


def test_transfer_function_on_unselected_foreground_keeps_background_edit() -> None:
    source = _pdf(
        b"0.25 g 0 0 100 100 re f /S gs 0.5 g 0 0 10 10 re f",
        resources=_state(TR=_TRANSFER),
    )
    assert _verified(source, plan_bytes(source, Background(_GRAY))) != source


def test_images_under_transfer_block_recolor_only() -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        result = _image()(pdf)
        result.ExtGState = pikepdf.Dictionary(S=pikepdf.Dictionary(TR=_TRANSFER))
        return result

    source = _pdf(b"/S gs /Im Do BI /W 1 /H 1 /CS /G /BPC 8 ID \x40 EI", resources=resources)
    plan = plan_bytes(source, Invert(), TransformPolicy(images="recolor"))
    assert _codes(plan) == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]
    assert _verified(source, plan_bytes(source, Invert())) != source


def test_shadings_under_transfer_block_selected_edits_once() -> None:
    def resources(_: pikepdf.Pdf) -> pikepdf.Dictionary:
        shade = pikepdf.Dictionary(
            ShadingType=2,
            ColorSpace=pikepdf.Name.DeviceGray,
            Coords=pikepdf.Array([0, 0, 100, 100]),
            Function=pikepdf.Dictionary(FunctionType=2, Domain=pikepdf.Array([0, 1]), N=1),
        )
        return pikepdf.Dictionary(
            ExtGState=pikepdf.Dictionary(S=pikepdf.Dictionary(TR=_TRANSFER)),
            Shading=pikepdf.Dictionary(Gradient=shade),
        )

    source = _pdf(b"/S gs /Gradient sh /Gradient sh 0.25 g 0 0 50 50 re f", resources=resources)
    assert _codes(plan_bytes(source, Invert())) == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]


def _page_contents(candidate: bytes) -> list[bytes]:
    with pikepdf.open(BytesIO(candidate)) as pdf:
        contents = pdf.pages[0].obj.Contents
        streams = list(contents) if isinstance(contents, pikepdf.Array) else [contents]
        return [stream.read_bytes() for stream in streams]


# Classification


@pytest.mark.parametrize(
    "source",
    [
        _pdf(b"1 g 0 0 100 100 re f BT ET"),
        _pdf(b"q 1 0 0 1 -5 -5 cm 1 g 0 0 110 110 re f Q 0 g 1 1 2 2 re f"),
        _pdf(b"0 1 -1 0 100 0 cm 1 g 0 0 100 100 re f"),
        _pdf(
            b"q 0.5 g /Fm Do Q",
            resources=_form(b"0 0 50 50 re f", Matrix=pikepdf.Array([2, 0, 0, 2, 0, 0])),
        ),
        _pdf(b"/S gs 1 g 0 0 100 100 re f", resources=_state(ca=1, CA=Decimal("0.5"))),
        _pdf(b"/Span BMC 1 g 0 0 100 100 re f EMC"),
    ],
    ids=["page", "translated", "rotated", "form", "stroke-alpha", "marked"],
)
def test_opaque_unclipped_first_fills_are_explicit_backgrounds(source: bytes) -> None:
    background = plan_bytes(source, _PRESERVE).backgrounds[0]

    assert background.kind == "explicit"
    assert background.paint == 0
    # The independent verifier proves the same background, so no canvas is allowed.
    assert not plan_bytes(source, Invert()).canvases
    _verified(source, plan_bytes(source, Invert()))


@pytest.mark.parametrize(
    "source",
    [
        _pdf(b"0 0 100 100 re W n 1 g 0 0 100 100 re f"),
        _pdf(b"BT 7 Tr (a) Tj ET 1 g 0 0 100 100 re f"),
        _pdf(b"/S gs 1 g 0 0 100 100 re f", resources=_state(ca=Decimal("0.5"))),
        _pdf(b"/OC /L BDC 1 g 0 0 100 100 re f EMC"),
        _pdf(b"1 g 0 0 m 100 0 l 100 100 l 0 100 l h f"),
        _pdf(b"1 g 0 0 100 100 re 0 0 1 1 re f"),
        _pdf(
            b"/Fm Do", resources=_form(b"1 g 0 0 100 100 re f", BBox=pikepdf.Array([0, 0, 50, 50]))
        ),
        _pdf(
            b"/Fm Do",
            resources=_form(
                b"1 g 0 0 100 100 re f", Group=pikepdf.Dictionary(S=pikepdf.Name.Transparency)
            ),
        ),
        _pdf(b"BT ET 0 0 1 1 re f 1 g 0 0 100 100 re f"),
        _pdf(b"1 g 0 0 100 100 re f 0 0 100 100 re f"),
        _pdf(b"1 g 0 0 100 100 re B"),
        _pdf(b"1 0 0 1 0 0 cm 1 g 0 0 100 100 re 1 cm f"),
    ],
    ids=[
        "clipped",
        "text-clip",
        "fill-alpha",
        "optional",
        "polygon",
        "two-rects",
        "form-bbox",
        "group",
        "after-text",
        "covered-later",
        "fill-stroke",
        "unknown-geometry",
    ],
)
def test_unprovable_covering_fills_are_ambiguous(source: bytes) -> None:
    assert _kind(source) == "ambiguous"
    _verified(source, plan_bytes(source, Invert()))


@pytest.mark.parametrize(
    "source",
    [
        _pdf(b"0 0 1 1 re f 1 g 0 0 50 50 re f"),
        _pdf(b"1 g 0 0 99 100 re f"),
        _pdf(b"1 g 10 10 m 20 20 l S"),
        _pdf(),
    ],
    ids=["small", "narrow", "stroke", "empty"],
)
def test_pages_without_a_covering_fill_show_the_canvas(source: bytes) -> None:
    assert _kind(source) == "implicit"
    _verified(source, plan_bytes(source, Background(_GRAY)))


@pytest.mark.parametrize(
    ("content", "kind"),
    [
        (b"1 g 0 0 50 100 re f 1 g 50 0 50 100 re f", "ambiguous"),
        (b"1 g 0 0 49 100 re f 1 g 50 0 50 100 re f", "implicit"),
        (b"1 g 0 0 50 50 re f 1 g 50 50 50 50 re f", "implicit"),
    ],
    ids=["tiled", "gap", "opposite-corners"],
)
def test_combined_fill_bounds_classify_background(content: bytes, kind: str) -> None:
    source = _pdf(content)

    assert _kind(source) == kind
    plan = plan_bytes(source, Background(_GRAY))
    if kind == "ambiguous":
        assert _codes(plan) == [RejectionCode.AMBIGUOUS_BACKGROUND]
        _verified(source, plan_bytes(source, Invert()))
    else:
        _verified(source, plan)


def test_tiled_opaque_images_hide_the_canvas() -> None:
    source = _pdf(
        b"q 50 0 0 100 0 0 cm /Im Do Q q 50 0 0 100 50 0 cm /Im Do Q",
        resources=_image(),
    )

    plan = plan_bytes(source, Invert())
    assert plan.backgrounds[0].kind == "ambiguous"
    assert plan.backgrounds[0].opaque_image
    assert _codes(plan_bytes(source, Background(_GRAY))) == [RejectionCode.AMBIGUOUS_BACKGROUND]
    _verified(source, plan)


@pytest.mark.parametrize(
    ("content", "hidden"),
    [
        (b"q 60 60 -60 60 50 -10 cm /Im Do Q", False),
        (b"0 0 50 100 re W n q 100 0 0 100 0 0 cm /Im Do Q", False),
        (b"q 120 120 -120 120 50 -70 cm /Im Do Q", True),
    ],
    ids=["rotated-bounds-only", "clipped", "rotated-covering"],
)
def test_only_proven_opaque_images_report_hidden_canvas(content: bytes, hidden: bool) -> None:
    source = _pdf(content, resources=_image())

    plan = plan_bytes(source, Invert())
    assert plan.backgrounds[0].kind == "ambiguous"
    assert plan.backgrounds[0].opaque_image is hidden
    _verified(source, plan)


def _font_resources(_: pikepdf.Pdf) -> pikepdf.Dictionary:
    font = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1)
    font.BaseFont = pikepdf.Name.Helvetica
    return pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))


@pytest.mark.parametrize(("size", "kind"), [(12, "implicit"), (100, "ambiguous")])
def test_text_height_controls_background_coverage(size: int, kind: str) -> None:
    source = _pdf(
        b"BT /F1 " + str(size).encode() + b" Tf 1 0 0 1 0 0 Tm (A) Tj ET",
        resources=_font_resources,
    )

    assert _kind(source) == kind
    _verified(source, plan_bytes(source, Invert()))


def test_text_without_proven_font_bounds_is_ambiguous() -> None:
    def resources(_: pikepdf.Pdf) -> pikepdf.Dictionary:
        font = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1)
        font.BaseFont = pikepdf.Name.Custom
        return pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))

    source = _pdf(b"BT /F1 12 Tf (A) Tj ET", resources=resources)

    assert _kind(source) == "ambiguous"
    _verified(source, plan_bytes(source, Invert()))


@pytest.mark.parametrize(
    "show",
    [b"() Tj", b"[] TJ", b"[() 100 ()] TJ", b"() '", b'1 2 () "'],
    ids=["literal", "array", "spaced-array", "next-line", "word-spacing"],
)
def test_empty_text_shows_do_not_hide_a_background(show: bytes) -> None:
    source = _pdf(b"BT /F1 100 Tf " + show + b" ET", resources=_font_resources)

    assert _kind(source) == "implicit"
    _verified(source, plan_bytes(source, Background(_GRAY)))


def test_empty_clipping_text_does_not_hide_the_next_fill() -> None:
    source = _pdf(
        b"BT /F1 100 Tf 4 Tr () Tj ET 1 g 0 0 100 100 re f",
        resources=_font_resources,
    )

    assert _kind(source) == "explicit"
    _verified(source, plan_bytes(source, Background(_GRAY)))


@pytest.mark.parametrize(
    ("matrix", "kind"), [(b"0 1 -1 0 0 0", "implicit"), (b"1 1 0 1 0 0", "ambiguous")]
)
def test_text_transform_requires_a_bounded_cross_axis(matrix: bytes, kind: str) -> None:
    source = _pdf(b"BT /F1 12 Tf " + matrix + b" Tm (A) Tj ET", resources=_font_resources)

    assert _kind(source) == kind
    _verified(source, plan_bytes(source, Invert()))


@pytest.mark.parametrize(
    ("encoding", "kind"), [("/Identity-H", "implicit"), ("/Identity-V", "ambiguous")]
)
def test_cid_text_coverage_uses_horizontal_metrics(encoding: str, kind: str) -> None:
    def resources(_: pikepdf.Pdf) -> pikepdf.Dictionary:
        descriptor = pikepdf.Dictionary(FontBBox=pikepdf.Array([0, -200, 1000, 800]))
        descendant = pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.CIDFontType2,
            FontDescriptor=descriptor,
        )
        font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type0,
            Encoding=pikepdf.Name(encoding),
            DescendantFonts=pikepdf.Array([descendant]),
        )
        return pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))

    source = _pdf(b"BT /F1 12 Tf <0041> Tj ET", resources=resources)

    assert _kind(source) == kind
    _verified(source, plan_bytes(source, Invert()))


def test_custom_font_descriptor_bounds_small_text() -> None:
    def resources(_: pikepdf.Pdf) -> pikepdf.Dictionary:
        font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Custom,
            FontDescriptor=pikepdf.Dictionary(FontBBox=pikepdf.Array([0, -200, 1000, 800])),
        )
        return pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))

    source = _pdf(b"BT /F1 12 Tf (A) Tj ET", resources=resources)

    assert _kind(source) == "implicit"
    _verified(source, plan_bytes(source, Invert()))


def test_wide_stroke_may_hide_the_background() -> None:
    source = _pdf(b"100 w 0 50 m 100 50 l S")

    assert _kind(source) == "ambiguous"


def test_graphics_state_line_width_may_hide_the_background() -> None:
    source = _pdf(b"/S gs 0 50 m 100 50 l S", resources=_state(LW=100, ML=1))

    assert _kind(source) == "ambiguous"
    _verified(source, plan_bytes(source, Invert()))


def test_invalid_graphics_state_stroke_width_is_ambiguous() -> None:
    source = _pdf(b"/S gs 0 50 m 100 50 l S", resources=_state(LW=pikepdf.Name.Invalid))

    assert _kind(source) == "ambiguous"
    _verified(source, plan_bytes(source, Invert()))


def test_stroked_text_has_unproven_coverage() -> None:
    source = _pdf(b"BT /F1 12 Tf 1 Tr (A) Tj ET", resources=_font_resources)

    assert _kind(source) == "ambiguous"
    _verified(source, plan_bytes(source, Invert()))


def _type3_with_glyph(content: bytes, *, image: bool = False) -> Builder:
    def build(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type3,
            FontBBox=pikepdf.Array([0, 0, 1, 1]),
            FontMatrix=pikepdf.Array([1, 0, 0, 1, 0, 0]),
            CharProcs=pikepdf.Dictionary(A=pdf.make_stream(content)),
            Encoding=pikepdf.Dictionary(Differences=pikepdf.Array([65, pikepdf.Name.A])),
            FirstChar=65,
            LastChar=65,
            Widths=pikepdf.Array([1]),
        )
        if image:
            font.Resources = _image()(pdf)
        return pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))

    return build


_type3_resources = _type3_with_glyph(b"1 0 d0 0 g 0 0 1 1 re f")


@pytest.mark.parametrize(("size", "kind"), [(12, "implicit"), (100, "ambiguous")])
def test_type3_text_coverage_uses_each_show(size: int, kind: str) -> None:
    source = _pdf(
        b"BT /F1 " + str(size).encode() + b" Tf 1 0 0 1 0 0 Tm (A) Tj 0 -20 Td (A) Tj ET",
        resources=_type3_resources,
    )

    assert _kind(source) == kind
    _verified(source, plan_bytes(source, Invert()))


@pytest.mark.parametrize(
    ("glyph", "image"),
    [
        (b"1 0 d0 0 g 0 0 100 100 re f", False),
        (b"1 0 d0 100 w 0 0 m 1 1 l S", False),
        (b"1 0 d0 100 0 0 100 0 0 cm /Im Do", True),
    ],
    ids=["fill", "stroke", "image"],
)
def test_type3_paint_outside_font_box_blocks_background(glyph: bytes, image: bool) -> None:
    source = _pdf(
        b"BT /F1 1 Tf (A) Tj ET",
        resources=_type3_with_glyph(glyph, image=image),
    )

    assert _kind(source) == "ambiguous"
    assert _codes(plan_bytes(source, Background(_GRAY))) == [RejectionCode.AMBIGUOUS_BACKGROUND]
    _verified(source, plan_bytes(source, Invert()))


@pytest.mark.parametrize(
    ("glyph", "kind"),
    [
        (b"1 0 d0", "implicit"),
        (b"1 0 d0 0 g 0 0 1 1 re f 0 0 1 1 re f", "implicit"),
        (b"1 0 d0 f", "ambiguous"),
        (b"1 0 d0 0 g -1 0 1 1 re f", "ambiguous"),
        (b"1 0 d0 0 g 0 -1 1 1 re f", "ambiguous"),
        (b"1 0 d0 0 g 0 0 1 100 re f", "ambiguous"),
    ],
    ids=["empty", "multiple-inside", "unbounded", "left", "below", "above"],
)
def test_type3_glyph_local_bounds_determine_background(glyph: bytes, kind: str) -> None:
    source = _pdf(b"BT /F1 1 Tf (A) Tj ET", resources=_type3_with_glyph(glyph))

    assert _kind(source) == kind
    _verified(source, plan_bytes(source, Invert()))


def test_empty_type3_glyph_does_not_hide_a_background() -> None:
    source = _pdf(
        b"BT /F1 100 Tf (A) Tj ET",
        resources=_type3_with_glyph(b"1 0 d0"),
    )

    assert _kind(source) == "implicit"
    _verified(source, plan_bytes(source, Background(_GRAY)))


@pytest.mark.parametrize(
    ("content", "kind"),
    [
        (b"1 cm 1 g 0 0 100 100 re f", "ambiguous"),
        (b"1 g 0 m 0 0 100 100 re f", "ambiguous"),
        (b"1 g 0 0 100 100 re 1 c f", "ambiguous"),
        (b"1 g 0 0 100 100 re 1 0 m f", "ambiguous"),
        (b"0 0 0 0 0 0 cm 1 g 0 0 100 100 re f", "implicit"),
        (b"1 0 0 0 0 0 cm 1 g 0 0 100 100 re f", "implicit"),
        (b"/OC /L BDC EMC EMC 1 g 0 0 100 100 re f", "explicit"),
        (b"1 g f 0 0 1 1 re f", "ambiguous"),
        (b"1 g 0 0 m 100 0 l 100 100 l 0 100 l h W n 0 0 100 100 re f", "ambiguous"),
        (b"1 g 0 0 100 re f", "ambiguous"),
        (_HUGE_CM * 7 + b"1 g 0 0 " + _HUGE + b".0 1 re f", "ambiguous"),
        (_HUGE + b" 0 0 1 0 0 cm 1 g 0 0 1 100 re f", "explicit"),
    ],
    ids=[
        "invalid-cm",
        "invalid-move",
        "invalid-curve",
        "invalid-rect-path",
        "zero-matrix",
        "singular-matrix",
        "unbalanced-emc",
        "paint-without-path",
        "polygon-clip",
        "invalid-rect",
        "overflowing-rect",
        "long-integers",
    ],
)
def test_planner_and_verifier_agree_on_edge_cases(content: bytes, kind: str) -> None:
    source = _pdf(content)

    assert _kind(source) == kind
    _verified(source, plan_bytes(source, Invert()))


def test_crop_box_is_the_region_a_background_must_cover() -> None:
    cropped = {"/CropBox": pikepdf.Array([10, 10, 60, 60])}

    assert _kind(_pdf(b"1 g 10 10 50 50 re f", page=cropped)) == "explicit"
    assert _kind(_pdf(b"1 g 10 10 49 50 re f", page=cropped)) == "implicit"


def test_opaque_images_are_reported_and_hide_the_canvas() -> None:
    scan = _pdf(b"q 100 0 0 100 0 0 cm /Im Do Q", resources=_image())

    plan = plan_bytes(scan, Invert())

    assert plan.backgrounds[0].kind == "ambiguous"
    assert plan.backgrounds[0].opaque_image
    assert plan.counts.opaque_image_pages == 1
    assert plan.counts.canvases == 1
    _verified(scan, plan)


def test_recolored_opaque_images_are_not_reported_as_preserved() -> None:
    scan = _pdf(b"q 100 0 0 100 0 0 cm /Im Do Q", resources=_image())

    plan = plan_bytes(scan, Invert(), TransformPolicy(images="recolor"))

    assert plan.backgrounds[0].opaque_image
    assert plan.opaque_image_pages == ()
    assert plan.counts.opaque_image_pages == 0
    assert plan_bytes(scan, Invert()).opaque_image_pages == (0,)


@pytest.mark.parametrize("entries", [{"SMask": None}, {"SMaskInData": 1}])
def test_translucent_images_do_not_hide_the_canvas(entries: dict[str, object]) -> None:
    def build(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        resources = _image()(pdf)
        image = resources.XObject.Im
        for key, value in entries.items():
            image[f"/{key}"] = (
                value if value is not None else pdf.make_stream(b"\x00", Width=1, Height=1)
            )
        return resources

    source = _pdf(b"q 100 0 0 100 0 0 cm /Im Do Q", resources=build)
    plan = plan_bytes(source, Invert())

    assert plan.backgrounds[0].kind == "implicit"
    assert not plan.backgrounds[0].opaque_image
    _verified(source, plan)


def test_glyph_marks_never_hide_a_background() -> None:
    def build(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type3,
            FontBBox=pikepdf.Array([0, 0, 1, 1]),
            FontMatrix=pikepdf.Array([1, 0, 0, 1, 0, 0]),
            CharProcs=pikepdf.Dictionary(a=pdf.make_stream(b"1 0 d0 0 0 1 rg 0 0 1 1 re f /Im Do")),
            Encoding=pikepdf.Dictionary(Differences=pikepdf.Array([97, pikepdf.Name.a])),
            Resources=_image()(pdf),
        )
        return pikepdf.Dictionary(Font=pikepdf.Dictionary(T=font))

    source = _pdf(b"BT /T 1 Tf (a) Tj ET", resources=build)
    plan = plan_bytes(source, Background(_GRAY))

    assert plan.backgrounds[0].kind == "implicit"
    _verified(source, plan)


def test_covers_rejects_degenerate_and_overflowing_rectangles() -> None:
    box = (0.0, 0.0, 10.0, 10.0)

    assert covers((1, 0, 0, 1, 0, 0), (0, 0, 10, 10), box)
    assert not covers((0, 0, 0, 0, 0, 0), (0, 0, 10, 10), box)
    assert not covers((1e308, 0, 0, 1e308, 0, 0), (0, 0, 1e10, 1e10), box)
    assert not covers((1, 0, 0, 0, 0, 0), (0, 0, 10, 10), box)


def test_pages_without_geometry_are_ambiguous() -> None:
    plan = plan_bytes(_pdf(b"0 g", page={"/Rotate": 45}), Invert())

    assert plan.backgrounds[0].kind == "ambiguous"
    assert _codes(plan) == [RejectionCode.AMBIGUOUS_BACKGROUND]
    assert plan.blockers[0].stream is None


@pytest.mark.parametrize(
    ("group", "color", "reason"),
    [
        (PageGroup("/DeviceRGB", space_present=True, knockout=True), _GRAY, "knockout"),
        (PageGroup(None, space_present=True, knockout=False), _GRAY, "unsupported space"),
        (PageGroup("/DeviceGray", space_present=True, knockout=False), (255, 0, 0), "gray page"),
        (PageGroup("/DeviceGray", space_present=True, knockout=False), _GRAY, None),
        (PageGroup(None, space_present=False, knockout=False), (255, 0, 0), None),
        (None, (255, 0, 0), None),
    ],
)
def test_page_groups_limit_the_canvas(
    group: PageGroup | None, color: tuple[int, int, int], reason: str | None
) -> None:
    one = Decimal(1)
    box = (Decimal(0), Decimal(0), one, one)
    geometry = PageGeometry(box, box, 0, one, group)

    failure = canvas_failure(geometry, color)

    assert (failure is None) is (reason is None)
    assert reason is None or reason in str(failure)
    assert canvas_failure(None, color) == "the page has no valid boxes"


def test_knockout_page_groups_reject_the_canvas() -> None:
    group = pikepdf.Dictionary(S=pikepdf.Name.Transparency, K=True)

    plan = plan_bytes(_pdf(b"0 g", page={"/Group": group}), Invert())

    assert _codes(plan) == [RejectionCode.AMBIGUOUS_BACKGROUND]
    assert "knockout" in plan.blockers[0].message


def test_contract_rejects_canvas_under_knockout_page_group() -> None:
    source = _pdf(
        b"0 g",
        page={"/Group": pikepdf.Dictionary(S=pikepdf.Name.Transparency, K=True)},
    )
    baseline = _pdf(b"0 g")
    accepted = plan_bytes(baseline, Invert())
    rejected = plan_bytes(source, Invert())
    forged = replace(rejected, blockers=(), canvases=accepted.canvases)

    assert "knockout" in _contract_failure(source, forged)


# Inversion canvas


def test_inversion_adds_a_black_canvas_under_implicit_pages(tmp_path: Path) -> None:
    source = _pdf(b"0.2 g 10 10 5 5 re f")
    path, destination = tmp_path / "in.pdf", tmp_path / "out.pdf"
    path.write_bytes(source)

    plan = plan_bytes(source, Invert())
    result = apply_transform(path, plan, destination)

    assert result.status == "complete"
    (canvas,) = plan.canvases
    assert canvas.content == b"q\n0 0 0 rg\n0 0 100 100 re\nf\nQ\n"
    assert plan.counts.canvases == 1
    assert plan.affected_pages == (0,)
    output = destination.read_bytes()
    assert output.startswith(source)
    assert _page_contents(output) == [canvas.content, b"0.8 g 10 10 5 5 re f"]


def test_canvas_is_added_to_pages_without_contents() -> None:
    source = _pdf()

    plan = plan_bytes(source, Invert())

    assert not plan.revisions
    assert not plan.unchanged
    candidate = _verified(source, plan)
    assert _page_contents(candidate) == [plan.canvases[0].content]


def test_canvas_runs_before_a_single_contents_stream() -> None:
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(100, 100)).obj.Contents = pdf.make_stream(b"0 g 0 0 1 1 re f")
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()

    candidate = _verified(source, plan_bytes(source, Invert()))

    assert _page_contents(candidate)[1] == b"1 g 0 0 1 1 re f"


def test_canvas_preserve_leaves_the_canvas_alone() -> None:
    source = _pdf(b"0.2 g 10 10 5 5 re f")

    plan = plan_bytes(source, _PRESERVE)

    assert not plan.canvases
    _verified(source, plan)
    assert plan_bytes(_pdf(), _PRESERVE).unchanged


def test_explicit_backgrounds_are_inverted_without_a_canvas() -> None:
    source = _pdf(b"1 g 0 0 100 100 re f 0 g 10 10 5 5 re f")

    plan = plan_bytes(source, Invert())

    assert not plan.canvases
    candidate = _verified(source, plan)
    assert _page_contents(candidate) == [b"0 g 0 0 100 100 re f 1 g 10 10 5 5 re f"]


@pytest.mark.parametrize(
    ("page", "rectangle"),
    [
        ({"/Rotate": 90}, b"0 0 100 100"),
        ({"/MediaBox": pikepdf.Array([-50, Decimal("20.5"), 50, 120])}, b"-50 20.5 100 99.5"),
        ({"/CropBox": pikepdf.Array([10, 10, 60, 60])}, b"0 0 100 100"),
        ({"/UserUnit": 2}, b"0 0 100 100"),
        ({"/MediaBox": pikepdf.Array([100, 100, 0, 0])}, b"0 0 100 100"),
    ],
)
def test_canvas_fills_the_media_box_in_default_user_space(
    page: dict[str, object], rectangle: bytes
) -> None:
    source = _pdf(b"0 g 40 40 1 1 re f", page=page)

    plan = plan_bytes(source, Invert())

    (canvas,) = plan.canvases
    assert rectangle + b" re" in canvas.content
    candidate = _verified(source, plan)
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(candidate)) as after:
        for key in ("/MediaBox", "/CropBox", "/Rotate", "/UserUnit"):
            assert repr(before.pages[0].obj.get(key)) == repr(after.pages[0].obj.get(key))


def test_tagged_documents_mark_the_canvas_as_an_artifact() -> None:
    source = _pdf(b"0 g 1 1 1 1 re f", structure=True)

    plan = plan_bytes(source, Invert())

    assert plan.canvases[0].content == b"q\n/Artifact BMC\n0 0 0 rg\n0 0 100 100 re\nf\nEMC\nQ\n"
    _verified(source, plan)


def test_shared_contents_get_one_canvas_per_page() -> None:
    pdf = pikepdf.new()
    stream = pdf.make_stream(b"0 g 1 1 1 1 re f")
    for _ in range(2):
        pdf.add_blank_page(page_size=(100, 100)).obj.Contents = pikepdf.Array([stream])
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert())

    first, second = plan.canvases
    assert second.stream.number == first.stream.number + 1
    assert plan.affected_pages == (0, 1)
    _verified(source, plan)


def test_a_blocked_page_receives_no_canvas() -> None:
    source = _pdf(b"0 g 1 1 1 1 re f", b"0 0 0 1 k 0 0 1 1 re f")

    plan = plan_bytes(source, Invert())

    assert plan.rejected
    assert not plan.canvases
    assert not plan.affected_pages


@pytest.mark.parametrize("revision", [4, 6])
def test_encrypted_documents_receive_encrypted_canvases(
    tmp_path: Path, revision: Literal[4, 6]
) -> None:
    encryption = pikepdf.Encryption(owner="owner", user="", R=revision, aes=True)
    source = _pdf(b"0.2 g 1 1 1 1 re f", encryption=encryption)
    path, destination = tmp_path / "in.pdf", tmp_path / "out.pdf"
    path.write_bytes(source)

    plan = plan_bytes(source, Invert())
    apply_transform(path, plan, destination)

    output = destination.read_bytes()
    assert b"0 0 100 100 re" not in output[len(source) :]
    with pikepdf.open(destination) as pdf:
        assert pdf.is_encrypted
    assert _page_contents(output)[0] == plan.canvases[0].content


# Background operation


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        # The background has its own setter, so its operand changes in place.
        (
            b"1 g 0 0 100 100 re f 1 g 10 10 5 5 re f",
            b"0.94902 g 0 0 100 100 re f 1 g 10 10 5 5 re f",
        ),
        # A white foreground fill shares the setter, so the background gets a local pair.
        (
            b"1 g 0 0 100 100 re f 10 10 5 5 re f",
            b"1 g \n0.94902 g\n0 0 100 100 re f\n1 g\n 10 10 5 5 re f",
        ),
    ],
)
def test_background_recolors_only_the_proven_white_background(
    content: bytes, expected: bytes
) -> None:
    source = _pdf(content)

    plan = plan_bytes(source, Background(_GRAY))

    assert not plan.canvases
    assert plan.counts.backgrounds_recolored == 1
    assert _page_contents(_verified(source, plan)) == [expected]


def test_background_recolors_a_proven_nonwhite_background() -> None:
    source = _pdf(b"0.5 0 0 rg 0 0 100 100 re f")

    plan = plan_bytes(source, Background((0, 0, 255)))

    candidate = _verified(source, plan)
    assert _page_contents(candidate) == [b"0 0 1 rg 0 0 100 100 re f"]


def test_background_inside_a_form_is_recolored() -> None:
    source = _pdf(b"/Fm Do", resources=_form(b"1 g 0 0 100 100 re f"))

    plan = plan_bytes(source, Background(_GRAY))

    assert plan.backgrounds[0].kind == "explicit"
    _verified(source, plan)


def test_background_supplies_a_canvas_for_an_implicit_page() -> None:
    source = _pdf(b"0 g 10 10 5 5 re f")

    plan = plan_bytes(source, Background((255, 0, 0)))

    assert plan.canvases[0].content == b"q\n1 0 0 rg\n0 0 100 100 re\nf\nQ\n"
    assert not plan.revisions
    _verified(source, plan)


def test_background_rejects_an_ambiguous_page() -> None:
    source = _pdf(b"0 g 1 1 1 1 re f 1 g 0 0 100 100 re f")

    plan = plan_bytes(source, Background(_GRAY))

    assert _codes(plan) == [RejectionCode.AMBIGUOUS_BACKGROUND]
    assert plan.blockers[0].offset is not None
    assert not plan.canvases


def test_background_rejects_a_scan() -> None:
    plan = plan_bytes(_pdf(b"q 100 0 0 100 0 0 cm /Im Do Q", resources=_image()), Background(_GRAY))

    assert _codes(plan) == [RejectionCode.AMBIGUOUS_BACKGROUND]
    assert "image" in plan.blockers[0].message


def _shading(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    shading = pdf.make_indirect(
        pikepdf.Dictionary(
            ShadingType=2,
            ColorSpace=pikepdf.Name.DeviceRGB,
            Coords=pikepdf.Array([0, 0, 100, 100]),
            Function=pikepdf.Dictionary(
                FunctionType=2,
                Domain=pikepdf.Array([0, 1]),
                C0=pikepdf.Array([0, 0, 0]),
                C1=pikepdf.Array([1, 1, 1]),
                N=1,
            ),
        )
    )
    return pikepdf.Dictionary(Shading=pikepdf.Dictionary(Sh=shading))


@pytest.mark.parametrize(
    ("content", "kind"),
    [
        (b"1 g 0 0 100 100 re f /Sh sh", "ambiguous"),
        (b"/Sh sh", "ambiguous"),
        (b"1 g 0 0 100 100 re f 0 0 100 100 re W n /Sh sh", "ambiguous"),
        (b"1 g 0 0 100 100 re f q 10 10 20 20 re W n /Sh sh Q", "explicit"),
        (b"q 10 10 20 20 re W n /Sh sh Q", "implicit"),
        (b"q 0 0 50 100 re W n 50 0 50 100 re W n /Sh sh Q", "implicit"),
        (b"q 10 10 20 20 re W n 0 0 m 1 /A l W n /Sh sh Q", "implicit"),
    ],
    ids=[
        "hides-fill",
        "unclipped",
        "page-clip",
        "small-over-fill",
        "small",
        "disjoint-clips",
        "unbounded-clip",
    ],
)
def test_shadings_fill_their_clip_and_may_hide_the_page(content: bytes, kind: str) -> None:
    source = _pdf(content, resources=_shading)

    assert _kind(source) == kind
    plan = plan_bytes(source, Background(_GRAY))
    if kind == "ambiguous":
        assert _codes(plan) == [RejectionCode.AMBIGUOUS_BACKGROUND]
        assert "shading" in plan.blockers[0].message or "hide" in plan.blockers[0].message
    else:
        _verified(source, plan)


def test_contract_layer_rejects_a_background_hidden_by_a_shading() -> None:
    source = _pdf(b"1 g 0 0 100 100 re f /Sh sh", resources=_shading)
    plan = plan_bytes(source, _PRESERVE)
    forged = replace(
        plan,
        operation=Background(_GRAY),
        revisions=(),
        object_revisions=(),
        affected_pages=(),
    )

    assert "ambiguous" in _contract_failure(source, forged, source)


@pytest.mark.parametrize(
    "mode",
    [pikepdf.Name.Multiply, pikepdf.Array([pikepdf.Name.Normal, pikepdf.Name.Screen])],
    ids=["multiply", "array"],
)
def test_blended_backgrounds_are_ambiguous_and_inverted_over_a_canvas(mode: object) -> None:
    source = _pdf(b"/S gs 1 g 0 0 100 100 re f", resources=_blend(mode))

    assert _kind(source) == "ambiguous"
    plan = plan_bytes(source, Invert())
    # The dual blend mode is correct only over the inverted, black canvas.
    assert plan.counts.canvases == 1
    _verified(source, plan)
    assert _codes(plan_bytes(source, Background(_GRAY))) == [RejectionCode.AMBIGUOUS_BACKGROUND]


def test_normal_blend_modes_keep_a_background_provable() -> None:
    source = _pdf(
        b"/S gs 1 g 0 0 100 100 re f",
        resources=_blend(pikepdf.Array([pikepdf.Name.Normal, pikepdf.Name.Compatible])),
    )

    assert _kind(source) == "explicit"
    _verified(source, plan_bytes(source, Invert()))


def test_contract_layer_rejects_a_missing_canvas_under_a_blended_background() -> None:
    source = _pdf(b"/S gs 1 g 0 0 100 100 re f", resources=_blend(pikepdf.Name.Multiply))
    plan = plan_bytes(source, Invert())
    forged = replace(plan, canvases=())

    assert "canvas pages differ" in _contract_failure(source, forged)


def test_background_leaves_a_matching_background_unchanged() -> None:
    source = _pdf(b"1 g 0 0 100 100 re f")

    plan = plan_bytes(source, Background((255, 255, 255)))

    assert plan.unchanged
    assert plan.counts.backgrounds_recolored == 0


def test_background_validates_its_color() -> None:
    with pytest.raises(ValueError, match="8-bit"):
        Background((256, 0, 0))
    with pytest.raises(ValueError, match="canvas policy"):
        Invert(canvas="keep")  # type: ignore[arg-type]


# Verification mutations


def _contract_failure(source: bytes, plan: TransformPlan, candidate: bytes | None = None) -> str:
    with pytest.raises(VerificationError) as error:
        verify_transform(source, _candidate(source, plan) if candidate is None else candidate, plan)
    return str(error.value)


def _with_canvas(plan: TransformPlan, content: bytes) -> TransformPlan:
    (canvas,) = plan.canvases
    return replace(plan, canvases=(replace(canvas, content=content),))


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"q\n1 0 0 rg\n0 0 100 100 re\nf\nQ\n", "rg operands differ"),
        (b"q\n0 0 0 rg\n1 0 100 100 re\nf\nQ\n", "re operands differ"),
        (b"0 0 0 rg\n0 0 100 100 re\nf\n", "instructions differ"),
        (b"q\n0 0 0 rg\n0 0 100 100 re\nf\n0 0 1 1 re f\nQ\n", "instructions differ"),
        (b"q\n/Span BMC\n0 0 0 rg\n0 0 100 100 re\nf\nEMC\nQ\n", "instructions differ"),
    ],
)
def test_contract_layer_rejects_a_wrong_canvas_program(content: bytes, message: str) -> None:
    source = _pdf(b"0 g 1 1 1 1 re f")
    plan = _with_canvas(plan_bytes(source, Invert()), content)

    assert message in _contract_failure(source, plan)


def test_contract_layer_rejects_a_wrong_artifact_tag() -> None:
    source = _pdf(b"0 g 1 1 1 1 re f", structure=True)
    plan = _with_canvas(
        plan_bytes(source, Invert()), b"q\n/Span BMC\n0 0 0 rg\n0 0 100 100 re\nf\nEMC\nQ\n"
    )

    assert "BMC operands differ" in _contract_failure(source, plan)


def test_contract_layer_requires_a_canvas_on_every_implicit_page() -> None:
    source = _pdf(b"0 g 1 1 1 1 re f", pages=2)
    plan = plan_bytes(source, Invert())
    missing = replace(plan, canvases=plan.canvases[:1], affected_pages=(0,))

    assert "canvas pages differ" in _contract_failure(source, missing)


def test_contract_layer_rejects_a_canvas_under_a_proven_background() -> None:
    source = _pdf(b"1 g 0 0 100 100 re f")
    plan = plan_bytes(source, _PRESERVE)
    inventory = inspect_bytes(source)
    stream = ObjectRef(inventory.next_object_number, 0)
    extra = PageCanvas(inventory.page_refs[0], stream, b"q\n0 0 0 rg\n0 0 100 100 re\nf\nQ\n")
    forged = replace(plan, operation=Invert(), canvases=(extra,))

    assert "canvas pages differ" in _contract_failure(source, forged)


def test_contract_layer_rejects_an_ambiguous_background_plan() -> None:
    source = _pdf(b"0 g 1 1 1 1 re f 1 g 0 0 100 100 re f")
    plan = plan_bytes(source, _PRESERVE)
    forged = replace(plan, operation=Background(_GRAY), revisions=(), affected_pages=())

    assert "ambiguous" in _contract_failure(source, forged, source)


def test_contract_layer_rejects_a_background_under_large_text() -> None:
    source = _pdf(b"BT /F1 100 Tf (A) Tj ET", resources=_font_resources)
    plan = plan_bytes(source, Background(_GRAY))
    forged = replace(plan, blockers=())

    assert "ambiguous" in _contract_failure(source, forged, source)


@pytest.mark.parametrize(
    "content",
    [b"1 g 0 0 100 100 re f 0.9 g 10 10 5 5 re f", b"1 g 0 0 100 100 re f 1 g 10 10 5 5 re f"],
)
def test_contract_layer_rejects_recoloring_foreground_fills(content: bytes) -> None:
    source = _pdf(content)
    target = (0, 0, 255)
    plan = plan_bytes(source, Replace((230, 230, 230), target, tolerance=25))
    forged = replace(plan, operation=Background(target))

    assert "paint color differs" in _contract_failure(source, forged)


def test_contract_layer_rejects_a_page_without_geometry_with_a_canvas() -> None:
    source = _pdf(b"0 g 1 1 1 1 re f")
    plan = plan_bytes(source, Invert())
    geometry_free = _pdf(b"0 g 1 1 1 1 re f", page={"/Rotate": 45})
    forged = replace(
        plan_bytes(geometry_free, _PRESERVE),
        operation=Invert(),
        canvases=plan.canvases,
        affected_pages=(0,),
    )

    assert "canvas" in _contract_failure(geometry_free, forged)


type _Patch = Callable[..., object]


def _patched_writer(monkeypatch: pytest.MonkeyPatch, name: str, patch: _Patch) -> None:
    original = getattr(writer_module, name)
    monkeypatch.setattr(writer_module, name, lambda *args: patch(original, *args))


def _canvas_last(original: _Patch, snapshot: object, index: int, canvas: ObjectRef) -> object:
    del original, snapshot, index
    return writer_module._RawValue(b"[4 0 R %d 0 R]" % canvas.number)


def _rotated_pages(
    original: _Patch, snapshot: object, isolation: object, canvases: Sequence[PageCanvas]
) -> object:
    pages = original(snapshot, isolation, canvases)
    assert isinstance(pages, list)
    for _, value in pages:
        value[generic.NameObject("/Rotate")] = writer_module._RawValue(b"90")
    return pages


def _compressed(original: _Patch, canvas: PageCanvas) -> object:
    stream = original(canvas)
    assert isinstance(stream, generic.StreamObject)
    stream.compress()  # type: ignore[no-untyped-call]
    return stream


def _other_content(original: _Patch, canvas: PageCanvas) -> object:
    return original(replace(canvas, content=b"q\nQ\n"))


@pytest.mark.parametrize(
    ("helper", "patch", "message"),
    [
        ("_contents_value", _canvas_last, "page contents differ from the canvas plan"),
        ("_page_updates", _rotated_pages, "updated page entries changed"),
        ("_canvas_stream", _compressed, "not a plain stream"),
        ("_canvas_stream", _other_content, "unexpected content"),
    ],
)
def test_byte_layer_rejects_a_mutated_canvas(
    monkeypatch: pytest.MonkeyPatch, helper: str, patch: _Patch, message: str
) -> None:
    source = _pdf(b"0 g 1 1 1 1 re f")
    plan = plan_bytes(source, Invert())
    _patched_writer(monkeypatch, helper, patch)

    assert message in _contract_failure(source, plan)


def test_byte_layer_requires_indirect_original_contents() -> None:
    with pytest.raises(VerificationError, match="not indirect"):
        _original_streams(pikepdf.Array([pikepdf.Name.X]), ObjectRef(3, 0))


def test_byte_layer_rejects_two_canvases_on_one_page() -> None:
    canvas = PageCanvas(ObjectRef(3, 0), ObjectRef(9, 0), b"")

    with pytest.raises(VerificationError, match="repeats a page"):
        _page_changes(ResourceIsolation(), (canvas, replace(canvas, stream=ObjectRef(10, 0))))


def test_byte_layer_rejects_a_canvas_on_a_page_without_contents_that_is_not_referenced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf()
    plan = plan_bytes(source, Invert())

    def no_reference(original: _Patch, snapshot: object, index: int, canvas: ObjectRef) -> object:
        del original, snapshot, index, canvas
        return writer_module._RawValue(b"[]")

    _patched_writer(monkeypatch, "_contents_value", no_reference)

    assert "does not run its canvas" in _contract_failure(source, plan)


def test_writer_rejects_inconsistent_canvases() -> None:
    source = _pdf(b"0 g 1 1 1 1 re f")
    plan = plan_bytes(source, Invert())
    (canvas,) = plan.canvases
    stranger = replace(canvas, page=ObjectRef(1, 0))
    twice = (canvas, replace(canvas, stream=ObjectRef(canvas.stream.number + 1, 0)))
    renumbered = replace(canvas, stream=ObjectRef(canvas.stream.number + 5, 0))

    for canvases, message in (
        ((stranger,), "not on a page"),
        (twice, "repeats a page"),
        ((renumbered,), "numbers differ"),
    ):
        with pytest.raises(WriterError, match=message):
            append_content_batch_revision(
                source, plan.input_sha256, plan.revisions, canvases=canvases
            )
