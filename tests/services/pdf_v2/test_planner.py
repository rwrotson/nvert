from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest
from nvert_native.isolated import IsolatedColorOp, IsolatedInvocation, IsolatedPage, IsolatedSpan

from nvert.services.pdf_v2 import (
    DocumentInventory,
    InspectionPolicy,
    Invert,
    ObjectRef,
    PaintSelector,
    RejectionCode,
    Replace,
    TransformPlan,
    TransformPolicy,
    inspect_bytes,
    plan_bytes,
    plan_transform,
    planner,
)
from nvert.services.pdf_v2.errors import InspectionError
from nvert.services.pdf_v2.patches import apply_content_patches

type Build = Callable[..., bytes]

_RED_TO_BLUE = Replace((255, 0, 0), (0, 0, 255))


def _edited(source: bytes, plan: TransformPlan) -> dict[int, bytes]:
    """Apply a plan's patches to the original decoded streams."""
    with pikepdf.open(BytesIO(source)) as pdf:
        return {
            revision.stream.number: apply_content_patches(
                pdf.get_object(revision.stream.number, revision.stream.generation).read_bytes(),
                revision.stream,
                revision.decoded_sha256,
                revision.patches,
            )
            for revision in plan.revisions
        }


def _codes(plan: TransformPlan) -> list[RejectionCode]:
    return [blocker.code for blocker in plan.blockers]


def _stream(source: bytes, plan: TransformPlan) -> bytes:
    (content,) = _edited(source, plan).values()
    return content


def test_invert_edits_operands_and_supplies_initial_colors(content_pdf: Build) -> None:
    source = content_pdf(b"0.2 0.4 .6 rg 0 0 10 10 re f 0 0 m 5 5 l S")

    plan = plan_bytes(source, Invert())

    assert not plan.rejected
    assert _stream(source, plan) == b"\n1 G\n0.8 0.6 0.4 rg 0 0 10 10 re f 0 0 m 5 5 l S"
    assert plan.affected_pages == (0,)
    assert plan.counts.paints == 2
    assert plan.counts.paints_changed == 2
    assert plan.counts.operands_changed == 3
    assert plan.counts.insertions == 1
    assert plan.assumptions == (
        "DeviceGray is interpreted as neutral screen gray",
        "DeviceRGB is interpreted as encoded sRGB",
    )
    assert plan.qpdf_version == "12.4.2"
    assert plan_bytes(source, Invert()) == plan


def test_one_setter_controlling_text_and_paths_is_edited_once(content_pdf: Build) -> None:
    source = content_pdf(b"0.25 g BT /F1 12 Tf (x) Tj ET 0 0 10 10 re f")

    plan = plan_bytes(source, Invert())

    assert _stream(source, plan) == b"0.75 g BT /F1 12 Tf (x) Tj ET 0 0 10 10 re f"
    assert plan.counts.paints_changed == 2
    assert plan.counts.operands_changed == 1


def test_color_state_crosses_contents_boundaries(content_pdf: Build) -> None:
    source = content_pdf(b"1 0", b" 0 rg", b" 0 0 10 10 re f")

    plan = plan_bytes(source, _RED_TO_BLUE)

    edited = _edited(source, plan)
    assert sorted(edited.values()) == [b" 1 rg", b"0 0"]
    assert plan.counts.operands_changed == 2


def test_restored_graphics_state_keeps_initial_and_saved_colors(content_pdf: Build) -> None:
    source = content_pdf(b"q 1 0 0 rg 0 0 1 1 re f Q 0 0 1 1 re f")

    plan = plan_bytes(source, Invert())

    assert _stream(source, plan) == b"\n1 g\nq 0 1 1 rg 0 0 1 1 re f Q 0 0 1 1 re f"


def test_color_space_reset_receives_an_explicit_color(content_pdf: Build) -> None:
    def resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(
            ColorSpace=pikepdf.Dictionary(G0=pikepdf.Array([pikepdf.Name.DeviceGray]))
        )

    source = content_pdf(
        b"/DeviceRGB cs 0 0 1 1 re f /G0 CS 0 0 m 1 1 l S /G0 cs", resources=resources
    )

    plan = plan_bytes(source, Invert())

    assert _stream(source, plan) == (
        b"/DeviceRGB cs\n1 1 1 sc\n 0 0 1 1 re f /G0 CS\n1 SC\n 0 0 m 1 1 l S /G0 cs"
    )


