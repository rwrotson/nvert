import hashlib
import importlib
from collections.abc import Callable, Sequence
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import cast

import pikepdf
import pytest
from pyhanko.pdf_utils import generic

from nvert.services.pdf import (
    Invert,
    PaintSelector,
    RejectionCode,
    Replace,
    ResourceCopy,
    ResourceIsolation,
    ResourceUpdate,
    StreamClone,
    TransformPlan,
    TransformPolicy,
    apply_transform,
    inspect_bytes,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf import routing as routing_module
from nvert.services.pdf import writer as writer_module
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.errors import VerificationError, WriterError
from nvert.services.pdf.report import transform_report
from nvert.services.pdf.types import InspectionPolicy, ObjectRef, ObjectRevision, PageCanvas
from nvert.services.pdf.verify import (
    _effective_resources,
    _marks_structure,
    verify_content_batch_candidate,
)
from nvert.services.pdf.verify_transform import _check_contract
from nvert.services.pdf.writer import append_content_batch_revision

_TEXT_ONLY = TransformPolicy(selector=PaintSelector(paths=False, stencils=False))
_RED_TO_BLUE = Replace(source=(255, 0, 0), target=(0, 0, 255))
_TEXT = b"BT /F1 1 Tf (a) Tj ET"


class _Book:
    """Build pages that invoke Form XObjects through chosen resource dictionaries."""

    def __init__(self) -> None:
        self.pdf = pikepdf.new()
        self.font = self.pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
            )
        )

    def form(self, content: bytes, **entries: object) -> pikepdf.Stream:
        return self.pdf.make_stream(
            content,
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 10, 10]),
            **entries,
        )

    def resources(self, **xobjects: pikepdf.Object) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=self.font),
            XObject=pikepdf.Dictionary({f"/{name}": item for name, item in xobjects.items()}),
        )

    def page(self, content: bytes, resources: pikepdf.Object | None = None) -> pikepdf.Page:
        page = self.pdf.add_blank_page(page_size=(10, 10))
        if resources is not None:
            page.obj.Resources = resources
        page.obj.Contents = self.pdf.make_stream(content)
        return page

    def save(self) -> bytes:
        output = BytesIO()
        self.pdf.save(output)
        return output.getvalue()


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source,
        plan.input_sha256,
        plan.revisions,
        isolation=plan.isolation,
        canvases=plan.canvases,
    )


def _verified(source: bytes, plan: TransformPlan) -> bytes:
    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    return candidate


def _codes(plan: TransformPlan) -> list[RejectionCode]:
    return [blocker.code for blocker in plan.blockers]


def _xobject(pdf: pikepdf.Pdf, page: int, name: str) -> tuple[int, int]:
    xobject: tuple[int, int] = pdf.pages[page].Resources.XObject[name].objgen
    return xobject


def _shared_form_book(*colors: bytes) -> tuple[bytes, ObjectRef]:
    """Pages that fill a path with their color and then show text through one shared Form."""
    book = _Book()
    form = book.form(_TEXT)
    for color in colors:
        book.page(color + b" 0 0 1 1 re f /Fm Do", book.resources(Fm=form))
    source = book.save()
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Fm.objgen)
    return source, ref


def test_inventory_reports_the_first_free_object_number() -> None:
    source, _ = _shared_form_book(b"1 0 0 rg")

    with pikepdf.open(BytesIO(source)) as pdf:
        assert inspect_bytes(source).next_object_number == int(pdf.trailer.Size)


def test_shared_form_is_cloned_for_one_page_and_left_unchanged_for_another(
    tmp_path: Path,
) -> None:
    source, form = _shared_form_book(b"1 0 0 rg", b"0 1 0 rg")
    next_number = inspect_bytes(source).next_object_number

    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)

    assert plan.revisions == ()
    assert plan.counts.clones == 1
    assert plan.counts.resource_copies == 1
    assert plan.affected_pages == (0,)
    (clone,) = plan.isolation.clones
    assert (clone.source, clone.new, clone.resources) == (form, ObjectRef(next_number, 0), None)
    (copy,) = plan.isolation.copies
    assert copy.bindings == (("/Fm", clone.new),)
    path = tmp_path / "input.pdf"
    path.write_bytes(source)
    result = apply_transform(path, plan, tmp_path / "output.pdf")
    assert result.status == "complete"
    with pikepdf.open(tmp_path / "output.pdf") as pdf:
        assert _xobject(pdf, 0, "/Fm") == (clone.new.number, 0)
        assert _xobject(pdf, 1, "/Fm") == (form.number, form.generation)
        assert pdf.get_object(form.number, form.generation).read_bytes() == _TEXT
        assert pdf.get_object(clone.new.number, 0).read_bytes() == (
            b"BT /F1 1 Tf \n0 0 1 rg\n(a) Tj\n1 0 0 rg\n ET"
        )


@pytest.mark.parametrize("cached", [64, 1])
def test_contract_verifier_parses_a_shared_form_once_per_document(
    monkeypatch: pytest.MonkeyPatch, cached: int
) -> None:
    book = _Book()
    form = book.form(_TEXT)
    other = book.form(_TEXT)
    for _ in range(3):
        book.page(b"1 0 0 rg /Fm Do /Fo Do", book.resources(Fm=form, Fo=other))
    source = book.save()
    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)
    decoded: list[ObjectRef] = []
    original = IndependentContentDecoder.decode_stream

    def counting(self: IndependentContentDecoder, ref: ObjectRef) -> bytes:
        decoded.append(ref)
        return original(self, ref)

    # The package re-exports the verify_transform function under the module name.
    module = importlib.import_module("nvert.services.pdf.verify_transform")
    monkeypatch.setattr(module, "_PARSED_STREAMS", cached)
    monkeypatch.setattr(IndependentContentDecoder, "decode_stream", counting)

    _check_contract(source, _candidate(source, plan), plan, InspectionPolicy())

    with pikepdf.open(BytesIO(source)) as pdf:
        form_ref = ObjectRef(*_xobject(pdf, 0, "/Fm"))
    # The inline-image check reads the Form once per document; the page model reads it once per
    # document, or on each of the three pages when the cache evicts it between uses.
    assert decoded.count(form_ref) == 2 + (2 if cached > 1 else 6)


def test_page_selection_isolates_shared_form_from_unselected_page() -> None:
    source, form = _shared_form_book(b"0.2 g", b"0.2 g")
    policy = TransformPolicy(pages=(0,), selector=PaintSelector(paths=False, stencils=False))

    plan = plan_bytes(source, Invert(canvas="preserve"), policy)

    assert plan.selected_pages == (0,)
    assert plan.affected_pages == (0,)
    assert plan.counts.clones == 1
    candidate = _verified(source, plan)
    with pytest.raises(VerificationError):
        verify_transform(source, candidate, replace(plan, selected_pages=(1,)))
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert _xobject(pdf, 0, "/Fm") != (form.number, form.generation)
        assert _xobject(pdf, 1, "/Fm") == (form.number, form.generation)
        assert pdf.get_object(form.number, form.generation).read_bytes() == _TEXT


