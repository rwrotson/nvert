import hashlib
import os
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import cast
from unittest.mock import Mock, call, patch

import pikepdf
import pytest
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PdfReader
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    StreamObject,
)

from nvert.services.pdf import InspectionPolicy, inspect_bytes, inspect_document
from nvert.services.pdf.errors import InspectionError
from nvert.services.pdf.inspect import (
    _appearance_uses,
    _catalog_features,
    _effective_page_resources,
    _linearized,
    _page_node,
    _page_refs,
    _resolve_allocated,
    _resource_streams,
    open_regular_input,
    read_input_snapshot,
    read_regular_input,
)
from nvert.services.pdf.types import (
    AnnotationInventory,
    AppearanceUse,
    CatalogFeatures,
    ObjectRef,
    PageAnnotations,
    PageContents,
    PageResources,
    ResourceBinding,
    ResourceStream,
)
from nvert.services.pdf.writer import append_comment_revision


def test_regular_input_uses_binary_flag_without_nonblocking_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "input.pdf"
    data = b"%PDF-1.7\r\n\x1a\r\n"
    source.write_bytes(data)
    real_open = os.open
    binary = getattr(os, "O_BINARY", 1 << 27)

    def open_binary(path: Path, flags: int) -> int:
        assert flags == os.O_RDONLY | binary
        if os.name != "nt":
            flags &= ~binary
        return real_open(path, flags)

    monkeypatch.delattr(os, "O_NONBLOCK", raising=False)
    monkeypatch.setattr(os, "O_BINARY", binary, raising=False)
    monkeypatch.setattr(os, "open", open_binary)
    with open_regular_input(source) as stream:
        assert stream.read() == data


def test_regular_input_bounds_short_reads(tmp_path: Path) -> None:
    with patch("nvert.services.pdf.inspect.open_regular_input") as open_input:
        read = open_input.return_value.__enter__.return_value.read1
        read.side_effect = [b"a", b"bc", b"def"]

        assert read_regular_input(tmp_path / "input", 6) == b"abcdef"

    assert read.call_args_list == [call(6), call(5), call(3)]


def test_input_snapshot_bounds_each_read(tmp_path: Path) -> None:
    source = tmp_path / "input.pdf"
    source.write_bytes(b"tiny")
    with patch("nvert.services.pdf.inspect.open_regular_input") as open_input:
        stream = open_input.return_value.__enter__.return_value
        stream.read.return_value = b"tiny"
        stream.read1.side_effect = [b"tiny", b""]

        assert read_input_snapshot(source, InspectionPolicy()) == b"tiny"

    assert stream.method_calls == [call.read1(1024**2), call.read1(1024**2)]


def test_inventory_agrees_on_basic_structure(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"% retained comment\n0 0 m 10 10 l S\n")

    result = inspect_document(source)

    assert result.input_sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    assert result.header_version == "1.3"
    assert result.effective_version == "1.3"
    assert result.page_count == 1
    assert result.page_refs == (ObjectRef(3, 0),)
    assert result.page_contents == (
        PageContents(page=ObjectRef(3, 0), form="stream", array=None, streams=(ObjectRef(4, 0),)),
    )
    assert result.page_resources == (
        PageResources(
            page=ObjectRef(3, 0),
            owner=ObjectRef(3, 0),
            dictionary=None,
            categories=(),
            bindings=(),
        ),
    )
    assert result.resource_streams == ()
    assert result.page_annotations == (
        PageAnnotations(page=ObjectRef(3, 0), array=None, annotations=()),
    )
    assert set(result.page_refs) <= set(result.reachable_refs)
    assert result.catalog_features == CatalogFeatures(
        output_intents=False,
        optional_content=False,
        structure_tree=False,
        acroform=False,
        metadata=False,
    )
    assert result.schema_version == 14
    assert result.revision_count == 1
    assert not result.encrypted
    assert not result.signed


def test_byte_snapshot_inventory_matches_file_inventory(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")

    assert inspect_bytes(source.read_bytes()) == inspect_document(source)


def test_inventory_records_catalog_preservation_features(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    featured = tmp_path / "featured.pdf"
    with pikepdf.open(source) as pdf:
        pdf.Root.OutputIntents = pikepdf.Array([pikepdf.Dictionary(S=pikepdf.Name.GTS_PDFX)])
        pdf.Root.OCProperties = pikepdf.Dictionary(OCGs=pikepdf.Array([]))
        pdf.Root.StructTreeRoot = pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot)
        pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([]))
        pdf.Root.Metadata = pikepdf.Stream(pdf, b"<x:xmpmeta/>")
        pdf.save(featured)

    inventory = inspect_document(featured)

    assert inventory.catalog_features == CatalogFeatures(
        output_intents=True,
        optional_content=True,
        structure_tree=True,
        acroform=True,
        metadata=True,
    )
    assert inventory.page_refs[0] in inventory.reachable_refs


