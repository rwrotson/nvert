from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf_v2 import (
    Invert,
    PaintSelector,
    RejectionCode,
    TransformPlan,
    TransformPolicy,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf_v2.errors import InspectionError, VerificationError
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]

_RADIO_FLAG = 1 << 15


def _button(
    content_pdf: Build,
    *,
    radio: bool,
    parented: bool,
    checked: bool = True,
    default_appearance: bool = True,
) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    on = pikepdf.Name.Choice if radio else pikepdf.Name.Yes
    value = on if checked else pikepdf.Name.Off
    mk = pikepdf.Dictionary(
        BC=pikepdf.Array([0.2, 0.4, 0.6]), BG=pikepdf.Array([0.1]), CA="4", R=90
    )
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 20, 20]),
            AS=value,
            MK=mk,
        )
    )
    if parented:
        root = pdf.make_indirect(
            pikepdf.Dictionary(
                FT=pikepdf.Name.Btn,
                Ff=_RADIO_FLAG if radio else 0,
                T="Choice" if radio else "Check",
                V=value,
                DV=pikepdf.Name.Off,
                Kids=pikepdf.Array([widget]),
            )
        )
        widget.Parent = root
        widgets = [widget]
        if radio:
            other = pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Widget,
                    Rect=pikepdf.Array([25, 0, 45, 20]),
                    AS=pikepdf.Name.Off,
                    MK=pikepdf.Dictionary(BC=pikepdf.Array([]), BG=pikepdf.Array([0.3])),
                    Parent=root,
                )
            )
            root.Kids.append(other)
            widgets.append(other)
    else:
        widget.FT = pikepdf.Name.Btn
        widget.Ff = _RADIO_FLAG if radio else 0
        widget.T = "Choice" if radio else "Check"
        widget.V = value
        widget.DV = pikepdf.Name.Off
        root = widget
        widgets = [widget]
    pdf.pages[0].obj.Annots = pikepdf.Array(widgets)
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([root]))
    if default_appearance:
        pdf.Root.AcroForm.DA = pikepdf.String("/ZaDb 12 Tf 0.2 g")
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )


@pytest.mark.parametrize("radio", [False, True])
@pytest.mark.parametrize("parented", [False, True])
def test_checked_widget_mk_is_blocked_by_its_viewer_drawn_mark(
    content_pdf: Build, radio: bool, parented: bool
) -> None:
    # Without /DA, viewers draw the mark of an on state in their default color.
    source = _button(content_pdf, radio=radio, parented=parented, default_appearance=False)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert "widget button mark keeps the viewer color" in {
        blocker.message for blocker in plan.blockers
    }


@pytest.mark.parametrize("radio", [False, True])
@pytest.mark.parametrize("parented", [False, True])
def test_unchecked_widget_mk_recolors_without_changing_field_state(
    content_pdf: Build, radio: bool, parented: bool
) -> None:
    checked = False
    source = _button(content_pdf, radio=radio, parented=parented, checked=checked)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert len(plan.object_revisions) == (2 if radio and parented else 1)
    # The default appearance colors the mark a viewer draws, so each widget takes it along.
    assert all(
        [name for name, _ in revision.entries] == ["/MK", "/DA"]
        for revision in plan.object_revisions
    )
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        root = widget.Parent if parented else widget
        expected = "/Choice" if radio and checked else "/Yes" if checked else "/Off"
        assert str(root.V) == expected
        assert str(widget.AS) == expected
        assert str(root.DV) == "/Off"
        assert [float(value) for value in widget.MK.BC] == pytest.approx([0.8, 0.6, 0.4])
        assert [float(value) for value in widget.MK.BG] == pytest.approx([0.9])
        assert str(widget.MK.CA) == "4"
        assert widget.MK.R == 90
        assert str(widget.DA) == "/ZaDb 12 Tf 0.8 g"
        if radio and parented:
            other = pdf.pages[0].Annots[1]
            assert str(other.AS) == "/Off"
            assert list(other.MK.BC) == []
            assert [float(value) for value in other.MK.BG] == pytest.approx([0.7])
            assert root.Kids[1].objgen == other.objgen


@pytest.mark.parametrize("radio", [False, True])
def test_stateful_widget_mk_obeys_path_selector(content_pdf: Build, radio: bool) -> None:
    source = _button(content_pdf, radio=radio, parented=True)
    plan = plan_bytes(
        source,
        Invert(canvas="preserve"),
        TransformPolicy(selector=PaintSelector(paths=False, text=False)),
    )

    assert plan.unchanged
    verify_transform(source, source, plan)


