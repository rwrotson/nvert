from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pikepdf
import pytest

from nvert.services.pdf_v2 import IndependentContentDecoder, inspect_bytes
from nvert.services.pdf_v2.decode import decode_stream_bytes
from nvert.services.pdf_v2.inspect import InspectionError
from nvert.services.pdf_v2.types import ObjectRef, PageContents


def test_decoder_preserves_order_empty_streams_and_repeated_references(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b"0 0 m\n")
    array_pdf = tmp_path / "array.pdf"
    with pikepdf.open(source) as pdf:
        first = pdf.pages[0].Contents
        empty = pikepdf.Stream(pdf, b"")
        pdf.pages[0].Contents = pikepdf.Array([first, empty, first])
        pdf.save(array_pdf)
    snapshot = array_pdf.read_bytes()
    inventory = inspect_bytes(snapshot)

    decoded = IndependentContentDecoder(snapshot, inventory).decode_page(0)

    assert decoded == (b"0 0 m\n", b"", b"0 0 m\n")


def test_decoder_rejects_bad_limits_and_wrong_snapshot(make_pdf: Callable[..., Path]) -> None:
    snapshot = make_pdf(b"0 0 m\n").read_bytes()
    inventory = inspect_bytes(snapshot)

    with pytest.raises(ValueError, match="limits must be positive"):
        IndependentContentDecoder(snapshot, inventory, max_decoded_bytes=0)
    with pytest.raises(InspectionError, match="input exceeds decoder byte limit") as error:
        IndependentContentDecoder(snapshot, inventory, max_input_bytes=len(snapshot) - 1)
    assert error.value.code == "RESOURCE_LIMIT"
    with pytest.raises(InspectionError, match="decoder input differs") as error:
        IndependentContentDecoder(snapshot + b" ", inventory)
    assert error.value.code == "SOURCE_CHANGED"


def test_decoder_rejects_invalid_page_and_stream_count(make_pdf: Callable[..., Path]) -> None:
    snapshot = make_pdf(b"0 0 m\n").read_bytes()
    inventory = inspect_bytes(snapshot)
    decoder = IndependentContentDecoder(snapshot, inventory, max_streams=1)

    with pytest.raises(ValueError, match="page index"):
        decoder.decode_page(1)
    doubled = replace(
        inventory,
        page_contents=(
            PageContents(
                inventory.page_refs[0],
                "array",
                None,
                inventory.page_contents[0].streams * 2,
            ),
        ),
    )
    with pytest.raises(InspectionError, match="stream limit") as error:
        IndependentContentDecoder(snapshot, doubled, max_streams=1).decode_page(0)
    assert error.value.code == "RESOURCE_LIMIT"


def test_decoder_enforces_aggregate_limit_on_repeated_stream(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b"0 0 m\n")
    repeated = tmp_path / "repeated.pdf"
    with pikepdf.open(source) as pdf:
        stream = pdf.pages[0].Contents
        pdf.pages[0].Contents = pikepdf.Array([stream, stream])
        pdf.save(repeated)
    snapshot = repeated.read_bytes()
    inventory = inspect_bytes(snapshot)

    with pytest.raises(InspectionError, match="decoder byte limit") as error:
        IndependentContentDecoder(snapshot, inventory, max_decoded_bytes=11).decode_page(0)

    assert error.value.code == "RESOURCE_LIMIT"


def test_decoder_limits_flate_expansion(make_pdf: Callable[..., Path]) -> None:
    snapshot = make_pdf(b" " * 100_000).read_bytes()
    inventory = inspect_bytes(snapshot)

    with pytest.raises(InspectionError, match="decoder work limit") as error:
        IndependentContentDecoder(snapshot, inventory, max_decoded_bytes=1_024).decode_page(0)

    assert error.value.code == "RESOURCE_LIMIT"


def test_decoder_rejects_nonstream_inventory_reference(make_pdf: Callable[..., Path]) -> None:
    snapshot = make_pdf(b"0 0 m\n").read_bytes()
    inventory = inspect_bytes(snapshot)
    malformed = replace(
        inventory,
        page_contents=(
            PageContents(inventory.page_refs[0], "stream", None, (inventory.page_refs[0],)),
        ),
    )

    with pytest.raises(InspectionError, match="not a stream") as error:
        IndependentContentDecoder(snapshot, malformed).decode_page(0)

    assert error.value.code == "PARSER_DISAGREEMENT"


def test_single_stream_decoder_rejects_missing_object(make_pdf: Callable[..., Path]) -> None:
    snapshot = make_pdf(b"0 0 m\n").read_bytes()

    with pytest.raises(InspectionError, match="cannot decode page content") as error:
        decode_stream_bytes(snapshot, ObjectRef(999999, 0))

    assert error.value.code == "MALFORMED_INPUT"


def test_single_stream_decoder_enforces_input_and_flate_limits(
    make_pdf: Callable[..., Path],
) -> None:
    snapshot = make_pdf(b" " * 100_000).read_bytes()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    assert decode_stream_bytes(snapshot, ref, max_decoded_bytes=100_000) == b" " * 100_000
    with pytest.raises(InspectionError, match="decoder work limit") as error:
        decode_stream_bytes(snapshot, ref, max_decoded_bytes=1_024)
    assert error.value.code == "RESOURCE_LIMIT"
    with pytest.raises(InspectionError, match="input exceeds decoder byte limit"):
        decode_stream_bytes(snapshot, ref, max_input_bytes=len(snapshot) - 1)
    with pytest.raises(ValueError, match="limits must be positive"):
        decode_stream_bytes(snapshot, ref, max_decoded_bytes=0)
