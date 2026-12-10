from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest
from pypdf import PdfReader
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from nvert.services.pdf import (
    Background,
    Invert,
    PaintSelector,
    RejectionCode,
    TransformPolicy,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf.action_syntax import (
    actions_failure,
    document_failure,
    script_failure,
    trigger_failure,
)
from nvert.services.pdf.errors import VerificationError
from nvert.services.pdf.plan_types import TransformPlan
from nvert.services.pdf.rich_text_syntax import (
    encode_text,
    parse_default_style,
    parse_rich_text,
)
from nvert.services.pdf.types import ObjectRef, ObjectRevision
from nvert.services.pdf.writer import append_content_batch_revision

type Build = Callable[..., bytes]


def _action(kind: str, **entries: object) -> DictionaryObject:
    action = DictionaryObject({NameObject("/S"): NameObject(kind)})
    for key, value in entries.items():
        action[NameObject(f"/{key}")] = value
    return action


def _script(text: str) -> DictionaryObject:
    return _action("/JavaScript", JS=TextStringObject(text))


@pytest.mark.parametrize(
    ("script", "failure"),
    [
        (b"var a = function () { return 1; };", None),
        (b'AFNumber_Format(2, 0, 2, 0, "\\u20ac", false);', None),
        (b"event.target.fillColor = color.red;", "JavaScript may change colors"),
        (b"f.buttonSetIcon(icon);", "JavaScript may change colors"),
        (b'this["\\x66ill\\x43olor"] = 1;', "JavaScript may change colors"),
        (b'new Function("return 1")();', "JavaScript may change colors"),
        (b"AFNumber_Format(2, 0);", "number format may show negative values in red"),
        (b"AFNumber_Format(2, 0, style, 0);", "number format may show negative values in red"),
    ],
)
def test_script_failures(script: bytes, failure: str | None) -> None:
    assert script_failure(script) == failure


def test_static_actions_and_chains_are_qualified() -> None:
    chained = _action("/GoTo", Next=ArrayObject([_action("/URI"), _script("app.alert(1);")]))
    assert actions_failure(chained, None) is None


@pytest.mark.parametrize(
    ("action", "failure"),
    [
        (_action("/Launch"), "action type may change appearances"),
        (_action("/JavaScript"), "JavaScript action has no script"),
        (_action("/JavaScript", JS=ByteStringObject(b"x.textColor = 1")), "may change colors"),
        (_action("/JavaScript", JS=ByteStringObject(b" " * (1 << 21))), "supported length"),
        (NumberObject(3), "action is not a dictionary"),
        (_action("/GoTo", Next=_action("/ImportData")), "action type may change appearances"),
    ],
)
def test_unqualified_actions_are_reported(action: object, failure: str) -> None:
    result = actions_failure(action)
    assert result is not None
    assert failure in result


def test_action_chains_are_bounded() -> None:
    actions = ArrayObject([_action("/GoTo") for _ in range(65)])
    assert actions_failure(actions) == "action chain exceeds the supported length"


def test_trigger_maps_must_be_dictionaries() -> None:
    node = DictionaryObject({NameObject("/AA"): NumberObject(1)})
    assert trigger_failure(node) == "additional actions are not a dictionary"


def _document(build: Callable[[pikepdf.Pdf], None]) -> PdfReader:
    pdf = pikepdf.new()
    pdf.add_blank_page()
    build(pdf)
    output = BytesIO()
    pdf.save(output)
    return PdfReader(BytesIO(output.getvalue()))


def _failure(reader: PdfReader) -> str | None:
    root = reader.trailer["/Root"]
    assert isinstance(root, DictionaryObject)
    return document_failure(root, list(reader.pages))


def _script_object(text: str) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS=pikepdf.String(text))


def test_document_scripts_in_name_trees_are_checked() -> None:
    def build(pdf: pikepdf.Pdf) -> None:
        leaf = pikepdf.Dictionary(Names=pikepdf.Array(["a", _script_object("x.fillColor = 1;")]))
        pdf.Root.Names = pikepdf.Dictionary(
            JavaScript=pikepdf.Dictionary(Kids=pikepdf.Array([pdf.make_indirect(leaf)]))
        )

    assert _failure(_document(build)) == "JavaScript may change colors"


@pytest.mark.parametrize(
    "build",
    [
        lambda pdf: setattr(pdf.Root, "OpenAction", _script_object("x.textColor = 1;")),
        lambda pdf: setattr(
            pdf.pages[0].obj, "AA", pikepdf.Dictionary(O=_script_object("x.borderColor = 1;"))
        ),
    ],
)
def test_opening_and_page_scripts_are_checked(build: Callable[[pikepdf.Pdf], None]) -> None:
    assert _failure(_document(build)) == "JavaScript may change colors"


def test_invalid_script_name_trees_are_reported() -> None:
    def build(pdf: pikepdf.Pdf) -> None:
        pdf.Root.Names = pikepdf.Dictionary(JavaScript=pikepdf.Array([]))

    assert _failure(_document(build)) == "JavaScript name tree is invalid"


def test_documents_without_scripts_are_qualified() -> None:
    def build(pdf: pikepdf.Pdf) -> None:
        pdf.Root.OpenAction = pikepdf.Array([pdf.pages[0].obj, pikepdf.Name.Fit])

    assert _failure(_document(build)) is None


def test_rich_text_keeps_utf16_and_utf8_encodings() -> None:
    utf16 = parse_default_style(
        ByteStringObject(b"\xfe\xff" + "color:#ff0000; ж".encode("utf-16-be"))
    )
    assert utf16.encoding == "utf-16"
    assert utf16.render(((0, 255, 255),)) == b"\xfe\xff" + "color:#00FFFF; ж".encode("utf-16-be")
    utf8 = parse_default_style(ByteStringObject(b"\xef\xbb\xbfcolor:#abc"))
    assert utf8.colors[0].rgb == (170, 187, 204)
    assert utf8.render(((1, 2, 3),)) == b"\xef\xbb\xbfcolor:#010203"
    assert encode_text("ж", "pdfdoc").startswith(b"\xfe\xff")


def test_default_styles_gain_a_color_declaration() -> None:
    assert parse_default_style(TextStringObject("")).with_default((1, 2, 3)) == b"color:#010203"
    assert (
        parse_default_style(TextStringObject("font: Helv; ")).with_default((0, 0, 0))
        == b"font: Helv;color:#000000"
    )


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (NumberObject(1), "direct PDF string"),
        (ByteStringObject(b" " * 70000), "supported length"),
        (TextStringObject('<b style="color: rgb(300, 0, 0)"/>'), "hex or rgb"),
        (TextStringObject('<b color="red"/>'), "color attribute"),
    ],
)
def test_rich_text_rejects_unsupported_values(value: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_rich_text(value)


def test_rich_text_color_count_must_match() -> None:
    with pytest.raises(ValueError, match="color count"):
        parse_default_style(TextStringObject("color:#000")).render(())


def test_document_scripts_block_widget_recoloring(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 50, 20]),
            FT=pikepdf.Name.Tx,
            T="Name",
            DA=pikepdf.String("/Helv 12 Tf 0.2 g"),
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]))
    pdf.Root.OpenAction = _script_object("this.getField('Name').textColor = color.red;")
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"))

    assert [(item.code, item.message) for item in plan.blockers] == [
        (
            RejectionCode.UNSUPPORTED_ANNOTATION_COLOR,
            "document script: JavaScript may change colors",
        )
    ]