@pytest.mark.parametrize("radio", [False, True])
def test_nested_stateful_widget_preserves_parent_links(content_pdf: Build, radio: bool) -> None:
    source = _button(content_pdf, radio=radio, parented=True, checked=False)
    with pikepdf.open(BytesIO(source)) as pdf:
        widget = pdf.pages[0].Annots[0]
        root = widget.Parent
        child = widget
        for _ in range(3):
            middle = pdf.make_indirect(pikepdf.Dictionary(Kids=pikepdf.Array([child])))
            child.Parent = middle
            child = middle
        child.Parent = root
        root.Kids[0] = child
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        root = widget.Parent.Parent.Parent.Parent
        assert root.Kids[0].objgen == widget.Parent.Parent.Parent.objgen
        assert str(root.V) == "/Off"
        assert str(widget.AS) == str(root.V)
        assert [float(value) for value in widget.MK.BG] == pytest.approx([0.9])


@pytest.mark.parametrize(
    "alteration",
    [
        "state_mismatch",
        "invalid_value",
        "invalid_default",
        "appearance",
        "middle_value",
    ],
)
def test_unqualified_stateful_widget_is_blocked(content_pdf: Build, alteration: str) -> None:
    source = _button(content_pdf, radio=False, parented=True, default_appearance=False)
    with pikepdf.open(BytesIO(source)) as pdf:
        widget = pdf.pages[0].Annots[0]
        root = widget.Parent
        if alteration == "state_mismatch":
            widget.AS = pikepdf.Name.Off
        elif alteration == "invalid_value":
            root.V = "Yes"
        elif alteration == "invalid_default":
            root.DV = "Off"
        elif alteration == "appearance":
            widget.AP = pikepdf.Dictionary()
        else:
            middle = pdf.make_indirect(
                pikepdf.Dictionary(Kids=pikepdf.Array([widget]), V=pikepdf.Name.Yes)
            )
            middle.Parent = root
            root.Kids = pikepdf.Array([middle])
            widget.Parent = middle
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert RejectionCode.UNSUPPORTED_ANNOTATION_COLOR in {blocker.code for blocker in plan.blockers}
    with pytest.raises(VerificationError, match=r"widget|appearance"):
        verify_transform(source, source, replace(plan, blockers=()))


def test_radio_widget_rejects_state_outside_field_value(content_pdf: Build) -> None:
    source = _button(content_pdf, radio=True, parented=True)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[1].AS = pikepdf.Name.Other
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert RejectionCode.UNSUPPORTED_ANNOTATION_COLOR in {blocker.code for blocker in plan.blockers}


def test_widget_inspection_rejects_non_name_state(content_pdf: Build) -> None:
    source = _button(content_pdf, radio=False, parented=True)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].AS = "Yes"
        output = BytesIO()
        pdf.save(output)

    with pytest.raises(InspectionError, match="appearance state is not a name"):
        plan_bytes(output.getvalue(), Invert(canvas="preserve"))


def test_stateful_widget_contract_rejects_changed_selection(content_pdf: Build) -> None:
    source = _button(content_pdf, radio=False, parented=True, checked=False)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    revision = plan.object_revisions[0]
    wrong = replace(
        plan,
        object_revisions=(replace(revision, entries=(*revision.entries, ("/AS", b"/Yes"))),),
    )

    with pytest.raises(VerificationError):
        verify_transform(source, _candidate(source, wrong), wrong)


@pytest.mark.parametrize("radio", [False, True])
def test_checked_widget_with_a_default_appearance_recolors_its_mark(
    content_pdf: Build, radio: bool
) -> None:
    source = _button(content_pdf, radio=radio, parented=False)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert str(pdf.pages[0].Annots[0].DA) == "/ZaDb 12 Tf 0.8 g"


def test_invisible_buttons_are_skipped(content_pdf: Build) -> None:
    pdf = pikepdf.open(
        BytesIO(_button(content_pdf, radio=True, parented=False, default_appearance=False))
    )
    pdf.pages[0].Annots[0].Rect = pikepdf.Array([0, 0, 0, 0])
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert plan.unchanged, plan.blockers
    verify_transform(source, source, plan)
