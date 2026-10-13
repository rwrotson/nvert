import hashlib
from io import BytesIO

from pypdf import PdfReader, apply_configuration
from pypdf.errors import LimitReachedError, PdfReadError
from pypdf.generic import IndirectObject, StreamObject

from nvert.services.pdf_v2.inspect import InspectionError
from nvert.services.pdf_v2.types import DocumentInventory, ObjectRef


def _decode_ref(reader: PdfReader, ref: ObjectRef, remaining: int, work_limit: int) -> bytes:
    try:
        stream = IndirectObject(ref.number, ref.generation, reader).get_object()
        if not isinstance(stream, StreamObject):
            raise InspectionError("PARSER_DISAGREEMENT", "page content is not a stream")
        with apply_configuration(
            zlib_maximum_output_length=remaining + 1,
            stream_decoding_work_maximum_length=work_limit,
        ):
            decoded = stream.get_data()
    except LimitReachedError as error:
        raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder work limit") from error
    except PdfReadError as error:
        raise InspectionError("MALFORMED_INPUT", "cannot decode page content") from error
    if len(decoded) > remaining:
        raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder byte limit")
    return decoded


def decode_stream_bytes(
    source: bytes,
    ref: ObjectRef,
    *,
    max_input_bytes: int = 128 * 1024 * 1024,
    max_decoded_bytes: int = 4 * 1024 * 1024,
) -> bytes:
    """Decode one indirect stream within input and decoded-byte limits."""
    if min(max_input_bytes, max_decoded_bytes) <= 0:
        raise ValueError("decoder limits must be positive")
    if len(source) > max_input_bytes:
        raise InspectionError("RESOURCE_LIMIT", "input exceeds decoder byte limit")
    reader = PdfReader(BytesIO(source), strict=True)
    return _decode_ref(reader, ref, max_decoded_bytes, max_decoded_bytes * 4)


class IndependentContentDecoder:
    """Decode inventoried page streams with independent byte limits."""

    def __init__(
        self,
        source: bytes,
        inventory: DocumentInventory,
        *,
        max_input_bytes: int = 128 * 1024 * 1024,
        max_decoded_bytes: int = 4 * 1024 * 1024,
        max_streams: int = 64,
    ) -> None:
        if min(max_input_bytes, max_decoded_bytes, max_streams) <= 0:
            raise ValueError("decoder limits must be positive")
        if len(source) > max_input_bytes:
            raise InspectionError("RESOURCE_LIMIT", "input exceeds decoder byte limit")
        if hashlib.sha256(source).hexdigest() != inventory.input_sha256:
            raise InspectionError("SOURCE_CHANGED", "decoder input differs from inventory")
        self._reader = PdfReader(BytesIO(source), strict=True)
        self._inventory = inventory
        self._max_decoded_bytes = max_decoded_bytes
        self._max_streams = max_streams

    def decode_page(self, page_index: int) -> tuple[bytes, ...]:
        """Return ordered decoded streams within the aggregate page limit."""
        if not 0 <= page_index < self._inventory.page_count:
            raise ValueError("page index is out of range")
        refs = self._inventory.page_contents[page_index].streams
        if len(refs) > self._max_streams:
            raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder stream limit")
        remaining = self._max_decoded_bytes
        result = []
        for ref in refs:
            decoded = _decode_ref(self._reader, ref, remaining, self._max_decoded_bytes * 4)
            remaining -= len(decoded)
            result.append(decoded)
        return tuple(result)
