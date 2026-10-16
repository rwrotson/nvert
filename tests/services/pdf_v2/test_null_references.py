import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pikepdf
import pytest
from pypdf import PdfReader
from pypdf.generic import DictionaryObject

from nvert.services.pdf_v2 import inspect_document
from nvert.services.pdf_v2.errors import InspectionError, RejectionCode, VerificationError
from nvert.services.pdf_v2.inspect import _is_allocated, _Reachability, _reachable_refs
from nvert.services.pdf_v2.publish import publish_comment_probe
from nvert.services.pdf_v2.types import ObjectRef
from nvert.services.pdf_v2.verify import verify_comment_candidate
from nvert.services.pdf_v2.writer import append_comment_revision

_CONTENT = b"1 0 0 rg 0 0 20 20 re f\n"


def _classic_pdf(
    catalog_extra: bytes, *, quartz_null: int | None = None, catalog: bytes | None = None
) -> bytes:
    """Build a classic-xref PDF; `quartz_null` gets an in-use entry at offset 0 and no object."""
    objects = {
        1: catalog or b"<< /Type /Catalog /Pages 2 0 R " + catalog_extra + b" >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 50 50] /Contents 4 0 R >>",
        4: b"<< /Length %d >>\nstream\n" % len(_CONTENT) + _CONTENT + b"endstream",
        5: b"<< /Type /StructTreeRoot /ParentTree 6 0 R >>",
    }
    size = max([*objects, quartz_null or 0]) + 1
    data = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {}
    for number, body in objects.items():
        offsets[number] = len(data)
        data += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(data)
    data += b"xref\n0 %d\n0000000000 65535 f \n" % size
    for number in range(1, size):
        if number in offsets:
            data += b"%010d 00000 n \n" % offsets[number]
        elif number == quartz_null:
            data += b"0000000000 00000 n \n"
        else:
            data += b"0000000000 65535 f \n"
    data += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref)
    return bytes(data)


def _publish(source: Path, tmp_path: Path, edited: ObjectRef) -> bytes:
    destination = tmp_path / "output.pdf"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    publish_comment_probe(source, destination, digest, edited)
    return destination.read_bytes()


@pytest.mark.parametrize("quartz", [True, False])
def test_undefined_structure_reference_is_null(tmp_path: Path, quartz: bool) -> None:
    source = tmp_path / "tagged.pdf"
    # Object 6 is either a Quartz offset-0 entry or absent from the xref (a free entry).
    source.write_bytes(_classic_pdf(b"/StructTreeRoot 5 0 R", quartz_null=6 if quartz else None))

    inventory = inspect_document(source)

    assert inventory.null_refs == (ObjectRef(6, 0),)
    assert ObjectRef(6, 0) not in inventory.reachable_refs
    assert ObjectRef(5, 0) in inventory.reachable_refs
    output = _publish(source, tmp_path, ObjectRef(4, 0))
    assert output.startswith(source.read_bytes())
    with pikepdf.open(tmp_path / "output.pdf") as pdf:
        assert pdf.Root.StructTreeRoot.get("/ParentTree") is None


def test_undefined_outline_reference_is_null(tmp_path: Path) -> None:
    source = tmp_path / "outlines.pdf"
    source.write_bytes(_classic_pdf(b"/Outlines 7 0 R", quartz_null=7))

    assert inspect_document(source).null_refs == (ObjectRef(7, 0),)
    assert _publish(source, tmp_path, ObjectRef(4, 0)).startswith(source.read_bytes())


@pytest.mark.parametrize("quartz", [True, False])
def test_undefined_rendering_reference_is_rejected(tmp_path: Path, quartz: bool) -> None:
    source = tmp_path / "optional-content.pdf"
    source.write_bytes(_classic_pdf(b"/OCProperties 7 0 R", quartz_null=7 if quartz else None))
    destination = tmp_path / "output.pdf"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    with pytest.raises(InspectionError, match="dangling object reference") as error:
        inspect_document(source)
    assert error.value.code == RejectionCode.MALFORMED_INPUT
    with pytest.raises(InspectionError):
        publish_comment_probe(source, destination, digest, ObjectRef(4, 0))
    assert not destination.exists()


def test_structure_tree_does_not_excuse_shared_rendering_reference(tmp_path: Path) -> None:
    source = tmp_path / "shared.pdf"
    # The same undefined object is reachable from the structure tree and from the catalog.
    source.write_bytes(_classic_pdf(b"/StructTreeRoot 5 0 R /OCProperties 6 0 R", quartz_null=6))

    with pytest.raises(InspectionError, match="dangling object reference"):
        inspect_document(source)


def test_verifier_rejects_revision_defining_a_null_object(tmp_path: Path) -> None:
    source = _classic_pdf(b"/StructTreeRoot 5 0 R", quartz_null=6)
    digest = hashlib.sha256(source).hexdigest()
    candidate = append_comment_revision(source, ObjectRef(4, 0), digest)
    verify_comment_candidate(source, candidate, ObjectRef(4, 0))
    xref = candidate.rindex(b"\nxref\n") + 1
    defined = b"6 0 obj\n<< /Nums [] >>\nendobj\n"
    section = candidate[xref:].replace(b"xref\n", b"xref\n6 1\n%010d 00000 n \n" % xref, 1)
    head, _, _ = section.rpartition(b"startxref\n")
    mutated = (
        candidate[:xref] + defined + head + b"startxref\n%d\n%%%%EOF\n" % (xref + len(defined))
    )

    # Defining the null object changes how the unchanged structure tree root resolves.
    with pytest.raises(VerificationError, match=r"object changed: ObjectRef\(number=5"):
        verify_comment_candidate(source, mutated, ObjectRef(4, 0))


def _reader_stub(**fields: object) -> PdfReader:
    defaults: dict[str, object] = {"xref_objStm": {}, "xref": {}, "xref_free_entry": {}}
    return cast("PdfReader", SimpleNamespace(**{**defaults, **fields}))


def test_allocation_rejects_freed_and_offset_zero_entries() -> None:
    ref = ObjectRef(7, 0)

    assert _is_allocated(_reader_stub(xref={0: {7: 100}}), ref)
    assert _is_allocated(_reader_stub(xref_objStm={7: (3, 0)}), ref)
    assert not _is_allocated(_reader_stub(xref={0: {7: 100}}, xref_free_entry={0: {7: True}}), ref)
    assert not _is_allocated(_reader_stub(xref={0: {7: 0}}), ref)
    assert not _is_allocated(_reader_stub(), ref)


def test_reachability_handles_direct_and_non_dictionary_catalogs(tmp_path: Path) -> None:
    direct = DictionaryObject()
    assert _Reachability(_reader_stub(), 10).visit(direct) is direct
    source = tmp_path / "array-catalog.pdf"
    source.write_bytes(_classic_pdf(b"", catalog=b"[ 2 0 R ]"))

    refs, nulls = _reachable_refs(PdfReader(source, strict=True), 10)

    assert refs == (ObjectRef(1, 0),)
    assert nulls == ()