def test_inventory_rejects_catalog_feature_parser_disagreement() -> None:
    primary = cast(PdfFileReader, Mock(root={"/Metadata": object()}))
    independent = cast(PdfReader, Mock(trailer={"/Root": DictionaryObject()}))

    with pytest.raises(InspectionError, match="catalog features differ") as error:
        _catalog_features(primary, independent)

    assert error.value.code == "PARSER_DISAGREEMENT"


def test_inventory_rejects_non_dictionary_catalog() -> None:
    primary = cast(PdfFileReader, Mock(root={}))
    independent = cast(PdfReader, Mock(trailer={"/Root": object()}))

    with pytest.raises(InspectionError, match="catalog is not a dictionary") as error:
        _catalog_features(primary, independent)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_identifies_inherited_and_local_page_resources(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    inherited = tmp_path / "inherited.pdf"
    with pikepdf.open(source) as pdf:
        pdf.add_blank_page()
        parent = pdf.Root.Pages
        parent.Resources = pdf.make_indirect(
            pikepdf.Dictionary(Font=pikepdf.Dictionary(), Properties=pikepdf.Dictionary())
        )
        del pdf.pages[0].obj["/Resources"]
        pdf.pages[1].Resources = pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary())
        pdf.save(inherited)
    reader = PdfReader(inherited, strict=True)
    page_ref = reader.pages[0].indirect_reference
    assert page_ref is not None
    page_node = page_ref.get_object()
    assert isinstance(page_node, DictionaryObject)
    parent = page_node.raw_get("/Parent")
    assert isinstance(parent, IndirectObject)
    parent_node = parent.get_object()
    assert isinstance(parent_node, DictionaryObject)
    resources = parent_node.raw_get("/Resources")
    assert isinstance(resources, IndirectObject)
    parent_ref = ObjectRef(parent.idnum, parent.generation)
    dictionary_ref = ObjectRef(resources.idnum, resources.generation)

    inventory = inspect_document(inherited)

    assert inventory.page_resources == (
        PageResources(
            page=inventory.page_refs[0],
            owner=parent_ref,
            dictionary=dictionary_ref,
            categories=("/Font", "/Properties"),
            bindings=(),
        ),
        PageResources(
            page=inventory.page_refs[1],
            owner=inventory.page_refs[1],
            dictionary=None,
            categories=("/ColorSpace",),
            bindings=(),
        ),
    )