def _xfa_widget(
    content_pdf: Build,
    *,
    direct: bool,
    fields: bool,
    pages: tuple[tuple[bytes, ...], ...] = ((b"",),),
) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(pages=pages)))
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 50, 20]),
            FT=pikepdf.Name.Tx,
            T="Name",
            DA=pikepdf.String("/Helv 12 Tf 0.2 g"),
        )
    )
    pdf.pages[-1].obj.Annots = pikepdf.Array([widget])
    form = pikepdf.Dictionary(
        Fields=pikepdf.Array([widget] if fields else []), XFA=pikepdf.String("<xdp/>")
    )
    pdf.Root.AcroForm = form if direct else pdf.make_indirect(form)
    output = BytesIO()
    if fields:
        pdf.save(output)
    else:
        with pytest.warns(pikepdf.PageCopyWarning):
            pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize("direct", [True, False])
def test_full_document_transform_removes_static_xfa(content_pdf: Build, direct: bool) -> None:
    source = _xfa_widget(content_pdf, direct=direct, fields=True, pages=((b"",), (b"",)))
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    assert plan.object_revisions[-1].entries[0][0] == ("/AcroForm" if direct else "/XFA")
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert "/XFA" not in pdf.Root.AcroForm
        assert len(pdf.Root.AcroForm.Fields) == 1


@pytest.mark.parametrize("direct", [True, False])
def test_xfa_removal_blocks_selected_page_transform(content_pdf: Build, direct: bool) -> None:
    source = _xfa_widget(
        content_pdf, direct=direct, fields=True, pages=((b"0.25 g 0 0 40 40 re f",), (b"",))
    )
    operation = Invert(canvas="preserve")

    plan = plan_bytes(source, operation, TransformPolicy(pages=(0,)))

    assert [(blocker.code, blocker.page_index) for blocker in plan.blockers] == [
        (RejectionCode.UNSAFE_RESOURCE_ISOLATION, None)
    ]
    assert not plan.revisions
    assert not plan.object_revisions

    noop = plan_bytes(
        source, operation, TransformPolicy(pages=(1,), selector=PaintSelector(text=False))
    )
    assert not noop.rejected
    assert noop.unchanged
    verify_transform(source, source, noop)


def test_xfa_removal_blocks_partial_replan(content_pdf: Build) -> None:
    source = _xfa_widget(
        content_pdf,
        direct=False,
        fields=True,
        pages=((b"0.25 g 0 0 40 40 re f",), (b"0 0 0 1 k 2 2 1 1 re f",)),
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(allow_partial=True))

    assert plan.selected_pages == (0,)
    assert plan.skipped_pages == (1,)
    assert [blocker.code for blocker in plan.skipped_blockers] == [
        RejectionCode.MISSING_SOURCE_PROFILE
    ]
    assert [(blocker.code, blocker.page_index) for blocker in plan.blockers] == [
        (RejectionCode.UNSAFE_RESOURCE_ISOLATION, None)
    ]


@pytest.mark.parametrize("direct", [True, False])
def test_verifier_rejects_selected_page_xfa_removal(content_pdf: Build, direct: bool) -> None:
    source = _xfa_widget(
        content_pdf, direct=direct, fields=True, pages=((b"0.25 g 0 0 40 40 re f",), (b"",))
    )
    full = plan_bytes(
        source, Invert(canvas="preserve"), TransformPolicy(selector=PaintSelector(text=False))
    )
    assert full.affected_pages == (0,)
    forged = replace(full, selected_pages=(0,), requested_pages=(0,))

    with pytest.raises(VerificationError, match="XFA removal requires all pages"):
        verify_transform(source, _forged_candidate(source, forged), forged)


def test_dynamic_xfa_forms_are_blocked(content_pdf: Build) -> None:
    plan = plan_bytes(
        _xfa_widget(content_pdf, direct=False, fields=False), Invert(canvas="preserve")
    )
    assert "dynamic XFA form has no AcroForm fields" in {item.message for item in plan.blockers}


