from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest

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
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]


def _annotated(
    content_pdf: Build, subtype: str = "Link", *, appearance: bool = False, gray: bool = False
) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    annotation = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name(f"/{subtype}"),
        Rect=pikepdf.Array([0, 0, 10, 10]),
        C=pikepdf.Array([0.2] if gray else [0.2, 0.4, 0.6]),
    )
    if subtype == "Link":
        annotation.A = pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.org")
    else:
        annotation.IC = pikepdf.Array([0.1] if gray else [0.1, 0.3, 0.5])
    if appearance:
        form = pdf.make_stream(b"0.2 0.4 0.6 RG 0 0 m 1 1 l S")
        form.Type = pikepdf.Name.XObject
        form.Subtype = pikepdf.Name.Form
        form.BBox = pikepdf.Array([0, 0, 1, 1])
        annotation.AP = pikepdf.Dictionary(N=form)
    pdf.pages[0].obj.Annots = pikepdf.Array([pdf.make_indirect(annotation)])
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def test_page_selection_recolors_only_selected_annotation(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(_annotated(content_pdf)))
    second = pdf.add_blank_page(page_size=(100, 100))
    second.obj.Contents = pdf.make_stream(b"")
    second.obj.Annots = pikepdf.Array(
        [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Link,
                    Rect=pikepdf.Array([0, 0, 10, 10]),
                    C=pikepdf.Array([0.2, 0.4, 0.6]),
                    A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.org"),
                )
            )
        ]
    )
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(pages=(0,)))

    assert not plan.rejected, plan.blockers
    assert plan.affected_pages == (0,)
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pytest.raises(VerificationError):
        verify_transform(source, candidate, replace(plan, selected_pages=(1,)))
    with pikepdf.open(BytesIO(candidate)) as updated:
        assert [float(value) for value in updated.pages[0].obj.Annots[0].C] != [0.2, 0.4, 0.6]
        assert [float(value) for value in updated.pages[1].obj.Annots[0].C] == [0.2, 0.4, 0.6]


def test_page_selection_rejects_annotation_shared_with_unselected_page(
    content_pdf: Build,
) -> None:
    pdf = pikepdf.open(BytesIO(_annotated(content_pdf)))
    second = pdf.add_blank_page(page_size=(100, 100))
    second.obj.Annots = pikepdf.Array([pdf.pages[0].obj.Annots[0]])
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"), TransformPolicy(pages=(0,)))

    assert plan.rejected
    assert RejectionCode.UNSAFE_RESOURCE_ISOLATION in [item.code for item in plan.blockers]


def _appearance_only(
    content_pdf: Build,
    normal: bytes,
    rollover: bytes | None = None,
    down: bytes | None = None,
    subtype: str = "Link",
) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"0.2 g 0 0 1 1 re f")))

    def form(content: bytes) -> pikepdf.Stream:
        return pdf.make_stream(
            content,
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
        )

    appearance = pikepdf.Dictionary(N=form(normal))
    if rollover is not None:
        appearance.R = form(rollover)
    if down is not None:
        appearance.D = form(down)
    annotation = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name(f"/{subtype}"),
        Rect=pikepdf.Array([0, 0, 1, 1]),
        AP=appearance,
    )
    if subtype == "Widget":
        annotation.FT = pikepdf.Name.Btn
    annotation = pdf.make_indirect(annotation)
    pdf.pages[0].obj.Annots = pikepdf.Array([annotation])
    if subtype == "Widget":
        pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([annotation]))
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def test_page_selection_skips_unsupported_appearance_on_unselected_page(
    content_pdf: Build,
) -> None:
    pdf = pikepdf.open(BytesIO(_appearance_only(content_pdf, b"0.2 0.4 0.6 RG 0 0 m 1 1 l S")))
    second = pdf.add_blank_page(page_size=(100, 100))
    unsupported = pdf.make_stream(b"0.1 g 0 0 1 1 re f q")
    unsupported.Type = pikepdf.Name.XObject
    unsupported.Subtype = pikepdf.Name.Form
    unsupported.BBox = pikepdf.Array([0, 0, 1, 1])
    second.obj.Annots = pikepdf.Array(
        [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Link,
                    Rect=pikepdf.Array([0, 0, 1, 1]),
                    AP=pikepdf.Dictionary(N=unsupported),
                )
            )
        ]
    )
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(pages=(0,)))

    assert not plan.rejected, plan.blockers
    assert plan.affected_pages == (0,)
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pytest.raises(VerificationError):
        verify_transform(source, candidate, replace(plan, selected_pages=(1,)))

    partial = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(allow_partial=True))
    assert partial.partial
    assert partial.skipped_pages == (1,)
    assert partial.affected_pages == (0,)
    verify_transform(
        source,
        append_content_batch_revision(
            source,
            partial.input_sha256,
            partial.revisions,
            object_revisions=partial.object_revisions,
        ),
        partial,
    )