def test_inventory_identifies_missing_page_resources(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    missing = tmp_path / "missing-resources.pdf"
    with pikepdf.open(source) as pdf:
        del pdf.pages[0].obj["/Resources"]
        pdf.save(missing)

    inventory = inspect_document(missing)

    assert inventory.page_resources == (
        PageResources(
            page=inventory.page_refs[0],
            owner=None,
            dictionary=None,
            categories=(),
            bindings=(),
        ),
    )


def test_inventory_rejects_non_dictionary_page_resources(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "malformed-resources.pdf"
    with pikepdf.open(source) as pdf:
        pdf.pages[0].Resources = pikepdf.Name.DeviceRGB
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="page resources are not a dictionary") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_records_named_resource_bindings(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    featured = tmp_path / "resource-bindings.pdf"
    with pikepdf.open(source) as pdf:
        form = pikepdf.Stream(pdf, b"")
        form.Type = pikepdf.Name.XObject
        form.Subtype = pikepdf.Name.Form
        form.BBox = pikepdf.Array([0, 0, 10, 10])
        pdf.pages[0].Resources = pikepdf.Dictionary(
            ColorSpace=pdf.make_indirect(pikepdf.Dictionary(CS1=pikepdf.Name.DeviceRGB)),
            XObject=pikepdf.Dictionary(Fm1=form),
            ProcSet=pikepdf.Array([pikepdf.Name.PDF]),
            NVertExtra=pikepdf.Dictionary(Keep=pikepdf.Name.Yes),
        )
        pdf.save(featured)
    with pikepdf.open(featured) as pdf:
        form_ref = ObjectRef(*pdf.pages[0].Resources.XObject.Fm1.objgen)

    inventory = inspect_document(featured)
    resources = inventory.page_resources[0]

    assert resources.categories == ("/ColorSpace", "/NVertExtra", "/ProcSet", "/XObject")
    assert resources.bindings == (
        ResourceBinding(category="/ColorSpace", name="/CS1", target=None),
        ResourceBinding(category="/XObject", name="/Fm1", target=form_ref),
    )
    assert inventory.resource_streams == (
        ResourceStream(
            stream=form_ref,
            kind="form",
            resources_present=False,
            dictionary=None,
            categories=(),
            bindings=(),
            struct_parent=False,
        ),
    )


def test_inventory_records_nested_form_and_tiling_pattern_resources(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    nested = tmp_path / "nested-resources.pdf"
    with pikepdf.open(source) as pdf:
        inner = pikepdf.Stream(pdf, b"1 0 0 rg\n")
        inner.Type = pikepdf.Name.XObject
        inner.Subtype = pikepdf.Name.Form
        inner.BBox = pikepdf.Array([0, 0, 10, 10])
        inner.Resources = pdf.make_indirect(
            pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(CS1=pikepdf.Name.DeviceRGB))
        )
        pattern = pikepdf.Stream(pdf, b"0 0 10 10 re f\n")
        pattern.Type = pikepdf.Name.Pattern
        pattern.PatternType = 1
        pattern.PaintType = 1
        pattern.TilingType = 1
        pattern.BBox = pikepdf.Array([0, 0, 10, 10])
        pattern.XStep = 10
        pattern.YStep = 10
        pattern.Resources = pikepdf.Dictionary(ExtGState=pikepdf.Dictionary(GS1=inner))
        outer = pikepdf.Stream(pdf, b"/Inner Do\n")
        outer.Type = pikepdf.Name.XObject
        outer.Subtype = pikepdf.Name.Form
        outer.BBox = pikepdf.Array([0, 0, 10, 10])
        outer.Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Inner=inner), Pattern=pikepdf.Dictionary(P1=pattern)
        )
        pdf.pages[0].Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Outer=outer, Alias=outer)
        )
        pdf.save(nested)
    with pikepdf.open(nested) as pdf:
        saved_outer = pdf.pages[0].Resources.XObject.Outer
        saved_inner = saved_outer.Resources.XObject.Inner
        saved_pattern = saved_outer.Resources.Pattern.P1
        outer_ref = ObjectRef(*saved_outer.objgen)
        inner_ref = ObjectRef(*saved_inner.objgen)
        pattern_ref = ObjectRef(*saved_pattern.objgen)
        inner_resources_ref = ObjectRef(*saved_inner.Resources.objgen)

    inventory = inspect_document(nested)

    assert inventory.page_resources[0].bindings == (
        ResourceBinding(category="/XObject", name="/Alias", target=outer_ref),
        ResourceBinding(category="/XObject", name="/Outer", target=outer_ref),
    )
    assert set(inventory.resource_streams) == {
        ResourceStream(
            stream=outer_ref,
            kind="form",
            resources_present=True,
            dictionary=None,
            categories=("/Pattern", "/XObject"),
            bindings=(
                ResourceBinding(category="/Pattern", name="/P1", target=pattern_ref),
                ResourceBinding(category="/XObject", name="/Inner", target=inner_ref),
            ),
            struct_parent=False,
        ),
        ResourceStream(
            stream=inner_ref,
            kind="form",
            resources_present=True,
            dictionary=inner_resources_ref,
            categories=("/ColorSpace",),
            bindings=(ResourceBinding(category="/ColorSpace", name="/CS1", target=None),),
            struct_parent=False,
        ),
        ResourceStream(
            stream=pattern_ref,
            kind="tiling_pattern",
            resources_present=True,
            dictionary=None,
            categories=("/ExtGState",),
            bindings=(ResourceBinding(category="/ExtGState", name="/GS1", target=inner_ref),),
            struct_parent=False,
        ),
    }
    with pytest.raises(InspectionError, match="resource-binding limit") as error:
        _resource_streams(PdfReader(nested, strict=True), inventory.reachable_refs, 5, 2)
    assert error.value.code == "RESOURCE_LIMIT"