def test_page_selection_adds_canvas_only_to_selected_page() -> None:
    book = _Book()
    for color in (b"0.2 g", b"0.4 g"):
        book.page(color + b" 0 0 1 1 re f")
    source = book.save()

    plan = plan_bytes(source, Invert(), TransformPolicy(pages=(0,)))

    assert not plan.rejected, plan.blockers
    assert len(plan.canvases) == 1
    assert plan.affected_pages == (0,)
    candidate = _verified(source, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert len(pdf.pages[0].Contents) == 2
        assert pdf.pages[1].Contents.read_bytes() == b"0.4 g 0 0 1 1 re f"


def test_partial_mode_isolates_shared_form_from_skipped_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, form = _shared_form_book(b"0.2 g", b"0.4 g")
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.get_object(form.number, form.generation).write(b"1 0 0 rg " + _TEXT)
        original = pdf.pages[1].Contents.read_bytes()
        pdf.pages[1].Contents = pdf.make_stream(original + b" 0 0 0 1 k 0 0 1 1 re f")
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(allow_partial=True))

    assert plan.partial
    assert plan.skipped_pages == (1,)
    assert plan.affected_pages == (0,)
    assert plan.counts.clones == 1
    candidate = _verified(source, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert _xobject(pdf, 0, "/Fm") != (form.number, form.generation)
        assert _xobject(pdf, 1, "/Fm") == (form.number, form.generation)
        assert pdf.pages[1].Contents.read_bytes() == (original + b" 0 0 0 1 k 0 0 1 1 re f")

    source_path = tmp_path / "input.pdf"
    source_path.write_bytes(source)
    result = apply_transform(source_path, plan, tmp_path / "output.pdf")
    changed = cast(
        list[dict[str, object]],
        transform_report(inspect_bytes(source), plan, result)["changed_objects"],
    )
    reasons = {reason for item in changed for reason in cast(list[str], item["reasons"])}
    assert {"isolated_stream_clone", "resource_copy", "resource_binding"} <= reasons

    original_updates = writer_module._page_updates
    skipped_stream = inspect_bytes(source).page_contents[1].streams[0]

    def swapped_contents(
        snapshot: writer_module._SourceSnapshot,
        isolation: ResourceIsolation,
        canvases: Sequence[PageCanvas],
    ) -> list[tuple[ObjectRef, generic.PdfObject]]:
        ((page, _),) = original_updates(snapshot, isolation, canvases)
        entries = writer_module._object_entries(snapshot, page)
        replacement = writer_module._raw_dictionary(
            entries,
            {
                "/Resources": writer_module._reference(plan.isolation.updates[0].resources),
                "/Contents": writer_module._reference(skipped_stream),
            },
        )
        return [(page, replacement)]

    monkeypatch.setattr(writer_module, "_page_updates", swapped_contents)
    error = _byte_failure(source, _candidate(source, plan), plan)
    assert "Contents references changed" in str(error)


def test_shared_form_is_edited_in_place_for_the_first_variant() -> None:
    source, form = _shared_form_book(b"0.2 g", b"0.4 g")

    plan = plan_bytes(source, Invert(), _TEXT_ONLY)

    assert [revision.stream for revision in plan.revisions] == [form]
    assert plan.counts.clones == 1
    assert plan.affected_pages == (0, 1)
    candidate = _verified(source, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert _xobject(pdf, 0, "/Fm") == (form.number, form.generation)
        assert _xobject(pdf, 1, "/Fm") == (plan.isolation.clones[0].new.number, 0)


def test_form_used_as_soft_mask_keeps_the_original_for_the_mask() -> None:
    book = _Book()
    form = book.form(b"0.2 g 0 0 1 1 re f")
    mask = pikepdf.Dictionary(S=pikepdf.Name.Luminosity, G=form)
    resources = book.resources(Fm=form)
    resources.ExtGState = pikepdf.Dictionary(M=pikepdf.Dictionary(SMask=mask))
    book.page(b"/M gs /Fm Do", resources)
    source = book.save()

    plan = plan_bytes(source, Invert())

    candidate = _verified(source, plan)
    (clone,) = plan.isolation.clones
    with pikepdf.open(BytesIO(candidate)) as pdf:
        page = pdf.pages[0]
        assert page.Resources.ExtGState.M.SMask.G.objgen == (clone.source.number, 0)
        assert _xobject(pdf, 0, "/Fm") == (clone.new.number, 0)
        assert pdf.get_object(clone.new.number, 0).read_bytes() == b"0.8 g 0 0 1 1 re f"
        assert page.Resources.ExtGState.M.SMask.G.read_bytes() == b"0.2 g 0 0 1 1 re f"


def test_resources_inherited_from_the_page_tree_are_copied_for_the_page() -> None:
    book = _Book()
    book.page(b"1 0 0 rg 0 0 1 1 re f /Fm Do")
    book.page(b"0 1 0 rg 0 0 1 1 re f /Fm Do")
    # pikepdf's page API pushes inherited attributes down, so add them after reopening.
    with pikepdf.open(BytesIO(book.save())) as pdf:
        copy = _Book()
        copy.pdf = pdf
        font = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1)
        )
        copy.font = font
        for kid in pdf.Root.Pages.Kids:
            del kid.Resources
        pdf.Root.Pages.Resources = copy.resources(Fm=copy.form(_TEXT))
        output = BytesIO()
        pdf.save(output)
        source = output.getvalue()

    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)

    candidate = _verified(source, plan)
    (update,) = plan.isolation.updates
    # pikepdf pushes inherited attributes down when it reads pages; the inventory does not.
    before, after = inspect_bytes(source), inspect_bytes(candidate)
    pages_node = before.page_resources[0].owner
    assert pages_node not in before.page_refs
    assert update.page == before.page_refs[0]
    assert after.page_resources[0].owner == update.page
    assert after.page_resources[0].dictionary == update.resources
    assert after.page_resources[1] == before.page_resources[1]
    assert after.page_resources[1].owner == pages_node


def test_nested_form_clones_its_parent_with_rebound_resources() -> None:
    book = _Book()
    inner = book.form(_TEXT)
    outer = book.form(b"/In Do", Resources=book.resources(In=inner))
    book.page(b"1 0 0 rg 0 0 1 1 re f /Out Do", book.resources(Out=outer))
    book.page(b"0 1 0 rg 0 0 1 1 re f /Out Do", book.resources(Out=outer))
    source = book.save()

    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)

    candidate = _verified(source, plan)
    assert plan.counts.clones == 2
    assert plan.counts.resource_copies == 2
    clones = {clone.source: clone for clone in plan.isolation.clones}
    with pikepdf.open(BytesIO(candidate)) as pdf:
        new_outer = pdf.pages[0].Resources.XObject.Out
        old_outer = pdf.pages[1].Resources.XObject.Out
        outer_clone = clones[ObjectRef(*old_outer.objgen)]
        assert new_outer.objgen == (outer_clone.new.number, 0)
        assert outer_clone.resources is not None
        assert new_outer.Resources.objgen == (outer_clone.resources.number, 0)
        inner_ref = ObjectRef(*old_outer.Resources.XObject.In.objgen)
        assert new_outer.Resources.XObject.In.objgen == (clones[inner_ref].new.number, 0)
        assert new_outer.read_bytes() == b"/In Do"


def test_pages_sharing_resources_share_one_copy() -> None:
    book = _Book()
    form = book.form(_TEXT)
    shared = book.pdf.make_indirect(book.resources(Fm=form))
    for color in (b"1 0 0 rg", b"1 0 0 rg", b"0 1 0 rg"):
        book.page(color + b" 0 0 1 1 re f /Fm Do", shared)
    source = book.save()

    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)

    _verified(source, plan)
    assert plan.counts.clones == 1
    (copy,) = plan.isolation.copies
    assert [update.resources for update in plan.isolation.updates] == [copy.new, copy.new]
    assert plan.affected_pages == (0, 1)


