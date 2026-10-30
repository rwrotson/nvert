import hashlib
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import cast

import pikepdf
import pytest
from pypdf import PdfReader

from nvert.services.pdf import decode
from nvert.services.pdf.errors import RejectionCode, VerificationError
from nvert.services.pdf.inspect import inspect_bytes
from nvert.services.pdf.readers import strict_pypdf_reader
from nvert.services.pdf.types import (
    DIAGNOSTIC_COMMENT,
    ContentPatch,
    ContentRevision,
    InspectionPolicy,
    ObjectRef,
    SourceSpan,
)
from nvert.services.pdf.verify import (
    _appended_object_end,
    _check_appended_object_layout,
    _check_classic_trailer_tail,
    _check_existing_objects,
    _check_object_zero_xref,
    _check_untouched_object,
    _check_xref_objects,
    _DecoderSnapshot,
    _KnownObjects,
    _name_token,
    _revision_layout,
    _RevisionLayout,
    _same_value,
    _serialized_object,
    _xref_binding,
    verify_comment_candidate,
    verify_content_batch_candidate,
)
from nvert.services.pdf.writer import append_comment_revision, append_content_batch_revision

_OBJECTS = {
    1: b"<< /Type /Catalog /Pages 2 0 R /Lang (en) /Extra 4 0 R /Real 5 0 R /Flag 6 0 R "
    b"/Nothing 7 0 R /Data 8 0 R /P#20Zero#92 1 >>",
    2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] /Contents 9 0 R >>",
    4: b"[1 2 3]",
    5: b"0.10",
    6: b"true",
    7: b"null",
    8: b"<< /Kind /Original /K#ff 1 /Length 7 >>\nstream\npayload\nendstream",
    9: b"<< /Length 15 >>\nstream\n0 0 10 10 re f\nendstream",
}
_CONTENT = ObjectRef(9, 0)


def _classic(objects: Mapping[int, bytes], trailer_extra: bytes = b"") -> bytes:
    body = bytearray(b"%PDF-1.7\n")
    offsets = {}
    for number, value in sorted(objects.items()):
        offsets[number] = len(body)
        body += b"%d 0 obj\n%s\nendobj\n" % (number, value)
    size = max(objects) + 1
    xref = len(body)
    body += b"xref\n0 %d\n0000000000 65535 f \n" % size
    body += b"".join(
        b"%010d 00000 n \n" % offsets[number] if number in offsets else b"0000000000 00001 f \n"
        for number in range(1, size)
    )
    body += b"trailer\n<< /Root 1 0 R /Size %d %s>>\nstartxref\n%d\n%%%%EOF\n" % (
        size,
        trailer_extra,
        xref,
    )
    return bytes(body)


def _pdf(**changes: bytes) -> bytes:
    """Serialize the fixture, replacing object bodies keyed as ``o<number>``."""
    return _classic(
        {number: changes.get(f"o{number}", value) for number, value in _OBJECTS.items()}
    )


def _append_revision(
    source: bytes, objects: Mapping[int, bytes], trailer_extra: bytes = b""
) -> bytes:
    """Append a classic incremental update that replaces or adds the given objects."""
    body = bytearray(source)
    offsets = {}
    for number, value in sorted(objects.items()):
        offsets[number] = len(body)
        body += b"%d 0 obj\n%s\nendobj\n" % (number, value)
    previous = int(source.rsplit(b"startxref", 1)[1].split()[0])
    previous_size = int(re.findall(rb"/Size (\d+)", source)[-1])
    size = max(previous_size, *(number + 1 for number in objects))
    xref = len(body)
    body += b"xref\n0 1\n0000000000 65535 f \n"
    body += b"".join(b"%d 1\n%010d 00000 n \n" % item for item in sorted(offsets.items()))
    body += b"trailer\n<< /Root 1 0 R /Size %d /Prev %d %s>>\nstartxref\n%d\n%%%%EOF\n" % (
        size,
        previous,
        trailer_extra,
        xref,
    )
    return bytes(body)


@contextmanager
def _pair(**changes: bytes) -> Iterator[tuple[pikepdf.Pdf, pikepdf.Pdf]]:
    with pikepdf.open(BytesIO(_pdf())) as original, pikepdf.open(BytesIO(_pdf(**changes))) as new:
        yield original, new


@pytest.mark.parametrize(
    ("number", "replacement", "message"),
    [
        (1, _OBJECTS[1].replace(b"(en)", b"(zz)"), "object changed"),
        (1, _OBJECTS[1].replace(b"#92", b"#93"), "object changed"),
        (4, b"[1 20 3]", "object changed"),
        (5, b"0.1", "object changed"),
        (5, b"0.11", "object changed"),
        (6, b"false", "object changed"),
        (7, b"0", "object changed"),
        (7, b"<< >>", "object changed"),
        (8, _OBJECTS[8].replace(b"/Original", b"/Changed!"), "stream dictionary changed"),
        (8, _OBJECTS[8].replace(b"/K#ff", b"/K#fe"), "stream dictionary changed"),
        (8, _OBJECTS[8].replace(b"payload", b"PAYLOAD"), "stream bytes changed"),
        (8, b"<< /Kind /Original >>", "stream type changed"),
    ],
)
def test_qpdf_layer_rejects_changed_object(number: int, replacement: bytes, message: str) -> None:
    ref = ObjectRef(number, 0)
    with _pair(**{f"o{number}": replacement}) as (original, updated):
        before = original.get_object((number, 0))
        after = updated.get_object((number, 0))

        with pytest.raises(VerificationError, match=message) as caught:
            _check_untouched_object(before, after, ref, _known(original, updated))
    assert caught.value.check == "existing_objects"


@pytest.mark.parametrize("number", sorted(_OBJECTS))
def test_qpdf_layer_accepts_unchanged_object(number: int) -> None:
    with _pair() as (original, updated):
        _check_untouched_object(
            original.get_object((number, 0)),
            updated.get_object((number, 0)),
            ObjectRef(number, 0),
            _known(original, updated),
        )


def _known(original: pikepdf.Pdf, updated: pikepdf.Pdf) -> _KnownObjects:
    return _KnownObjects(frozenset(original.get_xref_table()), frozenset(updated.get_xref_table()))


def _probe_stream() -> bytes:
    content = b"0 0 10 10 re f\n" + DIAGNOSTIC_COMMENT
    return b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content)


def _manual_probe(
    source: bytes, extra: Mapping[int, bytes] | None = None, trailer_extra: bytes = b""
) -> bytes:
    """Write the comment probe as an independent classic update, plus optional extra objects."""
    return _append_revision(source, {9: _probe_stream(), **(extra or {})}, trailer_extra)


def _readers(source: bytes, candidate: bytes) -> tuple[PdfReader, PdfReader]:
    return strict_pypdf_reader(source), strict_pypdf_reader(candidate)


def _rejected_check(error: pytest.ExceptionInfo[VerificationError]) -> str:
    return error.value.check


def test_independently_written_probe_verifies() -> None:
    source = _pdf()

    report = verify_comment_candidate(source, _manual_probe(source), _CONTENT)

    assert report.changed_objects == (_CONTENT,)


def test_verifier_rejects_page_count_change() -> None:
    source = _pdf()
    pages = b"<< /Type /Pages /Kids [3 0 R 3 0 R] /Count 2 >>"

    with pytest.raises(VerificationError, match="page count changed") as caught:
        verify_comment_candidate(source, _manual_probe(source, {2: pages}), _CONTENT)
    assert _rejected_check(caught) == "document"


def test_verifier_rejects_invalid_trailer_id() -> None:
    source = _pdf()
    candidate = _manual_probe(source, trailer_extra=b"/ID [<00>] ")

    with pytest.raises(VerificationError, match="invalid trailer ID") as caught:
        verify_comment_candidate(source, candidate, _CONTENT)
    assert _rejected_check(caught) == "revision_bookkeeping"


def test_verifier_preserves_scalar_trailer_entries() -> None:
    source = _classic(_OBJECTS, trailer_extra=b"/Custom 5 ")
    candidate = _manual_probe(source, trailer_extra=b"/Custom 5 ")

    verify_comment_candidate(source, candidate, _CONTENT)
    with pytest.raises(VerificationError, match="protected trailer"):
        verify_comment_candidate(
            source, _manual_probe(source, trailer_extra=b"/Custom 6 "), _CONTENT
        )


@pytest.mark.parametrize(
    ("key", "token"),
    [
        ("/Plain", b"/Plain"),
        ("/A\u00e9", b"/A#c3#a9"),
        ("/K\udcff", b"/K#ff"),
        ("/P Zero\udc92", b"/P#20Zero#92"),
        ("/A#B", b"/A#23B"),
        ("/A/B", b"/A#2fB"),
    ],
)
def test_name_token_restores_name_bytes(key: str, token: bytes) -> None:
    assert _name_token(key) == token


def _content_stream(dictionary_extra: bytes, content: bytes) -> bytes:
    return b"<< %s/Length %d >>\nstream\n%s\nendstream" % (
        dictionary_extra,
        len(content),
        content,
    )


def test_non_utf8_names_verify_end_to_end() -> None:
    source = _pdf()
    candidate = append_comment_revision(source, _CONTENT, hashlib.sha256(source).hexdigest())

    report = verify_comment_candidate(source, candidate, _CONTENT)

    assert report.changed_objects == (_CONTENT,)


def test_verifier_accepts_unchanged_non_utf8_edited_dictionary() -> None:
    source = _pdf(o9=_content_stream(b"/X#e9 1 ", b"0 0 10 10 re f\n"))
    probe = _content_stream(b"/X#e9 1 ", b"0 0 10 10 re f\n" + DIAGNOSTIC_COMMENT)

    verify_comment_candidate(source, _append_revision(source, {9: probe}), _CONTENT)


@pytest.mark.parametrize("probe_extra", [b"", b"/X#e8 1 ", b"/X#e9 2 ", b"/X#c3#a9 1 "])
def test_verifier_rejects_changed_non_utf8_edited_dictionary(probe_extra: bytes) -> None:
    source = _pdf(o9=_content_stream(b"/X#e9 1 ", b"0 0 10 10 re f\n"))
    probe = _content_stream(probe_extra, b"0 0 10 10 re f\n" + DIAGNOSTIC_COMMENT)

    with pytest.raises(VerificationError, match="edited stream dictionary changed") as caught:
        verify_comment_candidate(source, _append_revision(source, {9: probe}), _CONTENT)
    assert _rejected_check(caught) == "edited_stream"


def test_writer_keeps_escaped_keys_and_real_spellings_of_edited_streams() -> None:
    # pyHanko would write /X#e9 back as UTF-8 /X#C3#A9 and the real 0.0 as 0.
    source = _pdf(o9=_content_stream(b"/X#e9 1 /BBox [0.0 -8.0 .5] ", b"0 0 10 10 re f\n"))
    candidate = append_comment_revision(source, _CONTENT, hashlib.sha256(source).hexdigest())

    verify_comment_candidate(source, candidate, _CONTENT)
    appended = candidate[len(source) :]
    assert b"/X#e9 1" in appended
    assert b"/BBox [0.0 -8.0 .5]" in appended


def test_verifier_rejects_plan_for_non_stream_target() -> None:
    source = _pdf()

    with pytest.raises(VerificationError) as caught:
        verify_comment_candidate(source, _manual_probe(source), ObjectRef(1, 0))
    assert _rejected_check(caught) == "plan"
    assert caught.value.code == RejectionCode.PARSER_DISAGREEMENT


def test_verifier_rejects_empty_revision_plan() -> None:
    source = _pdf()

    with pytest.raises(VerificationError, match="at least one stream") as caught:
        verify_content_batch_candidate(source, source, ())
    assert _rejected_check(caught) == "plan"


