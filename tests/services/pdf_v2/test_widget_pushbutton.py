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
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]

_PUSHBUTTON_FLAG = 1 << 16
_RADIO_FLAG = 1 << 15


def _pushbutton(content_pdf: Build) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    button = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 50, 20]),
            FT=pikepdf.Name.Btn,
            Ff=_PUSHBUTTON_FLAG,
            T="Open",
            MK=pikepdf.Dictionary(
                BC=pikepdf.Array([0.2, 0.4, 0.6]), BG=pikepdf.Array([0.1]), CA="Open"
            ),
            A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.test/"),
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([button])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([button]))
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _parented_pushbutton(
    content_pdf: Build, *, form_appearance: bool = False, depth: int = 1
) -> bytes:
    source = _pushbutton(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        button = pdf.pages[0].Annots[0]
        child = button
        for level in range(depth):
            parent = pdf.make_indirect(pikepdf.Dictionary(Kids=pikepdf.Array([child])))
            if level == depth - 1:
                parent.FT = pikepdf.Name.Btn
                parent.Ff = _PUSHBUTTON_FLAG
                parent.T = "Open"
            child.Parent = parent
            child = parent
        del button["/FT"]
        del button["/Ff"]
        del button["/T"]
        pdf.Root.AcroForm.Fields = pikepdf.Array([child])
        if form_appearance:
            pdf.Root.AcroForm.DA = pikepdf.String("/Helv 12 Tf 0.2 g")
        output = BytesIO()
        pdf.save(output)
    return output.getvalue()


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )


def test_pushbutton_mk_recolors_and_preserves_action_and_caption(content_pdf: Build) -> None:
    source = _pushbutton(content_pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/MK"]

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        button = pdf.pages[0].Annots[0]
        assert [float(value) for value in button.MK.BC] == pytest.approx([0.8, 0.6, 0.4])
        assert [float(value) for value in button.MK.BG] == pytest.approx([0.9])
        assert str(button.MK.CA) == "Open"
        assert str(button.A.URI) == "https://example.test/"
        assert button.Ff == _PUSHBUTTON_FLAG
        assert "/V" not in button
        assert pdf.Root.AcroForm.Fields[0].objgen == button.objgen


def test_pushbutton_mk_obeys_path_selector(content_pdf: Build) -> None:
    source = _pushbutton(content_pdf)
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    assert plan.unchanged
    verify_transform(source, source, plan)


@pytest.mark.parametrize("form_appearance", [False, True])
def test_parented_pushbutton_mk_recolors_without_text_override(
    content_pdf: Build, form_appearance: bool
) -> None:
    source = _parented_pushbutton(content_pdf, form_appearance=form_appearance)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/MK"]
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        button = pdf.pages[0].Annots[0]
        parent = button.Parent
        assert [float(value) for value in button.MK.BC] == pytest.approx([0.8, 0.6, 0.4])
        assert [float(value) for value in button.MK.BG] == pytest.approx([0.9])
        assert str(button.MK.CA) == "Open"
        assert str(button.A.URI) == "https://example.test/"
        assert "/DA" not in button
        assert parent.Ff == _PUSHBUTTON_FLAG
        assert pdf.Root.AcroForm.Fields[0].objgen == parent.objgen
        assert parent.Kids[0].objgen == button.objgen


def test_parented_pushbutton_mk_obeys_path_selector(content_pdf: Build) -> None:
    source = _parented_pushbutton(content_pdf, form_appearance=True)
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    assert plan.unchanged
    verify_transform(source, source, plan)


@pytest.mark.parametrize("depth", [3, 31])
def test_nested_pushbutton_mk_preserves_field_tree(content_pdf: Build, depth: int) -> None:
    source = _parented_pushbutton(content_pdf, form_appearance=True, depth=depth)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/MK"]
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        button = pdf.pages[0].Annots[0]
        root = button
        for _ in range(depth):
            root = root.Parent
        assert [float(value) for value in button.MK.BC] == pytest.approx([0.8, 0.6, 0.4])
        assert str(button.A.URI) == "https://example.test/"
        assert "/DA" not in button
        assert root.Ff == _PUSHBUTTON_FLAG
        assert pdf.Root.AcroForm.Fields[0].objgen == root.objgen


@pytest.mark.parametrize(
    "alteration",
    ["too_deep", "middle_value", "middle_flags", "middle_type", "broken_kids", "cycle"],
)
def test_unqualified_nested_pushbutton_is_blocked(content_pdf: Build, alteration: str) -> None:
    source = _parented_pushbutton(content_pdf, depth=32 if alteration == "too_deep" else 3)
    if alteration != "too_deep":
        with pikepdf.open(BytesIO(source)) as pdf:
            nearest = pdf.pages[0].Annots[0].Parent
            middle = nearest.Parent
            if alteration == "middle_value":
                middle.V = pikepdf.Name.Yes
            elif alteration == "middle_flags":
                middle.Ff = _PUSHBUTTON_FLAG
            elif alteration == "middle_type":
                middle.FT = pikepdf.Name.Tx
            elif alteration == "broken_kids":
                middle.Kids = pikepdf.Array([])
            else:
                root = middle.Parent
                root.Parent = nearest
                nearest.Kids.append(root)
            output = BytesIO()
            pdf.save(output)
        source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]
    with pytest.raises(VerificationError, match="widget"):
        verify_transform(source, source, replace(plan, blockers=()))


@pytest.mark.parametrize("alteration", ["checkbox", "radio", "value", "child_state", "dynamic"])
def test_unqualified_parented_pushbutton_is_blocked(content_pdf: Build, alteration: str) -> None:
    source = _parented_pushbutton(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        button = pdf.pages[0].Annots[0]
        parent = button.Parent
        if alteration == "checkbox":
            parent.Ff = 0
        elif alteration == "radio":
            parent.Ff = _PUSHBUTTON_FLAG | _RADIO_FLAG
        elif alteration == "value":
            parent.V = pikepdf.Name.Yes
        elif alteration == "child_state":
            button.AS = pikepdf.Name.Off
        else:
            parent.AA = pikepdf.Dictionary()
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]
    with pytest.raises(VerificationError, match="widget"):
        verify_transform(output.getvalue(), output.getvalue(), replace(plan, blockers=()))


@pytest.mark.parametrize("alteration", ["checkbox", "radio", "value", "state", "da"])
def test_unqualified_button_is_blocked(content_pdf: Build, alteration: str) -> None:
    source = _pushbutton(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        button = pdf.pages[0].Annots[0]
        if alteration == "checkbox":
            button.Ff = 0
        elif alteration == "radio":
            button.Ff = _PUSHBUTTON_FLAG | _RADIO_FLAG
        elif alteration == "value":
            button.V = pikepdf.Name.Yes
        elif alteration == "state":
            button.AS = pikepdf.Name.Off
        else:
            button.DA = pikepdf.String("/Helv 12 Tf 0.2 g")
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


def test_pushbutton_contract_rejects_changed_caption(content_pdf: Build) -> None:
    source = _pushbutton(content_pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    revised = plan.object_revisions[0]
    raw = revised.entries[0][1].replace(b"/CA (Open)", b"/CA (Close)")
    assert raw != revised.entries[0][1]
    wrong = replace(plan, object_revisions=(replace(revised, entries=(("/MK", raw),)),))
    with pytest.raises(VerificationError, match="characteristics changed"):
        verify_transform(source, _candidate(source, wrong), wrong)