def test_two_variants_under_one_name_in_one_scope_are_rejected() -> None:
    source, form = _shared_form_book(b"1 0 0 rg 0 0 1 1 re f /Fm Do 0 1 0 rg")

    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)

    assert _codes(plan) == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]
    assert plan.blockers[0].stream == form
    assert "two variants under /Fm" in plan.blockers[0].message
    assert plan.isolation.empty


def test_soft_mask_sharing_the_page_name_of_a_cloned_form_is_rejected() -> None:
    book = _Book()
    inner = book.form(b"0.2 g 0 0 1 1 re f")
    group = book.form(b"/Fm Do")
    mask = pikepdf.Dictionary(S=pikepdf.Name.Luminosity, G=group)
    resources = book.resources(Fm=inner)
    resources.ExtGState = pikepdf.Dictionary(M=pikepdf.Dictionary(SMask=mask))
    book.page(b"/M gs /Fm Do", resources)

    plan = plan_bytes(book.save(), Invert())

    assert _codes(plan) == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]


def test_shared_soft_mask_uses_each_inherited_resource_scope() -> None:
    book = _Book()
    group = book.form(b"/Fm Do")
    mask = pikepdf.Dictionary(S=pikepdf.Name.Luminosity, G=group)
    first = book.form(b"0.3 g 0 0 1 1 re f")
    second = book.form(b"0.2 g 0 0 1 1 re f")
    outer = []
    for child, content in ((first, b"/M gs"), (second, b"/M gs /Fm Do")):
        resources = book.resources(Fm=child)
        resources.ExtGState = pikepdf.Dictionary(M=pikepdf.Dictionary(SMask=mask))
        outer.append(book.form(content, Resources=resources))
    book.page(b"/O1 Do /O2 Do", book.resources(O1=outer[0], O2=outer[1]))
    source = book.save()

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert _codes(plan) == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.O2.Resources.XObject.Fm.write(b"0.8 g 0 0 1 1 re f")
        output = BytesIO()
        pdf.save(output)
    with pytest.raises(VerificationError, match="soft-mask content changed"):
        _check_contract(source, output.getvalue(), plan, InspectionPolicy())


def test_untouched_cmyk_soft_mask_can_be_verified() -> None:
    book = _Book()
    group = book.form(b"0 0 0 1 k 0 0 1 1 re f")
    resources = book.resources()
    resources.ExtGState = pikepdf.Dictionary(
        M=pikepdf.Dictionary(SMask=pikepdf.Dictionary(S=pikepdf.Name.Luminosity, G=group))
    )
    source_page = b"/M gs 1 0 0 rg 0 0 1 1 re f"
    book.page(source_page, resources)
    source = book.save()

    _verified(source, plan_bytes(source, Invert()))


def _tagged_shared_form(content: bytes, **entries: object) -> bytes:
    """Two pages of a tagged document whose shared Form needs a different edit on each page."""
    book = _Book()
    form = book.form(content, **entries)
    properties = pikepdf.Dictionary(
        P0=pikepdf.Dictionary(MCID=0),
        oc1=book.pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.OCG, Name=pikepdf.String("Layer"))
        ),
    )
    form.Resources = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=book.font), Properties=properties
    )
    book.pdf.Root.StructTreeRoot = book.pdf.make_indirect(
        pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot)
    )
    book.page(b"1 0 0 rg 0 0 1 1 re f /Fm Do", book.resources(Fm=form))
    book.page(b"0 1 0 rg 0 0 1 1 re f /Fm Do", book.resources(Fm=form))
    return book.save()


@pytest.mark.parametrize(
    ("content", "entries"),
    [
        (b"/P <</MCID 0>> BDC " + _TEXT + b" EMC", {}),
        (b"/Span /P0 BDC " + _TEXT + b" EMC", {}),
        (b"/Span % a comment\n/P0 DP " + _TEXT, {}),
        (_TEXT, {"StructParents": 0}),
    ],
)
def test_tagged_form_clones_are_rejected(content: bytes, entries: dict[str, object]) -> None:
    plan = plan_bytes(_tagged_shared_form(content, **entries), _RED_TO_BLUE, _TEXT_ONLY)

    assert _codes(plan) == [RejectionCode.UNSAFE_TAGGED_CLONE]


def test_tagged_documents_clone_optional_content_forms() -> None:
    source = _tagged_shared_form(b"/OC /oc1 BDC " + _TEXT + b" EMC")

    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)

    assert plan.counts.clones == 1
    _verified(source, plan)


@pytest.mark.parametrize(
    ("content", "entries"),
    [
        (b"/Span /P0 BDC " + _TEXT + b" EMC", {}),
        (b"/P <</MCID 0>> BDC " + _TEXT + b" EMC", {}),
        (_TEXT, {"StructParents": 0}),
    ],
)
def test_verifier_rejects_tagged_clones_independently(
    monkeypatch: pytest.MonkeyPatch, content: bytes, entries: dict[str, object]
) -> None:
    source = _tagged_shared_form(content, **entries)
    monkeypatch.setattr(routing_module._Router, "_check_clone", lambda _self, _key: None)
    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)
    assert plan.counts.clones == 1

    with pytest.raises(VerificationError, match="duplicates structure references"):
        verify_transform(source, _candidate(source, plan), plan)