def test_verifier_rejects_page_output_above_caller_policy() -> None:
    second = b"0 0 5 5 re f\n"
    objects = {
        **_OBJECTS,
        3: _OBJECTS[3].replace(b"/Contents 9 0 R", b"/Contents [9 0 R 10 0 R]"),
        10: b"<< /Length %d >>\nstream\n%s\nendstream" % (len(second), second),
    }
    source = _classic(objects)
    candidate = _manual_probe(source)
    edited_size = len(b"0 0 10 10 re f\n" + DIAGNOSTIC_COMMENT)
    policy = InspectionPolicy(max_page_content_bytes=edited_size + len(second) - 1)

    verify_comment_candidate(source, candidate, _CONTENT)
    with pytest.raises(VerificationError) as caught:
        verify_comment_candidate(source, candidate, _CONTENT, policy=policy)
    assert _rejected_check(caught) == "content_limit"
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT


def test_verifier_rejects_qpdf_decode_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _pdf()

    def fail(_: pikepdf.Object) -> bytes:
        raise pikepdf.PdfError("damaged stream")

    monkeypatch.setattr(pikepdf.Object, "read_bytes", fail)
    with pytest.raises(VerificationError, match="cannot decode edited stream with qpdf") as caught:
        verify_comment_candidate(source, _manual_probe(source), _CONTENT)
    assert _rejected_check(caught) == "edited_stream"


class _MissingObjects:
    def get_xref_table(self) -> dict[tuple[int, int], object]:
        return {}

    def get_object(self, objgen: tuple[int, int]) -> pikepdf.Object:
        raise KeyError(objgen)


def test_qpdf_layer_rejects_missing_candidate_object() -> None:
    source = _pdf()
    snapshot = _DecoderSnapshot(strict_pypdf_reader(source), InspectionPolicy())
    with pikepdf.open(BytesIO(source)) as original:
        missing = cast("pikepdf.Pdf", _MissingObjects())

        with pytest.raises(VerificationError, match="disappeared") as caught:
            _check_existing_objects(original, missing, snapshot, {}, ({}, {}))
    assert _rejected_check(caught) == "existing_objects"


def test_xref_layer_independently_rejects_changed_object() -> None:
    source = _pdf()
    catalog = _OBJECTS[1].replace(b"(en)", b"(zz)")
    candidate = _manual_probe(source, {1: catalog})
    original, updated = _readers(source, candidate)

    with pytest.raises(VerificationError, match="object changed: ObjectRef") as caught:
        _check_xref_objects(original, updated, {_CONTENT}, len(source), _revision_layout(candidate))
    assert _rejected_check(caught) == "xref_objects"


def test_xref_layer_rejects_removed_object() -> None:
    source = _pdf()
    without_data = _classic({number: body for number, body in _OBJECTS.items() if number != 8})
    original, updated = _readers(source, without_data)

    with pytest.raises(VerificationError, match="disappeared: ObjectRef") as caught:
        _check_xref_objects(original, updated, set(), len(source), _revision_layout(without_data))
    assert _rejected_check(caught) == "xref_objects"


def test_xref_layer_rejects_new_object_claimed_as_xref_stream() -> None:
    source = _pdf()
    candidate = _manual_probe(source, {10: b"<< /Type /Other >>"})
    original, updated = _readers(source, candidate)
    claimed = _RevisionLayout(_revision_layout(candidate).startxref, ObjectRef(10, 0))

    with pytest.raises(VerificationError, match="unexpected new object") as caught:
        _check_xref_objects(original, updated, {_CONTENT}, len(source), claimed)
    assert _rejected_check(caught) == "xref_objects"


def test_xref_binding_rejects_missing_object() -> None:
    with pytest.raises(VerificationError, match="disappeared"):
        _xref_binding(strict_pypdf_reader(_pdf()), ObjectRef(99, 0))


def test_serialization_rejects_unresolved_object() -> None:
    with pytest.raises(VerificationError, match="unresolved"):
        _serialized_object(None)


