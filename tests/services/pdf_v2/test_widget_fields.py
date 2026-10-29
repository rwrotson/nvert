from collections.abc import Callable, Mapping
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf_v2 import Invert, RejectionCode, plan_bytes, verify_transform
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]


def _chain(pdf: pikepdf.Pdf, widget: pikepdf.Object, parents: list[pikepdf.Dictionary]) -> None:
    """Link a widget to a chain of parent fields, outermost last, and register the root."""
    child = widget
    for entries in parents:
        parent = pdf.make_indirect(entries)
        parent.Kids = pikepdf.Array([child])
        child.Parent = parent
        child = parent
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([child]))


def _field_widget(
    content_pdf: Build,
    widget_entries: Mapping[str, object],
    parents: list[pikepdf.Dictionary] | None = None,
    *,
    appearance: bool = False,
) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 10, 10]),
            MK=pikepdf.Dictionary(BC=pikepdf.Array([0.2])),
        )
    )
    for name, value in widget_entries.items():
        widget[f"/{name}"] = value
    if appearance:
        widget.AP = pikepdf.Dictionary(
            N=pdf.make_stream(b"0.2 G 0 0 1 1 re S", BBox=pikepdf.Array([0, 0, 1, 1]))
        )
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    if parents is None:
        pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]))
    else:
        _chain(pdf, widget, parents)
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def test_widgets_with_appearances_qualify_any_field_tree(content_pdf: Build) -> None:
    source = _field_widget(
        content_pdf,
        {},
        [pikepdf.Dictionary(FT=pikepdf.Name.Ch), pikepdf.Dictionary(T="Group")],
        appearance=True,
    )

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        widget = pdf.pages[0].Annots[0]
        assert [float(item) for item in widget.MK.BC] == pytest.approx([0.8])
        assert widget.AP.N.read_bytes() == b"0.8 G 0 0 1 1 re S"


_CHECKBOX = {"AS": pikepdf.Name.Off}


@pytest.mark.parametrize(
    ("widget", "parents", "message"),
    [
        ({"FT": pikepdf.Name("/Xx")}, None, "button, or signature field"),
        (
            {"FT": pikepdf.Name.Btn, "Ff": -1, "AS": pikepdf.Name.Off, "V": pikepdf.Name.Off},
            None,
            "flags are invalid",
        ),
        (
            {
                "FT": pikepdf.Name.Btn,
                "Ff": 1 << 15,
                "AS": pikepdf.Name.Other,
                "V": pikepdf.Name.On,
            },
            None,
            "radio state differs",
        ),
        (
            {"FT": pikepdf.Name("/Xx"), "T": "n"},
            [pikepdf.Dictionary(T="root")],
            "merged text, choice, or button field",
        ),
        (
            _CHECKBOX,
            [pikepdf.Dictionary(FT=pikepdf.Name.Btn, Ff=0, V=pikepdf.Name.Off, Subtype=1)],
            "parent is not a plain field",
        ),
        (
            _CHECKBOX,
            [pikepdf.Dictionary(FT=pikepdf.Name.Btn), pikepdf.Dictionary(T="Root")],
            "no button field type",
        ),
        (
            _CHECKBOX,
            [pikepdf.Dictionary(T=str(index)) for index in range(32)]
            + [pikepdf.Dictionary(FT=pikepdf.Name.Btn)],
            "exceeds the supported depth",
        ),
    ],
)
def test_button_field_trees_without_appearances_are_qualified(
    content_pdf: Build,
    widget: Mapping[str, object],
    parents: list[pikepdf.Dictionary] | None,
    message: str,
) -> None:
    source = _field_widget(content_pdf, widget, parents)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert [(item.code, message in item.message) for item in plan.blockers] == [
        (RejectionCode.UNSUPPORTED_ANNOTATION_COLOR, True)
    ]
    with pytest.raises(VerificationError, match="widget"):
        verify_transform(source, source, replace(plan, blockers=()))


@pytest.mark.parametrize("appearance", [False, True])
def test_field_tree_cycles_are_rejected(content_pdf: Build, appearance: bool) -> None:
    entries = {"FT": pikepdf.Name.Btn, "AS": pikepdf.Name.Off}
    pdf = pikepdf.open(BytesIO(_field_widget(content_pdf, entries, appearance=appearance)))
    widget = pdf.pages[0].Annots[0]
    parent = pdf.make_indirect(pikepdf.Dictionary(Kids=pikepdf.Array([widget])))
    widget.Parent = parent
    del widget.FT
    parent.FT = pikepdf.Name.Btn
    parent.Parent = parent
    parent.Kids.append(parent)
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))

    assert [(item.code, "cycle" in item.message) for item in plan.blockers] == [
        (RejectionCode.UNSUPPORTED_ANNOTATION_COLOR, True)
    ]