def test_untagged_documents_clone_marked_content_forms() -> None:
    book = _Book()
    form = book.form(b"/P <</MCID 0>> BDC " + _TEXT + b" EMC")
    book.page(b"1 0 0 rg 0 0 1 1 re f /Fm Do", book.resources(Fm=form))
    book.page(b"0 1 0 rg 0 0 1 1 re f /Fm Do", book.resources(Fm=form))
    source = book.save()

    _verified(source, plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY))


def test_tagged_clone_check_fails_closed_on_malformed_content() -> None:
    stream = pikepdf.new().make_stream(b"/Span /P0 BDC (unterminated")

    with pytest.raises(VerificationError, match="cannot parse clone content"):
        _marks_structure(stream)


def test_page_content_streams_needing_different_edits_are_rejected() -> None:
    book = _Book()
    stream = book.pdf.make_stream(b"0 0 1 1 re f BT /F1 1 Tf (a) Tj ET")
    for color in (b"1 0 0 rg", b"0 1 0 rg"):
        page = book.page(color, book.resources())
        page.obj.Contents = pikepdf.Array([page.obj.Contents, stream])

    plan = plan_bytes(book.save(), _RED_TO_BLUE, _TEXT_ONLY)

    assert _codes(plan) == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]
    assert "page content stream" in plan.blockers[0].message


def test_encrypted_documents_that_need_clones_are_rejected(tmp_path: Path) -> None:
    source, _ = _shared_form_book(b"1 0 0 rg", b"0 1 0 rg")
    path = tmp_path / "encrypted.pdf"
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.save(path, encryption=pikepdf.Encryption(owner="owner", user="", R=6))

    plan = plan_bytes(path.read_bytes(), _RED_TO_BLUE, _TEXT_ONLY)

    assert _codes(plan) == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]
    assert "encrypted" in plan.blockers[0].message


def _isolated_plan() -> tuple[bytes, TransformPlan]:
    source, _ = _shared_form_book(b"1 0 0 rg", b"0 1 0 rg")
    return source, plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)


def _with_isolation(
    plan: TransformPlan,
    *,
    clones: tuple[StreamClone, ...] | None = None,
    copies: tuple[ResourceCopy, ...] | None = None,
    updates: tuple[ResourceUpdate, ...] | None = None,
) -> TransformPlan:
    current = plan.isolation
    isolation = ResourceIsolation(
        current.clones if clones is None else clones,
        current.copies if copies is None else copies,
        current.updates if updates is None else updates,
    )
    return replace(plan, isolation=isolation)


def _writer_rejects(source: bytes, plan: TransformPlan, message: str) -> None:
    with pytest.raises(WriterError, match=message) as error:
        _candidate(source, plan)
    assert error.value.code == RejectionCode.INVALID_PLAN


def test_writer_rejects_inconsistent_isolation_records() -> None:
    source, plan = _isolated_plan()
    (clone,) = plan.isolation.clones
    (copy,) = plan.isolation.copies
    (update,) = plan.isolation.updates
    shifted = ObjectRef(clone.new.number + 5, 0)
    page = update.page
    other_page = ObjectRef(page.number + 100, 0)

    _writer_rejects(
        source, _with_isolation(plan, clones=(replace(clone, new=shifted),)), "numbers differ"
    )
    _writer_rejects(
        source, _with_isolation(plan, clones=(replace(clone, source=page),)), "not a Form"
    )
    _writer_rejects(
        source,
        _with_isolation(plan, updates=(replace(update, page=other_page),)),
        "not a planned page",
    )
    _writer_rejects(
        source,
        _with_isolation(plan, updates=(update, update)),
        "repeats a page",
    )
    _writer_rejects(
        source,
        _with_isolation(plan, copies=(replace(copy, bindings=(("/Other", clone.new),)),)),
        "unknown name",
    )
    _writer_rejects(
        source,
        _with_isolation(plan, copies=(replace(copy, owner=clone.source),)),
        "has no resources",
    )
    _writer_rejects(
        source,
        _with_isolation(plan, copies=(replace(copy, owner=ObjectRef(1, 0)),)),
        "not a page or Form",
    )


def test_writer_rejects_isolation_in_encrypted_documents(tmp_path: Path) -> None:
    source, plan = _isolated_plan()
    path = tmp_path / "encrypted.pdf"
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.save(path, encryption=pikepdf.Encryption(owner="owner", user="", R=6))
    encrypted = path.read_bytes()
    forged = replace(plan, input_sha256=hashlib.sha256(encrypted).hexdigest())

    _writer_rejects(encrypted, forged, "encrypted")


def _byte_failure(source: bytes, candidate: bytes, plan: TransformPlan) -> VerificationError:
    with pytest.raises(VerificationError) as error:
        verify_content_batch_candidate(source, candidate, plan.revisions, isolation=plan.isolation)
    return error.value


