from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest

from nvert.services.pdf_v2 import (
    Background,
    Invert,
    PaintSelector,
    RejectionCode,
    Replace,
    SetColor,
    TransformPlan,
    TransformPolicy,
    apply_transform,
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


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    assert not plan.rejected, plan.blockers
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )


def _form(pdf: pikepdf.Pdf, content: bytes, **entries: object) -> pikepdf.Stream:
    entries.setdefault("BBox", pikepdf.Array([0, 0, 1, 1]))
    return pdf.make_stream(content, Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form, **entries)


def _saved(pdf: pikepdf.Pdf) -> bytes:
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _appearance_only(
    content_pdf: Build,
    normal: bytes,
    rollover: bytes | None = None,
    down: bytes | None = None,
    subtype: str = "Link",
) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"0.2 g 0 0 1 1 re f")))
    appearance = pikepdf.Dictionary(N=_form(pdf, normal))
    if rollover is not None:
        appearance.R = _form(pdf, rollover)
    if down is not None:
        appearance.D = _form(pdf, down)
    annotation = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name(f"/{subtype}"),
            Rect=pikepdf.Array([0, 0, 1, 1]),
            AP=appearance,
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([annotation])
    return _saved(pdf)


def _appearance(pdf: pikepdf.Pdf, index: int = 0, kind: str = "/N") -> bytes:
    return bytes(pdf.pages[index].Annots[0].AP[kind].read_bytes())


def test_page_selection_skips_unsupported_appearance_on_unselected_page(
    content_pdf: Build,
) -> None:
    pdf = pikepdf.open(BytesIO(_appearance_only(content_pdf, b"0.2 0.4 0.6 RG 0 0 m 1 1 l S")))
    second = pdf.add_blank_page(page_size=(100, 100))
    state = pikepdf.Dictionary(Type=pikepdf.Name.ExtGState, BM=pikepdf.Name.Multiply)
    multiply = _form(
        pdf,
        b"/G0 gs 0.1 g 0 0 1 1 re f",
        Resources=pikepdf.Dictionary(ExtGState=pikepdf.Dictionary(G0=state)),
    )
    second.obj.Annots = pikepdf.Array(
        [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Link,
                    Rect=pikepdf.Array([0, 0, 1, 1]),
                    AP=pikepdf.Dictionary(N=multiply),
                )
            )
        ]
    )
    source = _saved(pdf)

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(pages=(0,)))

    assert plan.affected_pages == (0,)
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pytest.raises(VerificationError):
        verify_transform(source, candidate, replace(plan, selected_pages=(1,)))
    partial = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(allow_partial=True))
    assert partial.skipped_pages == (1,)
    assert {item.code for item in partial.skipped_blockers} == {
        RejectionCode.UNSUPPORTED_BLEND_MODE
    }
    verify_transform(source, _candidate(source, partial), partial)


@pytest.mark.parametrize("content", [b"q Q", b"% no paint\r\nq % nested\nQ", b""])
def test_nonpainting_appearance_stays_unchanged(content_pdf: Build, content: bytes) -> None:
    source = _appearance_only(content_pdf, content)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert plan.counts.paints_changed == 1
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert _appearance(pdf) == content


def test_appearance_entries_recolor_independently(content_pdf: Build) -> None:
    source = _appearance_only(
        content_pdf,
        b"0.2 G 0 0 1 1 re S",
        b"0.3 0.4 0.5 rg 0 0 1 1 re f",
        b"q 0.6 G 0 0 m 1 1 l S Q",
    )

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert len(plan.revisions) == 4
    assert plan.affected_pages == (0,)
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert _appearance(pdf) == b"0.8 G 0 0 1 1 re S"
        assert _appearance(pdf, kind="/R") == b"0.7 0.6 0.5 rg 0 0 1 1 re f"
        assert _appearance(pdf, kind="/D") == b"q 0.4 G 0 0 m 1 1 l S Q"


def _checkbox(content_pdf: Build, value: str = "/On") -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    appearance = pikepdf.Dictionary(
        N=pikepdf.Dictionary(
            Off=_form(pdf, b"0.1 G 0 0 1 1 re S"), On=_form(pdf, b"0.2 g 0 0 1 1 re f")
        ),
        D=pikepdf.Dictionary(Off=_form(pdf, b"0.5 G 0 0 1 1 re S"), On=_form(pdf, b"0.6 g")),
    )
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 1, 1]),
            FT=pikepdf.Name.Btn,
            V=pikepdf.Name(value),
            AS=pikepdf.Name.On,
            MK=pikepdf.Dictionary(BC=pikepdf.Array([0.2])),
            AP=appearance,
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]))
    return _saved(pdf)