def _stateful_appearance(content_pdf: Build, *, widget: bool = False) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))

    def form(color: bytes) -> pikepdf.Stream:
        return pdf.make_stream(
            color + b" G 0 0 1 1 re S",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
        )

    appearance = pikepdf.Dictionary(
        N=pikepdf.Dictionary(Off=form(b"0.1"), On=form(b"0.2")),
        R=pikepdf.Dictionary(Off=form(b"0.3"), On=form(b"0.4")),
        D=pikepdf.Dictionary(Off=form(b"0.5"), On=form(b"0.6")),
    )
    annotation = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name.Widget if widget else pikepdf.Name.Link,
        Rect=pikepdf.Array([0, 0, 1, 1]),
        AP=appearance,
        AS=pikepdf.Name.On,
    )
    if widget:
        annotation.FT = pikepdf.Name.Btn
        annotation.V = pikepdf.Name.On
    annotation = pdf.make_indirect(annotation)
    pdf.pages[0].obj.Annots = pikepdf.Array([annotation])
    if widget:
        pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([annotation]))
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize(
    "content",
    [b"q Q", b"% no paint\r\nq % nested\nQ", b" \x00\tq\fQ\r\n"],
)
def test_nonpainting_appearance_does_not_block_page_recolor(
    content_pdf: Build, content: bytes
) -> None:
    source = _appearance_only(content_pdf, content)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected
    assert plan.counts.paints_changed == 1
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Annots[0].AP.N.read_bytes() == content


@pytest.mark.parametrize("content", [b"q", b"Q", b"qQ", b"q 0 g Q", b"q 0 0 1 1 re f Q"])
def test_other_appearance_programs_remain_blocked(content_pdf: Build, content: bytes) -> None:
    source = _appearance_only(content_pdf, content)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert RejectionCode.UNSUPPORTED_ANNOTATION_APPEARANCE in {
        blocker.code for blocker in plan.blockers
    }


def test_rollover_appearance_is_checked_even_if_normal_is_nonpainting(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"q Q", b"0 g 0 0 1 1 re f q Q")

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert RejectionCode.UNSUPPORTED_ANNOTATION_APPEARANCE in {
        blocker.code for blocker in plan.blockers
    }


def test_direct_link_appearance_states_recolor_independently(content_pdf: Build) -> None:
    source = _appearance_only(
        content_pdf,
        b"0.2 G 0 0 1 1 re S",
        b"0.3 0.4 0.5 rg 0 0 1 1 re f",
        b"0.6 G 0 0 1 1 re S",
    )
    with pikepdf.open(BytesIO(source)) as pdf:
        original_refs = tuple(pdf.pages[0].Annots[0].AP[key].objgen for key in ("/N", "/R", "/D"))

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert len(plan.object_revisions) == 3
    assert plan.affected_pages == (0,)
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        appearance = pdf.pages[0].Annots[0].AP
        assert tuple(appearance[key].objgen for key in ("/N", "/R", "/D")) == original_refs
        assert appearance.N.read_bytes() == b"0.8 G 0 0 1 1 re S"
        assert appearance.R.read_bytes() == b"0.7 0.6 0.5 rg 0 0 1 1 re f"
        assert appearance.D.read_bytes() == b"0.4 G 0 0 1 1 re S"