def test_replace_matches_exact_colors_and_skips_others(content_pdf: Build) -> None:
    source = content_pdf(b"1 0 0 rg 0 0 1 1 re f 0.998 0 0 rg 0 0 1 1 re f")

    exact = plan_bytes(source, _RED_TO_BLUE)
    tolerant = plan_bytes(source, Replace((255, 0, 0), (0, 0, 255), tolerance=1))

    assert _stream(source, exact) == b"0 0 1 rg 0 0 1 1 re f 0.998 0 0 rg 0 0 1 1 re f"
    assert _stream(source, tolerant) == b"0 0 1 rg 0 0 1 1 re f 0 0 1 rg 0 0 1 1 re f"


def test_replace_without_matches_is_unchanged(content_pdf: Build) -> None:
    source = content_pdf(b"0 1 0 rg 0 0 1 1 re f")

    plan = plan_bytes(source, _RED_TO_BLUE)

    assert plan.unchanged
    assert plan.revisions == ()
    assert plan.counts.paints_changed == 0


def test_replace_quantizes_at_the_half_level_boundary(content_pdf: Build) -> None:
    source = content_pdf(b"0.5 g 0 0 1 1 re f 0.498 g 0 0 1 1 re f")

    plan = plan_bytes(source, Replace((128, 128, 128), (255, 255, 255)))

    assert _stream(source, plan) == b"1 g 0 0 1 1 re f 0.498 g 0 0 1 1 re f"


def test_replace_matches_a_long_fraction_below_the_boundary(content_pdf: Build) -> None:
    source = content_pdf(b"0.0019607843137254901960784313725 g 0 0 1 1 re f")

    plan = plan_bytes(source, Replace((0, 0, 0), (255, 255, 255)))

    assert not plan.rejected
    assert _stream(source, plan) == b"1 g 0 0 1 1 re f"


def test_replace_switches_gray_setters_to_rgb_when_needed(content_pdf: Build) -> None:
    source = content_pdf(b"0 g 0 0 1 1 re f /DeviceGray cs 0 0 1 1 re f 0 0 m 1 1 l S")

    plan = plan_bytes(source, Replace((0, 0, 0), (255, 0, 0)))

    assert _stream(source, plan) == (
        b"\n1 0 0 RG\n1 0 0 rg 0 0 1 1 re f /DeviceGray cs\n1 0 0 rg\n 0 0 1 1 re f 0 0 m 1 1 l S"
    )
    assert plan.counts.instructions_replaced == 1


@pytest.mark.parametrize(
    "content",
    [
        (b"0 g 0 0 1 1 re f 0.5 sc 0 0 1 1 re f",),
        (b"0 0 1 1 re f 0.5 sc 0 0 1 1 re f",),
        (b"/DeviceGray cs 0 0 1 1 re f 0 sc 0 0 1 1 re f",),
        (b"/DeviceGray cs 0.5 sc 0 sc 0 0 1 1 re f",),
        (b"0", b" g 0 0 1 1 re f"),
    ],
)
def test_replace_rejects_space_changes_that_later_components_rely_on(
    content_pdf: Build, content: tuple[bytes, ...]
) -> None:
    plan = plan_bytes(content_pdf(*content), Replace((0, 0, 0), (255, 0, 0)))

    assert RejectionCode.UNSUPPORTED_COLOR_CHANGE in _codes(plan)
    assert plan.rejected
    assert plan.revisions == ()