def test_inventory_rejects_invalid_form_resources(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "invalid-form-resources.pdf"
    with pikepdf.open(source) as pdf:
        form = pikepdf.Stream(pdf, b"")
        form.Type = pikepdf.Name.XObject
        form.Subtype = pikepdf.Name.Form
        form.BBox = pikepdf.Array([0, 0, 10, 10])
        form.Resources = pikepdf.Name.Bad
        pdf.pages[0].Resources.XObject = pikepdf.Dictionary(Fm=form)
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="stream resources are not a dictionary") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_invalid_resource_category(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "bad-resource-category.pdf"
    with pikepdf.open(source) as pdf:
        pdf.pages[0].Resources.XObject = pikepdf.Name.Bad
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="resource category is not a dictionary") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_resource_binding_limit(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    featured = tmp_path / "many-resource-bindings.pdf"
    with pikepdf.open(source) as pdf:
        pdf.pages[0].Resources.ColorSpace = pikepdf.Dictionary(
            CS1=pikepdf.Name.DeviceRGB, CS2=pikepdf.Name.DeviceGray
        )
        pdf.save(featured)

    with pytest.raises(InspectionError, match="resource-binding limit") as error:
        inspect_document(featured, InspectionPolicy(max_reachable_objects=1))

    assert error.value.code == "RESOURCE_LIMIT"


def test_inventory_rejects_page_parent_cycle() -> None:
    reader = cast(PdfReader, Mock())
    page = ObjectRef(1, 0)
    node = DictionaryObject({NameObject("/Parent"): IndirectObject(1, 0, reader)})

    with (
        patch("nvert.services.pdf.inspect._resolve_allocated", return_value=node),
        pytest.raises(InspectionError, match="cycle in page parent chain") as error,
    ):
        _effective_page_resources(reader, page, InspectionPolicy().max_reachable_objects)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_direct_page_parent() -> None:
    reader = cast(PdfReader, Mock())
    node = DictionaryObject({NameObject("/Parent"): DictionaryObject()})

    with (
        patch("nvert.services.pdf.inspect._resolve_allocated", return_value=node),
        pytest.raises(InspectionError, match="page parent is not indirect") as error,
    ):
        _effective_page_resources(reader, ObjectRef(1, 0), InspectionPolicy().max_reachable_objects)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_preserves_contents_array_order_and_repeated_refs(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    array_pdf = tmp_path / "contents-array.pdf"
    with pikepdf.open(source) as pdf:
        first = pdf.pages[0].Contents
        second = pikepdf.Stream(pdf, b"0 0 10 10 re f\n")
        pdf.pages[0].Contents = pikepdf.Array([first, second, first])
        pdf.save(array_pdf)
    with pikepdf.open(array_pdf) as pdf:
        expected = tuple(ObjectRef(*item.objgen) for item in pdf.pages[0].Contents)

    contents = inspect_document(array_pdf).page_contents[0]

    assert contents.form == "array"
    assert contents.array is None
    assert contents.streams == expected


def test_inventory_records_indirect_contents_array(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    array_pdf = tmp_path / "indirect-contents-array.pdf"
    with pikepdf.open(source) as pdf:
        first = pdf.pages[0].Contents
        pdf.pages[0].Contents = pdf.make_indirect(pikepdf.Array([first]))
        pdf.save(array_pdf)

    contents = inspect_document(array_pdf).page_contents[0]

    assert contents.form == "array"
    assert contents.array is not None
    assert len(contents.streams) == 1


def test_inventory_records_absent_contents(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf()
    empty = tmp_path / "no-contents.pdf"
    with pikepdf.open(source) as pdf:
        del pdf.pages[0].obj["/Contents"]
        pdf.save(empty)

    contents = inspect_document(empty).page_contents[0]

    assert contents == PageContents(page=contents.page, form="absent", array=None, streams=())


def test_inventory_rejects_non_stream_contents_member(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "bad-contents.pdf"
    with pikepdf.open(source) as pdf:
        pdf.pages[0].Contents = pikepdf.Array([pikepdf.Name.Bad])
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="page content is not indirect") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_non_stream_indirect_contents_member(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "bad-indirect-contents.pdf"
    with pikepdf.open(source) as pdf:
        pdf.pages[0].Contents = pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary())])
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="page content is not a stream") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_non_array_contents_value(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "bad-contents-value.pdf"
    with pikepdf.open(source) as pdf:
        pdf.pages[0].Contents = pikepdf.Name.Bad
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="page contents are not a stream or array") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_records_annotation_order_and_appearance_entries(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    annotated = tmp_path / "annotated.pdf"
    with pikepdf.open(source) as pdf:
        appearance = pikepdf.Stream(pdf, b"")
        first = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Link,
                Rect=pikepdf.Array([0, 0, 10, 10]),
                AP=pikepdf.Dictionary(N=appearance, D=appearance),
                C=pikepdf.Array([1, 0, 0]),
            )
        )
        second = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Square,
                Rect=pikepdf.Array([0, 0, 10, 10]),
                IC=pikepdf.Array([1, 1, 1]),
            )
        )
        pdf.pages[0].Annots = pdf.make_indirect(pikepdf.Array([first, second, first]))
        pdf.save(annotated)
    with pikepdf.open(annotated) as pdf:
        refs = tuple(ObjectRef(*item.objgen) for item in pdf.pages[0].Annots)
        appearance_ref = ObjectRef(*pdf.pages[0].Annots[0].AP.N.objgen)

    annotations = inspect_document(annotated).page_annotations[0]

    assert annotations.array is not None
    assert annotations.annotations == (
        AnnotationInventory(
            refs[0],
            "/Link",
            ("/D", "/N"),
            None,
            (
                AppearanceUse("/N", None, appearance_ref),
                AppearanceUse("/D", None, appearance_ref),
            ),
            ("/C",),
        ),
        AnnotationInventory(refs[1], "/Square", (), None, (), ("/IC",)),
        AnnotationInventory(
            refs[0],
            "/Link",
            ("/D", "/N"),
            None,
            (
                AppearanceUse("/N", None, appearance_ref),
                AppearanceUse("/D", None, appearance_ref),
            ),
            ("/C",),
        ),
    )


