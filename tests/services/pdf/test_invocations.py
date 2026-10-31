import hashlib
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest

from nvert.services.pdf import (
    IndependentContentDecoder,
    Invert,
    PaintSelector,
    RejectionCode,
    SetColor,
    TransformPlan,
    TransformPolicy,
    inspect_bytes,
    plan_bytes,
    plan_transform,
    verify_transform,
)
from nvert.services.pdf.errors import PdfError, VerificationError
from nvert.services.pdf.patches import apply_content_patches
from nvert.services.pdf.report import transform_report
from nvert.services.pdf.resolve import SpaceBuilder
from nvert.services.pdf.types import (
    ContentPatch,
    ContentRevision,
    InspectionPolicy,
    ObjectRef,
    SourceSpan,
)
from nvert.services.pdf.verify_transform import (
    _check_page_shadings,
    _compare_protected,
    _PageModel,
)
from nvert.services.pdf.writer import append_content_batch_revision

_TEXT_ONLY = TransformPolicy(selector=PaintSelector(paths=False, stencils=False))
_PATHS_ONLY = TransformPolicy(selector=PaintSelector(text=False))
# Inversion without the implicit canvas, for tests of paint edits alone.
_PRESERVE = Invert(canvas="preserve")
_TEST2 = Path(__file__).resolve().parents[3] / "test_files" / "test2.pdf"


class _Document:
    """Build a PDF whose pages share one resource dictionary."""

    def __init__(self) -> None:
        self.pdf = pikepdf.new()
        font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica
        )
        self.resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            XObject=pikepdf.Dictionary(),
            ExtGState=pikepdf.Dictionary(),
        )

    def form(self, name: str, content: bytes, **entries: object) -> pikepdf.Stream:
        form = self.pdf.make_stream(
            content,
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 10, 10]),
            **entries,
        )
        self.resources.XObject[name] = form
        return form

    def soft_mask(self, name: str, group: pikepdf.Stream) -> None:
        mask = pikepdf.Dictionary(S=pikepdf.Name.Luminosity, G=group)
        self.resources.ExtGState[name] = pikepdf.Dictionary(SMask=mask)

    def type3(self, name: str, glyph: bytes, code: int = 97) -> pikepdf.Stream:
        proc = self.pdf.make_stream(glyph)
        self.resources.Font[name] = pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type3,
            FontBBox=pikepdf.Array([0, 0, 1, 1]),
            FontMatrix=pikepdf.Array([0.001, 0, 0, 0.001, 0, 0]),
            CharProcs=pikepdf.Dictionary(a=proc),
            Encoding=pikepdf.Dictionary(Differences=pikepdf.Array([(0, 1), code, pikepdf.Name.a])),
            FirstChar=code,
            LastChar=code,
            Widths=pikepdf.Array([750]),
        )
        return proc

    def page(self, content: bytes) -> pikepdf.Stream:
        page = self.pdf.add_blank_page(page_size=(10, 10))
        page.obj.Resources = self.resources
        stream = self.pdf.make_stream(content)
        page.obj.Contents = stream
        return stream

    def save(self) -> bytes:
        output = BytesIO()
        self.pdf.save(output)
        return output.getvalue()


def _edits(source: bytes, plan: TransformPlan) -> dict[bytes, bytes]:
    """Map the original decoded bytes of each revised stream to its revised bytes."""
    edits = {}
    with pikepdf.open(BytesIO(source)) as pdf:
        for revision in plan.revisions:
            original = pdf.get_object(revision.stream.number, revision.stream.generation)
            decoded = original.read_bytes()
            edits[decoded] = apply_content_patches(
                decoded, revision.stream, revision.decoded_sha256, revision.patches
            )
    return edits


def _saved_ref(source: bytes, content: bytes) -> ObjectRef:
    """Find the saved object number of the stream whose decoded bytes are content."""
    with pikepdf.open(BytesIO(source)) as pdf:
        (match,) = (
            item.objgen
            for item in pdf.objects
            if isinstance(item, pikepdf.Stream) and item.read_bytes() == content
        )
    return ObjectRef(*match)


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source,
        plan.input_sha256,
        plan.revisions,
        isolation=plan.isolation,
        canvases=plan.canvases,
    )