def _resources_with(**entries: object) -> Callable[[pikepdf.Pdf], pikepdf.Dictionary]:
    def build(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        resources = pikepdf.Dictionary()
        for key, factory in entries.items():
            assert callable(factory)
            resources[f"/{key}"] = factory(pdf)
        return resources

    return build


def _form(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    form = pdf.make_stream(b"0 0 1 1 re f", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
    form.BBox = pikepdf.Array([0, 0, 1, 1])
    return pikepdf.Dictionary(Fm0=form)


def _type3(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        F3=pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type3)
    )


def _graphics_state_fonts(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        T=pikepdf.Dictionary(
            Font=pikepdf.Array([pikepdf.Dictionary(Subtype=pikepdf.Name.Type3), 12])
        ),
        N=pikepdf.Dictionary(
            Font=pikepdf.Array([pikepdf.Dictionary(Subtype=pikepdf.Name.Type1), 12])
        ),
    )


def _multiply(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(GS0=pikepdf.Dictionary(BM=pikepdf.Name.Multiply))


def _icc(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    profile = pdf.make_stream(b"profile", N=3)
    return pikepdf.Dictionary(Icc=pikepdf.Array([pikepdf.Name.ICCBased, profile]))


@pytest.mark.parametrize(
    ("content", "resources", "code"),
    [
        (b"0 0 0 1 k 0 0 1 1 re f", None, RejectionCode.MISSING_SOURCE_PROFILE),
        (b"/Icc cs 0 0 1 1 re f", _resources_with(ColorSpace=_icc), "UNSUPPORTED_COLOR_SPACE"),
        (b"/P0 scn 0 0 1 1 re f", None, RejectionCode.UNSUPPORTED_PATTERN),
        (b"/Sh0 sh", None, RejectionCode.UNSUPPORTED_SHADING),
        (b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI", None, RejectionCode.UNSUPPORTED_INLINE_IMAGE),
        (b"/Fm0 Do", _resources_with(XObject=_form), RejectionCode.UNSUPPORTED_FORM_CONTEXT),
        (b"BT /F3 1 Tf (a) Tj ET", _resources_with(Font=_type3), "UNSUPPORTED_TYPE3_FONT"),
        (b"foo", None, RejectionCode.UNSUPPORTED_OPERATOR),
        (b"/GS0 gs", _resources_with(ExtGState=_multiply), "UNSUPPORTED_BLEND_MODE"),
        (b"Q", None, RejectionCode.INVALID_CONTENT),
        (b"/Gone cs", None, RejectionCode.MISSING_RESOURCE),
    ],
)
def test_unsupported_features_reject_the_whole_request(
    content_pdf: Build,
    content: bytes,
    resources: Callable[[pikepdf.Pdf], pikepdf.Dictionary] | None,
    code: str,
) -> None:
    pages = ((b"0.5 g 0 0 1 1 re f",), (content,))
    plan = plan_bytes(content_pdf(pages=pages, resources=resources), Invert())

    assert plan.rejected
    assert [blocker.code for blocker in plan.blockers] == [RejectionCode(code)]
    assert plan.blockers[0].page_index == 1
    assert plan.revisions == ()
    assert plan.affected_pages == ()


def test_graphics_state_type3_font_is_rejected(content_pdf: Build) -> None:
    source = content_pdf(
        b"/T gs q /N gs BT (a) Tj ET Q BT (b) Tj ET",
        resources=_resources_with(ExtGState=_graphics_state_fonts),
    )

    plan = plan_bytes(source, Invert())

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_TYPE3_FONT]
    assert plan.revisions == ()


def test_blockers_report_stream_locations(content_pdf: Build) -> None:
    plan = plan_bytes(content_pdf(b"1 g", b" 0 0 0 1 k"), Invert())

    (blocker,) = plan.blockers
    assert blocker.stream is not None
    assert blocker.offset == 9
    assert blocker.message == "DeviceCMYK requires a source profile"


def test_shared_stream_with_identical_edits_is_patched_once() -> None:
    pdf = pikepdf.new()
    shared = pdf.make_stream(b"0.2 g 0 0 1 1 re f")
    for _ in range(2):
        page = pdf.add_blank_page()
        page.obj.Contents = shared
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert())

    assert len(plan.revisions) == 1
    assert plan.affected_pages == (0, 1)
    assert _stream(output.getvalue(), plan) == b"0.8 g 0 0 1 1 re f"


def test_shared_stream_that_needs_different_edits_is_rejected() -> None:
    pdf = pikepdf.new()
    shared = pdf.make_stream(b"0 0 1 1 re f")
    first = pdf.add_blank_page()
    first.obj.Contents = pikepdf.Array([pdf.make_stream(b"0.2 g"), shared])
    second = pdf.add_blank_page()
    second.obj.Contents = shared
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert())

    assert _codes(plan) == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]
    assert plan.blockers[0].stream is not None


def test_repeated_reference_with_different_state_is_rejected() -> None:
    pdf = pikepdf.new()
    repeated = pdf.make_stream(b"0 0 1 1 re f 0.5 g")
    page = pdf.add_blank_page()
    page.obj.Contents = pikepdf.Array([repeated, repeated])
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert())

    assert _codes(plan) == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]


def test_content_stream_reused_as_form_is_rejected() -> None:
    pdf = pikepdf.new()
    content = pdf.make_stream(b"0.2 g 0 0 1 1 re f")
    form = pdf.make_stream(b"", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
    page = pdf.add_blank_page()
    page.obj.Contents = content
    other = pdf.add_blank_page()
    other.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm0=form, Alias=content))
    content.Type = pikepdf.Name.XObject
    content.Subtype = pikepdf.Name.Form
    content.BBox = pikepdf.Array([0, 0, 1, 1])
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert())

    assert RejectionCode.UNSAFE_RESOURCE_ISOLATION in _codes(plan)