def test_byte_layer_rejects_a_clone_with_a_changed_bounding_box(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, plan = _isolated_plan()
    original = writer_module._clone_stream

    def wider(snapshot: writer_module._SourceSnapshot, clone: StreamClone) -> object:
        stream = original(snapshot, clone)
        stream["/BBox"] = writer_module._RawValue(b"[0 0 20 10]")
        return stream

    monkeypatch.setattr(writer_module, "_clone_stream", wider)

    error = _byte_failure(source, _candidate(source, plan), plan)
    assert "clone dictionary differs" in str(error)


def test_byte_layer_rejects_an_extra_new_object(monkeypatch: pytest.MonkeyPatch) -> None:
    source, plan = _isolated_plan()
    original = writer_module._new_objects

    def extra(
        snapshot: writer_module._SourceSnapshot,
        isolation: ResourceIsolation,
        canvases: Sequence[PageCanvas],
        object_revisions: Sequence[ObjectRevision],
    ) -> tuple[
        list[tuple[ObjectRef, generic.PdfObject]], list[tuple[ObjectRef, generic.PdfObject]]
    ]:
        added, pages = original(snapshot, isolation, canvases, object_revisions)
        last = added[-1][0]
        return [*added, (ObjectRef(last.number + 1, 0), writer_module._RawValue(b"null"))], pages

    monkeypatch.setattr(writer_module, "_new_objects", extra)

    error = _byte_failure(source, _candidate(source, plan), plan)
    assert error.check == "xref_objects"


def test_byte_layer_rejects_an_edited_pages_dictionary(monkeypatch: pytest.MonkeyPatch) -> None:
    source, plan = _isolated_plan()
    original = writer_module._page_updates

    def with_pages(
        snapshot: writer_module._SourceSnapshot,
        isolation: ResourceIsolation,
        canvases: Sequence[PageCanvas],
    ) -> list[tuple[ObjectRef, generic.PdfObject]]:
        pages = original(snapshot, isolation, canvases)
        with pikepdf.open(BytesIO(source)) as pdf:
            root = ObjectRef(*pdf.Root.Pages.objgen)
        entries = writer_module._object_entries(snapshot, root)
        rotated = writer_module._raw_dictionary(
            entries, {"/Rotate": writer_module._RawValue(b"90")}
        )
        return [*pages, (root, rotated)]

    monkeypatch.setattr(writer_module, "_page_updates", with_pages)

    error = _byte_failure(source, _candidate(source, plan), plan)
    assert error.check in {"existing_objects", "xref_objects"}


def test_byte_layer_rejects_a_copy_with_an_extra_rebinding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    book = _Book()
    form = book.form(_TEXT)
    other = book.form(b"0 0 1 1 re f")
    for color in (b"1 0 0 rg", b"0 1 0 rg"):
        book.page(color + b" 0 0 1 1 re f /Fm Do", book.resources(Fm=form, Other=other))
    source = book.save()
    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)
    original = writer_module._resource_copy

    def rebind_more(
        snapshot: writer_module._SourceSnapshot,
        copy: ResourceCopy,
        resource_revisions: dict[ObjectRef, bytes],
    ) -> object:
        extra = (*copy.bindings, ("/Other", copy.bindings[0][1]))
        return original(snapshot, replace(copy, bindings=extra), resource_revisions)

    monkeypatch.setattr(writer_module, "_resource_copy", rebind_more)

    error = _byte_failure(source, _candidate(source, plan), plan)
    assert "resource copy" in str(error)


def test_contract_layer_rejects_a_binding_swapped_on_the_wrong_page() -> None:
    source, plan = _isolated_plan()
    with pikepdf.open(BytesIO(source)) as pdf:
        second = ObjectRef(*pdf.pages[1].objgen)
    (update,) = plan.isolation.updates
    forged = replace(
        _with_isolation(plan, updates=(ResourceUpdate(second, update.resources),)),
        affected_pages=(1,),
    )

    with pytest.raises(VerificationError) as error:
        verify_transform(source, _candidate(source, forged), forged)
    assert error.value.check == "paint_contract"


def test_byte_layer_rejects_a_page_sharing_a_copy_of_other_resources() -> None:
    book = _Book()
    form = book.form(_TEXT)
    book.page(b"1 0 0 rg 0 0 1 1 re f /Fm Do", book.resources(Fm=form))
    book.page(b"0 1 0 rg 0 0 1 1 re f /Fm Do /Fm Do", book.resources(Fm=form, X=form))
    source = book.save()
    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)
    with pikepdf.open(BytesIO(source)) as pdf:
        second = ObjectRef(*pdf.pages[1].objgen)
    (update,) = plan.isolation.updates
    forged = _with_isolation(plan, updates=(update, ResourceUpdate(second, update.resources)))

    error = _byte_failure(source, _candidate(source, forged), forged)
    assert "other resources" in str(error)