def _verified(source: bytes, plan: TransformPlan) -> None:
    assert not plan.rejected, plan.blockers
    verify_transform(source, source if plan.unchanged else _candidate(source, plan), plan)


def _contract_failure(source: bytes, plan: TransformPlan) -> VerificationError:
    with pytest.raises(VerificationError) as error:
        verify_transform(source, _candidate(source, plan), plan)
    assert error.value.check == "paint_contract"
    return error.value


def _codes(plan: TransformPlan) -> list[RejectionCode]:
    return [blocker.code for blocker in plan.blockers]


def _forge(
    source: bytes, plan: TransformPlan, decoded: bytes, token: bytes, new: bytes
) -> TransformPlan:
    """Add a self-consistent patch that replaces one original token of a stream."""
    ref = _saved_ref(source, decoded)
    offset = decoded.index(token)
    patch = ContentPatch(
        SourceSpan(ref, offset, len(token), "color", hashlib.sha256(token).hexdigest()), new
    )
    revisions = [revision for revision in plan.revisions if revision.stream != ref]
    existing = [revision for revision in plan.revisions if revision.stream == ref]
    patches = (*existing[0].patches, patch) if existing else (patch,)
    revisions.append(
        ContentRevision(
            ref,
            hashlib.sha256(decoded).hexdigest(),
            tuple(sorted(patches, key=lambda item: item.source.offset)),
        )
    )
    return replace(plan, revisions=tuple(revisions))


def _without_patch(plan: TransformPlan, text: bytes) -> TransformPlan:
    revisions = []
    for revision in plan.revisions:
        patches = tuple(patch for patch in revision.patches if text not in patch.replacement)
        revisions.append(replace(revision, patches=patches))
    assert revisions != list(plan.revisions)
    return replace(plan, revisions=tuple(revisions))


def test_form_paints_change_inherited_and_own_colors() -> None:
    document = _Document()
    form = document.form("/Fm", b"0 0 1 1 re f 0.4 g 0 0 1 1 re f")
    page = document.page(b"0.2 g /Fm Do 0 0 1 1 re f")
    source = document.save()

    plan = plan_bytes(source, Invert())

    assert _edits(source, plan) == {
        page.read_bytes(): b"0.8 g /Fm Do 0 0 1 1 re f",
        form.read_bytes(): b"0 0 1 1 re f 0.6 g 0 0 1 1 re f",
    }
    assert plan.affected_pages == (0,)
    _verified(source, plan)


def test_nested_forms_take_the_outer_form_color() -> None:
    document = _Document()
    inner = document.pdf.make_stream(
        b"0 0 1 1 re S", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form
    )
    outer = document.form(
        "/Out", b"0.25 G /In Do", Resources=pikepdf.Dictionary(XObject={"/In": inner})
    )
    document.page(b"/Out Do")
    source = document.save()

    plan = plan_bytes(source, Invert())

    assert _edits(source, plan) == {outer.read_bytes(): b"0.75 G /In Do"}
    _verified(source, plan)


def test_report_locates_repeated_nested_form_blockers() -> None:
    document = _Document()
    inner = document.pdf.make_stream(
        b"0 0 0 1 k 0 0 1 1 re f",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 10, 10]),
    )
    document.form("/Out", b"/In Do /In Do", Resources=pikepdf.Dictionary(XObject={"/In": inner}))
    document.page(b"/Out Do")
    source = document.save()

    plan = plan_bytes(source, _PRESERVE)
    report = transform_report(inspect_bytes(source), plan, None)
    diagnostics = report["diagnostics"]

    assert plan.rejected
    assert isinstance(diagnostics, list)
    assert [item["code"] for item in diagnostics] == [
        "MISSING_SOURCE_PROFILE",
        "MISSING_SOURCE_PROFILE",
    ]
    with pikepdf.open(BytesIO(source)) as pdf:
        saved_outer = pdf.pages[0].Resources.XObject.Out
        saved_inner = saved_outer.Resources.XObject.In
        assert [item["invocation_path"] for item in diagnostics] == [
            [
                {
                    "kind": "form",
                    "object": {"number": saved_outer.objgen[0], "generation": 0},
                    "caller_offset": 5,
                },
                {
                    "kind": "form",
                    "object": {"number": saved_inner.objgen[0], "generation": 0},
                    "caller_offset": offset,
                },
            ]
            for offset in (4, 11)
        ]


@pytest.mark.parametrize("mode", range(8))
def test_text_in_forms_changes_the_channels_its_rendering_mode_paints(mode: int) -> None:
    document = _Document()
    document.form("/Fm", b"BT /F1 1 Tf %d Tr (a) Tj ET" % mode)
    page = document.page(b"0.2 g 0.4 G /Fm Do")
    source = document.save()

    plan = plan_bytes(source, Invert(), _TEXT_ONLY)

    fill = b"0.8" if mode in {0, 2, 4, 6} else b"0.2"
    stroke = b"0.6" if mode in {1, 2, 5, 6} else b"0.4"
    expected = fill + b" g " + stroke + b" G /Fm Do"
    assert _edits(source, plan).get(page.read_bytes(), b"0.2 g 0.4 G /Fm Do") == expected
    # Invisible and clipping-only text paints nothing and keeps its instructions.
    assert plan.counts.text_paints_in_forms == (0 if mode in {3, 7} else 1)
    _verified(source, plan)


def test_set_color_isolates_text_from_paths_inside_a_form() -> None:
    document = _Document()
    form = document.form("/Fm", b"0 0 1 1 re f BT /F1 1 Tf (a) Tj ET 0 0 2 2 re f")
    document.page(b"0.2 g /Fm Do")
    source = document.save()

    plan = plan_bytes(source, SetColor((255, 0, 0)), _TEXT_ONLY)

    assert _edits(source, plan) == {
        form.read_bytes(): b"0 0 1 1 re f BT /F1 1 Tf \n1 0 0 rg\n(a) Tj\n0.2 g\n ET 0 0 2 2 re f"
    }
    _verified(source, plan)
    error = _contract_failure(source, _without_patch(plan, b"0.2 g"))
    assert "paint color" in str(error)


def test_uncolored_type3_glyphs_take_the_text_color() -> None:
    document = _Document()
    glyph = document.type3("/T", b"750 0 0 0 1 1 d1 0 0 1 1 re f")
    page = document.page(b"0.2 g BT /T 1 Tf (aa) Tj ET")
    source = document.save()

    plan = plan_bytes(source, Invert())

    assert _edits(source, plan) == {page.read_bytes(): b"0.8 g BT /T 1 Tf (aa) Tj ET"}
    assert glyph.read_bytes() not in _edits(source, plan)
    _verified(source, plan)


def test_colored_type3_glyphs_change_their_own_colors_and_keep_metrics() -> None:
    document = _Document()
    glyph = document.type3("/T", b"750 0 d0 0.2 g 0 0 1 1 re f 0 0 1 1 re S")
    document.page(b"0.4 G BT /T 1 Tf (aa) Tj [(a) 10 (a)] TJ ET")
    source = document.save()

    plan = plan_bytes(source, Invert())

    edits = _edits(source, plan)
    assert edits[glyph.read_bytes()] == b"750 0 d0 0.8 g 0 0 1 1 re f 0 0 1 1 re S"
    _verified(source, plan)
    assert plan_bytes(source, _PRESERVE, _PATHS_ONLY).unchanged
    metrics = _forge(source, plan, glyph.read_bytes(), b"750", b"700")
    assert "non-color instructions" in str(_contract_failure(source, metrics))
    wrong = _forge(
        source, plan_bytes(source, _PRESERVE, _PATHS_ONLY), glyph.read_bytes(), b"0.2", b"0.7"
    )
    assert "paint color" in str(_contract_failure(source, wrong))


def test_type3_glyphs_of_an_indirect_char_procs_dictionary_are_inventoried() -> None:
    document = _Document()
    glyph = document.type3("/T", b"750 0 d0 0.2 g 0 0 1 1 re f")
    font = document.resources.Font.T
    font.CharProcs = document.pdf.make_indirect(font.CharProcs)
    document.page(b"BT /T 1 Tf (a) Tj ET")
    source = document.save()

    assert _saved_ref(source, glyph.read_bytes()) in inspect_bytes(source).glyph_streams
    plan = plan_bytes(source, _PRESERVE)

    assert _edits(source, plan)[glyph.read_bytes()] == b"750 0 d0 0.8 g 0 0 1 1 re f"
    _verified(source, plan)