def _selected(*, paths: bool = True, text: bool = True, stencils: bool = True) -> TransformPolicy:
    return TransformPolicy(selector=PaintSelector(paths=paths, text=text, stencils=stencils))


def test_local_restoration_isolates_selected_paths(content_pdf: Build) -> None:
    source = content_pdf(b"0.2 g BT /F1 12 Tf (x) Tj ET 0 0 1 1 re f BT (y) Tj ET")

    plan = plan_bytes(source, Invert(), _selected(text=False))

    assert _stream(source, plan) == (
        b"0.2 g BT /F1 12 Tf (x) Tj ET \n0.8 g\n0 0 1 1 re f\n0.2 g\n BT (y) Tj ET"
    )
    assert plan.counts.paints_selected == 1


def test_local_restoration_restores_named_spaces_and_initial_colors(content_pdf: Build) -> None:
    def resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(
            ColorSpace=pikepdf.Dictionary(C0=pikepdf.Array([pikepdf.Name.DeviceRGB])),
            Font=pikepdf.Dictionary(F1=pikepdf.Dictionary(Subtype=pikepdf.Name.Type1)),
        )

    source = content_pdf(
        b"BT /F1 9 Tf 2 Tr (a) Tj ET 0 0 m 1 1 l B /C0 CS 1 0 0 SC 0 0 m 1 1 l S BT 1 Tr (b) Tj ET",
        resources=resources,
    )

    plan = plan_bytes(source, Invert(), _selected(text=False))

    assert _stream(source, plan) == (
        b"BT /F1 9 Tf 2 Tr (a) Tj ET \n1 g 1 G\n0 0 m 1 1 l B\n0 g 0 G\n"
        b" /C0 CS 1 0 0 SC \n0 1 1 RG\n0 0 m 1 1 l S\n/C0 CS 1 0 0 SC\n BT 1 Tr (b) Tj ET"
    )


def test_local_restoration_of_components_in_initial_and_device_spaces(
    content_pdf: Build,
) -> None:
    source = content_pdf(
        b"0.25 sc 0 0 1 1 re f BT /F1 9 Tf (a) Tj ET 0 1 0 rg 0 0 1 sc 0 0 1 1 re f BT (b) Tj ET"
    )

    plan = plan_bytes(source, Invert(), _selected(text=False))

    assert _stream(source, plan) == (
        b"0.25 sc \n0.75 g\n0 0 1 1 re f\n0 g 0.25 sc\n BT /F1 9 Tf (a) Tj ET 0 1 0 rg 0 0 1 sc "
        b"\n1 1 0 rg\n0 0 1 1 re f\n0 1 0 rg 0 0 1 sc\n BT (b) Tj ET"
    )


def test_local_restoration_handles_stencil_masks(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = pdf.make_stream(
            b"\x00",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=1,
            Height=1,
            ImageMask=True,
        )
        image = pdf.make_stream(
            b"\x00",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=1,
            Height=1,
            BitsPerComponent=8,
            ColorSpace=pikepdf.Name.DeviceGray,
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(M=mask, Im=image))

    source = content_pdf(b"0 0 1 1 re f /M Do /Im Do", resources=resources)

    plan = plan_bytes(source, Invert(), _selected(paths=False))

    assert _stream(source, plan) == b"0 0 1 1 re f \n1 g\n/M Do\n0 g\n /Im Do"
    assert plan.counts.images_skipped == 1


def test_signed_input_is_rejected_before_interpretation(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = content_pdf(b"0 g")

    def signed(data: bytes, policy: InspectionPolicy) -> DocumentInventory:
        return replace(inspect_bytes(data, policy), signed=True)

    monkeypatch.setattr("nvert.services.pdf_v2.planner.inspect_bytes", signed)

    plan = plan_bytes(source, Invert())

    assert _codes(plan) == [RejectionCode.SIGNED_INPUT]
    assert plan.qpdf_version == ""


def test_password_protected_input_is_rejected() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page()
    page.obj.Contents = pdf.make_stream(b"0 g 0 0 1 1 re f")
    output = BytesIO()
    pdf.save(output, encryption=pikepdf.Encryption(user="secret", owner="owner", aes=True, R=6))
    policy = TransformPolicy(inspection=InspectionPolicy(password="secret"))

    plan = plan_bytes(output.getvalue(), Invert(), policy)

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_ENCRYPTION]


def test_annotations_that_paint_appearances_are_rejected(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"0 g 0 0 1 1 re f")))
    page = pdf.pages[0]
    empty = pdf.make_stream(b" \n", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
    painted = pdf.make_stream(b"0 g", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
    for appearance in (empty, painted):
        appearance.BBox = pikepdf.Array([0, 0, 1, 1])
    page.obj.Annots = pikepdf.Array(
        [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Link,
                    Rect=pikepdf.Array([0, 0, 1, 1]),
                    AP=pikepdf.Dictionary(N=stream),
                )
            )
            for stream in (empty, painted)
        ]
    )
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert())

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_ANNOTATION_APPEARANCE]
    assert plan.blockers[0].page_index == 0


