from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from io import BytesIO

import pikepdf
import pytest
from pypdf import PdfReader
from pypdf.generic import DictionaryObject

from nvert.services.pdf_v2 import Invert, RejectionCode, SetColor, plan_bytes, verify_transform
from nvert.services.pdf_v2.appearance_syntax import invisible_annotation
from nvert.services.pdf_v2.background import canvas_failure
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.planner import TransformPlan
from nvert.services.pdf_v2.types import ObjectRef, ObjectRevision, PageGeometry, PageGroup
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source,
        plan.input_sha256,
        plan.revisions,
        isolation=plan.isolation,
        canvases=plan.canvases,
        object_revisions=plan.object_revisions,
    )


def _saved(pdf: pikepdf.Pdf, **options: object) -> bytes:
    output = BytesIO()
    pdf.save(output, **options)  # type: ignore[arg-type]
    return output.getvalue()


def _published(source: bytes, operation: Invert | SetColor | None = None) -> bytes:
    plan = plan_bytes(source, operation or Invert())
    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    return candidate


def _group(space: str, components: int | None = None) -> PageGroup:
    return PageGroup(space=space, space_present=True, knockout=False, components=components)


def _geometry(group: PageGroup) -> PageGeometry:
    box = (Decimal(0), Decimal(0), Decimal(10), Decimal(10))
    return PageGeometry(box, box, 0, Decimal(1), group)


@pytest.mark.parametrize(
    ("group", "color", "failure"),
    [
        (_group("/ICCBased", 3), (0, 0, 0), None),
        (_group("/ICCBased", 1), (255, 255, 255), None),
        (_group("/ICCBased", 2), (0, 0, 0), "unsupported space"),
        (_group("/DeviceCMYK"), (0, 0, 0), None),
        (_group("/DeviceCMYK"), (10, 20, 30), "black or white"),
        (_group("/CalGray"), (255, 0, 0), "black or white"),
        (_group("/Lab"), (0, 0, 0), "unsupported space"),
    ],
)
def test_canvas_group_spaces(
    group: PageGroup, color: tuple[int, int, int], failure: str | None
) -> None:
    result = canvas_failure(_geometry(group), color)
    assert result is None if failure is None else failure in (result or "")


def _icc_profile_stream(pdf: pikepdf.Pdf, components: int) -> pikepdf.Stream:
    return pdf.make_stream(b"\x00" * 128, N=components)


def test_iccbased_page_groups_get_an_inverted_canvas() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    page.obj.Contents = pdf.make_stream(b"0.2 g 10 10 20 20 re f")
    page.obj.Group = pikepdf.Dictionary(
        S=pikepdf.Name.Transparency,
        CS=pikepdf.Array([pikepdf.Name.ICCBased, _icc_profile_stream(pdf, 3)]),
    )
    candidate = _published(_saved(pdf))
    with pikepdf.open(BytesIO(candidate)) as result:
        assert len(result.pages[0].Contents) == 2


def test_text_with_a_missing_font_is_recolored() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    page.obj.Contents = pdf.make_stream(b"BT /F9 12 Tf 0.2 g 10 10 Td (Hi) Tj ET")
    candidate = _published(_saved(pdf), Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        assert b"0.8 g" in result.pages[0].Contents.read_bytes()


def test_a_color_set_inside_a_path_is_recolored() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    page.obj.Contents = pdf.make_stream(b"10 10 m 0.2 g 20 20 l 20 10 l f")
    candidate = _published(_saved(pdf), Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        assert result.pages[0].Contents.read_bytes() == b"10 10 m 0.8 g 20 20 l 20 10 l f"


def _shading_pattern(pdf: pikepdf.Pdf, function: pikepdf.Object) -> pikepdf.Dictionary:
    shading = pikepdf.Dictionary(
        ShadingType=2,
        ColorSpace=pikepdf.Name.DeviceRGB,
        Coords=pikepdf.Array([0, 0, 100, 0]),
        Function=function,
    )
    return pdf.make_indirect(pikepdf.Dictionary(PatternType=2, Shading=shading))


def _pattern_page(function: Callable[[pikepdf.Pdf], pikepdf.Object], stroke: bool) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    page.obj.Resources = pikepdf.Dictionary(
        Pattern=pikepdf.Dictionary(P0=_shading_pattern(pdf, function(pdf)))
    )
    paint = b"0.43 0 0.02 RG 0 0 50 50 re B" if stroke else b"0 0 50 50 re f"
    page.obj.Contents = pdf.make_stream(b"/Pattern cs /P0 scn " + paint)
    return _saved(pdf)


def _exponential(pdf: pikepdf.Pdf) -> pikepdf.Object:
    del pdf
    return pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0], C1=[1, 1, 1], N=1)


def _stitching(pdf: pikepdf.Pdf) -> pikepdf.Object:
    children = pdf.make_indirect(pikepdf.Array([_exponential(pdf), _exponential(pdf)]))
    return pdf.make_indirect(
        pikepdf.Dictionary(
            FunctionType=3, Domain=[0, 1], Functions=children, Bounds=[0.5], Encode=[0, 1, 0, 1]
        )
    )


