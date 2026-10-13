from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from nvert.services.pdf_v2 import (
    inspect_bytes,
    validate_decoded_page_spans,
    validate_page_spans,
)
from nvert.services.pdf_v2.inspect import InspectionError
from nvert.services.pdf_v2.types import ObjectRef, PageContents


@dataclass
class Span:
    object_number: int
    generation: int
    offset: int
    length: int
    raw: bytes = b""


def test_page_spans_match_inventory_and_repeated_streams(make_pdf: Callable[..., Path]) -> None:
    inventory = inspect_bytes(make_pdf(b"0 0 m S\n").read_bytes())
    stream = inventory.page_contents[0].streams[0]
    repeated = replace(
        inventory,
        page_contents=(PageContents(inventory.page_refs[0], "array", None, (stream, stream)),),
    )

    validate_page_spans(
        repeated,
        0,
        repeated.input_sha256,
        [
            Span(stream.number, stream.generation, 0, 3),
            Span(stream.number, stream.generation, 0, 3),
        ],
    )


def test_page_spans_allow_empty_stream_between_observed_streams(
    make_pdf: Callable[..., Path],
) -> None:
    inventory = inspect_bytes(make_pdf(b"0 0 m S\n").read_bytes())
    first = inventory.page_contents[0].streams[0]
    second = ObjectRef(first.number + 1, 0)
    with_empty_middle = replace(
        inventory,
        page_contents=(
            PageContents(inventory.page_refs[0], "array", None, (first, ObjectRef(99, 0), second)),
        ),
    )

    validate_page_spans(
        with_empty_middle,
        0,
        inventory.input_sha256,
        [Span(first.number, 0, 0, 2), Span(second.number, 0, 0, 2)],
    )


@pytest.mark.parametrize(
    ("spans", "message"),
    [
        ([Span(99, 0, 0, 1)], "absent or out of order"),
        ([Span(4, 0, 1, 1)], "offsets differ"),
        ([Span(4, 0, 0, 0)], "offsets differ"),
        ([Span(4, 0, 0, 1), Span(4, 0, 2, 1)], "offsets differ"),
        ([Span(4, 0, 0, 1), Span(4, 0, 0, 1)], "absent or out of order"),
    ],
)
def test_page_spans_reject_mismatched_native_results(
    make_pdf: Callable[..., Path], spans: list[Span], message: str
) -> None:
    inventory = inspect_bytes(make_pdf(b"0 0 m S\n").read_bytes())

    with pytest.raises(InspectionError, match=message) as error:
        validate_page_spans(inventory, 0, inventory.input_sha256, spans)

    assert error.value.code == "PARSER_DISAGREEMENT"


def test_page_spans_reject_other_snapshot_and_page(make_pdf: Callable[..., Path]) -> None:
    inventory = inspect_bytes(make_pdf(b"0 0 m S\n").read_bytes())

    with pytest.raises(InspectionError, match="another input snapshot") as error:
        validate_page_spans(inventory, 0, "0" * 64, ())
    assert error.value.code == "SOURCE_CHANGED"
    with pytest.raises(ValueError, match="page index"):
        validate_page_spans(inventory, 1, inventory.input_sha256, ())


def test_decoded_spans_cover_repeated_streams_and_empty_gap(
    make_pdf: Callable[..., Path],
) -> None:
    inventory = inspect_bytes(make_pdf(b"0 0 m S\n").read_bytes())
    ref = inventory.page_contents[0].streams[0]
    contents = replace(
        inventory,
        page_contents=(
            PageContents(inventory.page_refs[0], "array", None, (ref, ObjectRef(99, 0), ref)),
        ),
    )
    spans = [
        Span(ref.number, 0, 0, 3, b"abc"),
        Span(ref.number, 0, 3, 1, b"d"),
        Span(ref.number, 0, 0, 4, b"abcd"),
    ]

    validate_decoded_page_spans(contents, 0, contents.input_sha256, spans, (b"abcd", b"", b"abcd"))


def test_decoded_spans_reject_omitted_middle_stream(make_pdf: Callable[..., Path]) -> None:
    inventory = inspect_bytes(make_pdf(b"0 0 m S\n").read_bytes())
    first = inventory.page_contents[0].streams[0]
    middle = ObjectRef(first.number + 1, 0)
    last = ObjectRef(first.number + 2, 0)
    contents = replace(
        inventory,
        page_contents=(PageContents(inventory.page_refs[0], "array", None, (first, middle, last)),),
    )
    spans = [Span(first.number, 0, 0, 1, b"a"), Span(last.number, 0, 0, 1, b"c")]

    with pytest.raises(InspectionError, match="bytes differ") as error:
        validate_decoded_page_spans(contents, 0, contents.input_sha256, spans, (b"a", b"b", b"c"))

    assert error.value.code == "PARSER_DISAGREEMENT"


@pytest.mark.parametrize(
    ("spans", "decoded", "message"),
    [
        ([], (b"abc",), "incomplete"),
        ([Span(4, 0, 0, 2, b"ab")], (b"abc",), "incomplete"),
        ([Span(4, 0, 0, 3, b"abd")], (b"abc",), "bytes differ"),
        ([Span(4, 0, 0, 4, b"abcd")], (b"abc",), "bytes differ"),
        ([Span(4, 0, 0, 3, b"abc")], (b"",), "extra spans"),
        ([], (), "stream count differs"),
    ],
)
def test_decoded_spans_reject_missing_or_altered_bytes(
    make_pdf: Callable[..., Path],
    spans: list[Span],
    decoded: tuple[bytes, ...],
    message: str,
) -> None:
    inventory = inspect_bytes(make_pdf(b"0 0 m S\n").read_bytes())

    with pytest.raises(InspectionError, match=message) as error:
        validate_decoded_page_spans(inventory, 0, inventory.input_sha256, spans, decoded)

    assert error.value.code == "PARSER_DISAGREEMENT"