@pytest.mark.parametrize("value", ["/On", "/Off"])
def test_every_checkbox_state_recolors_with_its_characteristics(
    content_pdf: Build, value: str
) -> None:
    source = _checkbox(content_pdf, value)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        assert str(widget.AS) == "/On"
        assert widget.AP.N.Off.read_bytes() == b"0.9 G 0 0 1 1 re S"
        assert widget.AP.N.On.read_bytes() == b"0.8 g 0 0 1 1 re f"
        assert widget.AP.D.Off.read_bytes() == b"0.5 G 0 0 1 1 re S"
        assert [float(item) for item in widget.MK.BC] == pytest.approx([0.8])


def _text_field(content_pdf: Build, appearance: bytes, default: bytes) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica
        )
    )
    form = _form(
        pdf,
        appearance,
        Resources=pikepdf.Dictionary(Font=pikepdf.Dictionary(Helv=font)),
        BBox=pikepdf.Array([0, 0, 50, 10]),
    )
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([10, 10, 60, 20]),
            FT=pikepdf.Name.Tx,
            DA=pikepdf.String(default),
            MK=pikepdf.Dictionary(BG=pikepdf.Array([1, 1, 0])),
            AP=pikepdf.Dictionary(N=form),
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]))
    return _saved(pdf)


def test_text_field_appearance_and_defaults_recolor_together(content_pdf: Build) -> None:
    source = _text_field(
        content_pdf,
        b"1 1 0 rg 0 0 50 10 re f /Tx BMC q BT /Helv 9 Tf 0.1 0.2 0.3 rg 2 2 Td (Hi) Tj ET Q EMC",
        b"/Helv 9 Tf 0.1 0.2 0.3 rg",
    )

    plan = plan_bytes(source, Invert(canvas="preserve"))

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        assert widget.AP.N.read_bytes() == (
            b"0 0 1 rg 0 0 50 10 re f /Tx BMC q BT /Helv 9 Tf 0.9 0.8 0.7 rg 2 2 Td (Hi) Tj ET Q"
            b" EMC"
        )
        assert bytes(widget.DA) == b"/Helv 9 Tf 0.9 0.8 0.7 rg"
        assert [float(item) for item in widget.MK.BG] == pytest.approx([0, 0, 1])


def test_text_field_with_unsupported_defaults_is_blocked(content_pdf: Build) -> None:
    source = _text_field(content_pdf, b"0 g 0 0 1 1 re f", b"/Helv 0 Tf 0 0 0 0 k")

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert [item.code for item in plan.blockers] == [RejectionCode.UNSUPPORTED_ANNOTATION_COLOR]


def test_appearance_colors_of_other_subtypes_recolor_their_typed_colors(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"0.2 0.4 0.6 rg 0 0 1 1 re f", subtype="Text")
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].C = pikepdf.Array([0.2, 0.4, 0.6])
        source = _saved(pdf)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        annotation = pdf.pages[0].Annots[0]
        assert [float(item) for item in annotation.C] == pytest.approx([0.8, 0.6, 0.4])
        assert _appearance(pdf) == b"0.8 0.6 0.4 rg 0 0 1 1 re f"


def test_appearance_blend_modes_block_like_page_content(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(_appearance_only(content_pdf, b"", subtype="Highlight")))
    state = pikepdf.Dictionary(Type=pikepdf.Name.ExtGState, BM=pikepdf.Name.Multiply)
    pdf.pages[0].Annots[0].AP.N = _form(
        pdf,
        b"/G0 gs 1 1 0 rg 0 0 1 1 re f",
        Resources=pikepdf.Dictionary(ExtGState=pikepdf.Dictionary(G0=state)),
    )

    plan = plan_bytes(_saved(pdf), Invert(canvas="preserve"))

    assert RejectionCode.UNSUPPORTED_BLEND_MODE in {item.code for item in plan.blockers}


def test_appearances_never_use_page_resources(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(_appearance_only(content_pdf, b"/G0 gs 0 0 1 1 re f")))
    pdf.pages[0].Resources.ExtGState = pikepdf.Dictionary(
        G0=pikepdf.Dictionary(Type=pikepdf.Name.ExtGState)
    )

    plan = plan_bytes(_saved(pdf), Invert(canvas="preserve"))

    assert RejectionCode.MISSING_RESOURCE in {item.code for item in plan.blockers}


def test_forms_inside_appearances_are_recolored(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(_appearance_only(content_pdf, b"")))
    inner = _form(pdf, b"0.2 g 0 0 1 1 re f")
    pdf.pages[0].Annots[0].AP.N = _form(
        pdf, b"/Fm Do", Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=inner))
    )
    source = _saved(pdf)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as updated:
        assert updated.pages[0].Annots[0].AP.N.Resources.XObject.Fm.read_bytes() == (
            b"0.8 g 0 0 1 1 re f"
        )


