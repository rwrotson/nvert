import hashlib
import random
from collections.abc import Callable
from io import BytesIO

import pikepdf
import pytest
from pypdf.errors import LimitReachedError

from nvert.services.pdf_v2 import inspect as inspect_module
from nvert.services.pdf_v2 import verify as verify_module
from nvert.services.pdf_v2.errors import (
    InspectionError,
    PdfV2Error,
    RejectionCode,
    VerificationError,
)
from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert.services.pdf_v2.readers import strict_pypdf_reader
from nvert.services.pdf_v2.types import ObjectRef
from nvert.services.pdf_v2.verify import verify_comment_candidate
from nvert.services.pdf_v2.writer import append_comment_revision

_MUTATIONS = 400


def _source() -> tuple[bytes, ObjectRef]:
    pdf = pikepdf.new()
    pdf.add_blank_page()
    pdf.pages[0].Contents = pdf.make_stream(b"0 0 10 10 re f\n")
    output = BytesIO()
    pdf.save(output, compress_streams=False, object_stream_mode=pikepdf.ObjectStreamMode.disable)
    with pikepdf.open(BytesIO(output.getvalue())) as reopened:
        ref = ObjectRef(*reopened.pages[0].Contents.objgen)
    return output.getvalue(), ref


def _mutants(data: bytes, seed: int, start: int = 0) -> list[bytes]:
    rng = random.Random(seed)  # noqa: S311 - reproducible test mutations, not cryptography
    result = []
    for _ in range(_MUTATIONS):
        mutant = bytearray(data)
        for _ in range(rng.randint(1, 4)):
            mutant[rng.randrange(start, len(mutant))] = rng.randrange(256)
        result.append(bytes(mutant))
    return result


def _rejections(call: Callable[[bytes], object], mutants: list[bytes]) -> int:
    rejected = 0
    for mutant in mutants:
        try:
            call(mutant)
        except PdfV2Error:
            rejected += 1
    return rejected


def _comment_revision(source: bytes, ref: ObjectRef) -> bytes:
    return append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())


def _replace_last_trailer(data: bytes, replacement: bytes) -> bytes:
    start = data.rindex(b"trailer")
    return data[:start] + replacement + data[data.rindex(b"startxref") :]


def test_mutated_inputs_reject_with_codes() -> None:
    source, ref = _source()
    mutants = _mutants(source, seed=0)

    assert _rejections(inspect_bytes, mutants) > 0
    assert _rejections(lambda mutant: _comment_revision(mutant, ref), mutants) > 0


def test_mutated_revisions_reject_with_codes() -> None:
    source, ref = _source()
    candidate = _comment_revision(source, ref)
    mutants = _mutants(candidate, seed=1, start=len(source))

    rejected = _rejections(lambda mutant: verify_comment_candidate(source, mutant, ref), mutants)
    assert rejected > 0


def test_reader_reports_non_dictionary_trailer_as_parser_error() -> None:
    source, _ = _source()

    with pytest.raises(ValueError, match="malformed trailer"):
        strict_pypdf_reader(_replace_last_trailer(source, b"trailer\n5\n"))


def test_verifier_rejects_non_dictionary_candidate_trailer() -> None:
    source, ref = _source()
    candidate = _replace_last_trailer(_comment_revision(source, ref), b"trailer\n5\n")

    with pytest.raises(VerificationError) as caught:
        verify_comment_candidate(source, candidate, ref)
    assert caught.value.code == RejectionCode.PRESERVATION_CHECK_FAILED


def test_verifier_rejects_qpdf_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    source, ref = _source()
    candidate = _comment_revision(source, ref)

    def fail(_: object, **__: object) -> bytes:
        raise RuntimeError("std::bad_cast")

    monkeypatch.setattr(verify_module, "_protected_stream_dictionary", fail)

    with pytest.raises(VerificationError, match="bad_cast") as caught:
        verify_comment_candidate(source, candidate, ref)
    assert caught.value.check == "document"


def test_inspection_reports_parser_limit_as_resource_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, _ = _source()

    def limited(*_: object) -> object:
        raise LimitReachedError("object limit")

    monkeypatch.setattr(inspect_module, "strict_pypdf_reader", limited)

    with pytest.raises(InspectionError) as caught:
        inspect_bytes(source)
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT
