import hashlib
import re
import zlib
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import BinaryIO

import pikepdf
import pytest
from pyhanko.pdf_utils import generic
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PdfReader
from pypdf._codecs._codecs import LzwCodec
from pypdf.generic import IndirectObject, NullObject

from nvert.services.pdf import inspect_document, readers
from nvert.services.pdf.errors import (
    InspectionError,
    PatchError,
    PdfError,
    RejectionCode,
    VerificationError,
    WriterError,
)
from nvert.services.pdf.publish import PublicationOptions, publish_comment_probe
from nvert.services.pdf.types import (
    DIAGNOSTIC_COMMENT,
    ContentPatch,
    ContentRevision,
    InspectionPolicy,
    ObjectRef,
    ObjectRevision,
    SourceSpan,
)
from nvert.services.pdf.verify import (
    _check_xref_objects,
    _revision_layout,
    verify_comment_candidate,
    verify_content_batch_candidate,
    verify_content_patch_candidate,
)
from nvert.services.pdf.writer import (
    _PreservationWriter,
    _raw_dictionary_entries,
    _replacement_stream,
    _validate_source_layout,
    append_comment_revision,
    append_content_batch_revision,
    append_content_patch_revision,
)


def _stream_with(original: generic.StreamObject, data: bytes) -> generic.StreamObject:
    """Rebuild a stream from pyHanko's parsed entries to forge a revision in a test."""
    entries = []
    for key in original:
        name, value = BytesIO(), BytesIO()
        generic.NameObject(key).write_to_stream(name)
        original.raw_get(key).write_to_stream(value)
        entries.append((name.getvalue(), value.getvalue()))
    return _replacement_stream(tuple(entries), data)


def _content_ref(source: bytes) -> ObjectRef:
    with pikepdf.open(BytesIO(source)) as pdf:
        return ObjectRef(*pdf.pages[0].Contents.objgen)


def _content_patch(
    original: bytes, ref: ObjectRef, token: bytes, replacement: bytes
) -> ContentPatch:
    offset = original.index(token)
    return ContentPatch(
        source=SourceSpan(
            ref, offset, len(token), "test_operand", hashlib.sha256(token).hexdigest()
        ),
        replacement=replacement,
    )