@pytest.mark.parametrize(
    ("tail", "message"),
    [
        (b"startxref\n9\n%%EOF\n", "does not identify an xref stream"),
        (b"%%EOF\n", "last startxref is missing"),
    ],
)
def test_revision_layout_rejects_unusable_final_pointer(tail: bytes, message: str) -> None:
    with pytest.raises(VerificationError, match=message) as caught:
        _revision_layout(b"%PDF-1.7\nnot an object\n" + tail)
    assert _rejected_check(caught) == "revision_layout"


def test_object_zero_check_rejects_non_stream_xref_object() -> None:
    source = _pdf()
    claimed = _RevisionLayout(0, ObjectRef(1, 0))

    with pytest.raises(VerificationError, match="object-zero"):
        _check_object_zero_xref(source, claimed, strict_pypdf_reader(source))


def test_appended_object_parser_rejects_wrong_or_broken_object() -> None:
    source = _pdf()
    candidate = _manual_probe(source)
    reader = strict_pypdf_reader(candidate)
    offset = reader.xref[0][9]

    with pytest.raises(VerificationError, match="wrong object"):
        _appended_object_end(candidate, reader, ObjectRef(8, 0), offset)
    broken = candidate[:offset] + b"9 0 obj\n<< /Length"
    with pytest.raises(VerificationError, match="cannot parse appended object"):
        _appended_object_end(broken, reader, _CONTENT, offset)


def test_appended_layout_rejects_bytes_before_first_object() -> None:
    source = _pdf()
    candidate = _manual_probe(source)
    reader = strict_pypdf_reader(candidate)
    layout = _revision_layout(candidate)

    _check_appended_object_layout(len(source), candidate, layout, reader)
    with pytest.raises(VerificationError, match="unreferenced appended bytes"):
        _check_appended_object_layout(len(source) - len(b"%%EOF\n"), candidate, layout, reader)


def test_classic_trailer_check_rejects_unparsable_trailer() -> None:
    source = _pdf()
    candidate = _manual_probe(source)
    reader = strict_pypdf_reader(candidate)
    layout = _revision_layout(candidate)
    marker = candidate.rindex(b"trailer\n") + len(b"trailer\n")
    broken = candidate[:marker] + b"(unterminated"

    with pytest.raises(VerificationError, match="cannot parse classic trailer"):
        _check_classic_trailer_tail(broken, layout, reader)


def test_inherited_page_attributes_verify_with_xref_stream() -> None:
    pdf = pikepdf.new()
    for _ in range(2):
        pdf.add_blank_page(page_size=(50, 50))
    for page in pdf.pages:
        del page.obj["/MediaBox"]
        page.obj.Contents = pdf.make_stream(b"1 0 0 rg 0 0 20 20 re f\n")
    pdf.Root.Pages.MediaBox = pikepdf.Array([0, 0, 50, 50])
    stream = BytesIO()
    pdf.save(stream, object_stream_mode=pikepdf.ObjectStreamMode.generate)
    source = stream.getvalue()
    target = inspect_bytes(source).page_contents[0].streams[0]
    candidate = append_comment_revision(source, target, hashlib.sha256(source).hexdigest())

    # qpdf pushes the inherited box into each page as a temporary object whose number
    # follows the last object, which the candidate's new xref stream shifts by one.
    verify_comment_candidate(source, candidate, target)


def _temporary_box(pdf: pikepdf.Pdf, *, padding: int) -> pikepdf.Dictionary:
    for _ in range(padding):
        pdf.make_indirect(pikepdf.Dictionary())
    return pikepdf.Dictionary(MediaBox=pdf.make_indirect(pikepdf.Array([0, 0, 50, 50])))


def test_temporary_objects_compare_by_value() -> None:
    with pikepdf.new() as first, pikepdf.new() as second:
        before = _temporary_box(first, padding=0)
        after = _temporary_box(second, padding=1)
        assert before.MediaBox.objgen != after.MediaBox.objgen
        known = _KnownObjects(frozenset(), frozenset())

        assert _same_value(before, after, known)
        after.MediaBox[2] = 51
        assert not _same_value(before, after, known)


