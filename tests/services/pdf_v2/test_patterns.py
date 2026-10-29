from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf_v2 import (
    Background,
    Invert,
    PaintSelector,
    RejectionCode,
    TransformPlan,
    TransformPolicy,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.patches import apply_content_patches
from nvert.services.pdf_v2.writer import append_content_batch_revision

_INVERT = Invert(canvas="preserve")


def _pattern(pdf: pikepdf.Pdf, content: bytes, paint_type: int) -> pikepdf.Stream:
    return pdf.make_stream(
        content,
        PatternType=1,
        PaintType=paint_type,
        TilingType=1,
        BBox=[0, 0, 10, 10],
        XStep=10,
        YStep=10,
        Resources=pikepdf.Dictionary(),
    )


def _pdf(
    pages: list[bytes],
    patterns: dict[str, tuple[bytes, int]],
    spaces: dict[str, object] | None = None,
) -> bytes:
    pdf = pikepdf.new()
    resources = pikepdf.Dictionary(
        Pattern=pikepdf.Dictionary(
            {name: _pattern(pdf, content, kind) for name, (content, kind) in patterns.items()}
        ),
        ColorSpace=pikepdf.Dictionary(spaces or {}),
        Font=pikepdf.Dictionary(
            F1=pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1)
        ),
    )
    for content in pages:
        page = pdf.add_blank_page(page_size=(100, 100))
        page.obj.Resources = resources
        page.obj.Contents = pdf.make_stream(content)
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, isolation=plan.isolation, canvases=plan.canvases
    )


def _edits(source: bytes, plan: TransformPlan) -> dict[int, bytes]:
    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)
    edited = {}
    with pikepdf.open(BytesIO(source)) as pdf:
        for revision in plan.revisions:
            decoded = pdf.get_object(
                revision.stream.number, revision.stream.generation
            ).read_bytes()
            edited[revision.stream.number] = apply_content_patches(
                decoded, revision.stream, revision.decoded_sha256, revision.patches
            )
    return edited


def _codes(plan: TransformPlan) -> list[RejectionCode]:
    return [blocker.code for blocker in plan.blockers]


def test_colored_pattern_cells_are_recolored() -> None:
    source = _pdf(
        [b"/Pattern cs /P0 scn 0 0 50 50 re f 0.2 g 0 0 1 1 re f"],
        {"/P0": (b"1 0 0 rg 0 0 5 5 re f", 1)},
    )

    plan = plan_bytes(source, _INVERT)

    assert sorted(_edits(source, plan).values()) == [
        b"/Pattern cs /P0 scn 0 0 50 50 re f 0.8 g 0 0 1 1 re f",
        b"0 1 1 rg 0 0 5 5 re f",
    ]


def test_uncolored_patterns_change_their_base_components() -> None:
    source = _pdf(
        [b"/Cs cs 1 0 0 /P1 scn 0 0 50 50 re f"],
        {"/P1": (b"0 0 5 5 re f", 2)},
        {"/Cs": pikepdf.Array([pikepdf.Name.Pattern, pikepdf.Name.DeviceRGB])},
    )

    plan = plan_bytes(source, _INVERT)

    assert list(_edits(source, plan).values()) == [b"/Cs cs 0 1 1 /P1 scn 0 0 50 50 re f"]


def test_a_shared_cell_that_needs_one_edit_is_revised_once() -> None:
    cell = (b"1 0 0 rg 0 0 5 5 re f", 1)
    source = _pdf([b"/Pattern cs /P0 scn 0 0 5 5 re f"] * 2, {"/P0": cell})

    plan = plan_bytes(source, _INVERT)

    assert b"0 1 1 rg 0 0 5 5 re f" in _edits(source, plan).values()


def test_initial_colors_in_cells_are_set_inside_the_cell() -> None:
    source = _pdf(
        [b"0.2 g 0 0 1 1 re f /Pattern cs /P0 scn 0 0 50 50 re f"],
        {"/P0": (b"0 0 5 5 re f", 1)},
    )

    plan = plan_bytes(source, _INVERT)

    assert sorted(_edits(source, plan).values()) == [
        b"\n1 g\n0 0 5 5 re f\n0 g\n",
        b"0.8 g 0 0 1 1 re f /Pattern cs /P0 scn 0 0 50 50 re f",
    ]


def test_initial_colors_in_forms_of_cells_are_set_inside_the_form() -> None:
    pdf = pikepdf.new()
    form = pdf.make_stream(
        b"0 0 5 5 re f",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 10, 10]),
    )
    cell = _pattern(pdf, b"/Fx Do", 1)
    cell.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fx=form))
    page = pdf.add_blank_page(page_size=(100, 100))
    page.obj.Resources = pikepdf.Dictionary(Pattern=pikepdf.Dictionary(P0=cell))
    page.obj.Contents = pdf.make_stream(b"0 0 1 1 re f /Pattern cs /P0 scn 0 0 50 50 re f")
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, _INVERT)

    assert sorted(_edits(source, plan).values()) == [
        b"\n1 g\n0 0 1 1 re f /Pattern cs /P0 scn 0 0 50 50 re f",
        b"\n1 g\n0 0 5 5 re f\n0 g\n",
    ]


def test_pattern_text_cannot_be_set_locally() -> None:
    source = _pdf(
        [b"/Cs cs 1 0 0 /P1 scn 0 0 5 5 re f BT /F1 9 Tf (a) Tj ET"],
        {"/P1": (b"0 0 5 5 re f", 2)},
        {"/Cs": pikepdf.Array([pikepdf.Name.Pattern, pikepdf.Name.DeviceRGB])},
    )

    plan = plan_bytes(source, _INVERT, TransformPolicy(selector=PaintSelector(text=False)))

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]


def test_pattern_fills_are_never_explicit_backgrounds() -> None:
    source = _pdf([b"/Pattern cs /P0 scn 0 0 100 100 re f"], {"/P0": (b"1 g 0 0 5 5 re f", 1)})

    plan = plan_bytes(source, Background((0, 0, 0)))

    assert RejectionCode.AMBIGUOUS_BACKGROUND in _codes(plan)


def test_shading_patterns_wait_for_stage_5d() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    page.obj.Resources = pikepdf.Dictionary(
        Pattern=pikepdf.Dictionary(
            Sh=pikepdf.Dictionary(PatternType=2, Shading=pikepdf.Dictionary())
        )
    )
    page.obj.Contents = pdf.make_stream(b"/Pattern cs /Sh scn 0 0 5 5 re f")
    output = BytesIO()
    pdf.save(output)

    assert _codes(plan_bytes(output.getvalue(), _INVERT)) == [RejectionCode.UNSUPPORTED_SHADING]


def test_verifier_requires_the_cell_edits() -> None:
    source = _pdf([b"/Pattern cs /P0 scn 0 0 50 50 re f"], {"/P0": (b"1 0 0 rg 0 0 5 5 re f", 1)})
    plan = plan_bytes(source, _INVERT)
    forged = plan.__class__(
        **{**{f: getattr(plan, f) for f in plan.__dataclass_fields__}, "revisions": ()}
    )

    with pytest.raises(VerificationError, match="paint color differs"):
        verify_transform(source, source, forged)