@pytest.mark.parametrize(
    ("content", "kind"), [(b"1 g 0 0 100 100 re f", "explicit"), (b"", "implicit")]
)
def test_static_xfa_blocks_background_edits(content_pdf: Build, content: bytes, kind: str) -> None:
    source = _xfa_widget(content_pdf, direct=False, fields=True, pages=((content,),))

    plan = plan_bytes(source, Background((0, 0, 0)))

    assert plan.backgrounds[0].kind == kind
    assert [(blocker.code, blocker.page_index) for blocker in plan.blockers] == [
        (RejectionCode.UNSUPPORTED_ANNOTATION_COLOR, None)
    ]
    assert not plan.revisions
    assert not plan.canvases


def test_static_xfa_allows_byte_identical_background(content_pdf: Build) -> None:
    source = _xfa_widget(content_pdf, direct=True, fields=True, pages=((b"0 g 0 0 100 100 re f",),))

    plan = plan_bytes(source, Background((0, 0, 0)))

    assert plan.backgrounds[0].kind == "explicit"
    assert plan.unchanged
    verify_transform(source, source, plan)


def _free_text(content_pdf: Build, **entries: str) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    annotation = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name.FreeText,
        Rect=pikepdf.Array([0, 0, 50, 20]),
        DA=pikepdf.String("/Helv 12 Tf 0 g"),
    )
    for key, value in entries.items():
        annotation[f"/{key}"] = pikepdf.String(value)
    pdf.pages[0].obj.Annots = pikepdf.Array([pdf.make_indirect(annotation)])
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _forge(plan: TransformPlan, name: str, text: bytes) -> TransformPlan:
    revision = plan.object_revisions[0]
    raw = b"<" + text.hex().encode() + b">"
    entries = tuple((key, raw if key == name else value) for key, value in revision.entries)
    if name not in dict(revision.entries):
        entries = (*entries, (name, raw))
    return replace(plan, object_revisions=(replace(revision, entries=entries),))


def _forged_candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )


@pytest.mark.parametrize(
    ("entries", "name", "text", "message"),
    [
        ({"DS": "color:#336699"}, "/DS", b"color:#336699", "differs from the requested"),
        ({"DS": "color:#336699"}, "/DS", b"font: X; color:#CC9966", "outside its colors"),
        ({"RC": "<b/>"}, "/DS", b"color:#000000", "added default style color"),
        ({"RC": "<b/>"}, "/DS", b"font: X;color:#FFFFFF", "outside its added color"),
        ({"DS": "font: X"}, "/DS", b"font: Y;color:#FFFFFF", "outside its added color"),
        ({"RC": '<b style="color:#000"/>'}, "/RC", b"<i/>", "outside its colors"),
    ],
)
def test_verifier_rejects_forged_rich_text(
    content_pdf: Build, entries: dict[str, str], name: str, text: bytes, message: str
) -> None:
    source = _free_text(content_pdf, **entries)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    wrong = _forge(plan, name, text)
    with pytest.raises(VerificationError, match=message):
        verify_transform(source, _forged_candidate(source, wrong), wrong)


def test_verifier_rejects_a_default_style_added_without_need(content_pdf: Build) -> None:
    source = _free_text(content_pdf)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    wrong = _forge(plan, "/DS", b"color:#FFFFFF")
    with pytest.raises(VerificationError, match="unsupported entries"):
        verify_transform(source, _forged_candidate(source, wrong), wrong)


def _widget_document(
    content_pdf: Build, build: Callable[[pikepdf.Pdf, pikepdf.Object], None]
) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([0, 0, 50, 20]),
            FT=pikepdf.Name.Tx,
            T="Name",
            DA=pikepdf.String("/Helv 12 Tf 0.2 g"),
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pdf.make_indirect(pikepdf.Dictionary(Fields=pikepdf.Array([widget])))
    build(pdf, widget)
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


_RED = "event.target.textColor = color.red;"


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (
            lambda pdf, widget: setattr(widget, "A", _script_object(_RED)),
            "selected annotation action",
        ),
        (
            lambda pdf, widget: setattr(
                pdf.Root.AcroForm, "AA", pikepdf.Dictionary(K=_script_object(_RED))
            ),
            "document script",
        ),
        (lambda pdf, widget: setattr(pdf.Root, "OpenAction", _script_object(_RED)), "document"),
    ],
)
def test_verifier_independently_rejects_color_scripts(
    content_pdf: Build, build: Callable[[pikepdf.Pdf, pikepdf.Object], None], message: str
) -> None:
    source = _widget_document(content_pdf, build)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert plan.rejected
    with pytest.raises(VerificationError, match=message):
        verify_transform(source, source, replace(plan, blockers=()))


