from collections.abc import Mapping, Sequence
from typing import Protocol

from nvert.services.pdf.errors import InspectionError, RejectionCode
from nvert.services.pdf.types import DocumentInventory, ObjectRef


class LexicalSpan(Protocol):
    """Expose the stream identity and position of a native lexical span."""

    @property
    def object_number(self) -> int:
        """Return the content stream object number."""
        ...

    @property
    def generation(self) -> int:
        """Return the content stream generation."""
        ...

    @property
    def offset(self) -> int:
        """Return the offset in decoded stream bytes."""
        ...

    @property
    def length(self) -> int:
        """Return the lexical span length."""
        ...

    @property
    def raw(self) -> bytes:
        """Return the original decoded bytes of the span."""
        ...


def validate_page_spans(
    inventory: DocumentInventory,
    page_index: int,
    input_sha256: str,
    spans: Sequence[LexicalSpan],
) -> None:
    """Check native span ownership against an independent page inventory."""
    if input_sha256 != inventory.input_sha256:
        raise InspectionError(
            RejectionCode.SOURCE_CHANGED, "native spans refer to another input snapshot"
        )
    if not 0 <= page_index < inventory.page_count:
        raise ValueError("page index is out of range")

    expected = inventory.page_contents[page_index].streams
    expected_index = 0
    current_ref: ObjectRef | None = None
    next_offset = 0
    for span in spans:
        ref = ObjectRef(span.object_number, span.generation)
        starts_stream = ref != current_ref or (span.offset == 0 and next_offset != 0)
        if starts_stream:
            while expected_index < len(expected) and expected[expected_index] != ref:
                expected_index += 1
            if expected_index == len(expected):
                raise InspectionError(
                    RejectionCode.PARSER_DISAGREEMENT,
                    "native content stream is absent or out of order",
                )
            expected_index += 1
            current_ref = ref
            next_offset = 0
        if span.length <= 0 or span.offset != next_offset:
            raise InspectionError(
                RejectionCode.PARSER_DISAGREEMENT, "native content span offsets differ"
            )
        next_offset += span.length


def validate_decoded_page_spans(
    inventory: DocumentInventory,
    page_index: int,
    input_sha256: str,
    spans: Sequence[LexicalSpan],
    decoded_streams: Sequence[bytes],
) -> None:
    """Match every native span to independently decoded page-content bytes."""
    validate_page_spans(inventory, page_index, input_sha256, spans)
    expected = inventory.page_contents[page_index].streams
    if len(decoded_streams) != len(expected):
        raise InspectionError(
            RejectionCode.PARSER_DISAGREEMENT, "decoded content stream count differs"
        )

    position = 0
    for ref, decoded in zip(expected, decoded_streams, strict=True):
        offset = 0
        while offset < len(decoded):
            if position == len(spans):
                raise InspectionError(
                    RejectionCode.PARSER_DISAGREEMENT, "native content stream is incomplete"
                )
            span = spans[position]
            if (
                (span.object_number, span.generation) != (ref.number, ref.generation)
                or span.offset != offset
                or span.length > len(decoded) - offset
                or span.raw != decoded[offset : offset + span.length]
            ):
                raise InspectionError(
                    RejectionCode.PARSER_DISAGREEMENT, "native content bytes differ"
                )
            offset += span.length
            position += 1
    if position != len(spans):
        raise InspectionError(RejectionCode.PARSER_DISAGREEMENT, "native content has extra spans")


def validate_span_bytes(spans: Sequence[LexicalSpan], decoded: Mapping[ObjectRef, bytes]) -> None:
    """Require native span bytes to match independently decoded stream bytes.

    A scan that stops early, at an unsupported inline image, covers only a prefix of its stream.
    """
    for span in spans:
        data = decoded.get(ObjectRef(span.object_number, span.generation))
        if data is None or data[span.offset : span.offset + span.length] != span.raw:
            raise InspectionError(
                RejectionCode.PARSER_DISAGREEMENT, "native span bytes differ from decoding"
            )
