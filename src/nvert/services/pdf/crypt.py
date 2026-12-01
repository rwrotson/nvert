from collections.abc import Mapping
from typing import Final, Literal

from pyhanko.pdf_utils.crypt import AuthStatus
from pyhanko.pdf_utils.reader import PdfFileReader

from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import InspectionError, RejectionCode
from nvert.services.pdf.types import EncryptionInventory

type _Method = Literal["RC4", "AESV2", "AESV3"]

# (V, R, crypt filter method) combinations covered by writer and verifier tests. V1 and V2 have
# no crypt filters; their RC4 key length follows /Length.
_QUALIFIED_METHODS: Final[Mapping[tuple[int, int, str | None], _Method]] = {
    (1, 2, None): "RC4",
    (2, 3, None): "RC4",
    (4, 4, "/V2"): "RC4",
    (4, 4, "/AESV2"): "AESV2",
    (5, 6, "/AESV3"): "AESV3",
}
_CRYPT_FILTER_VERSION: Final[int] = 4


def _unsupported(message: str) -> InspectionError:
    return InspectionError(RejectionCode.UNSUPPORTED_ENCRYPTION, message)


def _crypt_filter_method(encrypt: dict[str, object], version: int) -> str | None:
    """Return the one crypt filter method that streams, strings, and files share, if any."""
    if version < _CRYPT_FILTER_VERSION:
        return None
    names = {str(encrypt.get(name, "/Identity")) for name in ("/StmF", "/StrF")}
    if "/EFF" in encrypt:
        names.add(str(encrypt["/EFF"]))
    filters = resolved_get(encrypt, "/CF")
    if len(names) != 1 or not isinstance(filters, dict):
        raise _unsupported("unqualified encryption method")
    crypt_filter = resolved_get(filters, names.pop())
    method = resolved_get(crypt_filter, "/CFM") if isinstance(crypt_filter, dict) else None
    return str(method)


def _qualified_method(encrypt: dict[str, object]) -> _Method:
    if str(resolved_get(encrypt, "/Filter")) != "/Standard":
        raise _unsupported("only the standard security handler is qualified")
    version = int(str(resolved_get(encrypt, "/V")))
    key = (version, int(str(resolved_get(encrypt, "/R"))), _crypt_filter_method(encrypt, version))
    if key not in _QUALIFIED_METHODS:
        raise _unsupported("unqualified encryption method")
    return _QUALIFIED_METHODS[key]


def authenticate(reader: PdfFileReader, password: str) -> EncryptionInventory | None:
    """Open a qualified encrypted document with the policy's user or owner password."""
    encrypt = reader.encrypt_dict
    if not encrypt:
        return None
    method = _qualified_method(encrypt)
    if reader.decrypt(password).status not in {AuthStatus.USER, AuthStatus.OWNER}:
        raise _unsupported("encrypted input requires credentials")
    return EncryptionInventory(method=method, revision=int(str(encrypt["/R"])))