def test_soft_mask_content_is_never_edited() -> None:
    document = _Document()
    group = document.pdf.make_stream(
        b"0.2 g 0 0 1 1 re f", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form
    )
    document.soft_mask("/M", group)
    page = document.page(b"/M gs 0.4 g 0 0 1 1 re f")
    source = document.save()

    plan = plan_bytes(source, Invert())

    assert _edits(source, plan) == {page.read_bytes(): b"/M gs 0.6 g 0 0 1 1 re f"}
    _verified(source, plan)
    error = _contract_failure(source, _forge(source, plan, group.read_bytes(), b"0.2", b"0.3"))
    assert "soft-mask content changed" in str(error)


@pytest.mark.parametrize(("space", "rejected"), [(b"/CS0", True), (b"/DeviceRGB", False)])
def test_restoring_a_named_space_inside_a_form_is_rejected(space: bytes, rejected: bool) -> None:
    document = _Document()
    document.resources.ColorSpace = pikepdf.Dictionary(CS0=pikepdf.Array([pikepdf.Name.DeviceRGB]))
    document.form("/Fm", b"BT /F1 1 Tf (a) Tj ET")
    document.page(space + b" cs 0.2 0.2 0.2 sc 0 0 1 1 re f /Fm Do")
    source = document.save()

    plan = plan_bytes(source, Invert(), _TEXT_ONLY)

    if rejected:
        assert _codes(plan) == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]
    else:
        _verified(source, plan)


def test_contract_rejects_a_changed_coordinate_inside_a_form() -> None:
    document = _Document()
    form = document.form("/Fm", b"0.4 g 0 0 1 1 re f")
    document.page(b"/Fm Do")
    source = document.save()
    plan = plan_bytes(source, Invert())

    forged = _forge(source, plan, form.read_bytes(), b"1 1 re", b"1 2 re")

    assert "non-color instructions" in str(_contract_failure(source, forged))


@pytest.mark.skipif(not _TEST2.is_file(), reason="local Test2 book is not available")
def test_local_test2_inverts_text_through_forms() -> None:
    plan = plan_transform(_TEST2, Invert())

    assert plan.counts.text_paints_in_forms > 0
    _verified(_TEST2.read_bytes(), plan)


def test_type3_codes_outside_text_encodings_are_verified() -> None:
    document = _Document()
    glyph = document.type3("/T", b"0 0 d0 0.2 g 0 0 1 1 re f", code=0x7F)
    document.page(b"BT /T 1 Tf <7f> Tj ET")
    source = document.save()

    plan = plan_bytes(source, Invert())

    assert _edits(source, plan) == {glyph.read_bytes(): b"0 0 d0 0.8 g 0 0 1 1 re f"}
    _verified(source, plan)


def _model(source: bytes) -> _PageModel:
    inventory = inspect_bytes(source)
    decoder = IndependentContentDecoder(source, inventory)
    model = _PageModel(decoder, SpaceBuilder(decoder), exact=True)
    model.run_page(inventory, 0)
    return model


@pytest.mark.parametrize("nested", [False, True])
def test_soft_mask_cycle_is_rejected_by_planner_and_contract(nested: bool) -> None:
    document = _Document()
    if nested:
        document.form("/Inner", b"/M gs 0.2 g 0 0 1 1 re f")
        group = document.form("/Outer", b"/Inner Do")
    else:
        group = document.form("/Outer", b"/M gs 0.2 g 0 0 1 1 re f")
    document.soft_mask("/M", group)
    document.page(b"/Outer Do")
    source = document.save()

    plan = plan_bytes(source, _PRESERVE)

    assert RejectionCode.INVALID_CONTENT in _codes(plan)
    with pytest.raises(VerificationError, match="recursive soft-mask invocation"):
        _model(source)


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("self_mask", "recursive soft-mask invocation"),
        ("ancestor_mask", "recursive soft-mask invocation"),
        ("form", "content invocation is recursive or too deep"),
    ],
)
def test_protected_content_cycles_are_rejected_by_planner_and_contract(
    kind: str, message: str
) -> None:
    document = _Document()
    if kind == "ancestor_mask":
        document.form("/Inner", b"/M gs")
        group = document.form("/Outer", b"/Inner Do")
    elif kind == "form":
        group = document.form("/Outer", b"/Outer Do")
    else:
        group = document.form("/Outer", b"/M gs")
    document.soft_mask("/M", group)
    document.page(b"/M gs 0.2 g 0 0 1 1 re f")
    source = document.save()

    plan = plan_bytes(source, _PRESERVE)

    assert RejectionCode.INVALID_CONTENT in _codes(plan)
    with pytest.raises(VerificationError, match=message):
        _model(source)


def _image(document: _Document, name: str, *, mask: bool) -> None:
    document.resources.XObject[name] = document.pdf.make_stream(
        b"\x00",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=1,
        Height=1,
        ImageMask=mask,
        **({} if mask else {"ColorSpace": pikepdf.Name.DeviceGray, "BitsPerComponent": 8}),
    )


def _mask_state(document: _Document) -> None:
    group = document.pdf.make_stream(b"", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
    document.soft_mask("/M", group)


@pytest.mark.parametrize(
    ("glyph", "content", "message"),
    [
        (b"0 0 d0 0.5 sc", b"BT /T 1 Tf (a) Tj ET", "text color space"),
        (b"0 0 d0", b"BT /T 1 Tf 5 TJ ET", "text array operand"),
        (b"0 0 d0", b"BT /T 1 Tf Tj ET", "text operand is missing"),
        (b"0 0 d0", b"BT /T 1 Tf 5 Tj ET", "not a string"),
        (b"0 0 0 0 1 1 d1 1 g", b"BT /T 1 Tf (a) Tj ET", "uncolored glyph sets a color"),
        (b"0 0 0 0 1 1 d1 /Im Do", b"BT /T 1 Tf (a) Tj ET", "image in an uncolored glyph"),
        (b"0 0 d0 /M gs", b"BT /T 1 Tf (a) Tj ET", "soft mask inside"),
        (b"0 0 d0 /Fm Do", b"BT /T 1 Tf (a) Tj ET", "unsupported XObject"),
        (b"0 0 d0 BT (a) Tj ET", b"BT /T 1 Tf (a) Tj ET", "text inside a Type 3 glyph"),
        (b"0 0 d0", b"BT /T 1 Tf 1 Tr (a) Tj ET", "rendering mode"),
        (b"0 0 d0", b"BT /T 1 Tf (b) Tj ET", "no glyph name"),
        (b"0 0 d0", b"/Nope gs", "missing graphics state"),
        (b"0 0 d0", b"/Loop Do", "recursive"),
        (b"0 0 d0", b"/Ps Do", "unsupported XObject"),
        (b"0 0 d0", b"/Bad Do", "not a stream"),
    ],
)
def test_contract_model_rejects_content_outside_the_verified_subset(
    glyph: bytes, content: bytes, message: str
) -> None:
    document = _Document()
    document.type3("/T", glyph)
    document.form("/Fm", b"")
    _image(document, "/Im", mask=False)
    _mask_state(document)
    loop = document.form("/Loop", b"/Loop Do")
    loop.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Loop=loop))
    document.resources.XObject.Ps = document.pdf.make_stream(
        b"", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.PS
    )
    document.resources.XObject.Bad = document.pdf.make_indirect(pikepdf.Dictionary())
    document.page(content)

    with pytest.raises(VerificationError, match=message):
        _model(document.save())


def test_contract_model_follows_graphics_state_fonts_and_repeated_masks() -> None:
    document = _Document()
    document.type3("/T", b"0 0 d0 0.2 g 0 0 1 1 re f")
    document.resources.ExtGState.F = pikepdf.Dictionary(
        Font=pikepdf.Array([document.resources.Font.T, 1])
    )
    _image(document, "/Stencil", mask=True)
    _mask_state(document)
    document.page(b"/F gs /M gs /M gs BT (a) Tj ET /Stencil Do")

    model = _model(document.save())

    assert [paint.kind for paint in model.paints] == ["text", "stencil_mask"]
    assert len(model.protected) == 1


def _masked_shading(document: _Document) -> None:
    function = document.pdf.make_indirect(
        pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[1, 0.78431, 0], C1=[0, 0, 1], N=1)
    )
    shading = document.pdf.make_indirect(
        pikepdf.Dictionary(
            ShadingType=2, ColorSpace=pikepdf.Name.DeviceRGB, Coords=[0, 0, 1, 1], Function=function
        )
    )
    group = document.pdf.make_stream(
        b"/SH0 sh",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        Resources=pikepdf.Dictionary(Shading=pikepdf.Dictionary(SH0=shading)),
    )
    document.soft_mask("/M", group)