def test_nonpainting_normal_and_painted_rollover_are_supported(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"q Q", b"0.2 G 0 0 1 1 re S")
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert len(plan.object_revisions) == 1
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Annots[0].AP.N.read_bytes() == b"q Q"
        assert pdf.pages[0].Annots[0].AP.R.read_bytes() == b"0.8 G 0 0 1 1 re S"


@pytest.mark.parametrize("widget", [False, True])
def test_named_appearance_states_recolor_and_keep_selection(
    content_pdf: Build, widget: bool
) -> None:
    source = _stateful_appearance(content_pdf, widget=widget)
    with pikepdf.open(BytesIO(source)) as pdf:
        original_refs = {
            (kind, state): pdf.pages[0].Annots[0].AP[kind][state].objgen
            for kind in ("/N", "/R", "/D")
            for state in ("/Off", "/On")
        }

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert len(plan.object_revisions) == 5
    assert plan.affected_pages == (0,)
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        annotation = pdf.pages[0].Annots[0]
        assert str(annotation.AS) == "/On"
        if widget:
            assert str(annotation.V) == "/On"
        for kind, colors in (
            ("/N", (b"0.9", b"0.8")),
            ("/R", (b"0.7", b"0.6")),
            ("/D", (b"0.5", b"0.4")),
        ):
            for state, color in zip(("/Off", "/On"), colors, strict=True):
                assert annotation.AP[kind][state].objgen == original_refs[(kind, state)]
                assert annotation.AP[kind][state].read_bytes() == color + b" G 0 0 1 1 re S"


def test_widget_stateful_appearance_rejects_mismatched_value(content_pdf: Build) -> None:
    source = _stateful_appearance(content_pdf, widget=True)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].V = pikepdf.Name.Off
        output = BytesIO()
        pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))

    assert plan.rejected


@pytest.mark.parametrize("case", ["missing_state", "mixed_kinds", "shared_stream"])
def test_unqualified_named_appearance_states_remain_blocked(content_pdf: Build, case: str) -> None:
    with pikepdf.open(BytesIO(_stateful_appearance(content_pdf))) as pdf:
        annotation = pdf.pages[0].Annots[0]
        if case == "missing_state":
            annotation.AS = pikepdf.Name.Missing
        elif case == "mixed_kinds":
            annotation.AP.R = annotation.AP.R.On
        else:
            annotation.AP.N.On = annotation.AP.N.Off
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))

    assert RejectionCode.UNSUPPORTED_ANNOTATION_APPEARANCE in {
        blocker.code for blocker in plan.blockers
    }


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"0.2 G 0 0 1 1 re S", b"0.8 G 0 0 1 1 re S"),
        (b"0.2 0.4 0.6 rg 0 0 1 1 re f", b"0.8 0.6 0.4 rg 0 0 1 1 re f"),
    ],
)
def test_static_link_appearance_is_recolored_and_verified(
    content_pdf: Build, content: bytes, expected: bytes
) -> None:
    source = _appearance_only(content_pdf, content)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert len(plan.object_revisions) == 1
    assert plan.affected_pages == (0,)
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Annots[0].AP.N.read_bytes() == expected


@pytest.mark.parametrize("subtype", ["Square", "Circle", "Widget"])
def test_static_shape_appearance_is_recolored(content_pdf: Build, subtype: str) -> None:
    source = _appearance_only(content_pdf, b"0.2 0.4 0.6 rg 0 0 1 1 re f", subtype=subtype)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Annots[0].AP.N.read_bytes() == b"0.8 0.6 0.4 rg 0 0 1 1 re f"


@pytest.mark.parametrize(
    "case",
    [
        "text_field",
        "appearance_characteristics",
        "default_appearance",
        "border_style",
        "parent_field",
        "stored_value",
    ],
)
def test_other_widget_appearances_remain_blocked(content_pdf: Build, case: str) -> None:
    source = _appearance_only(content_pdf, b"0.2 g 0 0 1 1 re f", subtype="Widget")
    with pikepdf.open(BytesIO(source)) as pdf:
        widget = pdf.pages[0].Annots[0]
        if case == "text_field":
            widget.FT = pikepdf.Name.Tx
        elif case == "appearance_characteristics":
            widget.MK = pikepdf.Dictionary(BG=pikepdf.Array([0.2]))
        elif case == "default_appearance":
            widget.DA = pikepdf.String("0.2 g")
        elif case == "border_style":
            widget.BS = pikepdf.Dictionary(W=1)
        elif case == "parent_field":
            widget.Parent = pdf.make_indirect(pikepdf.Dictionary(FT=pikepdf.Name.Btn))
        else:
            widget.V = pikepdf.Name.Off
        output = BytesIO()
        pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))

    assert plan.rejected


def test_saved_graphics_state_appearance_recolors_line(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"q 0.2 0.4 0.6 RG 0 0 m 1 1 l S Q")
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Annots[0].AP.N.read_bytes() == b"q 0.8 0.6 0.4 RG 0 0 m 1 1 l S Q"


def test_multiple_appearance_paints_recolor_independently(content_pdf: Build) -> None:
    source = _appearance_only(
        content_pdf,
        b"q 0.2 g 0 0 1 1 re f 0.3 0.4 0.5 RG 0 0 m 1 1 l S 0.6 g 0 0 1 1 re f Q",
    )
    plan = plan_bytes(source, Replace((51, 51, 51), (255, 255, 255)))

    assert not plan.rejected, plan.blockers
    assert len(plan.object_revisions) == 1
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Annots[0].AP.N.read_bytes() == (
            b"q 1 g 0 0 1 1 re f 0.3 0.4 0.5 RG 0 0 m 1 1 l S 0.6 g 0 0 1 1 re f Q"
        )


def test_curved_appearance_and_even_odd_fill_are_recolored(content_pdf: Build) -> None:
    source = _appearance_only(
        content_pdf,
        b"0.2 g 0 0 1 1 re 0.2 0.2 0.6 0.6 re f* 0.3 G 0 0 m 0 1 1 1 1 0 c 1 -1 0 -1 0 0 c h S",
        subtype="Circle",
    )
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Annots[0].AP.N.read_bytes() == (
            b"0.8 g 0 0 1 1 re 0.2 0.2 0.6 0.6 re f* 0.7 G 0 0 m 0 1 1 1 1 0 c 1 -1 0 -1 0 0 c h S"
        )


def test_multiple_appearance_paints_verify_every_color(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"0.2 g 0 0 1 1 re f 0.3 G 0 0 1 1 re S")
    plan = plan_bytes(source, Invert(canvas="preserve"))
    revision = plan.object_revisions[0]
    wrong = replace(
        plan,
        object_revisions=(replace(revision, decoded=b"0.8 g 0 0 1 1 re f 0.3 G 0 0 1 1 re S"),),
    )
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )

    with pytest.raises(VerificationError, match="appearance color differs"):
        verify_transform(source, candidate, wrong)


@pytest.mark.parametrize(
    "content",
    [
        b"0.2 g 0 0 1 1 re f 0.3 G 0 0 1 1 re",
        b"0.2 g 0 0 1 1 re f q 0.3 G 0 0 1 1 re S Q",
        b" ".join([b"0.2 g 0 0 1 1 re f"] * 17),
    ],
)
def test_unqualified_multiple_appearance_paints_remain_blocked(
    content_pdf: Build, content: bytes
) -> None:
    source = _appearance_only(content_pdf, content)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert RejectionCode.UNSUPPORTED_ANNOTATION_APPEARANCE in {
        blocker.code for blocker in plan.blockers
    }


@pytest.mark.parametrize("wrong_content", [b"0.7 G 0 0 1 1 re S", b"0.8 G 0 0 2 1 re S"])
def test_appearance_verifier_rejects_wrong_color_or_geometry(
    content_pdf: Build, wrong_content: bytes
) -> None:
    source = _appearance_only(content_pdf, b"0.2 G 0 0 1 1 re S")
    plan = plan_bytes(source, Invert(canvas="preserve"))
    revision = plan.object_revisions[0]
    wrong = replace(
        plan,
        object_revisions=(replace(revision, decoded=wrong_content),),
    )
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )

    with pytest.raises(VerificationError, match="appearance color differs"):
        verify_transform(source, candidate, wrong)


def test_gray_appearance_can_expand_to_rgb(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"0.2 G 0 0 1 1 re S")
    plan = plan_bytes(source, SetColor((255, 0, 128)))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Annots[0].AP.N.read_bytes().startswith(b"1 0 0.501961 RG ")


def test_unselected_appearance_color_stays_unchanged(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"0.2 G 0 0 1 1 re S")
    plan = plan_bytes(source, Replace((0, 0, 0), (255, 255, 255)))

    assert plan.unchanged
    verify_transform(source, source, plan)


@pytest.mark.parametrize(
    "content",
    [b"0.2 G 0 0 1 1 re S q Q", b"0.2 G 0 0 1 1 re f", b"1.2 G 0 0 1 1 re S"],
)
def test_unsupported_painted_appearance_remains_blocked(content_pdf: Build, content: bytes) -> None:
    source = _appearance_only(content_pdf, content)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert RejectionCode.UNSUPPORTED_ANNOTATION_APPEARANCE in {
        blocker.code for blocker in plan.blockers
    }


def test_profile_remapped_appearance_is_blocked(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"0.2 G 0 0 1 1 re S")
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.Root.OutputIntents = pikepdf.Array([pikepdf.Dictionary(S=pikepdf.Name.GTS_PDFX)])
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))

    assert RejectionCode.UNSUPPORTED_ANNOTATION_APPEARANCE in {
        blocker.code for blocker in plan.blockers
    }


@pytest.mark.parametrize("subtype", ["Link", "Square", "Circle"])
def test_static_annotation_colors_are_revised_and_verified(
    content_pdf: Build, subtype: str
) -> None:
    source = _annotated(content_pdf, subtype)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert len(plan.object_revisions) == 1
    assert plan.affected_pages == (0,)
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        annotation = pdf.pages[0].Annots[0]
        assert [float(value) for value in annotation.C] == pytest.approx([0.8, 0.6, 0.4])
        if subtype == "Link":
            assert str(annotation.A.URI) == "https://example.org"
        else:
            assert [float(value) for value in annotation.IC] == pytest.approx([0.9, 0.7, 0.5])


@pytest.mark.parametrize("subtype", ["Link", "Square", "Circle"])
def test_gray_annotation_colors_invert_in_own_space(content_pdf: Build, subtype: str) -> None:
    source = _annotated(content_pdf, subtype, gray=True)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        annotation = pdf.pages[0].Annots[0]
        assert [float(value) for value in annotation.C] == pytest.approx([0.8])
        if subtype != "Link":
            assert [float(value) for value in annotation.IC] == pytest.approx([0.9])


def test_gray_annotation_can_expand_to_rgb_for_non_gray_target(content_pdf: Build) -> None:
    source = _annotated(content_pdf, "Square", gray=True)
    plan = plan_bytes(source, SetColor((255, 0, 128)))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        annotation = pdf.pages[0].Annots[0]
        assert [float(value) for value in annotation.C] == pytest.approx(
            [1, 0, 128 / 255], abs=1e-6
        )
        assert [float(value) for value in annotation.IC] == pytest.approx(
            [1, 0, 128 / 255], abs=1e-6
        )


def test_gray_annotation_contract_rejects_wrong_color_family(content_pdf: Build) -> None:
    source = _annotated(content_pdf, gray=True)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    wrong = replace(
        plan,
        object_revisions=(replace(plan.object_revisions[0], entries=(("/C", b"[0.8 0.8 0.8]"),)),),
    )
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )
    with pytest.raises(VerificationError, match="annotation color differs"):
        verify_transform(source, candidate, wrong)


def test_annotation_color_follows_selector_and_replace(content_pdf: Build) -> None:
    source = _annotated(content_pdf, "Square")
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    assert not plan_bytes(source, Invert(canvas="preserve"), policy).object_revisions

    plan = plan_bytes(source, Replace((51, 102, 153), (255, 0, 0)))
    assert not plan.rejected
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/C"]


def test_annotation_color_replace_without_match_is_unchanged(content_pdf: Build) -> None:
    source = _annotated(content_pdf)
    plan = plan_bytes(source, Replace((0, 0, 0), (255, 255, 255)))
    assert plan.unchanged
    verify_transform(source, source, plan)


@pytest.mark.parametrize("subtype", ["Link", "Square", "Circle"])
def test_transparent_annotation_colors_stay_unchanged(content_pdf: Build, subtype: str) -> None:
    source = _annotated(content_pdf, subtype)
    with pikepdf.open(BytesIO(source)) as pdf:
        annotation = pdf.pages[0].Annots[0]
        annotation.C = pikepdf.Array([])
        if subtype != "Link":
            annotation.IC = pikepdf.Array([])
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert plan.unchanged
    verify_transform(source, source, plan)


@pytest.mark.parametrize("transparent", ["/C", "/IC"])
def test_transparent_square_color_preserves_other_color(
    content_pdf: Build, transparent: str
) -> None:
    source = _annotated(content_pdf, "Square")
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0][transparent] = pikepdf.Array([])
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    expected_name = "/IC" if transparent == "/C" else "/C"
    assert [name for name, _ in plan.object_revisions[0].entries] == [expected_name]
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert list(pdf.pages[0].Annots[0][transparent]) == []


def test_annotation_contract_rejects_color_on_transparent_entry(content_pdf: Build) -> None:
    source = _annotated(content_pdf, "Square")
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].C = pikepdf.Array([])
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    revised = plan.object_revisions[0]
    wrong = replace(
        plan,
        object_revisions=(replace(revised, entries=(("/C", b"[0]"), *revised.entries)),),
    )
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )
    with pytest.raises(VerificationError, match="transparent annotation color changed"):
        verify_transform(source, candidate, wrong)


def test_annotation_color_contract_rejects_forged_target(content_pdf: Build) -> None:
    source = _annotated(content_pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    wrong = replace(
        plan,
        object_revisions=(replace(plan.object_revisions[0], entries=(("/C", b"[0 0 0]"),)),),
    )
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )
    with pytest.raises(VerificationError, match="annotation color differs"):
        verify_transform(source, candidate, wrong)


def test_annotation_color_contract_requires_revision(content_pdf: Build) -> None:
    source = _annotated(content_pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    missing = replace(plan, object_revisions=())
    with pytest.raises(VerificationError, match="annotation color differs"):
        verify_transform(source, source, missing)


@pytest.mark.parametrize("subtype", ["Link", "Square", "Circle"])
def test_annotation_color_and_appearance_recolor_together(content_pdf: Build, subtype: str) -> None:
    source = _annotated(content_pdf, subtype, appearance=True)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert len(plan.object_revisions) == 2
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        annotation = pdf.pages[0].Annots[0]
        assert [float(value) for value in annotation.C] == pytest.approx([0.8, 0.6, 0.4])
        assert annotation.AP.N.read_bytes() == b"0.8 0.6 0.4 RG 0 0 m 1 1 l S"
        if subtype == "Link":
            assert str(annotation.A.URI) == "https://example.org"
        else:
            assert [float(value) for value in annotation.IC] == pytest.approx([0.9, 0.7, 0.5])


def test_annotation_with_unsupported_appearance_is_blocked(content_pdf: Build) -> None:
    source = _annotated(content_pdf, appearance=True)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].AP.N.write(b"0.2 g 0 0 1 1 re f 0 0 m 1 1 l S")
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert RejectionCode.UNSUPPORTED_ANNOTATION_APPEARANCE in {
        blocker.code for blocker in plan.blockers
    }


def test_malformed_annotation_color_is_blocked(content_pdf: Build) -> None:
    source = _annotated(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].C = pikepdf.Array([0.2, 0.4])
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


@pytest.mark.parametrize("color", [[0.2, pikepdf.Name.Bad, 0.6], [0.2, 1.2, 0.6]])
def test_invalid_annotation_color_component_is_blocked(
    content_pdf: Build, color: list[object]
) -> None:
    source = _annotated(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].C = pikepdf.Array(color)
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


def test_dynamic_annotation_action_is_blocked(content_pdf: Build) -> None:
    source = _annotated(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].A = pikepdf.Dictionary(
            S=pikepdf.Name.JavaScript, JS="app.alert('changed')"
        )
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]
