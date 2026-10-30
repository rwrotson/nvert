from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import cast

import pikepdf
import pytest
from nvert_native.isolated import (
    IsolatedColorOp,
    IsolatedInvocation,
    IsolatedPage,
    IsolatedPaint,
    IsolatedSpan,
)

from nvert.services.pdf import (
    DocumentInventory,
    InspectionPolicy,
    Invert,
    ObjectRef,
    PaintSelector,
    RejectionCode,
    Replace,
    TransformPlan,
    TransformPolicy,
    apply_transform,
    inspect_bytes,
    plan_bytes,
    plan_transform,
    planner,
)
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.errors import InspectionError, VerificationError
from nvert.services.pdf.patches import apply_content_patches
from nvert.services.pdf.resolve import ColorResolver, _OpColor
from nvert.services.pdf.spaces import DeviceSpace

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


def test_page_policy_rejects_unsorted_and_out_of_range_indexes(content_pdf: Build) -> None:
    with pytest.raises(ValueError, match="sorted unique"):
        TransformPolicy(pages=(1, 0))
    with pytest.raises(InspectionError, match="page count"):
        plan_bytes(content_pdf(b"0.2 g"), Invert(), TransformPolicy(pages=(1,)))
    with pytest.raises(ValueError, match="partial mode"):
        TransformPolicy(allow_partial=cast(bool, 1))


def test_page_selection_ignores_unsupported_paint_on_unselected_page(content_pdf: Build) -> None:
    source = content_pdf(pages=((b"0.2 g 0 0 1 1 re f",), (b"0 0 0 1 k 0 0 1 1 re f",)))

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(pages=(0,)))

    assert not plan.rejected
    assert plan.affected_pages == (0,)
    assert len(plan.revisions) == 1


def test_partial_mode_skips_entire_unsupported_page(content_pdf: Build, tmp_path: Path) -> None:
    source = content_pdf(
        pages=(
            (b"0.2 g 0 0 1 1 re f",),
            (b"0.4 g 0 0 1 1 re f 0 0 0 1 k 2 2 1 1 re f",),
        )
    )
    policy = TransformPolicy(allow_partial=True)

    plan = plan_bytes(source, Invert(), policy)

    assert not plan.rejected
    assert plan.partial
    assert plan.requested_pages == (0, 1)
    assert plan.selected_pages == (0,)
    assert plan.skipped_pages == (1,)
    assert plan.affected_pages == (0,)
    assert [blocker.code for blocker in plan.skipped_blockers] == [
        RejectionCode.MISSING_SOURCE_PROFILE
    ]
    assert plan.skipped_blockers[0].invocation_path == ()
    assert len(plan.canvases) == 1
    source_path = tmp_path / "input.pdf"
    output_path = tmp_path / "output.pdf"
    source_path.write_bytes(source)
    result = apply_transform(source_path, plan, output_path)
    assert result.status == "partial"
    with pytest.raises(VerificationError, match="page selection metadata"):
        apply_transform(
            source_path,
            replace(plan, skipped_pages=()),
            tmp_path / "invalid.pdf",
        )
    assert not (tmp_path / "invalid.pdf").exists()
    for name, invalid in (
        ("flag.pdf", replace(plan, allow_partial=False)),
        ("diagnostics.pdf", replace(plan, skipped_blockers=())),
    ):
        with pytest.raises(VerificationError, match="page selection metadata"):
            apply_transform(source_path, invalid, tmp_path / name)
        assert not (tmp_path / name).exists()
    with pikepdf.open(output_path) as pdf:
        assert b"0.8 g" in b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
        assert b"0.4 g" in b"".join(stream.read_bytes() for stream in pdf.pages[1].Contents)


def test_partial_mode_can_publish_identity_when_every_page_is_skipped(
    content_pdf: Build, tmp_path: Path
) -> None:
    source = content_pdf(b"0 0 0 1 k 0 0 1 1 re f")
    plan = plan_bytes(source, Invert(), TransformPolicy(allow_partial=True))

    assert plan.partial
    assert plan.unchanged
    assert plan.selected_pages == ()
    assert plan.skipped_pages == (0,)
    source_path = tmp_path / "input.pdf"
    output_path = tmp_path / "output.pdf"
    source_path.write_bytes(source)
    result = apply_transform(source_path, plan, output_path)
    assert result.status == "partial"
    assert output_path.read_bytes() == source