def test_initial_colors_inside_appearances_use_local_edits(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"0 0 1 1 re S")

    plan = plan_bytes(source, Invert(canvas="preserve"))

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert _appearance(pdf) == b"\n1 G\n0 0 1 1 re S\n0 G\n"


def test_shared_appearances_are_revised_once(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(_appearance_only(content_pdf, b"0.2 G 0 0 1 1 re S")))
    first = pdf.pages[0].Annots[0]
    second = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Link,
            Rect=pikepdf.Array([5, 5, 6, 6]),
            AP=pikepdf.Dictionary(N=first.AP.N),
        )
    )
    pdf.pages[0].Annots.append(second)
    source = _saved(pdf)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert len(plan.revisions) == 2
    verify_transform(source, _candidate(source, plan), plan)


def test_appearances_shared_with_an_unselected_page_are_rejected(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(_appearance_only(content_pdf, b"0.2 G 0 0 1 1 re S")))
    second = pdf.add_blank_page(page_size=(100, 100))
    second.obj.Annots = pikepdf.Array(
        [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Link,
                    Rect=pikepdf.Array([0, 0, 1, 1]),
                    AP=pikepdf.Dictionary(N=pdf.pages[0].Annots[0].AP.N),
                )
            )
        ]
    )

    plan = plan_bytes(_saved(pdf), Invert(canvas="preserve"), TransformPolicy(pages=(0,)))

    assert [item.code for item in plan.blockers] == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]


def test_appearances_never_classify_the_page_background(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    pdf.pages[0].obj.Annots = pikepdf.Array(
        [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Square,
                    Rect=pikepdf.Array([0, 0, 100, 100]),
                    AP=pikepdf.Dictionary(N=_form(pdf, b"1 g 0 0 1 1 re f")),
                )
            )
        ]
    )
    source = _saved(pdf)

    plan = plan_bytes(source, Invert())

    assert [item.kind for item in plan.backgrounds] == ["implicit"]
    assert len(plan.canvases) == 1
    assert plan_bytes(source, Background((10, 20, 30))).counts.paints_changed == 0


def test_appearance_verifier_rejects_a_wrong_color(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"0.2 G 0 0 1 1 re S")
    plan = plan_bytes(source, Invert(canvas="preserve"))
    revision = next(item for item in plan.revisions if len(item.patches) == 1)
    wrong = replace(
        plan,
        revisions=tuple(
            replace(item, patches=(replace(item.patches[0], replacement=b"0.7"),))
            if item is revision
            else item
            for item in plan.revisions
        ),
    )

    with pytest.raises(VerificationError, match="paint color differs"):
        verify_transform(source, _candidate(source, wrong), wrong)


def test_gray_appearance_can_expand_to_rgb(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"0.2 G 0 0 1 1 re S")
    plan = plan_bytes(source, SetColor((255, 0, 128)))

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert _appearance(pdf).startswith(b"1 0 0.501961 RG ")


def test_unselected_appearance_color_stays_unchanged(content_pdf: Build) -> None:
    source = _appearance_only(content_pdf, b"0.2 G 0 0 1 1 re S")
    plan = plan_bytes(source, Replace((0, 0, 0), (255, 255, 255)))

    assert plan.unchanged
    verify_transform(source, source, plan)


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

    assert len(plan.object_revisions) == 1
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        annotation = pdf.pages[0].Annots[0]
        assert [float(value) for value in annotation.C] == pytest.approx([0.8, 0.6, 0.4])
        assert annotation.AP.N.read_bytes() == b"0.8 0.6 0.4 RG 0 0 m 1 1 l S"
        if subtype == "Link":
            assert str(annotation.A.URI) == "https://example.org"
        else:
            assert [float(value) for value in annotation.IC] == pytest.approx([0.9, 0.7, 0.5])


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


def test_color_changing_annotation_action_is_blocked(content_pdf: Build) -> None:
    source = _annotated(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].A = pikepdf.Dictionary(
            S=pikepdf.Name.JavaScript, JS="this.getAnnots()[0].strokeColor = color.red;"
        )
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


def test_appearances_without_a_form_subtype_are_published(
    content_pdf: Build, tmp_path: Path
) -> None:
    pdf = pikepdf.open(BytesIO(_appearance_only(content_pdf, b"")))
    pdf.pages[0].Annots[0].AP.N = pdf.make_stream(
        b"0.2 g 0 0 1 1 re f", BBox=pikepdf.Array([0, 0, 1, 1])
    )
    source = tmp_path / "source.pdf"
    source.write_bytes(_saved(pdf))

    plan = plan_bytes(source.read_bytes(), Invert(canvas="preserve"))
    result = apply_transform(source, plan, tmp_path / "output.pdf")

    assert result.status == "complete"
    with pikepdf.open(tmp_path / "output.pdf") as updated:
        assert _appearance(updated) == b"0.8 g 0 0 1 1 re f"