@pytest.mark.parametrize("function", [_exponential, _stitching])
@pytest.mark.parametrize("stroke", [False, True])
def test_direct_pattern_shadings_and_their_functions_are_recolored(
    function: Callable[[pikepdf.Pdf], pikepdf.Object], *, stroke: bool
) -> None:
    candidate = _published(_pattern_page(function, stroke), Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        pattern = result.pages[0].Resources.Pattern.P0
        shading_function = pattern.Shading.Function
        first = (
            shading_function.Functions[0] if "/Functions" in shading_function else shading_function
        )
        assert [float(item) for item in first.C0] == [1, 1, 1]
        if stroke:
            assert b"0.57 1 0.98 RG" in result.pages[0].Contents.read_bytes()


def _widget(pdf: pikepdf.Pdf, **entries: pikepdf.Object | str) -> pikepdf.Dictionary:
    appearance = pdf.make_stream(
        b"0.2 g 0 0 10 10 re f",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 10, 10]),
    )
    widget = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name.Widget,
        Rect=pikepdf.Array([0, 0, 10, 10]),
        AP=pikepdf.Dictionary(N=appearance),
    )
    for key, value in entries.items():
        widget[f"/{key}"] = value
    return pdf.make_indirect(widget)


def test_widgets_outside_the_field_tree_are_static_annotations(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    widget = _widget(pdf, MK=pikepdf.Dictionary(BG=pikepdf.Array([1])))
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    with pytest.warns(pikepdf.PageCopyWarning):
        source = _saved(pdf)
    candidate = _published(source, Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        assert [float(item) for item in result.pages[0].Annots[0].MK.BG] == [0]


def test_regenerated_widgets_obey_viewer_drawn_rules(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    widget = _widget(
        pdf,
        FT=pikepdf.Name.Tx,
        T="Name",
        MK=pikepdf.Dictionary(BG=pikepdf.Array([1])),
        BS=pikepdf.Dictionary(S=pikepdf.Name.B),
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]), NeedAppearances=True)
    plan = plan_bytes(_saved(pdf), Invert(canvas="preserve"))
    assert [(item.code, item.message) for item in plan.blockers] == [
        (RejectionCode.UNSUPPORTED_ANNOTATION_COLOR, "widget border shades derive from its colors")
    ]


def test_choice_fields_without_appearances_are_recolored(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 10, 10]),
            FT=pikepdf.Name.Ch,
            T="Choice",
            DA=pikepdf.String("/Helv 9 Tf 0 g"),
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]))
    candidate = _published(_saved(pdf), Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        assert str(result.pages[0].Annots[0].DA) == "/Helv 9 Tf 1 g"


def test_encrypted_object_stream_members_keep_their_strings(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    link = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Square,
            Rect=pikepdf.Array([0, 0, 10, 10]),
            C=pikepdf.Array([1, 0, 0]),
            Contents=pikepdf.String("Keep me"),
            NM=pikepdf.String("<hex>"),
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([link])
    source = _saved(
        pdf,
        object_stream_mode=pikepdf.ObjectStreamMode.generate,
        encryption=pikepdf.Encryption(owner="owner", user="", R=6),
    )
    candidate = _published(source, Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        annotation = result.pages[0].Annots[0]
        assert str(annotation.Contents) == "Keep me"
        assert str(annotation.NM) == "<hex>"
        assert [float(item) for item in annotation.C] == [0, 1, 1]


def _drawn_widget(
    content_pdf: Build, **entries: pikepdf.Object | str | int
) -> tuple[pikepdf.Pdf, pikepdf.Dictionary]:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    widget = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Widget, Rect=pikepdf.Array([0, 0, 10, 10])
    )
    for key, value in entries.items():
        widget[f"/{key}"] = value
    widget = pdf.make_indirect(widget)
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    return pdf, widget


def test_fields_under_naming_parents_are_qualified(content_pdf: Build) -> None:
    pdf, widget = _drawn_widget(
        content_pdf,
        FT=pikepdf.Name.Btn,
        T="Photo",
        Ff=1 << 16,
        DA=pikepdf.String("/Helv 10 Tf 0 g"),
    )
    parent = pdf.make_indirect(pikepdf.Dictionary(T="form1", Kids=pikepdf.Array([widget])))
    widget.Parent = parent
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([parent]))
    candidate = _published(_saved(pdf), Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        assert str(result.pages[0].Annots[0].DA) == "/Helv 10 Tf 1 g"


def test_fields_under_parents_with_field_attributes_use_the_field_tree(
    content_pdf: Build,
) -> None:
    pdf, widget = _drawn_widget(content_pdf, FT=pikepdf.Name.Tx, T="Name")
    parent = pdf.make_indirect(pikepdf.Dictionary(T="form1", V="x", Kids=pikepdf.Array([widget])))
    widget.Parent = parent
    widget.DA = pikepdf.String("/Helv 10 Tf 0 g")
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([parent]))
    candidate = _published(_saved(pdf), Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        assert str(result.pages[0].Annots[0].DA) == "/Helv 10 Tf 1 g"


def test_checkboxes_without_flags_and_signature_fields_are_qualified(content_pdf: Build) -> None:
    pdf, checkbox = _drawn_widget(
        content_pdf,
        FT=pikepdf.Name.Btn,
        T="Check",
        V=pikepdf.Name.Yes,
        AS=pikepdf.Name.Yes,
        DA=pikepdf.String("0.2 g /ZaDb 0 Tf"),
    )
    signature = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([20, 0, 30, 10]),
            FT=pikepdf.Name.Sig,
            T="Sign",
        )
    )
    pdf.pages[0].obj.Annots.append(signature)
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([checkbox, signature]))
    candidate = _published(_saved(pdf), Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        assert str(result.pages[0].Annots[0].DA) == "0.8 g /ZaDb 0 Tf"


def test_indirect_annotation_colors_become_direct(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    color = pdf.make_indirect(pikepdf.Array([1, 0.5, 0]))
    annotation = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Square,
            Rect=pikepdf.Array([0, 0, 10, 10]),
            C=color,
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([annotation])
    candidate = _published(_saved(pdf), Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        updated = result.pages[0].Annots[0].C
        assert not updated.is_indirect
        assert [float(item) for item in updated] == [0, 0.5, 1]


@pytest.mark.parametrize("entries", [{"F": 2}, {"F": 32}, {"Rect": [0, 0, 0, 10]}])
def test_invisible_annotations_keep_their_colors(
    content_pdf: Build, entries: dict[str, object]
) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    annotation = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name.Square,
        Rect=pikepdf.Array([0, 0, 10, 10]),
        C=pikepdf.Array([1, 0, 0]),
    )
    for key, value in entries.items():
        annotation[f"/{key}"] = value
    pdf.pages[0].obj.Annots = pikepdf.Array([pdf.make_indirect(annotation)])
    source = _saved(pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert plan.unchanged, plan.blockers
    verify_transform(source, source, plan)


def test_verifier_rejects_revisions_of_invisible_annotations(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    annotation = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Square,
            Rect=pikepdf.Array([0, 0, 10, 10]),
            C=pikepdf.Array([1, 0, 0]),
            F=2,
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([annotation])
    source = _saved(pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(source)) as saved:
        ref = ObjectRef(*saved.pages[0].Annots[0].objgen)
    forced = replace(plan, object_revisions=(ObjectRevision(ref, (("/C", b"[0 1 1]"),)),))
    with pytest.raises(VerificationError, match="invisible annotation"):
        verify_transform(source, _candidate(source, forced), forced)


@pytest.mark.parametrize(
    ("rect", "expected"),
    [("indirect", True), ("names", False), ("short", False)],
)
def test_annotation_rectangles_decide_visibility(rect: str, expected: bool) -> None:
    pdf = pikepdf.new()
    value: pikepdf.Object
    if rect == "indirect":
        value = pdf.make_indirect(pikepdf.Array([0, 0, 0, 0]))
    elif rect == "names":
        value = pikepdf.Array([pikepdf.Name.A] * 4)
    else:
        value = pikepdf.Array([0, 0])
    pdf.Root.Node = pikepdf.Dictionary(Rect=value)
    output = BytesIO()
    pdf.save(output)
    root = PdfReader(BytesIO(output.getvalue())).trailer["/Root"]
    assert isinstance(root, DictionaryObject)
    node = root["/Node"]
    assert isinstance(node, DictionaryObject)
    assert invisible_annotation(node) is expected


def test_widgets_without_colors_need_no_form(content_pdf: Build) -> None:
    pdf, _ = _drawn_widget(content_pdf, FT=pikepdf.Name.Tx, T="Orphan")
    with pytest.warns(pikepdf.PageCopyWarning):
        source = _saved(pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert plan.unchanged, plan.blockers
    verify_transform(source, source, plan)


@pytest.mark.parametrize("field_type", [pikepdf.Name.Tx, pikepdf.Name("/Xx")])
def test_named_fields_must_be_registered_text_or_buttons(
    content_pdf: Build, field_type: pikepdf.Name
) -> None:
    pdf, widget = _drawn_widget(content_pdf, FT=field_type, T="Name")
    parent = pdf.make_indirect(pikepdf.Dictionary(T="form1", Kids=pikepdf.Array([])))
    widget.Parent = parent
    widget.DA = pikepdf.String("/Helv 10 Tf 0 g")
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([parent]))
    source = _saved(pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert plan.rejected
    with pytest.raises(VerificationError, match="widget"):
        verify_transform(source, source, replace(plan, blockers=()))


def test_static_widgets_ignore_field_rich_text(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    widget = _widget(pdf, FT=pikepdf.Name.Tx, T="Self", DA=pikepdf.String("/Helv 9 Tf 0 g"))
    widget.Parent = widget
    widget.Ff = 1 << 25
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    with pytest.warns(pikepdf.PageCopyWarning):
        source = _saved(pdf)
    candidate = _published(source, Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(candidate)) as result:
        assert str(result.pages[0].Annots[0].DA) == "/Helv 9 Tf 1 g"