def test_temporary_object_differs_from_new_xref_reference() -> None:
    with pikepdf.new() as first, pikepdf.new() as second:
        before = _temporary_box(first, padding=0)
        after = _temporary_box(second, padding=0)
        # The candidate's box is a real xref object, as if a new revision had allocated it.
        known = _KnownObjects(frozenset(), frozenset({after.MediaBox.objgen}))

        assert not _same_value(before, after, known)


def _temporary_cycle(pdf: pikepdf.Pdf, payload: bytes) -> pikepdf.Dictionary:
    first = pdf.make_indirect(pikepdf.Dictionary())
    second = pdf.make_indirect(pikepdf.Dictionary(Back=first))
    first.Next = second
    first.Data = pdf.make_stream(payload)
    return pikepdf.Dictionary(Start=first)


def test_temporary_cycles_and_streams_compare_by_value() -> None:
    known = _KnownObjects(frozenset(), frozenset())
    with pikepdf.new() as first, pikepdf.new() as second, pikepdf.new() as third:
        before = _temporary_cycle(first, b"same")

        assert _same_value(before, _temporary_cycle(second, b"same"), known)
        assert not _same_value(before, _temporary_cycle(third, b"other"), known)


def test_verifier_rejects_source_with_unsafe_trailing_bytes(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"1 0 0 rg\n").read_bytes() + b"Access denied."
    ref = inspect_bytes(source).page_contents[0].streams[0]
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    with pytest.raises(VerificationError, match="unsafe bytes") as caught:
        verify_comment_candidate(
            source, candidate, ref, policy=InspectionPolicy(max_trailing_bytes=4)
        )
    assert _rejected_check(caught) == "revision_layout"


def _multi_stream_source(
    make_pdf: Callable[..., Path], count: int
) -> tuple[bytes, list[ObjectRef]]:
    path = make_pdf(b"1 0 0 rg\n")
    with pikepdf.open(path) as pdf:
        streams = [pdf.pages[0].Contents]
        streams += [pikepdf.Stream(pdf, b"1 0 0 rg\n") for _ in range(count - 1)]
        pdf.pages[0].Contents = pikepdf.Array(streams)
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    with pikepdf.open(BytesIO(source)) as pdf:
        refs = [ObjectRef(*item.objgen) for item in pdf.pages[0].Contents]
    return source, refs


@pytest.mark.parametrize("count", [1, 6])
def test_batch_verifier_opens_the_source_once_for_all_streams(
    make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    source, refs = _multi_stream_source(make_pdf, count)
    content = b"1 0 0 rg\n"
    revisions = tuple(
        ContentRevision(
            ref,
            hashlib.sha256(content).hexdigest(),
            (
                ContentPatch(
                    SourceSpan(ref, 0, 1, "test_operand", hashlib.sha256(b"1").hexdigest()), b"0"
                ),
            ),
        )
        for ref in refs
    )
    candidate = append_content_batch_revision(source, hashlib.sha256(source).hexdigest(), revisions)
    opened: list[int] = []

    def counting_open(data: bytes, password: str = "") -> PdfReader:
        opened.append(len(data))
        return strict_pypdf_reader(data, password)

    monkeypatch.setattr(decode, "strict_pypdf_reader", counting_open)
    report = verify_content_batch_candidate(source, candidate, revisions)

    assert report.changed_objects == tuple(sorted(refs, key=lambda ref: ref.number))
    # One reader decodes every planned source stream; one bounds the candidate's page output.
    assert opened == [len(source), len(candidate)]


def test_batch_verifier_rejects_an_oversized_source_as_a_plan_failure(
    make_pdf: Callable[..., Path],
) -> None:
    source, refs = _multi_stream_source(make_pdf, 1)
    revision = ContentRevision(refs[0], "0" * 64, ())
    policy = InspectionPolicy(max_input_bytes=len(source) - 1)

    with pytest.raises(VerificationError) as caught:
        verify_content_batch_candidate(source, source, (revision,), policy=policy)

    assert caught.value.check == "plan"
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT
