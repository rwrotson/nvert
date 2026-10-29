from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest
from pypdf.generic import ArrayObject, DictionaryObject, NameObject

from nvert.services.pdf_v2 import (
    Invert,
    PaintSelector,
    RejectionCode,
    Replace,
    SetColor,
    TransformPlan,
    TransformPolicy,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.types import ObjectRef, ObjectRevision
from nvert.services.pdf_v2.verify_annotations import _check_widget_colors
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]


def _widget(
    content_pdf: Build,
    *,
    transparent_border: bool = False,
    indirect_mk: bool = False,
    appearance: str | None = "/Helv 12 Tf 0.5 g",
) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    mk = pikepdf.Dictionary(
        BC=pikepdf.Array([] if transparent_border else [0.2, 0.4, 0.6]),
        BG=pikepdf.Array([0.1]),
        R=90,
    )
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 50, 20]),
            FT=pikepdf.Name.Tx,
            T="Name",
            V="Ada",
            MK=pdf.make_indirect(mk) if indirect_mk else mk,
        )
    )
    if appearance is not None:
        widget.DA = pikepdf.String(appearance)
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(
        Fields=pikepdf.Array([widget]), DA=pikepdf.String("/Helv 12 Tf 0 g")
    )
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )


def _parented_widget(
    content_pdf: Build,
    *,
    parent_appearance: str | None,
    depth: int = 1,
    nearest_appearance: str | None = None,
) -> bytes:
    source = _widget(content_pdf, appearance=None)
    with pikepdf.open(BytesIO(source)) as pdf:
        widget = pdf.pages[0].Annots[0]
        del widget["/MK"]
        child = widget
        for level in range(depth):
            parent = pdf.make_indirect(pikepdf.Dictionary(Kids=pikepdf.Array([child])))
            if level == depth - 1:
                parent.FT = pikepdf.Name.Tx
                parent.T = "Name"
                parent.V = "Ada"
                if parent_appearance is not None:
                    parent.DA = pikepdf.String(parent_appearance)
            elif level == 0 and nearest_appearance is not None:
                parent.DA = pikepdf.String(nearest_appearance)
            child.Parent = parent
            child = parent
        del widget["/FT"]
        del widget["/T"]
        del widget["/V"]
        pdf.Root.AcroForm.Fields = pikepdf.Array([child])
        output = BytesIO()
        pdf.save(output)
    return output.getvalue()


def _parented_widget_with_mk(content_pdf: Build, *, depth: int = 1) -> bytes:
    source = _parented_widget(content_pdf, parent_appearance="/Helv 12 Tf 0.2 g", depth=depth)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].MK = pikepdf.Dictionary(
            BC=pikepdf.Array([0.2, 0.4, 0.6]), BG=pikepdf.Array([]), R=90
        )
        output = BytesIO()
        pdf.save(output)
    return output.getvalue()


def test_direct_widget_mk_colors_are_revised_without_field_changes(content_pdf: Build) -> None:
    source = _widget(content_pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/MK"]
    assert plan.affected_pages == (0,)

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        assert [float(value) for value in widget.MK.BC] == pytest.approx([0.8, 0.6, 0.4])
        assert [float(value) for value in widget.MK.BG] == pytest.approx([0.9])
        assert widget.MK.R == 90
        assert str(widget.V) == "Ada"
        assert pdf.Root.AcroForm.Fields[0].objgen == widget.objgen


def test_transparent_widget_border_stays_transparent(content_pdf: Build) -> None:
    source = _widget(content_pdf, transparent_border=True)
    plan = plan_bytes(source, SetColor((255, 0, 128)))
    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        mk = pdf.pages[0].Annots[0].MK
        assert list(mk.BC) == []
        assert [float(value) for value in mk.BG] == pytest.approx([1, 0, 128 / 255], abs=1e-6)


def test_widget_mk_follows_path_selector_and_replace(content_pdf: Build) -> None:
    source = _widget(content_pdf)
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    assert plan_bytes(source, Invert(canvas="preserve"), policy).unchanged

    plan = plan_bytes(source, Replace((51, 102, 153), (255, 0, 0)))
    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        mk = pdf.pages[0].Annots[0].MK
        assert [float(value) for value in mk.BC] == pytest.approx([1, 0, 0])
        assert [float(value) for value in mk.BG] == pytest.approx([0.1])


def test_widget_mk_without_matching_color_is_unchanged(content_pdf: Build) -> None:
    source = _widget(content_pdf)
    plan = plan_bytes(source, Replace((0, 0, 0), (255, 255, 255)))
    assert plan.unchanged
    verify_transform(source, source, plan)


def test_widget_mk_with_only_background_recolors(content_pdf: Build) -> None:
    source = _widget(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        del pdf.pages[0].Annots[0].MK["/BC"]
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        mk = pdf.pages[0].Annots[0].MK
        assert "/BC" not in mk
        assert [float(value) for value in mk.BG] == pytest.approx([0.9])


def test_widget_mk_without_colors_is_unchanged(content_pdf: Build) -> None:
    source = _widget(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        mk = pdf.pages[0].Annots[0].MK
        del mk["/BC"]
        del mk["/BG"]
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert plan.unchanged
    verify_transform(source, source, plan)


def test_widget_mk_and_default_appearance_share_a_revision(content_pdf: Build) -> None:
    source = _widget(content_pdf, appearance="/Helv 12 Tf 0.2 g")
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/MK", "/DA"]
    assert plan.affected_pages == (0,)

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        assert str(widget.DA) == "/Helv 12 Tf 0.8 g"
        assert [float(value) for value in widget.MK.BG] == pytest.approx([0.9])
        assert str(widget.V) == "Ada"
        assert str(pdf.Root.AcroForm.DA) == "/Helv 12 Tf 0 g"


def _alter_widget_parent_link(pdf: pikepdf.Pdf, alteration: str) -> None:
    widget = pdf.pages[0].Annots[0]
    if alteration == "broken_ancestor":
        widget.Parent.Parent = pdf.make_indirect(pikepdf.Dictionary(FT=pikepdf.Name.Tx))
    elif alteration == "direct_parent":
        widget.Parent = pikepdf.Array([1])
    else:
        widget.Parent = pdf.make_indirect(pikepdf.Array([1]))


def _alter_widget_parent_field(pdf: pikepdf.Pdf, alteration: str) -> None:
    parent = pdf.pages[0].Annots[0].Parent
    if alteration == "unregistered":
        pdf.Root.AcroForm.Fields = pikepdf.Array([])
    elif alteration == "missing_kid":
        parent.Kids = pikepdf.Array([])
    elif alteration == "dynamic":
        parent.AA = _color_script()
    elif alteration == "bad_da":
        parent.DA = pikepdf.String("/Helv 12 Tf 0.2 0.4 0.6 0 k")
    elif alteration == "indirect_da":
        parent.DA = pdf.make_indirect(pikepdf.String("/Helv 12 Tf 0.2 g"))
    elif alteration == "wrong_ft":
        parent.FT = pikepdf.Name.Btn
        pdf.pages[0].Annots[0].MK = pikepdf.Dictionary(BC=pikepdf.Array([0.2]))
    elif alteration == "no_ft":
        del parent["/FT"]
    else:
        _alter_widget_parent_link(pdf, alteration)


@pytest.mark.parametrize(
    ("paths", "text", "expected"),
    [(False, True, ["/DA"]), (True, False, ["/MK"]), (False, False, [])],
)
def test_widget_selectors_keep_mk_and_default_appearance_independent(
    content_pdf: Build, paths: bool, text: bool, expected: list[str]
) -> None:
    source = _widget(content_pdf, appearance="0.2 0.4 0.6 rg /Helv 12 Tf")
    policy = TransformPolicy(selector=PaintSelector(paths=paths, text=text))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    assert not plan.rejected, plan.blockers
    if not expected:
        assert plan.unchanged
        verify_transform(source, source, plan)
        return
    assert [name for name, _ in plan.object_revisions[0].entries] == expected
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        assert str(widget.DA) == (
            "0.8 0.6 0.4 rg /Helv 12 Tf" if text else "0.2 0.4 0.6 rg /Helv 12 Tf"
        )
        assert [float(value) for value in widget.MK.BG] == pytest.approx([0.9] if paths else [0.1])


def test_widget_default_appearance_without_mk_recolors(content_pdf: Build) -> None:
    source = _widget(content_pdf, appearance="/Helv 12 Tf 0.2 g")
    with pikepdf.open(BytesIO(source)) as pdf:
        del pdf.pages[0].Annots[0]["/MK"]
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, SetColor((255, 0, 128)))
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/DA"]
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert str(pdf.pages[0].Annots[0].DA) == "/Helv 12 Tf 1 0 0.501961 rg"


@pytest.mark.parametrize("indirect_form", [False, True])
def test_inherited_widget_appearance_adds_field_override(
    content_pdf: Build, indirect_form: bool
) -> None:
    source = _widget(content_pdf, appearance=None)
    if indirect_form:
        with pikepdf.open(BytesIO(source)) as pdf:
            pdf.Root.AcroForm = pdf.make_indirect(pdf.Root.AcroForm)
            output = BytesIO()
            pdf.save(output)
        source = output.getvalue()
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/DA"]
    assert plan.affected_pages == (0,)

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        assert str(widget.DA) == "/Helv 12 Tf 1 g"
        assert str(pdf.Root.AcroForm.DA) == "/Helv 12 Tf 0 g"
        assert str(widget.V) == "Ada"


@pytest.mark.parametrize("second_appearance", [None, "/Helv 12 Tf 0.5 g"])
def test_inherited_widget_appearance_isolates_fields(
    content_pdf: Build, second_appearance: str | None
) -> None:
    source = _widget(content_pdf, appearance=None)
    with pikepdf.open(BytesIO(source)) as pdf:
        second_field = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Widget,
                Rect=pikepdf.Array([60, 0, 110, 20]),
                FT=pikepdf.Name.Tx,
                T="Second",
                V="Bee",
            )
        )
        if second_appearance is not None:
            second_field.DA = pikepdf.String(second_appearance)
        pdf.pages[0].obj.Annots.append(second_field)
        pdf.Root.AcroForm.Fields.append(second_field)
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    assert not plan.rejected, plan.blockers
    assert len(plan.object_revisions) == (2 if second_appearance is None else 1)

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        first, second_widget = pdf.pages[0].Annots
        assert str(first.DA) == "/Helv 12 Tf 1 g"
        assert str(second_widget.DA) == (
            "/Helv 12 Tf 1 g" if second_appearance is None else second_appearance
        )
        assert str(second_widget.V) == "Bee"
        assert str(pdf.Root.AcroForm.DA) == "/Helv 12 Tf 0 g"


def test_inherited_widget_appearance_obeys_text_selector(content_pdf: Build) -> None:
    source = _widget(content_pdf, appearance=None)
    policy = TransformPolicy(selector=PaintSelector(paths=False, text=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    assert plan.unchanged
    verify_transform(source, source, plan)


@pytest.mark.parametrize("parent_appearance", ["/Helv 12 Tf 0.2 g", None])
def test_parented_widget_appearance_adds_child_override(
    content_pdf: Build, parent_appearance: str | None
) -> None:
    source = _parented_widget(content_pdf, parent_appearance=parent_appearance)
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/DA"]
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        parent = widget.Parent
        assert str(widget.DA) == (
            "/Helv 12 Tf 0.8 g" if parent_appearance is not None else "/Helv 12 Tf 1 g"
        )
        if parent_appearance is not None:
            assert str(parent.DA) == parent_appearance
        assert str(parent.V) == "Ada"
        assert pdf.Root.AcroForm.Fields[0].objgen == parent.objgen
        assert parent.Kids[0].objgen == widget.objgen


@pytest.mark.parametrize(
    ("nearest_appearance", "root_appearance", "expected"),
    [
        ("/Helv 12 Tf 0.4 g", "/Helv 12 Tf 0.2 g", "/Helv 12 Tf 0.6 g"),
        (None, "/Helv 12 Tf 0.2 g", "/Helv 12 Tf 0.8 g"),
        (None, None, "/Helv 12 Tf 1 g"),
    ],
)
def test_nested_widget_appearance_uses_nearest_default(
    content_pdf: Build,
    nearest_appearance: str | None,
    root_appearance: str | None,
    expected: str,
) -> None:
    source = _parented_widget(
        content_pdf,
        parent_appearance=root_appearance,
        depth=3,
        nearest_appearance=nearest_appearance,
    )
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == ["/DA"]
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        nearest = widget.Parent
        middle = nearest.Parent
        root = middle.Parent
        assert str(widget.DA) == expected
        if nearest_appearance is not None:
            assert str(nearest.DA) == nearest_appearance
        if root_appearance is not None:
            assert str(root.DA) == root_appearance
        assert str(root.V) == "Ada"
        assert pdf.Root.AcroForm.Fields[0].objgen == root.objgen


def test_nested_widget_appearance_accepts_depth_limit(content_pdf: Build) -> None:
    source = _parented_widget(content_pdf, parent_appearance="/Helv 12 Tf 0.2 g", depth=31)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


@pytest.mark.parametrize("alteration", ["too_deep", "missing_middle_kid", "middle_action", "cycle"])
def test_unqualified_nested_widget_appearance_is_blocked(
    content_pdf: Build, alteration: str
) -> None:
    source = _parented_widget(
        content_pdf,
        parent_appearance="/Helv 12 Tf 0.2 g",
        depth=32 if alteration == "too_deep" else 3,
    )
    if alteration != "too_deep":
        with pikepdf.open(BytesIO(source)) as pdf:
            nearest = pdf.pages[0].Annots[0].Parent
            middle = nearest.Parent
            if alteration == "missing_middle_kid":
                middle.Kids = pikepdf.Array([])
            elif alteration == "middle_action":
                middle.AA = _color_script()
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


def test_parented_widget_appearance_obeys_text_selector(content_pdf: Build) -> None:
    source = _parented_widget(content_pdf, parent_appearance="/Helv 12 Tf 0.2 g")
    policy = TransformPolicy(selector=PaintSelector(paths=False, text=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    assert plan.unchanged
    verify_transform(source, source, plan)


@pytest.mark.parametrize(
    "alteration",
    [
        "unregistered",
        "missing_kid",
        "dynamic",
        "bad_da",
        "indirect_da",
        "wrong_ft",
        "broken_ancestor",
        "no_ft",
        "direct_parent",
        "parent_array",
    ],
)
def test_unqualified_parented_widget_appearance_is_blocked(
    content_pdf: Build, alteration: str
) -> None:
    source = _parented_widget(content_pdf, parent_appearance="/Helv 12 Tf 0.2 g")
    with pikepdf.open(BytesIO(source)) as pdf:
        _alter_widget_parent_field(pdf, alteration)
        output = BytesIO()
        if alteration == "unregistered":
            with pytest.warns(pikepdf.PageCopyWarning):
                pdf.save(output)
        else:
            pdf.save(output)
    policy = TransformPolicy(selector=PaintSelector(paths=alteration == "wrong_ft"))
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"), policy)
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]
    with pytest.raises(VerificationError, match=r"widget|default appearance"):
        verify_transform(output.getvalue(), output.getvalue(), replace(plan, blockers=()))


@pytest.mark.parametrize(
    ("paths", "text", "expected_entries"),
    [(True, True, ["/MK", "/DA"]), (True, False, ["/MK"]), (False, True, ["/DA"])],
)
def test_parented_widget_mk_and_appearance_follow_selectors(
    content_pdf: Build, paths: bool, text: bool, expected_entries: list[str]
) -> None:
    source = _parented_widget_with_mk(content_pdf, depth=3)
    policy = TransformPolicy(selector=PaintSelector(paths=paths, text=text))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    assert not plan.rejected, plan.blockers
    assert [name for name, _ in plan.object_revisions[0].entries] == expected_entries
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        root = widget.Parent.Parent.Parent
        assert [float(value) for value in widget.MK.BC] == pytest.approx(
            [0.8, 0.6, 0.4] if paths else [0.2, 0.4, 0.6]
        )
        assert list(widget.MK.BG) == []
        assert widget.MK.R == 90
        assert (str(widget.DA) if "/DA" in widget else None) == (
            "/Helv 12 Tf 0.8 g" if text else None
        )
        assert str(root.DA) == "/Helv 12 Tf 0.2 g"
        assert str(root.V) == "Ada"


def test_parented_widget_mk_requires_qualified_field_tree(content_pdf: Build) -> None:
    source = _parented_widget_with_mk(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Annots[0].Parent.FT = pikepdf.Name.Btn
        output = BytesIO()
        pdf.save(output)
    policy = TransformPolicy(selector=PaintSelector(text=False))
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"), policy)
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


def test_unregistered_widget_field_is_blocked(content_pdf: Build) -> None:
    source = _widget(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.Root.AcroForm.Fields = pikepdf.Array([])
        output = BytesIO()
        with pytest.warns(pikepdf.PageCopyWarning):
            pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


def test_widget_mk_contract_rejects_changed_rotation(content_pdf: Build) -> None:
    source = _widget(content_pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    raw = plan.object_revisions[0].entries[0][1].replace(b"/R 90", b"/R 180")
    assert raw != plan.object_revisions[0].entries[0][1]
    wrong = replace(
        plan, object_revisions=(replace(plan.object_revisions[0], entries=(("/MK", raw),)),)
    )
    with pytest.raises(VerificationError, match="characteristics changed"):
        verify_transform(source, _candidate(source, wrong), wrong)


@pytest.mark.parametrize("raw", [b"42", b"<< /BC [0.8 0.6 0.4] /BG [0.9] /R 90 /CA (x) >>"])
def test_widget_mk_contract_rejects_changed_structure(content_pdf: Build, raw: bytes) -> None:
    source = _widget(content_pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    wrong = replace(
        plan, object_revisions=(replace(plan.object_revisions[0], entries=(("/MK", raw),)),)
    )
    with pytest.raises(VerificationError, match="widget appearance characteristics"):
        verify_transform(source, _candidate(source, wrong), wrong)


def test_widget_color_verifier_rejects_missing_dictionary_or_entry() -> None:
    source = DictionaryObject({NameObject("/BC"): ArrayObject()})
    with pytest.raises(VerificationError, match="direct dictionaries"):
        _check_widget_colors(source, ArrayObject(), Invert(canvas="preserve"))
    with pytest.raises(VerificationError, match="keys changed"):
        _check_widget_colors(source, DictionaryObject(), Invert(canvas="preserve"))


def test_widget_mk_contract_rejects_forged_color(content_pdf: Build) -> None:
    source = _widget(content_pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    raw = plan.object_revisions[0].entries[0][1].replace(b"[0.9]", b"[0]")
    assert raw != plan.object_revisions[0].entries[0][1]
    wrong = replace(
        plan, object_revisions=(replace(plan.object_revisions[0], entries=(("/MK", raw),)),)
    )
    with pytest.raises(VerificationError, match="widget color differs"):
        verify_transform(source, _candidate(source, wrong), wrong)


def test_widget_default_appearance_contract_rejects_font_change(content_pdf: Build) -> None:
    source = _widget(content_pdf, appearance="/Helv 12 Tf 0.2 g")
    plan = plan_bytes(source, Invert(canvas="preserve"))
    revision = plan.object_revisions[0]
    wrong = replace(
        plan,
        object_revisions=(
            replace(
                revision,
                entries=(revision.entries[0], ("/DA", b"<2f463220313220546620302e382067>")),
            ),
        ),
    )
    with pytest.raises(VerificationError, match="changed its instructions"):
        verify_transform(source, _candidate(source, wrong), wrong)


def test_inherited_widget_appearance_contract_requires_override(content_pdf: Build) -> None:
    source = _widget(content_pdf, appearance=None)
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    missing = replace(plan, object_revisions=())
    with pytest.raises(VerificationError, match="annotation color differs"):
        verify_transform(source, source, missing)


def test_parented_widget_appearance_contract_requires_override(content_pdf: Build) -> None:
    source = _parented_widget(content_pdf, parent_appearance="/Helv 12 Tf 0.2 g")
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)
    missing = replace(plan, object_revisions=())
    with pytest.raises(VerificationError, match="annotation color differs"):
        verify_transform(source, source, missing)


def test_widget_mk_contract_rejects_new_color_on_transparent_border(content_pdf: Build) -> None:
    source = _widget(content_pdf, transparent_border=True)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    raw = plan.object_revisions[0].entries[0][1].replace(b"/BC [ ]", b"/BC [0]")
    assert raw != plan.object_revisions[0].entries[0][1]
    wrong = replace(
        plan, object_revisions=(replace(plan.object_revisions[0], entries=(("/MK", raw),)),)
    )
    with pytest.raises(VerificationError, match="transparent widget color changed"):
        verify_transform(source, _candidate(source, wrong), wrong)


@pytest.mark.parametrize(
    "alteration",
    ["cmyk", "form_action", "dynamic_xfa", "parent", "button"],
)
def test_unqualified_widget_mk_is_blocked(content_pdf: Build, alteration: str) -> None:
    source = _widget(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        widget = pdf.pages[0].Annots[0]
        if alteration == "cmyk":
            widget.MK.BC = pikepdf.Array([0.2, 0.3, 0.4, 0.5])
        elif alteration == "dynamic_xfa":
            pdf.Root.AcroForm.XFA = pikepdf.String("dynamic")
            pdf.Root.AcroForm.Fields = pikepdf.Array([])
            widget.AP = pikepdf.Dictionary(N=pdf.make_stream(b"", Subtype=pikepdf.Name.Form))
            widget.AP.N.BBox = pikepdf.Array([0, 0, 1, 1])
        elif alteration == "form_action":
            pdf.Root.AcroForm.AA = _color_script()
        elif alteration == "parent":
            widget.Parent = pdf.make_indirect(pikepdf.Dictionary(FT=pikepdf.Name.Tx))
        elif alteration == "button":
            widget.FT = pikepdf.Name.Btn
        output = BytesIO()
        if alteration == "dynamic_xfa":
            with pytest.warns(pikepdf.PageCopyWarning):
                pdf.save(output)
        else:
            pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert {blocker.code for blocker in plan.blockers} == {
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    }


def _color_script() -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        K=pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS="event.target.fillColor = color.red;")
    )


@pytest.mark.parametrize("alteration", ["static_xfa", "need_appearances", "safe_actions"])
def test_widget_form_features_are_qualified(content_pdf: Build, alteration: str) -> None:
    source = _widget(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        widget = pdf.pages[0].Annots[0]
        if alteration == "static_xfa":
            pdf.Root.AcroForm.XFA = pikepdf.String("<xdp/>")
        elif alteration == "need_appearances":
            pdf.Root.AcroForm.NeedAppearances = True
        else:
            widget.A = pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS="app.alert(1);")
            widget.AA = pikepdf.Dictionary(
                F=pikepdf.Dictionary(
                    S=pikepdf.Name.JavaScript, JS='AFNumber_Format(2, 0, 0, 0, "\\u20ac", false);'
                ),
                D=pikepdf.Dictionary(S=pikepdf.Name.ResetForm),
            )
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    if alteration == "static_xfa":
        with pikepdf.open(BytesIO(candidate)) as pdf:
            assert "/XFA" not in pdf.Root.AcroForm
        kept = replace(plan, object_revisions=plan.object_revisions[:-1])
        with pytest.raises(VerificationError, match="keeps its XFA form"):
            verify_transform(source, _candidate(source, kept), kept)


@pytest.mark.parametrize(
    "script",
    [
        "event.target.textColor = color.red;",
        'this["fill" + "Color"] = 1;',
        'AFNumber_Format(2, 0, 1, 0, "", true);',
        "eval(code);",
    ],
)
def test_widget_actions_are_blocked(content_pdf: Build, script: str) -> None:
    source = _widget(content_pdf)
    with pikepdf.open(BytesIO(source)) as pdf:
        widget = pdf.pages[0].Annots[0]
        widget.AA = pikepdf.Dictionary(F=pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS=script))
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


@pytest.mark.parametrize("appearance", ["/Helv 12 Tf 0.2 0.4 0.6 0 k", "/CS0 cs 1 sc /Helv 12 Tf"])
def test_unqualified_widget_default_appearance_is_blocked(
    content_pdf: Build, appearance: str
) -> None:
    source = _widget(content_pdf, appearance=appearance)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


@pytest.mark.parametrize("alteration", ["indirect", "unregistered"])
def test_widget_default_appearance_requires_direct_qualified_field(
    content_pdf: Build, alteration: str
) -> None:
    source = _widget(content_pdf, appearance="/Helv 12 Tf 0.2 g")
    with pikepdf.open(BytesIO(source)) as pdf:
        del pdf.pages[0].Annots[0]["/MK"]
        if alteration == "indirect":
            pdf.pages[0].Annots[0].DA = pdf.make_indirect(pikepdf.String("/Helv 12 Tf 0.2 g"))
        else:
            pdf.Root.AcroForm.Fields = pikepdf.Array([])
        output = BytesIO()
        if alteration == "unregistered":
            with pytest.warns(pikepdf.PageCopyWarning):
                pdf.save(output)
        else:
            pdf.save(output)
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


@pytest.mark.parametrize("appearance", ["/Helv 12 Tf 0.2 0.4 0.6 0 k", "indirect"])
def test_unqualified_inherited_widget_appearance_is_blocked(
    content_pdf: Build, appearance: str
) -> None:
    source = _widget(content_pdf, appearance=None)
    with pikepdf.open(BytesIO(source)) as pdf:
        value = pikepdf.String("/Helv 12 Tf 0.2 g" if appearance == "indirect" else appearance)
        pdf.Root.AcroForm.DA = pdf.make_indirect(value) if appearance == "indirect" else value
        output = BytesIO()
        pdf.save(output)
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"), policy)
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_ANNOTATION_COLOR
    ]


def _bordered(content_pdf: Build, style: str) -> bytes:
    with pikepdf.open(BytesIO(_widget(content_pdf))) as pdf:
        pdf.pages[0].Annots[0].BS = pikepdf.Dictionary(S=pikepdf.Name(f"/{style}"), W=2)
        output = BytesIO()
        pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize("style", ["B", "I"])
def test_beveled_or_inset_widget_mk_is_blocked(content_pdf: Build, style: str) -> None:
    plan = plan_bytes(_bordered(content_pdf, style), Invert(canvas="preserve"))

    assert [blocker.message for blocker in plan.blockers] == [
        "widget border shades derive from its colors"
    ]


@pytest.mark.parametrize("style", ["S", "D", "U"])
def test_flat_widget_border_styles_recolor(content_pdf: Build, style: str) -> None:
    source = _bordered(content_pdf, style)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers

    verify_transform(source, _candidate(source, plan), plan)


def test_verifier_rejects_a_beveled_widget_mk_revision(content_pdf: Build) -> None:
    source = _bordered(content_pdf, "B")
    plan = plan_bytes(source, Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Annots[0].objgen)
    mk = b"<< /BC [0.8 0.6 0.4] /BG [0.9] /R 90 >>"
    forged = replace(plan, blockers=(), object_revisions=(ObjectRevision(ref, (("/MK", mk),)),))

    with pytest.raises(VerificationError, match="border shades"):
        verify_transform(source, _candidate(source, forged), forged)


def test_indirect_widget_mk_is_written_directly(content_pdf: Build) -> None:
    source = _widget(content_pdf, indirect_mk=True)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        mk = pdf.pages[0].Annots[0].MK
        assert not mk.is_indirect
        assert [float(item) for item in mk.BC] == pytest.approx([0.8, 0.6, 0.4])


def test_indirect_widget_mk_of_an_encrypted_file_is_blocked(content_pdf: Build) -> None:
    with pikepdf.open(BytesIO(_widget(content_pdf, indirect_mk=True))) as pdf:
        output = BytesIO()
        pdf.save(output, encryption=pikepdf.Encryption(owner="owner", user="", R=6))
    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))
    assert [item.message for item in plan.blockers] == [
        "indirect widget appearance characteristics of an encrypted file"
    ]


def _icon_button() -> bytes:
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(100, 100))
    pdf.pages[0].obj.Contents = pdf.make_stream(b"")
    icon = pdf.make_stream(
        b"0.2 g 0 0 10 10 re f",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 10, 10]),
    )
    appearance = pdf.make_stream(
        b"q /FRM Do Q",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 50, 20]),
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(FRM=icon)),
    )
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 50, 20]),
            FT=pikepdf.Name.Btn,
            Ff=65536,
            T="Go",
            MK=pikepdf.Dictionary(BC=pikepdf.Array([0.2]), BG=pikepdf.Array([0.9]), I=icon, TP=1),
            AP=pikepdf.Dictionary(N=appearance),
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]))
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def test_widget_mk_icon_keeps_its_reference_while_its_content_is_recolored() -> None:
    source = _icon_button()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    with pikepdf.open(BytesIO(source)) as pdf:
        icon = ObjectRef(*pdf.pages[0].Annots[0].MK.I.objgen)
    assert icon in {revision.stream for revision in plan.revisions}

    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        mk = pdf.pages[0].Annots[0].MK
        assert mk.I.objgen == (icon.number, icon.generation)
        assert mk.I.read_bytes() == b"0.8 g 0 0 10 10 re f"


def test_widget_mk_contract_rejects_a_retargeted_icon() -> None:
    source = _icon_button()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    revision = next(item for item in plan.object_revisions if item.entries[0][0] == "/MK")
    raw = revision.entries[0][1]
    with pikepdf.open(BytesIO(source)) as pdf:
        appearance = pdf.pages[0].Annots[0].AP.N.objgen
        icon = pdf.pages[0].Annots[0].MK.I.objgen
    forged_raw = raw.replace(b"/I %d %d R" % icon, b"/I %d %d R" % appearance)
    assert forged_raw != raw
    forged = replace(
        plan,
        object_revisions=tuple(
            replace(item, entries=(("/MK", forged_raw),)) if item is revision else item
            for item in plan.object_revisions
        ),
    )
    with pytest.raises(VerificationError, match="characteristics changed"):
        verify_transform(source, _candidate(source, forged), forged)