def test_regenerated_buttons_recolor_their_default_appearance(content_pdf: Build) -> None:
    def build(pdf: pikepdf.Pdf, widget: pikepdf.Object) -> None:
        widget.FT = pikepdf.Name.Btn
        widget.Ff = 1 << 16
        del widget["/DA"]
        widget.AP = pikepdf.Dictionary(
            N=pdf.make_stream(
                b"0.2 g 0 0 1 1 re f", Subtype=pikepdf.Name.Form, BBox=pikepdf.Array([0, 0, 1, 1])
            )
        )
        pdf.Root.AcroForm.DA = pikepdf.String("/ZaDb 0 Tf 0 g")
        pdf.Root.AcroForm.NeedAppearances = True

    source = _widget_document(content_pdf, build)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    candidate = _forged_candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert str(pdf.pages[0].Annots[0].DA) == "/ZaDb 0 Tf 1 g"


def _xfa_plan(content_pdf: Build) -> tuple[bytes, TransformPlan]:
    def build(pdf: pikepdf.Pdf, widget: pikepdf.Object) -> None:
        del widget
        pdf.Root.AcroForm.XFA = pikepdf.String("<xdp/>")

    source = _widget_document(content_pdf, build)
    return source, plan_bytes(source, Invert(canvas="preserve"))


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ((("/XFA", b"(other)"),), "keeps its XFA form"),
        ((("/XFA", b"null"), ("/DA", b"(/Helv 9 Tf 0 g)")), "unsupported entries"),
    ],
)
def test_verifier_rejects_forged_xfa_removals(
    content_pdf: Build, entries: tuple[tuple[str, bytes], ...], message: str
) -> None:
    source, plan = _xfa_plan(content_pdf)
    form = plan.object_revisions[-1]
    wrong = replace(
        plan, object_revisions=(*plan.object_revisions[:-1], replace(form, entries=entries))
    )
    with pytest.raises(VerificationError, match=message):
        verify_transform(source, _forged_candidate(source, wrong), wrong)


def test_verifier_rejects_xfa_removals_without_xfa(content_pdf: Build) -> None:
    source = _widget_document(content_pdf, lambda pdf, widget: None)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(source)) as pdf:
        form = pdf.Root.AcroForm.objgen
    removal = ObjectRevision(ObjectRef(*form), (("/Fields", b"[]"),))
    wrong = replace(plan, object_revisions=(*plan.object_revisions, removal))
    with pytest.raises(VerificationError):
        verify_transform(source, _forged_candidate(source, wrong), wrong)


@pytest.mark.parametrize(
    ("appearance", "message"),
    [(b"/Helv 12 Tf 0.8 g 1 g", "unexpected instruction"), (b"/Helv 12 Tf", "instructions")],
)
def test_verifier_rejects_forged_default_appearance_shapes(
    content_pdf: Build, appearance: bytes, message: str
) -> None:
    source = _widget_document(content_pdf, lambda pdf, widget: None)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    wrong = _forge(plan, "/DA", appearance)
    with pytest.raises(VerificationError, match=message):
        verify_transform(source, _forged_candidate(source, wrong), wrong)


def test_verifier_requires_a_fill_for_the_initial_black(content_pdf: Build) -> None:
    def build(pdf: pikepdf.Pdf, widget: pikepdf.Object) -> None:
        del pdf
        widget.DA = pikepdf.String("/Helv 12 Tf")

    source = _widget_document(content_pdf, build)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    with pytest.raises(VerificationError, match="initial black"):
        verify_transform(source, source, replace(plan, object_revisions=()))