def test_partial_mode_stops_when_a_blocker_persists(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = content_pdf(pages=((b"0.2 g 0 0 1 1 re f",), (b"0 0 0 1 k 0 0 1 1 re f",)))
    rejected = plan_bytes(source, Invert())
    calls = 0

    def repeated(*args: object, **kwargs: object) -> TransformPlan:
        nonlocal calls
        calls += 1
        if calls > 2:
            raise AssertionError("partial planning did not converge")
        return rejected

    monkeypatch.setattr(planner, "_plan_strict_bytes", repeated)
    plan = plan_bytes(source, Invert(), TransformPolicy(allow_partial=True))

    assert calls == 2
    assert plan.rejected
    assert plan.skipped_pages == (1,)


def test_partial_mode_prepares_source_once(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = content_pdf(pages=((b"0.2 g 0 0 1 1 re f",), (b"0 0 0 1 k 0 0 1 1 re f",)))
    calls = {"inspect": 0, "interpret": 0, "decode": 0}
    for name, key in (
        ("inspect_bytes", "inspect"),
        ("interpret_document", "interpret"),
        ("_independent_decoder", "decode"),
    ):
        original = getattr(planner, name)

        def counted(
            *args: object,
            _original: Callable[..., object] = original,
            _key: str = key,
            **kwargs: object,
        ) -> object:
            calls[_key] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(planner, name, counted)

    plan = plan_bytes(source, Invert(), TransformPolicy(allow_partial=True))

    assert plan.partial
    assert plan.skipped_pages == (1,)
    assert calls == {"inspect": 1, "interpret": 1, "decode": 1}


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
    ("content", "expected"),
    [
        (
            (b"0 g 0 0 1 1 re f 0.5 sc 0 0 1 1 re f",),
            b"0 g \n1 0 0 rg\n0 0 1 1 re f\n0 g\n 0.5 sc 0 0 1 1 re f",
        ),
        (
            (b"0 0 1 1 re f 0.5 sc 0 0 1 1 re f",),
            b"\n1 0 0 rg\n0 0 1 1 re f\n0 g\n 0.5 sc 0 0 1 1 re f",
        ),
        (
            (b"/DeviceGray cs 0 0 1 1 re f 0 sc 0 0 1 1 re f",),
            b"/DeviceGray cs \n1 0 0 rg\n0 0 1 1 re f\n/DeviceGray cs\n 0 sc \n1 0 0 rg"
            b"\n0 0 1 1 re f\n/DeviceGray cs 0 sc\n",
        ),
        (
            (b"/DeviceGray cs 0.5 sc 0 sc 0 0 1 1 re f",),
            b"/DeviceGray cs 0.5 sc 0 sc \n1 0 0 rg\n0 0 1 1 re f\n/DeviceGray cs 0 sc\n",
        ),
        # The restore reassembles an instruction split across content streams.
        ((b"0", b" g 0 0 1 1 re f"), b" g \n1 0 0 rg\n0 0 1 1 re f\n0 g\n"),
    ],
)
def test_space_changes_that_later_components_rely_on_use_local_edits(
    content_pdf: Build, content: tuple[bytes, ...], expected: bytes
) -> None:
    source = content_pdf(*content)

    plan = plan_bytes(source, Replace((0, 0, 0), (255, 0, 0)))

    assert _stream(source, plan) == expected


def _resources_with(**entries: object) -> Callable[[pikepdf.Pdf], pikepdf.Dictionary]:
    def build(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        resources = pikepdf.Dictionary()
        for key, factory in entries.items():
            assert callable(factory)
            resources[f"/{key}"] = factory(pdf)
        return resources

    return build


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
        (b"/Sh0 sh", None, RejectionCode.MISSING_RESOURCE),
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


def test_repeated_page_objects_are_rejected_but_inspectable(content_pdf: Build) -> None:
    with pikepdf.open(BytesIO(content_pdf(b"0.2 g 0 0 1 1 re f"))) as pdf:
        pages = pdf.Root.Pages
        pages.Kids.append(pages.Kids[0])
        pages.Count = 2
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert())

    assert inspect_bytes(source).page_count == 2
    assert _codes(plan) == [RejectionCode.MALFORMED_INPUT]
    (blocker,) = plan.blockers
    assert blocker.page_index is None
    assert blocker.stream == inspect_bytes(source).page_refs[1]
    assert blocker.message == "page object repeats in the page tree"
    assert plan.revisions == ()

    partial = plan_bytes(source, Invert(), TransformPolicy(allow_partial=True))
    assert partial.rejected
    assert partial.blockers[0].code == RejectionCode.MALFORMED_INPUT
    assert partial.selected_pages == (0, 1)
    assert partial.skipped_pages == ()


def test_blockers_report_stream_locations(content_pdf: Build) -> None:
    plan = plan_bytes(content_pdf(b"1 g", b" 0 0 0 1 k 0 0 1 1 re f"), Invert())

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


def test_content_stream_reused_as_form_gets_one_edit() -> None:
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

    # The unused binding renders nothing; the page occurrence decides the single edit.
    assert not plan.rejected
    assert len(plan.revisions) == 1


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


def test_signed_input_is_planned(content_pdf: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    source = content_pdf(b"0 g 0 0 1 1 re f")

    def signed(data: bytes, policy: InspectionPolicy) -> DocumentInventory:
        return replace(inspect_bytes(data, policy), signed=True)

    monkeypatch.setattr("nvert.services.pdf.planner.inspect_bytes", signed)

    plan = plan_bytes(source, Invert())

    assert RejectionCode.SIGNED_INPUT not in _codes(plan)
    assert not plan.rejected, plan.blockers


def test_password_protected_input_is_rejected() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page()
    page.obj.Contents = pdf.make_stream(b"0 g 0 0 1 1 re f")
    output = BytesIO()
    pdf.save(output, encryption=pikepdf.Encryption(user="secret", owner="owner", aes=True, R=6))
    policy = TransformPolicy(inspection=InspectionPolicy(password="secret"))

    plan = plan_bytes(output.getvalue(), Invert(), policy)

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_ENCRYPTION]


def test_appearances_without_paints_need_no_edits(content_pdf: Build) -> None:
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

    assert not plan.blockers
    with pikepdf.open(BytesIO(output.getvalue())) as saved:
        contents = ObjectRef(*saved.pages[0].obj.Contents[0].objgen)
    assert {item.stream for item in plan.revisions} == {contents}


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
    page = IsolatedPage(0, spans, (op,), (), (), 0, 0, 0, (root,))
    paint = IsolatedPaint(
        1,
        "path_fill",
        -1,
        uses_fill=True,
        uses_stroke=False,
        fill_source=0,
        stroke_source=-1,
        start_span=2,
        operator_span=2,
        invocation=0,
    )
    page = replace(page, paints=(paint,))
    colors = ColorResolver(None, InspectionPolicy())
    colors._ops[(0, 0)] = _OpColor(DeviceSpace("DeviceGray"), None)
    shared = planner._Shared(planner._Tally(), colors)

    page_planner = planner._PagePlanner(page, Invert(), PaintSelector(), shared)
    page_planner.plan()

    assert [blocker.code for blocker in page_planner.blockers] == [RejectionCode.INVALID_CONTENT]
    assert page_planner.blockers[0].offset == 4
    assert page_planner.edits == []


def test_planner_rejects_overlapping_replacements() -> None:
    ref = ObjectRef(4, 0)
    edits = [planner._Edit(0, ref, 0, 1, "a", b"x", index) for index in range(2)]

    with pytest.raises(InspectionError) as error:
        planner._merge(edits)

    assert error.value.code == RejectionCode.INVALID_PLAN


def _form_pdf(content_pdf: Build) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"/X0 Do")))
    form = pdf.make_stream(b"0.2 g 0 0 1 1 re f", Type=pikepdf.Name.XObject)
    form.Subtype = pikepdf.Name.Form
    form.BBox = pikepdf.Array([0, 0, 1, 1])
    pdf.pages[0].obj.Resources.XObject = pikepdf.Dictionary(X0=form)
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def test_page_bytes_that_differ_from_independent_decoding_are_rejected(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = IndependentContentDecoder.decode_page

    def flipped(self: IndependentContentDecoder, page_index: int) -> tuple[bytes, ...]:
        return tuple(item.replace(b"0.2", b"0.3") for item in original(self, page_index))

    monkeypatch.setattr(IndependentContentDecoder, "decode_page", flipped)

    with pytest.raises(InspectionError) as error:
        plan_bytes(content_pdf(b"0.2 g 0 0 1 1 re f"), Invert())

    assert error.value.code == RejectionCode.PARSER_DISAGREEMENT


def test_form_bytes_that_differ_from_independent_decoding_are_rejected(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = IndependentContentDecoder.decode_stream

    def flipped(self: IndependentContentDecoder, ref: ObjectRef) -> bytes:
        return original(self, ref).replace(b"0.2", b"0.3")

    monkeypatch.setattr(IndependentContentDecoder, "decode_stream", flipped)

    with pytest.raises(InspectionError) as error:
        plan_bytes(_form_pdf(content_pdf), Invert())

    assert error.value.code == RejectionCode.PARSER_DISAGREEMENT


def test_form_bytes_that_match_independent_decoding_plan(content_pdf: Build) -> None:
    plan = plan_bytes(_form_pdf(content_pdf), Invert(canvas="preserve"))

    assert not plan.blockers
    assert plan.counts.paints_changed == 1