def test_glyphs_needing_different_edits_are_rejected() -> None:
    book = _Book()
    glyph = book.pdf.make_stream(b"750 0 d0 0.2 g 0 0 1 1 re f")
    resources = book.resources()
    resources.Font.T = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type3,
        FontBBox=pikepdf.Array([0, 0, 1, 1]),
        FontMatrix=pikepdf.Array([0.001, 0, 0, 0.001, 0, 0]),
        CharProcs=pikepdf.Dictionary(a=glyph),
        Encoding=pikepdf.Dictionary(Differences=pikepdf.Array([97, pikepdf.Name.a])),
        FirstChar=97,
        LastChar=97,
        Widths=pikepdf.Array([750]),
    )
    # The soft mask shows the same glyph, so its description must stay unchanged.
    group = book.form(b"BT /T 1 Tf (a) Tj ET")
    mask = pikepdf.Dictionary(S=pikepdf.Name.Luminosity, G=group)
    resources.ExtGState = pikepdf.Dictionary(M=pikepdf.Dictionary(SMask=mask))
    book.page(b"/M gs BT /T 1 Tf (a) Tj ET", resources)

    plan = plan_bytes(book.save(), Invert())

    assert _codes(plan) == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]
    assert "Type 3 glyph description" in plan.blockers[0].message


def test_shared_glyph_uses_each_fonts_image_resources() -> None:
    book = _Book()
    glyph = book.pdf.make_stream(b"500 0 d0 /I Do")
    ordinary = book.pdf.make_stream(
        bytes((255, 0, 0)),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=1,
        Height=1,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
    )
    stencil = book.pdf.make_stream(
        bytes((128,)),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=1,
        Height=1,
        ImageMask=True,
        BitsPerComponent=1,
    )
    resources = book.resources()
    for name, image in (("T1", ordinary), ("T2", stencil)):
        resources.Font[f"/{name}"] = book.pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type3,
                FontBBox=pikepdf.Array([0, 0, 1000, 1000]),
                FontMatrix=pikepdf.Array([0.001, 0, 0, 0.001, 0, 0]),
                CharProcs=pikepdf.Dictionary(A=glyph),
                Encoding=pikepdf.Dictionary(Differences=pikepdf.Array([65, pikepdf.Name.A])),
                FirstChar=65,
                LastChar=65,
                Widths=pikepdf.Array([500]),
                Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(I=image)),
            )
        )
    book.page(b"1 0 0 rg BT /T1 10 Tf (A) Tj /T2 10 Tf (A) Tj ET", resources)
    source = book.save()

    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)

    assert not plan.rejected
    assert plan.counts.paints == 1
    assert plan.counts.paints_changed == 1
    _verified(source, plan)
    forged = replace(plan, revisions=(), affected_pages=())
    with pytest.raises(VerificationError, match="paint color differs"):
        verify_transform(source, source, forged)


def test_shared_glyph_uses_each_callers_inherited_resources() -> None:
    book = _Book()
    glyph = book.pdf.make_stream(b"500 0 d0 /I Do")
    font = book.pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type3,
            FontBBox=pikepdf.Array([0, 0, 1000, 1000]),
            FontMatrix=pikepdf.Array([0.001, 0, 0, 0.001, 0, 0]),
            CharProcs=pikepdf.Dictionary(A=glyph),
            Encoding=pikepdf.Dictionary(Differences=pikepdf.Array([65, pikepdf.Name.A])),
            FirstChar=65,
            LastChar=65,
            Widths=pikepdf.Array([500]),
        )
    )
    ordinary = book.pdf.make_stream(
        bytes((255, 0, 0)),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=1,
        Height=1,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
    )
    stencil = book.pdf.make_stream(
        bytes((128,)),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=1,
        Height=1,
        ImageMask=True,
        BitsPerComponent=1,
    )
    outer = []
    for image in (ordinary, stencil):
        resources = book.resources(I=image)
        resources.Font.T = font
        outer.append(book.form(b"BT /T 10 Tf (A) Tj ET", Resources=resources))
    book.page(b"1 0 0 rg /O1 Do /O2 Do", book.resources(O1=outer[0], O2=outer[1]))
    source = book.save()

    plan = plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)

    assert not plan.rejected
    assert plan.counts.paints == 1
    assert plan.counts.paints_changed == 1
    _verified(source, plan)


def test_pages_in_object_streams_are_updated() -> None:
    source, _ = _shared_form_book(b"1 0 0 rg", b"0 1 0 rg")
    with pikepdf.open(BytesIO(source)) as pdf:
        output = BytesIO()
        pdf.save(output, object_stream_mode=pikepdf.ObjectStreamMode.generate)
    compressed = output.getvalue()
    with pikepdf.open(BytesIO(compressed)) as pdf:
        form = ObjectRef(*pdf.pages[1].Resources.XObject.Fm.objgen)

    plan = plan_bytes(compressed, _RED_TO_BLUE, _TEXT_ONLY)

    candidate = _verified(compressed, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert _xobject(pdf, 1, "/Fm") == (form.number, form.generation)
        assert _xobject(pdf, 0, "/Fm") == (plan.isolation.clones[0].new.number, 0)


def test_tagged_documents_clone_forms_without_structure_references() -> None:
    book = _Book()
    form = book.form(_TEXT)
    book.pdf.Root.StructTreeRoot = book.pdf.make_indirect(
        pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot)
    )
    book.page(b"1 0 0 rg 0 0 1 1 re f /Fm Do", book.resources(Fm=form))
    book.page(b"0 1 0 rg 0 0 1 1 re f /Fm Do", book.resources(Fm=form))
    source = book.save()

    _verified(source, plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY))


