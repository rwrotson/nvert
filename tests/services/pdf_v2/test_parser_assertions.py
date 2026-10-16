from collections.abc import Callable
from io import BytesIO

import pytest
from pyhanko.pdf_utils.reader import PdfFileReader

from nvert.services.pdf_v2.errors import (
    InspectionError,
    RejectionCode,
    is_parser_assertion,
    parser_errors_as,
)
from nvert.services.pdf_v2.inspect import inspect_bytes


def _reject(message: str) -> InspectionError:
    return InspectionError(RejectionCode.MALFORMED_INPUT, message)


def test_descending_xref_stream_index_is_rejected(
    xref_stream_pdf: Callable[..., bytes],
) -> None:
    # pyHanko checks that xref-stream subsections ascend with `assert`.
    source = xref_stream_pdf().replace(b"/Index [0 6]", b"/Index [3 3 0 3]")

    with pytest.raises(InspectionError) as error:
        inspect_bytes(source)
    assert error.value.code == RejectionCode.MALFORMED_INPUT
    assert isinstance(error.value.__cause__, AssertionError)


def test_pyhanko_assertion_becomes_the_given_rejection(
    xref_stream_pdf: Callable[..., bytes],
) -> None:
    source = xref_stream_pdf().replace(b"/Index [0 6]", b"/Index [3 3 0 3]")

    with pytest.raises(InspectionError, match="AssertionError"), parser_errors_as(_reject):
        PdfFileReader(BytesIO(source), strict=True)


def test_own_assertion_is_not_a_parser_rejection() -> None:
    with pytest.raises(AssertionError), parser_errors_as(_reject):
        raise AssertionError


def test_parser_assertion_requires_a_pyhanko_frame() -> None:
    with pytest.raises(AssertionError) as caught:
        raise AssertionError
    assert not is_parser_assertion(caught.value)
    assert not is_parser_assertion(ValueError())
    assert not is_parser_assertion(AssertionError())
