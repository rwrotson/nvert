import pytest

from nvert.services.pdf.crypt import _qualified_method
from nvert.services.pdf.errors import InspectionError, RejectionCode


def test_embedded_file_filter_must_match_stream_and_string_filters() -> None:
    encrypt: dict[str, object] = {
        "/Filter": "/Standard",
        "/V": 4,
        "/R": 4,
        "/StmF": "/StdCF",
        "/StrF": "/StdCF",
        "/EFF": "/StdCF",
        "/CF": {"/StdCF": {"/CFM": "/AESV2"}},
    }
    assert _qualified_method(encrypt) == "AESV2"
    encrypt["/EFF"] = "/Other"
    with pytest.raises(InspectionError, match="unqualified encryption method"):
        _qualified_method(encrypt)


def test_unlisted_version_and_revision_are_unqualified() -> None:
    with pytest.raises(InspectionError) as caught:
        _qualified_method({"/Filter": "/Standard", "/V": 3, "/R": 3})
    assert caught.value.code == RejectionCode.UNSUPPORTED_ENCRYPTION
