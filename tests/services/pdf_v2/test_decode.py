import zlib
from base64 import a85encode
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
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

    with pytest.raises(InspectionError, match=r"decoder .* limit") as error:
        IndependentContentDecoder(snapshot, inventory, max_decoded_bytes=11).decode_page(0)

    assert error.value.code == "RESOURCE_LIMIT"


def test_decoder_limits_flate_expansion(make_pdf: Callable[..., Path]) -> None:
    snapshot = make_pdf(b" " * 100_000).read_bytes()
    inventory = inspect_bytes(snapshot)

    with pytest.raises(InspectionError, match=r"decoder .* limit") as error:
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
    with pytest.raises(InspectionError, match=r"decoder .* limit") as error:
        decode_stream_bytes(snapshot, ref, max_decoded_bytes=1_024)
    assert error.value.code == "RESOURCE_LIMIT"
    with pytest.raises(InspectionError, match="input exceeds decoder byte limit"):
        decode_stream_bytes(snapshot, ref, max_input_bytes=len(snapshot) - 1)
    with pytest.raises(ValueError, match="limits must be positive"):
        decode_stream_bytes(snapshot, ref, max_decoded_bytes=0)


def test_decoder_rejects_corrupt_flate_that_pypdf_recovers(
    make_pdf: Callable[..., Path],
) -> None:
    snapshot = make_pdf(b"0 0 m\n").read_bytes()
    with pikepdf.open(BytesIO(snapshot)) as pdf:
        stream = pdf.pages[0].Contents
        ref = ObjectRef(*stream.objgen)
        raw = stream.read_raw_bytes()
    assert snapshot.count(raw) == 1
    corrupt = snapshot.replace(raw, b"\xff" + raw[1:], 1)

    with pytest.raises(InspectionError, match="invalid Flate") as error:
        decode_stream_bytes(corrupt, ref)

    assert error.value.code == "MALFORMED_INPUT"


def test_decoder_rejects_trailing_flate_data() -> None:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    content = b"0 0 m\n"
    stream = pikepdf.Stream(pdf, b"")
    stream.write(zlib.compress(content) + b"junk", filter=pikepdf.Name.FlateDecode)
    page.Contents = stream
    output = BytesIO()
    pdf.save(output)
    snapshot = output.getvalue()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    with pytest.raises(InspectionError, match="trailing Flate") as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == "MALFORMED_INPUT"


def test_decoder_rejects_incomplete_flate_data() -> None:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(zlib.compress(b"0 0 m\n")[:-1], filter=pikepdf.Name.FlateDecode)
    page.Contents = stream
    output = BytesIO()
    pdf.save(output)
    snapshot = output.getvalue()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    with pytest.raises(InspectionError, match="incomplete or trailing Flate") as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == "MALFORMED_INPUT"


def test_decoder_accepts_ascii85_flate_chain() -> None:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    content = b"0 0 m\n"
    stream = pikepdf.Stream(pdf, b"")
    encoded = a85encode(zlib.compress(content), adobe=True)[2:]
    stream.write(
        encoded,
        filter=pikepdf.Array([pikepdf.Name.ASCII85Decode, pikepdf.Name.FlateDecode]),
    )
    page.Contents = stream
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    snapshot = output.getvalue()

    assert (
        decode_stream_bytes(snapshot, inspect_bytes(snapshot).page_contents[0].streams[0])
        == content
    )


def test_decoder_rejects_invalid_ascii85_in_filter_chain() -> None:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(
        a85encode(zlib.compress(b"0 0 m\n"), adobe=True)[2:],
        filter=pikepdf.Array([pikepdf.Name.ASCII85Decode, pikepdf.Name.FlateDecode]),
    )
    page.Contents = stream
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    snapshot = output.getvalue()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]
    with pikepdf.open(BytesIO(snapshot)) as parsed:
        raw = parsed.pages[0].Contents.read_raw_bytes()
    assert snapshot.count(raw) == 1
    corrupt = snapshot.replace(raw, b"\xff" + raw[1:], 1)

    with pytest.raises(InspectionError, match="invalid ASCII85") as error:
        decode_stream_bytes(corrupt, ref)

    assert error.value.code == "MALFORMED_INPUT"


def test_decoder_limits_compressed_work(make_pdf: Callable[..., Path]) -> None:
    snapshot = make_pdf(b"0 0 m\n").read_bytes()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    with pytest.raises(InspectionError, match="decoder work limit") as error:
        decode_stream_bytes(snapshot, ref, max_decoded_bytes=1)

    assert error.value.code == "RESOURCE_LIMIT"


def test_decoder_rejects_invalid_flate_predictor() -> None:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(zlib.compress(b"0 0 m\n"), filter=pikepdf.Name.FlateDecode)
    stream["/DecodeParms"] = pikepdf.Dictionary(Predictor=99)
    page.Contents = stream
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    snapshot = output.getvalue()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    with pytest.raises(InspectionError, match="cannot decode page content") as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == "MALFORMED_INPUT"


def test_decoder_limits_unfiltered_content_bytes() -> None:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    page.Contents = pikepdf.Stream(pdf, b"0 0 m\n")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    snapshot = output.getvalue()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    with pytest.raises(InspectionError, match="decoder byte limit") as error:
        decode_stream_bytes(snapshot, ref, max_decoded_bytes=5)

    assert error.value.code == "RESOURCE_LIMIT"


def test_decoder_rejects_unqualified_content_filter() -> None:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(b"\x05" + b"0 0 m\n" + b"\x80", filter=pikepdf.Name.RunLengthDecode)
    page.Contents = stream
    output = BytesIO()
    pdf.save(output)
    snapshot = output.getvalue()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    with pytest.raises(InspectionError, match="not qualified") as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == "UNSUPPORTED_FILTER"