def _sparse_pdf(content: bytes, *, stream_dictionary_extra: bytes = b"") -> bytes:
    parts = [b"%PDF-1.4\n"]
    objects = {
        1: (0, b"<< /Type /Catalog /Pages 2 0 R >>"),
        2: (0, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
        3: (
            0,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] "
            b"/Resources << >> /Contents 8 2 R >>",
        ),
        4: (0, b"null"),
    }
    offsets = {}
    for number, (generation, body) in objects.items():
        offsets[number] = sum(map(len, parts))
        parts.append(f"{number} {generation} obj\n".encode() + body + b"\nendobj\n")
    xref = sum(map(len, parts))
    parts.append(b"xref\n0 11\n")
    free_next = {0: 5, 5: 6, 6: 7, 7: 8, 8: 9, 9: 10, 10: 0}
    for number in range(11):
        if number in objects:
            parts.append(f"{offsets[number]:010} {objects[number][0]:05} n \n".encode())
        else:
            generation = 65535 if number == 0 else (2 if number == 8 else 1)
            parts.append(f"{free_next[number]:010} {generation:05} f \n".encode())
    parts.append(f"trailer\n<< /Size 11 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    stream_offset = sum(map(len, parts))
    parts.append(
        f"8 2 obj\n<< /Length {len(content)}".encode()
        + stream_dictionary_extra
        + b" >>\nstream\n"
        + content
        + b"\nendstream\nendobj\n"
    )
    update_xref = sum(map(len, parts))
    parts.append(f"xref\n8 1\n{stream_offset:010} 00002 n \n".encode())
    parts.append(
        f"trailer\n<< /Size 11 /Root 1 0 R /Prev {xref} >>\n"
        f"startxref\n{update_xref}\n%%EOF\n".encode()
    )
    return b"".join(parts)


def _hybrid_pdf(source: bytes) -> bytes:
    organized = BytesIO()
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.save(organized, min_version="1.5", object_stream_mode=pikepdf.ObjectStreamMode.generate)
    base = organized.getvalue()
    marker = base.rfind(b"startxref\n")
    assert marker >= 0
    stream_offset = int(base[marker + len(b"startxref\n") :].splitlines()[0])
    stream_header = re.match(rb"(\d+) (\d+) obj\b", base[stream_offset:])
    assert stream_header is not None
    stream_number, stream_generation = map(int, stream_header.groups())
    with pikepdf.open(BytesIO(base)) as pdf:
        root_number, root_generation = pdf.Root.objgen
        size = int(pdf.trailer.Size)
    table_offset = marker
    table = (
        b"xref\n0 1\n0000000000 65535 f \n"
        + f"{stream_number} 1\n{stream_offset:010} {stream_generation:05} n \n".encode()
        + f"trailer\n<< /Size {size} /Root {root_number} {root_generation} R ".encode()
        + f"/XRefStm {stream_offset} >>\nstartxref\n{table_offset}\n%%EOF\n".encode()
    )
    return base[:marker] + table


def test_sparse_xref_preserves_generation_null_and_free_entries() -> None:
    source = _sparse_pdf(b"1.000 0 0 rg\n")
    ref = ObjectRef(8, 2)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    report = verify_comment_candidate(source, candidate, ref)

    assert report.changed_objects == (ref,)
    assert candidate.startswith(source)
    reader = PdfReader(BytesIO(candidate), strict=True)
    assert str(reader.trailer["/Size"]) == "11"
    assert 8 in reader.xref[2]
    assert reader.xref_free_entry[1][5]
    assert isinstance(reader.get_object(IndirectObject(4, 0, reader)), NullObject)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Contents.objgen == (8, 2)
        assert pdf.pages[0].Contents.read_bytes() == b"1.000 0 0 rg\n\n% nvert preservation probe\n"


def test_writer_rejects_oversized_decoded_content_before_publication(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b" " * (4 * 1024 * 1024 + 1))
    snapshot = source.read_bytes()
    digest = hashlib.sha256(snapshot).hexdigest()
    ref = _content_ref(snapshot)
    destination = tmp_path / "oversized-output.pdf"

    with pytest.raises(WriterError) as caught:
        append_comment_revision(snapshot, ref, digest)
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT
    with pytest.raises(WriterError) as caught:
        publish_comment_probe(source, destination, digest, ref)
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT

    assert not destination.exists()


def test_writer_rejects_corrupt_flate_before_publication(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    snapshot = source.read_bytes()
    with pikepdf.open(BytesIO(snapshot)) as pdf:
        raw = pdf.pages[0].Contents.read_raw_bytes()
    assert snapshot.count(raw) == 1
    source.write_bytes(snapshot.replace(raw, b"\xff" + raw[1:], 1))
    corrupt = source.read_bytes()
    digest = hashlib.sha256(corrupt).hexdigest()
    ref = _content_ref(corrupt)
    destination = tmp_path / "corrupt-output.pdf"

    with pytest.raises(WriterError) as caught:
        append_comment_revision(corrupt, ref, digest)
    assert caught.value.code == RejectionCode.MALFORMED_INPUT
    with pytest.raises(WriterError) as caught:
        publish_comment_probe(source, destination, digest, ref)
    assert caught.value.code == RejectionCode.MALFORMED_INPUT

    assert not destination.exists()


def test_writer_rejects_xref_object_id_collision() -> None:
    source = _sparse_pdf(b"1 0 0 rg\n").replace(
        b"/Size 11 /Root 1 0 R /Prev", b"/Size 8 /Root 1 0 R /Prev"
    )

    with pytest.raises(WriterError) as caught:
        append_comment_revision(source, ObjectRef(8, 2), hashlib.sha256(source).hexdigest())
    assert caught.value.code == RejectionCode.MALFORMED_INPUT


def test_writer_rejects_xref_stream_id_outside_declared_size(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    organized = tmp_path / "xref-stream.pdf"
    with pikepdf.open(make_pdf(b"1 0 0 rg\n")) as pdf:
        pdf.save(organized, min_version="1.5", object_stream_mode=pikepdf.ObjectStreamMode.generate)
    source = organized.read_bytes()
    tail = re.search(rb"startxref\s+(\d+)\s+%%EOF\s*$", source)
    assert tail is not None
    offset = int(tail.group(1))
    header = re.match(rb"(\d+)\s+\d+\s+obj\b", source[offset:])
    size = re.search(rb"/Size\s+(\d+)", source[offset:])
    assert header is not None
    assert size is not None
    assert len(header.group(1)) == len(size.group(1))
    size_offset = offset + size.start(1)
    source = source[:size_offset] + header.group(1) + source[size_offset + len(size.group(1)) :]

    with pytest.raises(WriterError) as caught:
        append_comment_revision(source, _content_ref(source), hashlib.sha256(source).hexdigest())
    assert caught.value.code == RejectionCode.MALFORMED_INPUT


def test_writer_accepts_indirect_scalar_objects(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source_path = make_pdf(b"1 0 0 rg\n")
    organized = tmp_path / "scalar.pdf"
    with pikepdf.open(source_path) as pdf:
        pdf.Root["/Scalar"] = pdf.make_indirect(pikepdf.Integer(42))
        pdf.save(organized)
    source = organized.read_bytes()
    ref = _content_ref(source)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    verify_comment_candidate(source, candidate, ref)


def test_writer_keeps_inert_trailing_bytes_before_new_revision(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    # A download error page appended after %%EOF, without a final newline.
    source.write_bytes(source.read_bytes() + b"Access denied.")
    snapshot = source.read_bytes()
    destination = tmp_path / "trailing-output.pdf"

    assert inspect_document(source).trailing_bytes == len(b"Access denied.")
    publish_comment_probe(
        source, destination, hashlib.sha256(snapshot).hexdigest(), _content_ref(snapshot)
    )

    output = destination.read_bytes()
    assert output.startswith(snapshot)
    assert re.match(rb"\n\d+ 0 obj", output[len(snapshot) :])
    with pikepdf.open(destination) as pdf:
        assert DIAGNOSTIC_COMMENT in pdf.pages[0].Contents.read_bytes()


@pytest.mark.parametrize(
    ("tail", "policy"),
    [
        (b"9 0 obj\n<< >>\nendobj\n", InspectionPolicy()),
        (b"trailer << /Root 1 0 R >>", InspectionPolicy()),
        (b"x" * 17, InspectionPolicy(max_trailing_bytes=16)),
    ],
)
def test_writer_rejects_unsafe_trailing_bytes_without_publication(
    make_pdf: Callable[..., Path], tmp_path: Path, tail: bytes, policy: InspectionPolicy
) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    source.write_bytes(source.read_bytes() + tail)
    snapshot = source.read_bytes()
    digest = hashlib.sha256(snapshot).hexdigest()
    destination = tmp_path / "trailing-output.pdf"

    with pytest.raises(InspectionError, match="unsafe bytes after it") as inspected:
        inspect_document(source, policy)
    assert inspected.value.code == RejectionCode.MALFORMED_INPUT
    with pytest.raises(WriterError, match="final startxref is missing"):
        _validate_source_layout(snapshot, 1_000, policy)
    with pytest.raises(PdfError) as published:
        publish_comment_probe(
            source,
            destination,
            digest,
            _content_ref(snapshot),
            options=PublicationOptions(policy=policy),
        )
    assert published.value.code == RejectionCode.MALFORMED_INPUT
    assert not destination.exists()


def test_verifier_rejects_unreadable_candidate_page_tree(
    make_pdf: Callable[..., Path],
) -> None:
    source = make_pdf(b"1 0 0 rg\n").read_bytes()
    ref = _content_ref(source)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    with pikepdf.open(BytesIO(source)) as pdf:
        pages_ref = ObjectRef(*pdf.Root.Pages.objgen)
        root_ref = ObjectRef(*pdf.Root.objgen)
        size = int(pdf.trailer.Size)
    previous_xref = int(candidate.rsplit(b"startxref\n", 1)[1].splitlines()[0])
    object_offset = len(candidate)
    bad_pages = (
        f"{pages_ref.number} {pages_ref.generation} obj\n"
        "<< /Type /Pages /Kids [999999 0 R] /Count 1 >>\nendobj\n"
    ).encode()
    xref_offset = object_offset + len(bad_pages)
    bad_revision = (
        bad_pages
        + f"xref\n{pages_ref.number} 1\n{object_offset:010} {pages_ref.generation:05} n \n".encode()
        + f"trailer\n<< /Size {size} /Root {root_ref.number} {root_ref.generation} R "
        f"/Prev {previous_xref} >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )

    with pytest.raises(VerificationError, match="cannot read revision page tree"):
        verify_comment_candidate(source, candidate + bad_revision, ref)


@pytest.mark.parametrize("entry", [b"/DocChecksum /7B85AEEE ", b"/Custom (old) "])
def test_new_trailer_repeats_only_the_last_trailer(
    make_pdf: Callable[..., Path],
    dropped_trailer_entry_pdf: Callable[[bytes, bytes], bytes],
    entry: bytes,
) -> None:
    source = dropped_trailer_entry_pdf(make_pdf(b"1 0 0 rg\n").read_bytes(), entry)
    key = entry.split()[0].decode()
    ref = _content_ref(source)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    verify_comment_candidate(source, candidate, ref)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert key not in pdf.trailer
    reader = PdfFileReader(BytesIO(candidate), strict=True)
    assert key in reader.trailer


@pytest.mark.parametrize("organization", ["sparse", "xref_stream"])
def test_noop_preserves_organized_input_bytes(
    make_pdf: Callable[..., Path], tmp_path: Path, organization: str
) -> None:
    source_path = tmp_path / f"{organization}.pdf"
    if organization == "sparse":
        source_path.write_bytes(_sparse_pdf(b"1 0 0 rg\n"))
    else:
        with pikepdf.open(make_pdf(b"1 0 0 rg\n")) as pdf:
            pdf.save(
                source_path,
                min_version="1.5",
                object_stream_mode=pikepdf.ObjectStreamMode.generate,
            )
    source = source_path.read_bytes()
    destination = tmp_path / "copy.pdf"

    result = publish_comment_probe(
        source_path, destination, hashlib.sha256(source).hexdigest(), None
    )

    assert result.unchanged
    assert destination.read_bytes() == source


def test_hybrid_xref_preserves_compressed_objects_and_noop(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = _hybrid_pdf(make_pdf(b"1 0 0 rg\n").read_bytes())
    source_path = tmp_path / "hybrid.pdf"
    source_path.write_bytes(source)
    ref = _content_ref(source)
    original_reader = PdfReader(BytesIO(source), strict=True)
    assert original_reader.xref_objStm
    assert "/XRefStm" in original_reader.trailer
    inventory = inspect_document(source_path)
    assert inventory.has_xref_stream
    assert inventory.revision_count == 1

    copy = tmp_path / "hybrid-copy.pdf"
    result = publish_comment_probe(source_path, copy, inventory.input_sha256, None)
    assert result.unchanged
    assert copy.read_bytes() == source

    candidate = append_comment_revision(source, ref, inventory.input_sha256)
    report = verify_comment_candidate(source, candidate, ref)
    assert report.changed_objects == (ref,)
    assert candidate.startswith(source)
    assert PdfFileReader(BytesIO(candidate), strict=True).total_revisions == 2
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Contents.objgen == (ref.number, ref.generation)
        assert pdf.pages[0].Contents.read_bytes() == b"1 0 0 rg\n\n% nvert preservation probe\n"


def test_xref_stream_revision_preserves_compressed_objects(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    path = make_pdf(b"1 0 0 rg\n")
    organized = tmp_path / "object-streams.pdf"
    with pikepdf.open(path) as pdf:
        pdf.save(organized, min_version="1.5", object_stream_mode=pikepdf.ObjectStreamMode.generate)
    source = organized.read_bytes()
    ref = _content_ref(source)
    original_reader = PdfReader(BytesIO(source), strict=True)
    assert original_reader.xref_objStm
    assert PdfFileReader(BytesIO(source), strict=True).has_xref_stream

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    report = verify_comment_candidate(source, candidate, ref)

    assert report.changed_objects == (ref,)
    assert candidate.startswith(source)
    candidate_reader = PdfFileReader(BytesIO(candidate), strict=True)
    assert candidate_reader.has_xref_stream
    assert candidate_reader.total_revisions == 2
    with pikepdf.open(BytesIO(source)) as original, pikepdf.open(BytesIO(candidate)) as updated:
        prior_refs = {item.objgen for item in original.objects if isinstance(item, pikepdf.Object)}
        added = [
            item
            for item in updated.objects
            if isinstance(item, pikepdf.Stream) and item.objgen not in prior_refs
        ]
        assert len(added) == 1
        assert added[0].Type == pikepdf.Name.XRef
        assert updated.pages[0].Contents.objgen == (ref.number, ref.generation)
        assert updated.pages[0].Contents.read_bytes() == b"1 0 0 rg\n\n% nvert preservation probe\n"


@pytest.mark.parametrize(("header_version", "catalog_version"), [("1.4", "2.0"), ("2.0", None)])
def test_effective_version_preserved_across_revision(
    make_pdf: Callable[..., Path],
    tmp_path: Path,
    header_version: str,
    catalog_version: str | None,
) -> None:
    path = make_pdf(b"1 0 0 rg\n")
    versioned = tmp_path / "versioned.pdf"
    with pikepdf.open(path) as pdf:
        if catalog_version is not None:
            pdf.Root.Version = pikepdf.Name(f"/{catalog_version}")
        pdf.save(versioned, min_version=header_version)
    inventory = inspect_document(versioned)
    source = versioned.read_bytes()
    ref = _content_ref(source)

    candidate = append_comment_revision(source, ref, inventory.input_sha256)
    verify_comment_candidate(source, candidate, ref)

    assert inventory.header_version == header_version
    assert inventory.effective_version == "2.0"
    assert candidate.startswith(f"%PDF-{header_version}".encode())
    assert PdfFileReader(BytesIO(candidate), strict=True).input_version == (2, 0)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        if catalog_version is None:
            assert "/Version" not in pdf.Root
        else:
            assert pdf.Root.Version == pikepdf.Name(f"/{catalog_version}")


def test_writer_preserves_high_precision_stream_dictionary() -> None:
    source = _sparse_pdf(
        b"1 0 0 rg\n",
        stream_dictionary_extra=(
            b" /NVertPrecision 0.12345678901234567890123456789"
            b" /NVertBinary <00ff80>"
            b" /NVertNested << /Precise 0.98765432109876543210987654321 >>"
        ),
    )
    ref = ObjectRef(8, 2)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    verify_comment_candidate(source, candidate, ref)

    assert b"0.12345678901234567890123456789" in candidate[len(source) :]
    assert b"<00ff80>" in candidate[len(source) :]
    assert b"0.98765432109876543210987654321" in candidate[len(source) :]
    with pikepdf.open(BytesIO(source)) as original, pikepdf.open(BytesIO(candidate)) as updated:
        assert (
            original.get_object((8, 2)).NVertPrecision == updated.get_object((8, 2)).NVertPrecision
        )


@pytest.mark.parametrize("negative_zero", [b"-0", b"-0.", b"-.0", b"-0.000"])
def test_writer_preserves_negative_zero_in_stream_dictionary(negative_zero: bytes) -> None:
    source = _sparse_pdf(
        b"1 0 0 rg\n", stream_dictionary_extra=b" /NVertNested << /Zero " + negative_zero + b" >>"
    )
    ref = ObjectRef(8, 2)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    verify_comment_candidate(source, candidate, ref)
    assert b"/Zero " + negative_zero + b" >>" in candidate[len(source) :]


@pytest.mark.parametrize(
    "extra",
    [
        b" /NVertText (literal -0)",
        b" /NVertText (nested (value -0))",
        b" /NVertText (escaped \\) -0)",
        b" /NVertName /-0",
        b" % -0 comment\n /NVertFlag true",
    ],
)
def test_writer_allows_negative_zero_text_in_dictionary(extra: bytes) -> None:
    source = _sparse_pdf(b"1 0 0 rg\n", stream_dictionary_extra=extra)
    ref = ObjectRef(8, 2)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    verify_comment_candidate(source, candidate, ref)


def test_writer_preserves_negative_zero_after_stream_text_in_dictionary() -> None:
    source = _sparse_pdf(
        b"1 0 0 rg\n", stream_dictionary_extra=b" /NVertText (stream\n) /NVertZero -0"
    )
    ref = ObjectRef(8, 2)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    verify_comment_candidate(source, candidate, ref)
    assert b"/NVertZero -0" in candidate[len(source) :]


def test_writer_allows_negative_zero_in_content_bytes() -> None:
    source = _sparse_pdf(b"-0 0 0 rg\n")
    ref = ObjectRef(8, 2)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    verify_comment_candidate(source, candidate, ref)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Contents.read_bytes().startswith(b"-0 0 0 rg\n")


def test_patch_revision_preserves_prior_update_chain() -> None:
    source = _sparse_pdf(b"1.000 0 0 rg\n")
    ref = ObjectRef(8, 2)
    first = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    content = b"1.000 0 0 rg\n\n% nvert preservation probe\n"
    patch = _content_patch(content, ref, b"1.000", b"0.5")
    decoded_hash = hashlib.sha256(content).hexdigest()

    second = append_content_patch_revision(
        first, ref, hashlib.sha256(first).hexdigest(), decoded_hash, (patch,)
    )
    report = verify_content_patch_candidate(first, second, ref, decoded_hash, (patch,))

    assert report.changed_objects == (ref,)
    assert second.startswith(first)
    assert PdfFileReader(BytesIO(first), strict=True).total_revisions == 3
    assert PdfFileReader(BytesIO(second), strict=True).total_revisions == 4
    with pikepdf.open(BytesIO(second)) as pdf:
        assert pdf.pages[0].Contents.objgen == (8, 2)
        assert pdf.pages[0].Contents.read_bytes() == (b"0.5 0 0 rg\n\n% nvert preservation probe\n")


@pytest.mark.parametrize(("number", "generation"), [(4, 0), (5, 1)])
def test_verifier_rejects_null_or_free_object_override(number: int, generation: int) -> None:
    source = _sparse_pdf(b"1 0 0 rg\n")
    ref = ObjectRef(8, 2)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    input_stream = BytesIO(candidate)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    writer.objects[(generation, number)] = generic.BooleanObject(  # type: ignore[no-untyped-call]
        value=True
    )
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]

    with pytest.raises(
        VerificationError, match=r"unexpected new object|unexpected revised object|object changed"
    ):
        verify_comment_candidate(source, output_stream.getvalue(), ref)


def test_verifier_rejects_extra_xref_stream_object(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    path = make_pdf(b"1 0 0 rg\n")
    organized = tmp_path / "object-streams.pdf"
    with pikepdf.open(path) as pdf:
        pdf.save(organized, min_version="1.5", object_stream_mode=pikepdf.ObjectStreamMode.generate)
    source = organized.read_bytes()
    ref = _content_ref(source)
    first = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    input_stream = BytesIO(first)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    fake_xref = generic.StreamObject(
        dict_data=generic.DictionaryObject(  # type: ignore[no-untyped-call]
            {generic.pdf_name("/Type"): generic.pdf_name("/XRef")}
        ),
        stream_data=b"",
    )
    writer.add_object(fake_xref)
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]

    with pytest.raises(VerificationError, match="unexpected new object"):
        verify_comment_candidate(source, output_stream.getvalue(), ref)


def test_verifier_rejects_extra_revision_without_content_change(
    make_pdf: Callable[..., Path],
) -> None:
    source = make_pdf(b"1 0 0 rg\n").read_bytes()
    ref = _content_ref(source)
    first = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    input_stream = BytesIO(first)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    existing = generic.IndirectObject(  # type: ignore[no-untyped-call]
        ref.number, ref.generation, reader
    ).get_object()
    writer.objects[(ref.generation, ref.number)] = existing
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]

    with pytest.raises(VerificationError, match="revision chain"):
        verify_comment_candidate(source, output_stream.getvalue(), ref)


@pytest.mark.parametrize("organization", ["classic", "xref_stream"])
def test_verifier_rejects_identical_protected_object_rewrite(
    make_pdf: Callable[..., Path], tmp_path: Path, organization: str
) -> None:
    path = make_pdf(b"1 0 0 rg\n")
    if organization == "xref_stream":
        organized = tmp_path / "object-streams.pdf"
        with pikepdf.open(path) as pdf:
            pdf.save(
                organized, min_version="1.5", object_stream_mode=pikepdf.ObjectStreamMode.generate
            )
        path = organized
    source = path.read_bytes()
    ref = _content_ref(source)
    input_stream = BytesIO(source)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    content = generic.IndirectObject(  # type: ignore[no-untyped-call]
        ref.number, ref.generation, reader
    ).get_object()
    assert isinstance(content, generic.StreamObject)
    writer.objects[(ref.generation, ref.number)] = _stream_with(
        content, content.data + b"\n% nvert preservation probe\n"
    )
    page_ref = PdfReader(BytesIO(source), strict=True).pages[0].indirect_reference
    assert page_ref is not None
    page = generic.IndirectObject(  # type: ignore[no-untyped-call]
        page_ref.idnum, page_ref.generation, reader
    ).get_object()
    writer.objects[(page_ref.generation, page_ref.idnum)] = page
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]
    candidate = output_stream.getvalue()

    assert candidate.startswith(source)
    assert (
        PdfFileReader(BytesIO(candidate), strict=True).total_revisions == reader.total_revisions + 1
    )
    with pikepdf.open(BytesIO(source)) as original, pikepdf.open(BytesIO(candidate)) as updated:
        page_objgen = (page_ref.idnum, page_ref.generation)
        assert original.pages[0].objgen == updated.pages[0].objgen == page_objgen
        assert original.get_object(page_objgen).unparse(resolved=True) == updated.get_object(
            page_objgen
        ).unparse(resolved=True)
    with pytest.raises(VerificationError, match="unexpected revised object"):
        verify_comment_candidate(source, candidate, ref)


def test_verifier_rejects_xref_remap_to_old_source_bytes() -> None:
    source = _sparse_pdf(b"1 0 0 rg\n")
    edited = ObjectRef(8, 2)
    source_reader = PdfReader(BytesIO(source), strict=True)
    catalog_offset = source_reader.xref[0][1]
    candidate = append_comment_revision(source, edited, hashlib.sha256(source).hexdigest())
    suffix = candidate[len(source) :]
    remap = f"3 1\n{catalog_offset:010} 00000 n \ntrailer\n".encode()
    candidate = source + suffix.replace(b"trailer\n", remap, 1)
    candidate_reader = PdfReader(BytesIO(candidate), strict=True)

    assert candidate_reader.xref[0][3] == catalog_offset
    with pytest.raises(VerificationError, match="object changed") as caught:
        _check_xref_objects(
            source_reader, candidate_reader, {edited}, len(source), _revision_layout(candidate)
        )
    assert caught.value.check == "xref_objects"


def test_verifier_rejects_redundant_free_xref_entry() -> None:
    source = _sparse_pdf(b"1 0 0 rg\n")
    ref = ObjectRef(8, 2)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    suffix = candidate[len(source) :]
    assert suffix.count(b"trailer\n") == 1
    altered = source + suffix.replace(b"trailer\n", b"5 1\n0000000000 00001 f \ntrailer\n", 1)
    assert PdfReader(BytesIO(altered), strict=True).pages
    assert PdfFileReader(BytesIO(altered), strict=True).total_revisions == 3

    with pytest.raises(VerificationError, match="unexpected free xref entry"):
        verify_comment_candidate(source, altered, ref)


def test_verifier_rejects_changed_object_zero_free_link() -> None:
    source = _sparse_pdf(b"1 0 0 rg\n")
    ref = ObjectRef(8, 2)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    suffix = candidate[len(source) :]
    assert suffix.count(b"0000000000 65535 f") == 1
    altered = source + suffix.replace(b"0000000000 65535 f", b"0000000005 65535 f", 1)
    assert PdfReader(BytesIO(altered), strict=True).pages
    assert PdfFileReader(BytesIO(altered), strict=True).total_revisions == 3

    with pytest.raises(VerificationError, match="object-zero xref entry changed"):
        verify_comment_candidate(source, altered, ref)


def test_verifier_rejects_changed_object_zero_xref_stream_entry(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    organized = tmp_path / "object-streams.pdf"
    with pikepdf.open(make_pdf(b"1 0 0 rg\n")) as pdf:
        pdf.save(organized, min_version="1.5", object_stream_mode=pikepdf.ObjectStreamMode.generate)
    source = organized.read_bytes()
    ref = _content_ref(source)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    marker = candidate.rfind(b"startxref\n")
    assert marker >= 0
    xref_offset = int(candidate[marker + len(b"startxref\n") :].splitlines()[0])
    data_offset = candidate.index(b"stream\n", xref_offset) + len(b"stream\n")
    header = candidate[xref_offset:data_offset]
    length_match = re.search(rb"/Length\s+(\d+)", header)
    assert length_match is not None
    length = int(length_match.group(1))
    raw = candidate[data_offset : data_offset + length]
    decoded = zlib.decompress(raw)
    assert decoded[:11] == b"\x00" * 9 + b"\xff\xff"
    mutated = zlib.compress(decoded[:8] + b"\x01" + decoded[9:])
    new_header = (
        header[: length_match.start(1)] + str(len(mutated)).encode() + header[length_match.end(1) :]
    )
    altered = candidate[:xref_offset] + new_header + mutated + candidate[data_offset + length :]
    assert PdfReader(BytesIO(altered), strict=True).pages
    assert PdfFileReader(BytesIO(altered), strict=True).total_revisions == 2

    with pytest.raises(VerificationError, match="object-zero xref entry changed"):
        verify_comment_candidate(source, altered, ref)


def test_verifier_rejects_unreferenced_classic_trailer_text() -> None:
    source = _sparse_pdf(b"1 0 0 rg\n")
    ref = ObjectRef(8, 2)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    marker = candidate.rfind(b"startxref\n")
    assert marker >= 0
    altered = candidate[:marker] + b"% unexpected trailer note\n" + candidate[marker:]
    assert PdfReader(BytesIO(altered), strict=True).pages
    assert PdfFileReader(BytesIO(altered), strict=True).total_revisions == 3

    with pytest.raises(VerificationError, match="unexpected classic trailer bytes"):
        verify_comment_candidate(source, altered, ref)


def test_verifier_rejects_comment_before_classic_trailer() -> None:
    source = _sparse_pdf(b"1 0 0 rg\n")
    ref = ObjectRef(8, 2)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    marker = candidate.rfind(b"trailer\n")
    assert marker >= len(source)
    altered = candidate[:marker] + b"% unexpected xref note\n" + candidate[marker:]
    assert PdfReader(BytesIO(altered), strict=True).pages
    assert PdfFileReader(BytesIO(altered), strict=True).total_revisions == 3

    with pytest.raises(VerificationError, match="unexpected classic trailer bytes"):
        verify_comment_candidate(source, altered, ref)


def test_verifier_rejects_unreferenced_appended_object() -> None:
    source = _sparse_pdf(b"1 0 0 rg\n")
    ref = ObjectRef(8, 2)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    marker = candidate.rfind(b"startxref\n")
    assert marker >= 0
    xref_offset = int(candidate[marker + len(b"startxref\n") :].splitlines()[0])
    orphan = b"99 0 obj\ntrue\nendobj\n"
    altered = (
        candidate[:xref_offset]
        + orphan
        + candidate[xref_offset : marker + len(b"startxref\n")]
        + str(xref_offset + len(orphan)).encode()
        + candidate[marker + len(b"startxref\n") + len(str(xref_offset)) :]
    )
    assert PdfReader(BytesIO(altered), strict=True).pages
    assert PdfFileReader(BytesIO(altered), strict=True).total_revisions == 3

    with pytest.raises(VerificationError, match="unreferenced appended bytes"):
        verify_comment_candidate(source, altered, ref)


def test_verifier_rejects_unreferenced_bytes_after_xref_stream(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    organized = tmp_path / "object-streams.pdf"
    with pikepdf.open(make_pdf(b"1 0 0 rg\n")) as pdf:
        pdf.save(organized, min_version="1.5", object_stream_mode=pikepdf.ObjectStreamMode.generate)
    source = organized.read_bytes()
    ref = _content_ref(source)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    marker = candidate.rfind(b"startxref\n")
    assert marker >= 0
    altered = candidate[:marker] + b"99 0 obj\ntrue\nendobj\n" + candidate[marker:]
    assert PdfReader(BytesIO(altered), strict=True).pages
    assert PdfFileReader(BytesIO(altered), strict=True).total_revisions == 2

    with pytest.raises(VerificationError, match="unreferenced appended bytes"):
        verify_comment_candidate(source, altered, ref)


def test_patch_revision_changes_only_declared_content(make_pdf: Callable[..., Path]) -> None:
    original_content = b"% keep\r\n1.000 0 0 rg\n10 10 m\n"
    source = make_pdf(original_content).read_bytes()
    ref = _content_ref(source)
    patches = (
        _content_patch(original_content, ref, b"10 10", b"20 20"),
        _content_patch(original_content, ref, b"1.000", b"0.5"),
    )
    decoded_hash = hashlib.sha256(original_content).hexdigest()

    candidate = append_content_patch_revision(
        source, ref, hashlib.sha256(source).hexdigest(), decoded_hash, patches
    )
    report = verify_content_patch_candidate(source, candidate, ref, decoded_hash, patches)

    assert report.changed_objects == (ref,)
    assert candidate.startswith(source)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Contents.objgen == (ref.number, ref.generation)
        assert pdf.pages[0].Contents.read_bytes() == b"% keep\r\n0.5 0 0 rg\n20 20 m\n"


def test_patch_revision_accepts_qualified_predictor_stream() -> None:
    content = b"1 0 0 rg\n"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(zlib.compress(b"\x00" + content), filter=pikepdf.Name.FlateDecode)
    stream["/DecodeParms"] = pikepdf.Dictionary(Predictor=15, Columns=len(content))
    page.Contents = stream
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    source = output.getvalue()
    ref = _content_ref(source)
    patch = _content_patch(content, ref, b"1", b"0")

    candidate = append_content_patch_revision(
        source,
        ref,
        hashlib.sha256(source).hexdigest(),
        hashlib.sha256(content).hexdigest(),
        (patch,),
    )
    report = verify_content_patch_candidate(
        source, candidate, ref, hashlib.sha256(content).hexdigest(), (patch,)
    )

    assert report.changed_objects == (ref,)
    with pikepdf.open(BytesIO(candidate)) as updated:
        assert updated.pages[0].Contents.read_bytes() == b"0 0 0 rg\n"
        assert "/DecodeParms" not in updated.pages[0].Contents


@pytest.mark.parametrize(
    ("encoded", "filter_name"),
    [
        (b"31 20 30 20 30 20 72 67 0a>", pikepdf.Name.ASCIIHexDecode),
        (b"\x08" + b"1 0 0 rg\n" + b"\x80", pikepdf.Name.RunLengthDecode),
        (LzwCodec().encode(b"1 0 0 rg\n"), pikepdf.Name.LZWDecode),
    ],
)
def test_patch_revision_accepts_qualified_plain_filters(
    encoded: bytes, filter_name: pikepdf.Name
) -> None:
    content = b"1 0 0 rg\n"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(encoded, filter=filter_name)
    page.Contents = stream
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    source = output.getvalue()
    ref = _content_ref(source)
    patch = _content_patch(content, ref, b"1", b"0")
    expected_hash = hashlib.sha256(content).hexdigest()

    candidate = append_content_patch_revision(
        source, ref, hashlib.sha256(source).hexdigest(), expected_hash, (patch,)
    )
    report = verify_content_patch_candidate(source, candidate, ref, expected_hash, (patch,))

    assert report.changed_objects == (ref,)
    with pikepdf.open(BytesIO(candidate)) as updated:
        assert updated.pages[0].Contents.read_bytes() == b"0 0 0 rg\n"


def test_batch_revision_updates_two_content_streams_once(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    first_content = b"1 0 0 rg\n"
    second_content = b"0 0 10 10 re f\n"
    path = make_pdf(first_content)
    organized = tmp_path / "two-streams.pdf"
    with pikepdf.open(path) as pdf:
        first = pdf.pages[0].Contents
        second = pikepdf.Stream(pdf, second_content)
        pdf.pages[0].Contents = pikepdf.Array([first, second])
        pdf.save(organized)
    source = organized.read_bytes()
    with pikepdf.open(BytesIO(source)) as pdf:
        first_ref, second_ref = (ObjectRef(*stream.objgen) for stream in pdf.pages[0].Contents)
    revisions = (
        ContentRevision(
            second_ref,
            hashlib.sha256(second_content).hexdigest(),
            (_content_patch(second_content, second_ref, b"10", b"20"),),
        ),
        ContentRevision(
            first_ref,
            hashlib.sha256(first_content).hexdigest(),
            (_content_patch(first_content, first_ref, b"1", b"0"),),
        ),
    )

    candidate = append_content_batch_revision(source, hashlib.sha256(source).hexdigest(), revisions)
    report = verify_content_batch_candidate(source, candidate, revisions)

    assert candidate.startswith(source)
    assert PdfFileReader(BytesIO(candidate), strict=True).total_revisions == 2
    assert report.changed_objects == tuple(
        sorted((first_ref, second_ref), key=lambda ref: (ref.number, ref.generation))
    )
    with pikepdf.open(BytesIO(candidate)) as pdf:
        contents = pdf.pages[0].Contents
        assert tuple(ObjectRef(*stream.objgen) for stream in contents) == (first_ref, second_ref)
        assert contents[0].read_bytes() == b"0 0 0 rg\n"
        assert contents[1].read_bytes() == b"0 0 20 10 re f\n"

    with pytest.raises(WriterError, match="repeats a stream"):
        append_content_batch_revision(
            source, hashlib.sha256(source).hexdigest(), (revisions[0], revisions[0])
        )
    with pytest.raises(VerificationError, match="repeats a stream"):
        verify_content_batch_candidate(source, candidate, (revisions[0], revisions[0]))
    stale = replace(revisions[0], decoded_sha256="0" * 64)
    with pytest.raises(PatchError, match="decoded stream hash changed"):
        append_content_batch_revision(
            source, hashlib.sha256(source).hexdigest(), (revisions[1], stale)
        )
    tampered = append_comment_revision(candidate, second_ref, hashlib.sha256(candidate).hexdigest())
    with pytest.raises(VerificationError, match="unexpected content"):
        verify_content_batch_candidate(source, tampered, revisions)

    identity_patch = replace(revisions[1].patches[0], replacement=b"1")
    identity_first = replace(revisions[1], patches=(identity_patch,))
    mixed = (revisions[0], identity_first)
    mixed_candidate = append_content_batch_revision(
        source, hashlib.sha256(source).hexdigest(), mixed
    )
    mixed_report = verify_content_batch_candidate(source, mixed_candidate, mixed)
    assert mixed_report.changed_objects == (second_ref,)
    with pikepdf.open(BytesIO(source)) as original, pikepdf.open(BytesIO(mixed_candidate)) as pdf:
        assert pdf.get_object((first_ref.number, first_ref.generation)).read_raw_bytes() == (
            original.get_object((first_ref.number, first_ref.generation)).read_raw_bytes()
        )

    identity_second = replace(
        revisions[0], patches=(_content_patch(second_content, second_ref, b"10", b"10"),)
    )
    identity_batch = (identity_first, identity_second)
    identical = append_content_batch_revision(
        source, hashlib.sha256(source).hexdigest(), identity_batch
    )
    identity_report = verify_content_batch_candidate(source, identical, identity_batch)
    assert identical == source
    assert identity_report.changed_objects == ()
    with pytest.raises(VerificationError, match="no-op candidate differs"):
        verify_content_batch_candidate(source, candidate, identity_batch)


def test_patch_revision_rejects_stale_span(make_pdf: Callable[..., Path]) -> None:
    content = b"1 0 0 rg\n"
    source = make_pdf(content).read_bytes()
    ref = _content_ref(source)
    stale = _content_patch(b"2 0 0 rg\n", ref, b"2", b"0")
    decoded_hash = hashlib.sha256(content).hexdigest()

    with pytest.raises(PatchError, match="patch source bytes changed"):
        append_content_patch_revision(
            source, ref, hashlib.sha256(source).hexdigest(), decoded_hash, (stale,)
        )
    with pytest.raises(VerificationError, match="patch source bytes changed"):
        verify_content_patch_candidate(source, source, ref, decoded_hash, (stale,))


def test_patch_verifier_rejects_undeclared_content(make_pdf: Callable[..., Path]) -> None:
    content = b"1 0 0 rg\n"
    source = make_pdf(content).read_bytes()
    ref = _content_ref(source)
    patch = _content_patch(content, ref, b"1", b"0")
    decoded_hash = hashlib.sha256(content).hexdigest()
    candidate = append_content_patch_revision(
        source, ref, hashlib.sha256(source).hexdigest(), decoded_hash, (patch,)
    )
    altered = append_comment_revision(candidate, ref, hashlib.sha256(candidate).hexdigest())

    with pytest.raises(VerificationError, match="unexpected content"):
        verify_content_patch_candidate(source, altered, ref, decoded_hash, (patch,))


def test_patch_revision_rejects_empty_plan(make_pdf: Callable[..., Path]) -> None:
    content = b"1 0 0 rg\n"
    source = make_pdf(content).read_bytes()
    ref = _content_ref(source)
    decoded_hash = hashlib.sha256(content).hexdigest()

    with pytest.raises(WriterError, match="at least one patch"):
        append_content_patch_revision(
            source, ref, hashlib.sha256(source).hexdigest(), decoded_hash, ()
        )
    with pytest.raises(VerificationError, match="at least one patch"):
        verify_content_patch_candidate(source, source, ref, decoded_hash, ())


def test_patch_verifier_rejects_invalid_plan(make_pdf: Callable[..., Path]) -> None:
    content = b"1 0 0 rg\n"
    source = make_pdf(content).read_bytes()
    ref = _content_ref(source)
    decoded_hash = hashlib.sha256(content).hexdigest()
    valid = _content_patch(content, ref, b"1", b"0")
    cases = (
        ((replace(valid, source=replace(valid.source, stream=ObjectRef(9, 0))),), "different"),
        ((replace(valid, source=replace(valid.source, offset=-1)),), "outside"),
        ((replace(valid, source=replace(valid.source, length=len(content) + 1)),), "outside"),
        ((valid, valid), "overlap"),
    )

    with pytest.raises(VerificationError, match="decoded stream hash changed"):
        verify_content_patch_candidate(source, source, ref, "0" * 64, (valid,))
    for patches, message in cases:
        with pytest.raises(VerificationError, match=message):
            verify_content_patch_candidate(source, source, ref, decoded_hash, patches)


def test_comment_revision_preserves_prefix_and_page(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"% original\n0 0 m 10 10 l S\n").read_bytes()
    ref = _content_ref(source)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    report = verify_comment_candidate(source, candidate, ref)
    assert report.changed_objects == (ref,)
    assert report.original_prefix
    assert candidate.startswith(source)
    original_reader = PdfReader(BytesIO(source), strict=True)
    candidate_reader = PdfReader(BytesIO(candidate), strict=True)
    assert candidate_reader.pdf_header == original_reader.pdf_header
    assert len(candidate_reader.pages) == len(original_reader.pages)
    assert candidate_reader.pages[0].mediabox == original_reader.pages[0].mediabox
    assert candidate_reader.metadata == original_reader.metadata
    assert candidate_reader.trailer["/Size"] == original_reader.trailer["/Size"]
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Contents.objgen == (ref.number, ref.generation)
        assert pdf.pages[0].Contents.read_bytes() == (
            b"% original\n0 0 m 10 10 l S\n\n% nvert preservation probe\n"
        )


def test_comment_revision_preserves_metadata_and_annotation(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    path = make_pdf(b"BT /F1 8 Tf (retained text) Tj ET\n0 0 10 10 re S\n")
    source_path = tmp_path / "protected-objects.pdf"
    xmp = (
        b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        b'<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        b"<dc:description>retained metadata</dc:description>"
        b"</rdf:Description></rdf:RDF></x:xmpmeta>"
    )
    with pikepdf.open(path) as pdf:
        pdf.docinfo["/Title"] = "Retained title"
        pdf.Root.Metadata = pikepdf.Stream(
            pdf,
            xmp,
            pikepdf.Dictionary(Type=pikepdf.Name("/Metadata"), Subtype=pikepdf.Name("/XML")),
        )
        pdf.Root.NVertExtra = pikepdf.Dictionary(Flag=True)
        annotation = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name("/Annot"),
                Subtype=pikepdf.Name("/Link"),
                Rect=pikepdf.Array([0, 0, 5, 5]),
                A=pikepdf.Dictionary(S=pikepdf.Name("/URI"), URI="https://example.test/"),
            )
        )
        pdf.pages[0].Annots = pikepdf.Array([annotation])
        pdf.pages[0].Rotate = 90
        pdf.save(source_path)
    source = source_path.read_bytes()
    ref = _content_ref(source)
    with pikepdf.open(BytesIO(source)) as pdf:
        original_xmp = pdf.Root.Metadata.read_bytes()
    assert b"retained metadata" in original_xmp

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    report = verify_comment_candidate(source, candidate, ref)

    assert report.changed_objects == (ref,)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.docinfo.Title == "Retained title"
        assert pdf.Root.Metadata.read_bytes() == original_xmp
        assert bool(pdf.Root.NVertExtra.Flag)
        assert pdf.pages[0].Annots[0].A.URI == "https://example.test/"
        assert pdf.pages[0].Rotate == 90
        assert pdf.pages[0].Contents.read_bytes().startswith(b"BT /F1 8 Tf (retained text) Tj ET\n")


def test_comment_revision_preserves_contents_array(make_pdf: Callable[..., Path]) -> None:
    path = make_pdf(b"1 0 0 rg\n")
    with pikepdf.open(path) as pdf:
        first = pdf.pages[0].Contents
        second = pikepdf.Stream(pdf, b"0 0 10 10 re f\n")
        pdf.pages[0].Contents = pikepdf.Array([first, second])
        pdf.save(path.with_name("array.pdf"))
    source = path.with_name("array.pdf").read_bytes()
    with pikepdf.open(BytesIO(source)) as pdf:
        refs = tuple(item.objgen for item in pdf.pages[0].Contents)
        second_data = pdf.pages[0].Contents[1].read_bytes()

    candidate = append_comment_revision(
        source, ObjectRef(*refs[0]), hashlib.sha256(source).hexdigest()
    )

    with pikepdf.open(BytesIO(candidate)) as pdf:
        contents = pdf.pages[0].Contents
        assert tuple(item.objgen for item in contents) == refs
        assert contents[1].read_bytes() == second_data


def test_verifier_rejects_undeclared_stream_change(make_pdf: Callable[..., Path]) -> None:
    path = make_pdf(b"0 0 10 10 re f\n")
    with pikepdf.open(path) as pdf:
        first = pdf.pages[0].Contents
        second = pikepdf.Stream(pdf, b"0 0 20 20 re S\n")
        pdf.pages[0].Contents = pikepdf.Array([first, second])
        pdf.save(path.with_name("two-streams.pdf"))
    source = path.with_name("two-streams.pdf").read_bytes()
    with pikepdf.open(BytesIO(source)) as pdf:
        first_ref, second_ref = (ObjectRef(*item.objgen) for item in pdf.pages[0].Contents)
    first_candidate = append_comment_revision(source, first_ref, hashlib.sha256(source).hexdigest())
    candidate = append_comment_revision(
        first_candidate, second_ref, hashlib.sha256(first_candidate).hexdigest()
    )

    with pytest.raises(VerificationError, match="stream dictionary changed"):
        verify_comment_candidate(source, candidate, first_ref)


def test_verifier_rejects_changed_original_prefix(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf().read_bytes()
    ref = _content_ref(source)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    with pytest.raises(VerificationError, match="exact prefix"):
        verify_comment_candidate(source, b"X" + candidate[1:], ref)


def test_verifier_rejects_unmodified_content(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"0 0 10 10 re f\n").read_bytes()

    with pytest.raises(VerificationError, match="unexpected content"):
        verify_comment_candidate(source, source, _content_ref(source))


@pytest.mark.parametrize("mutation", ["incomplete_flate", "unsupported_filter"])
def test_verifier_rejects_unqualified_edited_stream(
    make_pdf: Callable[..., Path], mutation: str
) -> None:
    original_content = b"1 0 0 rg\n"
    updated_content = b"0 0 0 rg\n"
    source = make_pdf(original_content).read_bytes()
    ref = _content_ref(source)
    input_stream = BytesIO(source)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    original = generic.IndirectObject(  # type: ignore[no-untyped-call]
        ref.number, ref.generation, reader
    ).get_object()
    filter_name = "/FlateDecode" if mutation == "incomplete_flate" else "/DCTDecode"
    encoded = (
        zlib.compress(updated_content)[:-4] if mutation == "incomplete_flate" else updated_content
    )
    replacement = generic.StreamObject(
        dict_data=generic.DictionaryObject(  # type: ignore[no-untyped-call]
            {
                **{
                    key: original.raw_get(key)
                    for key in original
                    if key not in ("/Length", "/Filter", "/DecodeParms")
                },
                generic.pdf_name("/Filter"): generic.pdf_name(filter_name),
            }
        ),
        encoded_data=encoded,
    )
    writer.objects[(ref.generation, ref.number)] = replacement
    output = BytesIO()
    writer.write(output)  # type: ignore[no-untyped-call]
    candidate = output.getvalue()

    expected_code = (
        RejectionCode.MALFORMED_INPUT
        if mutation == "incomplete_flate"
        else RejectionCode.UNSUPPORTED_FILTER
    )
    with pytest.raises(VerificationError) as caught:
        verify_content_patch_candidate(
            source,
            candidate,
            ref,
            hashlib.sha256(original_content).hexdigest(),
            (_content_patch(original_content, ref, b"1", b"0"),),
        )
    assert caught.value.check == "edited_stream"
    assert caught.value.code == expected_code


def test_verifier_rejects_catalog_change(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"0 0 10 10 re f\n").read_bytes()
    ref = _content_ref(source)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    input_stream = BytesIO(candidate)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    # pyHanko's generic setters are untyped; this is an independent test mutation.
    writer.root[generic.pdf_name("/Lang")] = generic.TextStringObject("zz")
    writer.update_root()  # type: ignore[no-untyped-call]
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]

    with pytest.raises(VerificationError, match="object changed") as caught:
        verify_comment_candidate(source, output_stream.getvalue(), ref)
    assert caught.value.check == "existing_objects"


@pytest.mark.parametrize("entry", ["info", "annotation"])
def test_verifier_rejects_protected_object_change_in_same_revision(
    make_pdf: Callable[..., Path], tmp_path: Path, entry: str
) -> None:
    source_path = tmp_path / "protected.pdf"
    with pikepdf.open(make_pdf(b"1 0 0 rg\n")) as pdf:
        pdf.docinfo["/Title"] = "Original"
        annotation = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name("/Annot"),
                Subtype=pikepdf.Name("/Link"),
                Rect=pikepdf.Array([0, 0, 5, 5]),
                A=pikepdf.Dictionary(S=pikepdf.Name("/URI"), URI="https://example.test/"),
            )
        )
        pdf.pages[0].Annots = pikepdf.Array([annotation])
        pdf.save(source_path)
    source = source_path.read_bytes()
    with pikepdf.open(BytesIO(source)) as pdf:
        content_ref = ObjectRef(*pdf.pages[0].Contents.objgen)
        protected_ref = ObjectRef(
            *(pdf.docinfo.objgen if entry == "info" else pdf.pages[0].Annots[0].objgen)
        )
    input_stream = BytesIO(source)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    content = generic.IndirectObject(  # type: ignore[no-untyped-call]
        content_ref.number, content_ref.generation, reader
    ).get_object()
    writer.objects[(content_ref.generation, content_ref.number)] = _stream_with(
        content, content.data + b"\n% nvert preservation probe\n"
    )
    protected = generic.IndirectObject(  # type: ignore[no-untyped-call]
        protected_ref.number, protected_ref.generation, reader
    ).get_object()
    if entry == "info":
        protected[generic.pdf_name("/Title")] = generic.TextStringObject("Changed")
    else:
        protected[generic.pdf_name("/A")][generic.pdf_name("/URI")] = generic.TextStringObject(
            "https://changed.example/"
        )
    writer.objects[(protected_ref.generation, protected_ref.number)] = protected
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]
    candidate = output_stream.getvalue()

    assert PdfFileReader(BytesIO(candidate), strict=True).total_revisions == 2
    with pytest.raises(VerificationError, match="object changed") as caught:
        verify_comment_candidate(source, candidate, content_ref)
    assert caught.value.check == "existing_objects"


@pytest.mark.parametrize(
    ("original_token", "mutated_token"),
    [
        (b"10 10 m", b"20 10 m"),
        (b"(Glyph)", b"(Other)"),
        (b"10 0 Td", b"20 0 Td"),
    ],
)
def test_verifier_rejects_text_or_geometry_change_in_same_revision(
    make_pdf: Callable[..., Path], original_token: bytes, mutated_token: bytes
) -> None:
    original_content = b"BT /F1 8 Tf 10 0 Td (Glyph) Tj ET\n10 10 m 20 20 l S\n"
    source = make_pdf(original_content).read_bytes()
    content_ref = _content_ref(source)
    input_stream = BytesIO(source)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    content = generic.IndirectObject(  # type: ignore[no-untyped-call]
        content_ref.number, content_ref.generation, reader
    ).get_object()
    changed_content = original_content.replace(original_token, mutated_token)
    writer.objects[(content_ref.generation, content_ref.number)] = _stream_with(
        content, changed_content + b"\n% nvert preservation probe\n"
    )
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]
    candidate = output_stream.getvalue()

    assert PdfFileReader(BytesIO(candidate), strict=True).total_revisions == 2
    with pytest.raises(VerificationError, match="unexpected content"):
        verify_comment_candidate(source, candidate, content_ref)


def test_verifier_rejects_unselected_resource_reference_swap(make_pdf: Callable[..., Path]) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        def font() -> pikepdf.Dictionary:
            return pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
            )

        return pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=pdf.make_indirect(font()), F2=pdf.make_indirect(font()))
        )

    source = make_pdf(b"1 0 0 rg\n", resources=resources).read_bytes()
    with pikepdf.open(BytesIO(source)) as pdf:
        content_ref = ObjectRef(*pdf.pages[0].Contents.objgen)
        page_ref = ObjectRef(*pdf.pages[0].objgen)
        first_ref = ObjectRef(*pdf.pages[0].Resources.Font.F1.objgen)
        second_ref = ObjectRef(*pdf.pages[0].Resources.Font.F2.objgen)
        assert pdf.pages[0].Resources.Font.F1.unparse(resolved=True) == pdf.pages[
            0
        ].Resources.Font.F2.unparse(resolved=True)
    assert first_ref != second_ref
    input_stream = BytesIO(source)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    content = generic.IndirectObject(  # type: ignore[no-untyped-call]
        content_ref.number, content_ref.generation, reader
    ).get_object()
    writer.objects[(content_ref.generation, content_ref.number)] = _stream_with(
        content, content.data + b"\n% nvert preservation probe\n"
    )
    page = generic.IndirectObject(  # type: ignore[no-untyped-call]
        page_ref.number, page_ref.generation, reader
    ).get_object()
    page[generic.pdf_name("/Resources")][generic.pdf_name("/Font")][generic.pdf_name("/F1")] = (
        generic.IndirectObject(  # type: ignore[no-untyped-call]
            second_ref.number, second_ref.generation, reader
        )
    )
    writer.objects[(page_ref.generation, page_ref.number)] = page
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]
    candidate = output_stream.getvalue()

    assert PdfFileReader(BytesIO(candidate), strict=True).total_revisions == 2
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert ObjectRef(*pdf.pages[0].Resources.Font.F1.objgen) == second_ref
        assert ObjectRef(*pdf.pages[0].Resources.Font.F2.objgen) == second_ref
    with pytest.raises(VerificationError, match="object changed") as caught:
        verify_comment_candidate(source, candidate, content_ref)
    assert caught.value.check == "existing_objects"


@pytest.mark.parametrize("property_name", ["mask_sample", "alpha"])
def test_verifier_rejects_protected_paint_property_in_same_revision(
    make_pdf: Callable[..., Path], property_name: str
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = pikepdf.Stream(pdf, b"\x80")
        mask.Type = pikepdf.Name.XObject
        mask.Subtype = pikepdf.Name.Image
        mask.Width = mask.Height = 1
        mask.BitsPerComponent = 8
        mask.ColorSpace = pikepdf.Name.DeviceGray
        image = pikepdf.Stream(pdf, b"\xff\x00\x00")
        image.Type = pikepdf.Name.XObject
        image.Subtype = pikepdf.Name.Image
        image.Width = image.Height = 1
        image.BitsPerComponent = 8
        image.ColorSpace = pikepdf.Name.DeviceRGB
        image.SMask = mask
        state = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.ExtGState, ca=0.5, CA=0.5))
        return pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Im1=image),
            ExtGState=pikepdf.Dictionary(GS1=state),
        )

    source = make_pdf(b"/GS1 gs\n/Im1 Do\n", resources=resources).read_bytes()
    with pikepdf.open(BytesIO(source)) as pdf:
        content_ref = ObjectRef(*pdf.pages[0].Contents.objgen)
        mask_ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im1.SMask.objgen)
        state_ref = ObjectRef(*pdf.pages[0].Resources.ExtGState.GS1.objgen)
        assert pdf.pages[0].Resources.XObject.Im1.SMask.read_bytes() == b"\x80"
        assert float(pdf.pages[0].Resources.ExtGState.GS1.ca) == 0.5
    input_stream = BytesIO(source)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    content = generic.IndirectObject(  # type: ignore[no-untyped-call]
        content_ref.number, content_ref.generation, reader
    ).get_object()
    writer.objects[(content_ref.generation, content_ref.number)] = _stream_with(
        content, content.data + b"\n% nvert preservation probe\n"
    )
    if property_name == "mask_sample":
        mask = generic.IndirectObject(  # type: ignore[no-untyped-call]
            mask_ref.number, mask_ref.generation, reader
        ).get_object()
        writer.objects[(mask_ref.generation, mask_ref.number)] = _stream_with(mask, b"\x40")
    else:
        state = generic.IndirectObject(  # type: ignore[no-untyped-call]
            state_ref.number, state_ref.generation, reader
        ).get_object()
        # pyHanko leaves the PDF scalar constructor untyped.
        state[generic.pdf_name("/ca")] = generic.FloatObject("0.25")  # type: ignore[no-untyped-call]
        writer.objects[(state_ref.generation, state_ref.number)] = state
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]
    candidate = output_stream.getvalue()

    assert PdfFileReader(BytesIO(candidate), strict=True).total_revisions == 2
    with pikepdf.open(BytesIO(candidate)) as pdf:
        if property_name == "mask_sample":
            assert pdf.pages[0].Resources.XObject.Im1.SMask.read_bytes() == b"\x40"
        else:
            assert float(pdf.pages[0].Resources.ExtGState.GS1.ca) == 0.25
    expected_error = "stream bytes changed" if property_name == "mask_sample" else "object changed"
    with pytest.raises(VerificationError, match=expected_error):
        verify_comment_candidate(source, candidate, content_ref)