def _nested_plan() -> tuple[bytes, TransformPlan]:
    book = _Book()
    inner = book.form(_TEXT)
    outer = book.form(b"/In Do", Resources=book.resources(In=inner))
    book.page(b"1 0 0 rg 0 0 1 1 re f /Out Do", book.resources(Out=outer))
    book.page(b"0 1 0 rg 0 0 1 1 re f /Out Do", book.resources(Out=outer))
    source = book.save()
    return source, plan_bytes(source, _RED_TO_BLUE, _TEXT_ONLY)


type _Mutation = Callable[[generic.DictionaryObject, TransformPlan], generic.PdfObject]


def _set(key: str, raw: bytes) -> _Mutation:
    def mutate(value: generic.DictionaryObject, _: TransformPlan) -> generic.PdfObject:
        value[generic.NameObject(key)] = writer_module._RawValue(raw)
        return value

    return mutate


def _delete(key: str) -> _Mutation:
    def mutate(value: generic.DictionaryObject, _: TransformPlan) -> generic.PdfObject:
        del value[generic.NameObject(key)]
        return value

    return mutate


def _point_at_clone(value: generic.DictionaryObject, plan: TransformPlan) -> generic.PdfObject:
    clone = plan.isolation.clones[0].new
    value[generic.NameObject("/Resources")] = writer_module._RawValue(b"%d 0 R" % clone.number)
    return value


def _as_stream(_: generic.DictionaryObject, __: TransformPlan) -> generic.PdfObject:
    return generic.StreamObject(stream_data=b"")


def _other_content(value: generic.DictionaryObject, _: TransformPlan) -> generic.PdfObject:
    entries = {key: item for key, item in value.items() if key not in ("/Length", "/Filter")}
    return generic.StreamObject(dict_data=entries, stream_data=b"/In Do ")


@pytest.mark.parametrize(
    ("helper", "mutate", "message"),
    [
        ("_page_updates", _set("/Rotate", b"90"), "updated page entries changed"),
        ("_page_updates", _set("/MediaBox", b"[0 0 20 20]"), "updated page entry changed"),
        ("_page_updates", _point_at_clone, "planned resources"),
        ("_resource_copy", _delete("/Font"), "categories differ"),
        ("_resource_copy", _set("/Font", b"<< >>"), "changed /Font"),
        ("_resource_copy", _set("/XObject", b"<< >>"), "XObject names differ"),
        ("_resource_copy", _as_stream, "not a dictionary"),
        ("_clone_stream", _delete("/Resources"), "resource copy"),
        ("_clone_stream", _other_content, "unexpected content"),
    ],
)
def test_byte_layer_rejects_mutated_isolation_objects(
    monkeypatch: pytest.MonkeyPatch, helper: str, mutate: _Mutation, message: str
) -> None:
    source, plan = _nested_plan()
    original = getattr(writer_module, helper)
    outer = next(clone for clone in plan.isolation.clones if clone.resources is not None)

    def mutated(snapshot: writer_module._SourceSnapshot, item: object, *rest: object) -> object:
        result = original(snapshot, item, *rest)
        if helper == "_page_updates":
            return [(ref, mutate(value, plan)) for ref, value in result]
        # Only the outer Form's clone and resource copy change; pages keep valid resources.
        if item != outer and getattr(item, "new", None) != outer.resources:
            return result
        return mutate(result, plan)

    monkeypatch.setattr(writer_module, helper, mutated)

    error = _byte_failure(source, _candidate(source, plan), plan)
    assert message in str(error)


def test_byte_layer_rejects_a_copy_that_does_not_rebind(monkeypatch: pytest.MonkeyPatch) -> None:
    source, plan = _isolated_plan()
    original = writer_module._resource_copy

    def unbound(
        snapshot: writer_module._SourceSnapshot,
        copy: ResourceCopy,
        resource_revisions: dict[ObjectRef, bytes],
    ) -> generic.DictionaryObject:
        return original(snapshot, replace(copy, bindings=()), resource_revisions)

    monkeypatch.setattr(writer_module, "_resource_copy", unbound)

    error = _byte_failure(source, _candidate(source, plan), plan)
    assert "does not rebind" in str(error)


def test_effective_resources_require_a_resource_dictionary() -> None:
    book = _Book()
    form = book.form(b"0 0 1 1 re f")
    book.page(b"/Fm Do", book.resources(Fm=form))
    with pikepdf.open(BytesIO(book.save())) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Fm.objgen)
        with pytest.raises(VerificationError, match="has no resources"):
            _effective_resources(pdf, ref)