def _masked_shading_refs(source: bytes) -> set[ObjectRef]:
    with pikepdf.open(BytesIO(source)) as pdf:
        group = pdf.pages[0].Resources.ExtGState.M.SMask.G
        shading = group.Resources.Shading.SH0
        return {ObjectRef(*shading.objgen), ObjectRef(*shading.Function.objgen)}


def test_soft_mask_shading_is_preserved_and_not_selected() -> None:
    document = _Document()
    _masked_shading(document)
    document.page(b"/M gs 0.4 g 0 0 1 1 re f")
    source = document.save()

    plan = plan_bytes(source, Invert())

    _verified(source, plan)
    assert plan.revisions
    assert not {revision.stream for revision in plan.revisions} & _masked_shading_refs(source)


def test_contract_rejects_a_revised_soft_mask_shading() -> None:
    document = _Document()
    _masked_shading(document)
    document.page(b"/M gs")
    source = document.save()
    model = _model(source)
    plan = plan_bytes(source, Invert())
    decoder = IndependentContentDecoder(source, inspect_bytes(source))

    assert [use.protected for use in model.shadings] == [True]
    with pytest.raises(VerificationError, match="unselected shading was revised"):
        _check_page_shadings(
            (model, model), plan, (decoder, decoder), (set(), _masked_shading_refs(source), set())
        )


def test_contract_rejects_different_soft_mask_references() -> None:
    document = _Document()
    _mask_state(document)
    document.page(b"/M gs")
    masked = _model(document.save())
    plain = _Document()
    plain.page(b"")
    unmasked = _model(plain.save())

    with pytest.raises(VerificationError, match="references differ"):
        _compare_protected(masked, unmasked, (None, None))  # type: ignore[arg-type]  # decoders are unused when references differ


def test_explicitly_unmasked_images_are_not_stencil_paints() -> None:
    document = _Document()
    _image(document, "/Im", mask=False)
    document.page(b"0.2 g /Im Do 0 0 1 1 re f")
    source = document.save()

    plan = plan_bytes(source, Invert())

    assert plan.counts.images_skipped == 1
    _verified(source, plan)


def test_writer_bounds_the_output_of_an_invoked_stream() -> None:
    document = _Document()
    document.form("/Fm", b"0.25 g 0 0 1 1 re f")
    document.page(b"/Fm Do")
    source = document.save()
    plan = plan_bytes(source, Invert())
    (revision,) = plan.revisions
    longer = replace(revision.patches[0], replacement=b"0.75" + b" " * 64)
    policy = InspectionPolicy(max_page_content_bytes=32)

    with pytest.raises(PdfError) as error:
        append_content_batch_revision(
            source, plan.input_sha256, (replace(revision, patches=(longer,)),), policy=policy
        )

    assert error.value.code == RejectionCode.RESOURCE_LIMIT


def test_inline_stencils_in_uncolored_glyphs_take_the_text_color() -> None:
    document = _Document()
    glyph = document.type3(
        "/T", b"750 0 0 0 1 1 d1 q 1 0 0 1 0 0 cm BI /IM true /W 8 /H 1 ID \x0f EI Q"
    )
    page = document.page(b"0.2 g BT /T 1 Tf (a) Tj ET")
    source = document.save()

    plan = plan_bytes(source, _PRESERVE)

    assert not plan.rejected, plan.blockers
    assert _edits(source, plan) == {page.read_bytes(): b"0.8 g BT /T 1 Tf (a) Tj ET"}
    assert glyph.read_bytes() not in _edits(source, plan)
    _verified(source, plan)


def test_sampled_inline_images_in_uncolored_glyphs_stay_blocked() -> None:
    document = _Document()
    document.type3("/T", b"750 0 0 0 1 1 d1 BI /W 1 /H 1 /CS /G /BPC 8 ID x EI")
    document.page(b"0.2 g BT /T 1 Tf (a) Tj ET")

    plan = plan_bytes(document.save(), _PRESERVE)

    assert RejectionCode.UNSUPPORTED_TYPE3_FONT in {blocker.code for blocker in plan.blockers}