def test_empty_link_appearances_do_not_block(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"0.2 g 0 0 1 1 re f")))
    empty = pdf.make_stream(b"", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
    empty.BBox = pikepdf.Array([0, 0, 1, 1])
    pdf.pages[0].obj.Annots = pikepdf.Array(
        [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Link,
                    Rect=pikepdf.Array([0, 0, 1, 1]),
                    AP=pikepdf.Dictionary(N=empty),
                )
            )
        ]
    )
    output = BytesIO()
    pdf.save(output)

    assert not plan_bytes(output.getvalue(), Invert()).rejected


def test_plan_transform_reads_a_bounded_snapshot(content_pdf: Build, tmp_path: Path) -> None:
    path = tmp_path / "input.pdf"
    path.write_bytes(content_pdf(b"0.2 g 0 0 1 1 re f"))
    small = TransformPolicy(inspection=InspectionPolicy(max_input_bytes=10))

    assert plan_transform(path, Invert()).revisions
    with pytest.raises(InspectionError) as limited:
        plan_transform(path, Invert(), small)
    with pytest.raises(InspectionError) as missing:
        plan_transform(tmp_path / "missing.pdf", Invert())

    assert limited.value.code == RejectionCode.RESOURCE_LIMIT
    assert missing.value.code == RejectionCode.INPUT_IO


def _span(raw: bytes, kind: str, offset: int) -> IsolatedSpan:
    return IsolatedSpan(4, 0, offset, len(raw), kind, raw)


def test_planner_blocks_operands_that_are_not_pdf_numbers() -> None:
    spans = (_span(b"1e5", "real", 0), _span(b" ", "space", 3), _span(b"g", "word", 4))
    op = IsolatedColorOp(0, "fill", "g", "DeviceGray", b"", (0,), 0, 2, 0, 0)
    root = IsolatedInvocation("page", -1, 0, 0, b"", -1, 0, len(spans), 0)
    page = IsolatedPage(0, spans, (op,), (), (), 0, 0, 0, (root,), ())
    tally = planner._Tally()

    page_planner = planner._PagePlanner(page, Invert(), PaintSelector(), tally)

    assert [blocker.code for blocker in page_planner.blockers] == [RejectionCode.INVALID_CONTENT]
    assert page_planner.blockers[0].offset == 4


def test_planner_rejects_overlapping_replacements() -> None:
    ref = ObjectRef(4, 0)
    edits = [planner._Edit(0, ref, 0, 1, "a", b"x", index) for index in range(2)]

    with pytest.raises(InspectionError) as error:
        planner._merge(edits)

    assert error.value.code == RejectionCode.INVALID_PLAN


def _text_form(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    form = pdf.make_stream(
        b"BT /F1 1 Tf (a) Tj 3 Tr (b) Tj ET 0 0 1 1 re f",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
    )
    return pikepdf.Dictionary(Fm0=form)


def _helvetica(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        F1=pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1)
    )


def test_text_inside_forms_is_inventoried_and_blocked_at_the_caller(content_pdf: Build) -> None:
    source = content_pdf(
        b"0.5 g /Fm0 Do", resources=_resources_with(XObject=_text_form, Font=_helvetica)
    )

    plan = plan_bytes(source, Invert())

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_FORM_CONTEXT]
    assert plan.blockers[0].offset == len(b"0.5 g /Fm0 ")
    # Invisible text (Tr 3) paints nothing.
    assert plan.counts.text_paints_in_forms == 1


_TEST2 = Path(__file__).resolve().parents[3] / "test_files" / "test2.pdf"


@pytest.mark.skipif(not _TEST2.is_file(), reason="local Test2 book is not available")
def test_local_test2_contains_text_through_forms() -> None:
    plan = plan_transform(_TEST2, Invert())

    assert plan.counts.text_paints_in_forms > 0
    assert set(_codes(plan)) == {RejectionCode.UNSUPPORTED_FORM_CONTEXT}
