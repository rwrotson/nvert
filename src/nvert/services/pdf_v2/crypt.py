from typing import Literal

from pyhanko.pdf_utils.crypt import AuthStatus
from pyhanko.pdf_utils.reader import PdfFileReader

from nvert.services.pdf_v2.entries import resolved_get
from nvert.services.pdf_v2.errors import InspectionError, RejectionCode
from nvert.services.pdf_v2.types import EncryptionInventory

type _Method = Literal["AESV2", "AESV3"]

# (V, R, crypt filter method) combinations covered by writer and verifier tests.
_QUALIFIED_METHODS: dict[tuple[int, int, str], _Method] = {
    (4, 4, "/AESV2"): "AESV2",
    (5, 6, "/AESV3"): "AESV3",
}


def _unsupported(message: str) -> InspectionError:
    return InspectionError(RejectionCode.UNSUPPORTED_ENCRYPTION, message)


def _qualified_method(encrypt: dict[str, object]) -> _Method:
    if str(resolved_get(encrypt, "/Filter")) != "/Standard":
        raise _unsupported("only the standard security handler is qualified")
    filters = resolved_get(encrypt, "/CF")
    crypt_filter = resolved_get(filters, "/StdCF") if isinstance(filters, dict) else None
    method = resolved_get(crypt_filter, "/CFM") if isinstance(crypt_filter, dict) else None
    key = (
        int(str(resolved_get(encrypt, "/V"))),
        int(str(resolved_get(encrypt, "/R"))),
        str(method),
    )
    names = {str(encrypt.get(name, "/StdCF")) for name in ("/StmF", "/StrF", "/EFF")}
    if key not in _QUALIFIED_METHODS or names != {"/StdCF"}:
        raise _unsupported("unqualified encryption method")
    if str(resolved_get(encrypt, "/EncryptMetadata", "True")).lower() != "true":
        raise _unsupported("unencrypted metadata is not qualified")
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