def test_inventory_rejects_non_array_annotations(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "bad-annots.pdf"
    with pikepdf.open(source) as pdf:
        pdf.pages[0].Annots = pikepdf.Name.Bad
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="page annotations are not an array") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_skips_inert_direct_annotations_and_rejects_drawing_ones(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    inert = tmp_path / "direct-link.pdf"
    drawing = tmp_path / "direct-colored-link.pdf"
    with pikepdf.open(source) as pdf:
        pdf.pages[0].Annots = pikepdf.Array([pikepdf.Dictionary(Subtype=pikepdf.Name.Link)])
        pdf.save(inert)
        pdf.pages[0].Annots = pikepdf.Array(
            [pikepdf.Dictionary(Subtype=pikepdf.Name.Link, C=pikepdf.Array([1, 0, 0]))]
        )
        pdf.save(drawing)

    assert inspect_document(inert).page_annotations[0].annotations == ()
    with pytest.raises(InspectionError, match="annotation is not indirect") as error:
        inspect_document(drawing)
    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_records_direct_annotation_array_and_indirect_appearance(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    annotated = tmp_path / "direct-annots-array.pdf"
    with pikepdf.open(source) as pdf:
        appearance = pdf.make_indirect(pikepdf.Dictionary(N=pikepdf.Stream(pdf, b"")))
        annotation = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Rect=pikepdf.Array([0, 0, 10, 10]),
                AP=appearance,
                DA=pikepdf.String("0 g"),
                MK=pikepdf.Dictionary(BG=pikepdf.Array([1, 1, 1])),
            )
        )
        pdf.pages[0].Annots = pikepdf.Array([annotation])
        pdf.save(annotated)

    annotations = inspect_document(annotated).page_annotations[0]

    assert annotations.array is None
    assert len(annotations.annotations) == 1
    assert annotations.annotations[0].subtype is None
    assert annotations.annotations[0].appearance_entries == ("/N",)
    assert len(annotations.annotations[0].appearances) == 1
    assert annotations.annotations[0].appearances[0].kind == "/N"
    assert annotations.annotations[0].color_entries == ("/DA", "/MK")


def test_inventory_records_all_named_appearance_states(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    annotated = tmp_path / "appearance-states.pdf"
    with pikepdf.open(source) as pdf:
        off = pikepdf.Stream(pdf, b"0 g\n")
        on = pikepdf.Stream(pdf, b"1 g\n")
        annotation = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Stamp,
                Rect=pikepdf.Array([0, 0, 10, 10]),
                AP=pikepdf.Dictionary(
                    N=pikepdf.Dictionary(Off=off, On=on),
                    R=on,
                    D=pikepdf.Dictionary(Down=off),
                ),
                AS=pikepdf.Name.On,
            )
        )
        pdf.pages[0].Annots = pikepdf.Array([annotation])
        pdf.save(annotated)
    with pikepdf.open(annotated) as pdf:
        appearance = pdf.pages[0].Annots[0].AP
        off_ref = ObjectRef(*appearance.N.Off.objgen)
        on_ref = ObjectRef(*appearance.N.On.objgen)

    inventory = inspect_document(annotated).page_annotations[0].annotations[0]

    assert inventory.appearance_state == "/On"
    assert inventory.appearances == (
        AppearanceUse("/N", "/Off", off_ref),
        AppearanceUse("/N", "/On", on_ref),
        AppearanceUse("/R", None, on_ref),
        AppearanceUse("/D", "/Down", off_ref),
    )


@pytest.mark.parametrize(("state", "accepted"), [(pikepdf.Name.Bad, True), (5, False)])
def test_inventory_skips_name_states_and_rejects_other_non_stream_states(
    make_pdf: Callable[..., Path], tmp_path: Path, state: object, accepted: bool
) -> None:
    source = make_pdf()
    malformed = tmp_path / "bad-appearance-state.pdf"
    with pikepdf.open(source) as pdf:
        annotation = pdf.make_indirect(
            pikepdf.Dictionary(
                Subtype=pikepdf.Name.Stamp,
                AP=pikepdf.Dictionary(N=pikepdf.Dictionary(On=state)),
            )
        )
        pdf.pages[0].Annots = pikepdf.Array([annotation])
        pdf.save(malformed)

    if accepted:
        (inventory,) = inspect_document(malformed).page_annotations[0].annotations
        assert inventory.appearances == ()
        return
    with pytest.raises(InspectionError, match="appearance stream is not indirect") as error:
        inspect_document(malformed)
    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_direct_appearance_stream() -> None:
    appearance = DictionaryObject({NameObject("/N"): StreamObject()})

    with pytest.raises(InspectionError, match="appearance stream is not indirect") as error:
        _appearance_uses(cast(PdfReader, Mock()), appearance)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_invalid_appearance_entry(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "bad-appearance-entry.pdf"
    with pikepdf.open(source) as pdf:
        annotation = pdf.make_indirect(
            pikepdf.Dictionary(Subtype=pikepdf.Name.Stamp, AP=pikepdf.Dictionary(N=42))
        )
        pdf.pages[0].Annots = pikepdf.Array([annotation])
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="appearance entry is not a stream") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_invalid_selected_appearance_state(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "bad-selected-state.pdf"
    with pikepdf.open(source) as pdf:
        annotation = pdf.make_indirect(pikepdf.Dictionary(Subtype=pikepdf.Name.Stamp, AS=42))
        pdf.pages[0].Annots = pikepdf.Array([annotation])
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="appearance state is not a name") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_invalid_annotation_subtype(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "bad-annot-subtype.pdf"
    with pikepdf.open(source) as pdf:
        annotation = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=42))
        pdf.pages[0].Annots = pikepdf.Array([annotation])
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="annotation subtype is not a name") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_invalid_annotation_appearance(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "bad-annot-appearance.pdf"
    with pikepdf.open(source) as pdf:
        annotation = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Stamp, AP=42)
        )
        pdf.pages[0].Annots = pikepdf.Array([annotation])
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="annotation appearance is not a dictionary") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_annotation_limit(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf()
    annotated = tmp_path / "many-annots.pdf"
    with pikepdf.open(source) as pdf:
        first = pdf.make_indirect(pikepdf.Dictionary(Subtype=pikepdf.Name.Link))
        second = pdf.make_indirect(pikepdf.Dictionary(Subtype=pikepdf.Name.Link))
        pdf.pages[0].Annots = pikepdf.Array([first, second])
        pdf.save(annotated)

    with pytest.raises(InspectionError, match="annotation limit") as error:
        inspect_document(annotated, InspectionPolicy(max_reachable_objects=1))

    assert error.value.code == "RESOURCE_LIMIT"


def test_inventory_rejects_byte_limit(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf()

    with pytest.raises(InspectionError, match="byte limit") as error:
        inspect_document(source, InspectionPolicy(max_input_bytes=1))

    assert error.value.code == "RESOURCE_LIMIT"

    with pytest.raises(InspectionError, match="byte limit") as snapshot_error:
        inspect_bytes(source.read_bytes(), InspectionPolicy(max_input_bytes=1))

    assert snapshot_error.value.code == "RESOURCE_LIMIT"


def test_inventory_rechecks_byte_limit_after_source_growth(
    make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    original = source.read_bytes()
    policy = InspectionPolicy(max_input_bytes=len(original) + 1)

    def grow_after_size_check(path: Path, checked_policy: InspectionPolicy) -> None:
        assert path.stat().st_size <= checked_policy.max_input_bytes
        path.write_bytes(original + b"extra")

    monkeypatch.setattr("nvert.services.pdf.inspect._check_input", grow_after_size_check)

    with pytest.raises(InspectionError, match="byte limit") as error:
        inspect_document(source, policy)

    assert error.value.code == "RESOURCE_LIMIT"


def test_inventory_hash_and_size_match_bytes_read_after_source_replacement(
    make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"% long original\n" * 100)
    replacement = make_pdf(name="replacement.pdf").read_bytes()
    assert len(replacement) < source.stat().st_size

    def replace_after_size_check(path: Path, _policy: InspectionPolicy) -> None:
        path.write_bytes(replacement)

    monkeypatch.setattr("nvert.services.pdf.inspect._check_input", replace_after_size_check)

    inventory = inspect_document(source)

    assert inventory.input_bytes == len(replacement)
    assert inventory.input_sha256 == hashlib.sha256(replacement).hexdigest()


def test_inventory_rejects_reachable_object_limit(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf()

    with pytest.raises(InspectionError, match="reachable-object limit") as error:
        inspect_document(source, InspectionPolicy(max_reachable_objects=1))

    assert error.value.code == "RESOURCE_LIMIT"


def test_inventory_rejects_invalid_policy(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf()

    with pytest.raises(ValueError, match="positive"):
        inspect_document(source, InspectionPolicy(max_pages=0))
    with pytest.raises(ValueError, match="positive"):
        inspect_document(source, InspectionPolicy(max_reachable_objects=0))


def test_inventory_rejects_missing_header(tmp_path: Path) -> None:
    source = tmp_path / "broken.pdf"
    source.write_bytes(b"not a PDF")

    with pytest.raises(InspectionError, match="PDF header") as error:
        inspect_document(source)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_invalid_header_version(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf()
    original = source.read_bytes()
    source.write_bytes(b"%PDF-1x3" + original[len(b"%PDF-1.3") :])

    with pytest.raises(InspectionError, match="invalid PDF header version") as error:
        inspect_document(source)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_invalid_catalog_version(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "malformed-version.pdf"
    with pikepdf.open(source) as pdf:
        pdf.Root.Version = pikepdf.Name("/2x0")
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="invalid catalog version") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_encrypted_input(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf()
    encrypted = tmp_path / "encrypted.pdf"
    with pikepdf.open(source) as pdf:
        pdf.save(encrypted, encryption=pikepdf.Encryption(owner="owner", user="user"))

    with pytest.raises(InspectionError, match="requires credentials") as error:
        inspect_document(encrypted)

    assert error.value.code == "UNSUPPORTED_ENCRYPTION"


def test_inventory_rejects_page_limit(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    two_pages = tmp_path / "two-pages.pdf"
    with pikepdf.open(make_pdf()) as pdf:
        pdf.add_blank_page()
        pdf.save(two_pages)

    assert inspect_document(two_pages, InspectionPolicy(max_pages=2)).page_count == 2
    with pytest.raises(InspectionError, match="page limit") as error:
        inspect_document(two_pages, InspectionPolicy(max_pages=1))
    assert error.value.code == "RESOURCE_LIMIT"


def test_inventory_rejects_page_without_indirect_reference() -> None:
    reader = cast(PdfReader, Mock(pages=[Mock(indirect_reference=None)]))

    with pytest.raises(InspectionError, match="no indirect reference") as error:
        _page_refs(reader, 10)
    assert error.value.code == "PARSER_DISAGREEMENT"


def test_inventory_rejects_allocated_reference_without_object() -> None:
    reader = cast(PdfReader, Mock(xref_objStm={}, xref={0: {5: 100}}, xref_free_entry={}))
    value = cast(IndirectObject, Mock(get_object=Mock(return_value=None)))

    with pytest.raises(InspectionError, match="unresolved object reference") as error:
        _resolve_allocated(reader, value, ObjectRef(5, 0))
    assert error.value.code == "MALFORMED_INPUT"


@pytest.mark.parametrize("helper", ["page_tree", "page"])
def test_inventory_rejects_non_dictionary_page_node(helper: str) -> None:
    reader = cast(PdfReader, Mock())
    page = ObjectRef(1, 0)

    def resolve() -> object:
        if helper == "page_tree":
            return _effective_page_resources(reader, page, InspectionPolicy().max_reachable_objects)
        return _page_node(reader, page)

    with (
        patch("nvert.services.pdf.inspect._resolve_allocated", return_value=ArrayObject()),
        pytest.raises(InspectionError, match="is not a dictionary") as error,
    ):
        resolve()
    assert error.value.code == "MALFORMED_INPUT"


def _annotated(
    source: Path, destination: Path, annotation: Callable[[pikepdf.Pdf], object]
) -> Path:
    with pikepdf.open(source) as pdf:
        pdf.pages[0].Annots = pikepdf.Array([annotation(pdf)])
        pdf.save(destination)
    return destination


def test_inventory_rejects_indirect_non_stream_appearance_state(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    def annotation(pdf: pikepdf.Pdf) -> object:
        state = pdf.make_indirect(pikepdf.Dictionary(Bad=pikepdf.Name.Value))
        return pdf.make_indirect(
            pikepdf.Dictionary(
                Subtype=pikepdf.Name.Stamp, AP=pikepdf.Dictionary(N=pikepdf.Dictionary(On=state))
            )
        )

    malformed = _annotated(make_pdf(), tmp_path / "state.pdf", annotation)

    with pytest.raises(InspectionError, match="appearance value is not a stream") as error:
        inspect_document(malformed)
    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_records_indirect_appearance_state_map(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    def annotation(pdf: pikepdf.Pdf) -> object:
        states = pdf.make_indirect(pikepdf.Dictionary(On=pikepdf.Stream(pdf, b"")))
        return pdf.make_indirect(
            pikepdf.Dictionary(Subtype=pikepdf.Name.Stamp, AP=pikepdf.Dictionary(N=states))
        )

    inventory = inspect_document(_annotated(make_pdf(), tmp_path / "map.pdf", annotation))

    (use,) = inventory.page_annotations[0].annotations[0].appearances
    assert (use.kind, use.state) == ("/N", "/On")


def test_inventory_rejects_indirect_non_dictionary_annotation(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    def annotation(pdf: pikepdf.Pdf) -> object:
        return pdf.make_indirect(pikepdf.Array([1, 2]))

    malformed = _annotated(make_pdf(), tmp_path / "array-annot.pdf", annotation)

    with pytest.raises(InspectionError, match="annotation is not a dictionary") as error:
        inspect_document(malformed)
    assert error.value.code == "MALFORMED_INPUT"


@pytest.mark.parametrize(
    ("name", "message"), [("missing.pdf", "cannot stat"), ("", "not a regular file")]
)
def test_inventory_reports_unreadable_input_path(tmp_path: Path, name: str, message: str) -> None:
    with pytest.raises(InspectionError, match=message) as error:
        inspect_document(tmp_path / name)
    assert error.value.code == "INPUT_IO"


def test_inventory_rejects_encryption_disagreement(make_pdf: Callable[..., Path]) -> None:
    disagreeing = Mock(is_encrypted=True)

    with (
        patch("nvert.services.pdf.inspect.strict_pypdf_reader", return_value=disagreeing),
        pytest.raises(InspectionError, match="encryption status differs") as error,
    ):
        inspect_document(make_pdf())
    assert error.value.code == "PARSER_DISAGREEMENT"


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_inspection_rejects_nonregular_input_before_open(tmp_path: Path, kind: str) -> None:
    source = tmp_path / "input"
    if kind == "directory":
        source.mkdir()
    else:
        os.mkfifo(source)

    with pytest.raises(InspectionError) as error:
        inspect_document(source)

    assert error.value.code == "INPUT_IO"


def test_inventory_records_linearization_and_document_id(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    plain = make_pdf(b"0 0 10 10 re f\n")
    linearized = tmp_path / "linearized.pdf"
    with pikepdf.open(plain) as pdf:
        pdf.save(linearized, linearize=True)

    before = inspect_document(linearized)
    candidate = append_comment_revision(
        linearized.read_bytes(), before.page_contents[0].streams[0], before.input_sha256
    )
    after = inspect_bytes(candidate)

    assert before.linearized
    assert not inspect_document(plain).linearized
    # An appended revision no longer matches the linearization dictionary's file length.
    assert not after.linearized
    assert before.document_id is not None
    assert after.document_id is not None
    assert after.document_id[0] == before.document_id[0]


def test_inventory_without_document_id(tmp_path: Path) -> None:
    path = tmp_path / "no-id.pdf"
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(path, static_id=True)
    source = path.read_bytes()
    # pikepdf always writes an /ID; blank it out at the same length.
    start = source.rindex(b"/ID")
    end = source.index(b"]", start) + 1
    source = source[:start] + b" " * (end - start) + source[end:]

    assert inspect_bytes(source).document_id is None


def test_inventory_rejects_malformed_document_id(tmp_path: Path) -> None:
    path = tmp_path / "bad-id.pdf"
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(path, static_id=True)
    source = path.read_bytes()
    start = source.rindex(b"/ID")
    end = source.index(b"]", start) + 1
    replacement = b"/ID [1 2]"
    source = source[:start] + replacement.ljust(end - start) + source[end:]

    with pytest.raises(InspectionError, match="document ID entry is not a string"):
        inspect_bytes(source)


def test_inventory_rejects_document_id_that_is_not_a_pair(tmp_path: Path) -> None:
    path = tmp_path / "single-id.pdf"
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(path, static_id=True)
    source = path.read_bytes()
    start = source.rindex(b"/ID")
    end = source.index(b"]", start) + 1
    source = source[:start] + b"/ID [<00>]".ljust(end - start) + source[end:]

    with pytest.raises(InspectionError, match="document ID is not a pair"):
        inspect_bytes(source)


def test_linearization_requires_an_allocated_first_object(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"0 0 10 10 re f\n").read_bytes()
    reader = PdfReader(BytesIO(source))

    # No object header within the first kilobyte.
    assert not _linearized(reader, b"%PDF-1.7\n" + b" " * 2048)
    # A header naming an object absent from the xref.
    assert not _linearized(reader, b"%PDF-1.7\n999 0 obj\n<< /Linearized 1 >>\nendobj\n")