def test_verifier_rejects_font_program_change_in_same_revision(
    make_pdf: Callable[..., Path],
) -> None:
    original_program = b"%!PS-AdobeFont-1.0: Probe 1.0\n"
    changed_program = original_program.replace(b"Probe", b"Qrobe")

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        program = pikepdf.Stream(pdf, original_program)
        program.Length1 = len(original_program)
        descriptor = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.FontDescriptor,
                FontName=pikepdf.Name.Probe,
                Flags=4,
                FontBBox=pikepdf.Array([0, -200, 1000, 900]),
                ItalicAngle=0,
                Ascent=800,
                Descent=-200,
                CapHeight=700,
                StemV=80,
                FontFile=program,
            )
        )
        font = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Probe,
                FirstChar=65,
                LastChar=65,
                Widths=pikepdf.Array([500]),
                FontDescriptor=descriptor,
            )
        )
        return pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))

    source = make_pdf(b"BT /F1 12 Tf (A) Tj ET\n", resources=resources).read_bytes()
    with pikepdf.open(BytesIO(source)) as pdf:
        content_ref = ObjectRef(*pdf.pages[0].Contents.objgen)
        program_ref = ObjectRef(*pdf.pages[0].Resources.Font.F1.FontDescriptor.FontFile.objgen)
        assert (
            pdf.pages[0].Resources.Font.F1.FontDescriptor.FontFile.read_bytes() == original_program
        )
    input_stream = BytesIO(source)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    content = generic.IndirectObject(  # type: ignore[no-untyped-call]
        content_ref.number, content_ref.generation, reader
    ).get_object()
    writer.objects[(content_ref.generation, content_ref.number)] = _stream_with(
        content, content.data + b"\n% nvert preservation probe\n"
    )
    program = generic.IndirectObject(  # type: ignore[no-untyped-call]
        program_ref.number, program_ref.generation, reader
    ).get_object()
    writer.objects[(program_ref.generation, program_ref.number)] = _stream_with(
        program, changed_program
    )
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]
    candidate = output_stream.getvalue()

    assert PdfFileReader(BytesIO(candidate), strict=True).total_revisions == 2
    with pikepdf.open(BytesIO(source)) as original, pikepdf.open(BytesIO(candidate)) as pdf:
        original_font = original.pages[0].Resources.Font.F1.FontDescriptor.FontFile
        updated_font = pdf.pages[0].Resources.Font.F1.FontDescriptor.FontFile
        assert original_font.stream_dict.unparse() == updated_font.stream_dict.unparse(), (
            original_font.stream_dict.unparse(),
            updated_font.stream_dict.unparse(),
        )
        assert updated_font.read_bytes() == changed_program
    with pytest.raises(VerificationError, match="stream bytes changed"):
        verify_comment_candidate(source, candidate, content_ref)


@pytest.mark.parametrize(
    ("entry", "message"),
    [("unknown", "protected trailer"), ("id", "first trailer ID"), ("size", "trailer size")],
)
def test_verifier_rejects_trailer_mutation(
    make_pdf: Callable[..., Path], tmp_path: Path, entry: str, message: str
) -> None:
    path = make_pdf(b"1 0 0 rg\n")
    source_path = tmp_path / "custom-trailer.pdf"
    with pikepdf.open(path) as pdf:
        pdf.trailer.NVertProbe = pikepdf.String("keep")
        pdf.save(source_path)
    source = source_path.read_bytes()
    ref = _content_ref(source)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    revision = candidate[len(source) :]
    if entry == "unknown":
        mutated = revision.replace(b"/NVertProbe (keep)", b"/NVertProbe (evil)")
    elif entry == "id":
        mutated = re.sub(rb"(/ID \[ <)[0-9a-f]", rb"\g<1>0", revision, count=1)
        if mutated == revision:
            mutated = re.sub(rb"(/ID \[ <)[0-9a-f]", rb"\g<1>1", revision, count=1)
    else:
        mutated = re.sub(
            rb"/Size (\d+)",
            lambda match: b"/Size " + str(int(match.group(1)) + 1).encode(),
            revision,
            count=1,
        )
    assert mutated != revision

    with pytest.raises(VerificationError, match=message):
        verify_comment_candidate(source, source + mutated, ref)


def test_verifier_rejects_xref_stream_trailer_mutation(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    path = make_pdf(b"1 0 0 rg\n")
    source_path = tmp_path / "custom-xref-stream.pdf"
    with pikepdf.open(path) as pdf:
        pdf.trailer.NVertProbe = pikepdf.String("keep")
        pdf.save(
            source_path, min_version="1.5", object_stream_mode=pikepdf.ObjectStreamMode.generate
        )
    source = source_path.read_bytes()
    ref = _content_ref(source)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    revision = candidate[len(source) :]
    mutated = revision.replace(b"/NVertProbe (keep)", b"/NVertProbe (evil)")
    assert mutated != revision

    with pytest.raises(VerificationError, match="protected trailer"):
        verify_comment_candidate(source, source + mutated, ref)


def test_comment_revision_rejects_changed_source(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf().read_bytes()

    with pytest.raises(WriterError, match="source hash changed"):
        append_comment_revision(source, _content_ref(source), "0" * 64)


def test_comment_revision_rejects_non_content_stream(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf().read_bytes()

    with pytest.raises(WriterError, match="not a content stream"):
        append_comment_revision(source, ObjectRef(1, 0), hashlib.sha256(source).hexdigest())


def _pages_pdf(count: int) -> tuple[bytes, tuple[ObjectRef, ...]]:
    pdf = pikepdf.new()
    for _ in range(count):
        pdf.add_blank_page()
        pdf.pages[-1].Contents = pdf.make_stream(b"1 0 0 rg\n")
    output = BytesIO()
    pdf.save(output)
    with pikepdf.open(BytesIO(output.getvalue())) as reopened:
        refs = tuple(ObjectRef(*page.Contents.objgen) for page in reopened.pages)
    return output.getvalue(), refs


def _parser_openings(monkeypatch: pytest.MonkeyPatch, count: int) -> int:
    source, refs = _pages_pdf(count)
    revisions = tuple(
        ContentRevision(
            ref,
            hashlib.sha256(b"1 0 0 rg\n").hexdigest(),
            (_content_patch(b"1 0 0 rg\n", ref, b"1", b"0"),),
        )
        for ref in refs
    )
    openings = 0

    def counting_reader(stream: BinaryIO, *, strict: bool) -> PdfReader:
        nonlocal openings
        openings += 1
        return PdfReader(stream, strict=strict)

    with monkeypatch.context() as patch:
        patch.setattr(readers, "PdfReader", counting_reader)
        append_content_batch_revision(source, hashlib.sha256(source).hexdigest(), revisions)
    return openings


def test_batch_revision_parses_source_a_bounded_number_of_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _parser_openings(monkeypatch, 6) == _parser_openings(monkeypatch, 1)


@pytest.mark.parametrize("target", [b"garbage", b"9 0 obj"])
def test_source_layout_rejects_unusable_xref_pointer(target: bytes) -> None:
    source = b"%PDF-1.7\n" + target + b"\nstartxref\n9\n%%EOF\n"

    with pytest.raises(WriterError, match="xref stream exceeds trailer size") as caught:
        _validate_source_layout(source, 5, InspectionPolicy())
    assert caught.value.code == RejectionCode.MALFORMED_INPUT


def test_batch_revision_rejects_empty_plan(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf().read_bytes()

    with pytest.raises(WriterError, match="at least one stream") as caught:
        append_content_batch_revision(source, hashlib.sha256(source).hexdigest(), ())
    assert caught.value.code == RejectionCode.INVALID_PLAN


def test_comment_revision_checks_only_the_edited_page() -> None:
    source, refs = _pages_pdf(3)

    candidate = append_comment_revision(source, refs[1], hashlib.sha256(source).hexdigest())

    report = verify_comment_candidate(source, candidate, refs[1])
    assert report.changed_objects == (refs[1],)


def test_writer_skips_quartz_xref_stream_number(xref_stream_pdf: Callable[..., bytes]) -> None:
    # Quartz append mode gives its xref stream the number that /Size declares as next free.
    source = xref_stream_pdf(size=5, list_self=False)
    ref = ObjectRef(4, 0)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    verify_comment_candidate(source, candidate, ref)
    assert _revision_layout(candidate).xref_stream == ObjectRef(6, 0)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert int(pdf.trailer.Size) == 7


def test_writer_rejects_xref_stream_beyond_declared_size(
    xref_stream_pdf: Callable[..., bytes],
) -> None:
    source = xref_stream_pdf(xref_number=6, size=5, list_self=False)

    with pytest.raises(WriterError, match="xref stream exceeds trailer size"):
        append_comment_revision(source, ObjectRef(4, 0), hashlib.sha256(source).hexdigest())


def test_comment_revision_edits_stream_with_eol_counted_in_length() -> None:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(50, 50))
    stream = pikepdf.Stream(pdf, b"")
    stream.write(
        zlib.compress(b"1 0 0 rg 0 0 20 20 re f\n") + b"\r\n", filter=pikepdf.Name.FlateDecode
    )
    page.Contents = stream
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()
    ref = _content_ref(source)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    verify_comment_candidate(source, candidate, ref)


def test_raw_dictionary_entries_keep_exact_value_bytes() -> None:
    data = (
        b"7 0 obj % note\n<< /A [0.0 [1] (x]) <<>>] /B << /C <6162> >> /D 12 0 R /E /N#20x"
        b" /F .5 /G (a\\)b) % tail\n>> stream"
    )

    assert _raw_dictionary_entries(data, 0) == (
        (b"/A", b"[0.0 [1] (x]) <<>>]"),
        (b"/B", b"<< /C <6162> >>"),
        (b"/D", b"12 0 R"),
        (b"/E", b"/N#20x"),
        (b"/F", b".5"),
        (b"/G", b"(a\\)b)"),
    )


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"stream", "header"),
        (b"7 0 obj [1]", "dictionary is missing"),
        (b"7 0 obj << 1 2 >>", "not a name"),
        (b"7 0 obj << /A [1 2", "unterminated"),
        (b"7 0 obj << /A 1 %", "not a name"),
    ],
)
def test_raw_dictionary_entries_reject_malformed_dictionaries(data: bytes, message: str) -> None:
    with pytest.raises(WriterError, match=message):
        _raw_dictionary_entries(data, 0)


def test_writer_rejects_dictionaries_that_parsers_read_differently(
    make_pdf: Callable[..., Path],
) -> None:
    source = make_pdf(b"1 0 0 rg\n").read_bytes()
    ref = _content_ref(source)
    header = b"%d %d obj" % (ref.number, ref.generation)
    start = source.index(header) + len(header)
    opening = source.index(b"<<", start)
    duplicated = source[: opening + 2] + b" /Z 1 /Z 2" + source[opening + 2 :]

    with pytest.raises(WriterError) as error:
        append_comment_revision(duplicated, ref, hashlib.sha256(duplicated).hexdigest())

    assert error.value.code in {RejectionCode.PARSER_DISAGREEMENT, RejectionCode.MALFORMED_INPUT}


def test_object_revision_writes_a_planned_empty_payload(
    make_pdf: Callable[..., Path],
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        lookup = pdf.make_stream(b"\x00\xff")
        return pikepdf.Dictionary(Probe=pikepdf.Array([lookup]))

    source = make_pdf(b"0 0 10 10 re f\n", resources=resources).read_bytes()
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.Probe[0].objgen)
    revision = ObjectRevision(ref, (), hashlib.sha256(b"\x00\xff").hexdigest(), b"")

    candidate = append_content_batch_revision(
        source, hashlib.sha256(source).hexdigest(), (), object_revisions=(revision,)
    )

    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.get_object((ref.number, ref.generation)).read_bytes() == b""
