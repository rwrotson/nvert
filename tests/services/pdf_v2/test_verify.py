from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.types import ObjectRef
from nvert.services.pdf_v2.verify import _check_untouched_object

_OBJECTS = {
    1: b"<< /Type /Catalog /Pages 2 0 R /Lang (en) /Extra 4 0 R /Real 5 0 R /Flag 6 0 R "
    b"/Nothing 7 0 R /Data 8 0 R >>",
    2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] >>",
    4: b"[1 2 3]",
    5: b"0.10",
    6: b"true",
    7: b"null",
    8: b"<< /Kind /Original /Length 7 >>\nstream\npayload\nendstream",
}


def _pdf(**changes: bytes) -> bytes:
    """Serialize the fixture, replacing object bodies keyed as ``o<number>``."""
    body = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, value in _OBJECTS.items():
        offsets.append(len(body))
        body += b"%d 0 obj\n%s\nendobj\n" % (number, changes.get(f"o{number}", value))
    xref = len(body)
    body += b"xref\n0 %d\n0000000000 65535 f \n" % (len(_OBJECTS) + 1)
    body += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    body += b"trailer\n<< /Root 1 0 R /Size %d >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(_OBJECTS) + 1,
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
        (4, b"[1 20 3]", "object changed"),
        (5, b"0.1", "object changed"),
        (5, b"0.11", "object changed"),
        (6, b"false", "object changed"),
        (7, b"0", "object changed"),
        (7, b"<< >>", "object changed"),
        (8, _OBJECTS[8].replace(b"/Original", b"/Changed!"), "stream dictionary changed"),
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
            _check_untouched_object(before, after, ref)
    assert caught.value.check == "existing_objects"


@pytest.mark.parametrize("number", sorted(_OBJECTS))
def test_qpdf_layer_accepts_unchanged_object(number: int) -> None:
    with _pair() as (original, updated):
        _check_untouched_object(
            original.get_object((number, 0)), updated.get_object((number, 0)), ObjectRef(number, 0)
        )
