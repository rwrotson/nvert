import hashlib
import zlib
from base64 import a85encode
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest
from pypdf._codecs._codecs import LzwCodec
from pypdf.errors import LimitReachedError
from pypdf.generic import StreamObject

from nvert.services.pdf_v2 import IndependentContentDecoder, decode, inspect_bytes
from nvert.services.pdf_v2.decode import decode_stream_bytes
from nvert.services.pdf_v2.errors import InspectionError
from nvert.services.pdf_v2.lzw import decode_lzw, encode_lzw, inline_lzw_length
from nvert.services.pdf_v2.types import InspectionPolicy, ObjectRef, PageContents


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

    with pytest.raises(ValueError, match="positive integer"):
        IndependentContentDecoder(
            snapshot, inventory, policy=InspectionPolicy(max_page_content_bytes=0)
        )
    with pytest.raises(InspectionError, match="input exceeds decoder byte limit") as error:
        IndependentContentDecoder(
            snapshot, inventory, policy=InspectionPolicy(max_input_bytes=len(snapshot) - 1)
        )
    assert error.value.code == "RESOURCE_LIMIT"
    with pytest.raises(InspectionError, match="decoder input differs") as error:
        IndependentContentDecoder(snapshot + b" ", inventory)
    assert error.value.code == "SOURCE_CHANGED"


def test_decoder_rejects_invalid_page_and_stream_count(make_pdf: Callable[..., Path]) -> None:
    snapshot = make_pdf(b"0 0 m\n").read_bytes()
    inventory = inspect_bytes(snapshot)
    decoder = IndependentContentDecoder(
        snapshot, inventory, policy=InspectionPolicy(max_page_streams=1)
    )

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
        IndependentContentDecoder(
            snapshot, doubled, policy=InspectionPolicy(max_page_streams=1)
        ).decode_page(0)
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
        IndependentContentDecoder(
            snapshot, inventory, policy=InspectionPolicy(max_page_content_bytes=11)
        ).decode_page(0)

    assert error.value.code == "RESOURCE_LIMIT"


def test_decoder_limits_flate_expansion(make_pdf: Callable[..., Path]) -> None:
    snapshot = make_pdf(b" " * 100_000).read_bytes()
    inventory = inspect_bytes(snapshot)

    with pytest.raises(InspectionError, match=r"decoder .* limit") as error:
        IndependentContentDecoder(
            snapshot, inventory, policy=InspectionPolicy(max_page_content_bytes=1_024)
        ).decode_page(0)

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

    assert (
        decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=100_000))
        == b" " * 100_000
    )
    with pytest.raises(InspectionError, match=r"decoder .* limit") as error:
        decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=1_024))
    assert error.value.code == "RESOURCE_LIMIT"
    with pytest.raises(InspectionError, match="input exceeds decoder byte limit"):
        decode_stream_bytes(
            snapshot, ref, policy=InspectionPolicy(max_input_bytes=len(snapshot) - 1)
        )
    with pytest.raises(ValueError, match="positive integer"):
        decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=0))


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


def _flate_page(raw: bytes) -> tuple[bytes, ObjectRef]:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(raw, filter=pikepdf.Name.FlateDecode)
    page.Contents = stream
    output = BytesIO()
    pdf.save(output)
    snapshot = output.getvalue()
    return snapshot, inspect_bytes(snapshot).page_contents[0].streams[0]


@pytest.mark.parametrize("tail", [b"junk", b"\n\n", b" ", b"\n\r", b"\n", b"\r", b"\r\n"])
def test_decoder_ignores_data_after_the_flate_stream(tail: bytes) -> None:
    # Acrobat Distiller counts the end-of-line before endstream in /Length.
    snapshot, ref = _flate_page(zlib.compress(b"0 0 m\n") + tail)

    assert decode_stream_bytes(snapshot, ref) == b"0 0 m\n"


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

    with pytest.raises(InspectionError, match="incomplete Flate") as error:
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
        decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=1))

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

    with pytest.raises(InspectionError, match="predictor is not qualified") as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == "UNSUPPORTED_FILTER"


def _predictor_pdf(encoded: bytes, parameters: pikepdf.Object) -> tuple[bytes, ObjectRef]:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(zlib.compress(encoded), filter=pikepdf.Name.FlateDecode)
    stream["/DecodeParms"] = parameters
    page.Contents = stream
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    snapshot = output.getvalue()
    return snapshot, inspect_bytes(snapshot).page_contents[0].streams[0]


@pytest.mark.parametrize(
    ("encoded", "expected"),
    [
        (b"\x00abcdef", b"abcdef"),
        (b"\x01a\x01\x01\x01\x01\x01", b"abcdef"),
        (b"\x00abcdef\x02\x00\x00\x00\x00\x00\x00", b"abcdefabcdef"),
        (b"\x03\x02\x01\x01\x01\x01\x01", b"\x02\x02\x02\x02\x02\x02"),
        (b"\x04\x02\x00\x00\x00\x00\x00", b"\x02\x02\x02\x02\x02\x02"),
    ],
)
def test_decoder_qualifies_png_predictors(encoded: bytes, expected: bytes) -> None:
    snapshot, ref = _predictor_pdf(encoded, pikepdf.Dictionary(Predictor=15, Columns=6))

    assert decode_stream_bytes(snapshot, ref) == expected
    assert (
        decode_stream_bytes(
            snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=len(expected))
        )
        == expected
    )


def test_decoder_qualifies_tiff_predictor() -> None:
    snapshot, ref = _predictor_pdf(
        b"a1\x01\x01\x01\x01", pikepdf.Dictionary(Predictor=2, Columns=3, Colors=2)
    )

    assert decode_stream_bytes(snapshot, ref) == b"a1b2c3"


def test_decoder_qualifies_identity_predictor() -> None:
    snapshot, ref = _predictor_pdf(b"0 0 m\n", pikepdf.Dictionary(Predictor=1))

    assert decode_stream_bytes(snapshot, ref) == b"0 0 m\n"


def test_decoder_rejects_predictor_output_over_limit() -> None:
    snapshot, ref = _predictor_pdf(
        b"\x00abcdef\x00abcdef", pikepdf.Dictionary(Predictor=15, Columns=6)
    )

    with pytest.raises(InspectionError, match="decoder byte limit") as error:
        decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=11))

    assert error.value.code == "RESOURCE_LIMIT"


@pytest.mark.parametrize(
    "parameters",
    [
        pikepdf.Dictionary(Predictor=15, Columns=0),
        pikepdf.Dictionary(Predictor=15, Columns=6, Colors=17),
        pikepdf.Dictionary(Predictor=15, Columns=6, Unsupported=1),
        pikepdf.Array([pikepdf.Dictionary(Predictor=15), None]),
        pikepdf.Array([pikepdf.String("invalid")]),
    ],
)
def test_decoder_rejects_unqualified_predictor_parameters(parameters: pikepdf.Object) -> None:
    snapshot, ref = _predictor_pdf(b"\x00abcdef", parameters)

    with pytest.raises(InspectionError) as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code in {"RESOURCE_LIMIT", "UNSUPPORTED_FILTER"}


def test_decoder_rejects_predictor_row_wider_than_limit() -> None:
    snapshot, ref = _predictor_pdf(b"\x00abcdef", pikepdf.Dictionary(Predictor=15, Columns=6))

    with pytest.raises(InspectionError, match="decoder byte limit") as error:
        decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=5))

    assert error.value.code == "RESOURCE_LIMIT"


@pytest.mark.parametrize(
    ("encoded", "parameters", "code"),
    [
        (b"\x00abc", pikepdf.Dictionary(Predictor=15, Columns=6), "MALFORMED_INPUT"),
        (b"\x05abcdef", pikepdf.Dictionary(Predictor=15, Columns=6), "MALFORMED_INPUT"),
        (b"abcdef", pikepdf.Dictionary(Predictor=2, Columns=4), "MALFORMED_INPUT"),
        (
            b"abcdef",
            pikepdf.Dictionary(Predictor=2, Columns=6, BitsPerComponent=4),
            "UNSUPPORTED_FILTER",
        ),
    ],
)
def test_decoder_rejects_unqualified_predictor_data(
    encoded: bytes, parameters: pikepdf.Dictionary, code: str
) -> None:
    snapshot, ref = _predictor_pdf(encoded, parameters)

    with pytest.raises(InspectionError) as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == code


def test_decoder_limits_unfiltered_content_bytes() -> None:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    page.Contents = pikepdf.Stream(pdf, b"0 0 m\n")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    snapshot = output.getvalue()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    with pytest.raises(InspectionError, match="decoder byte limit") as error:
        decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=5))

    assert error.value.code == "RESOURCE_LIMIT"


def test_decoder_rejects_unqualified_content_filter() -> None:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(b"unqualified", filter=pikepdf.Name.DCTDecode)
    page.Contents = stream
    output = BytesIO()
    pdf.save(output)
    snapshot = output.getvalue()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    with pytest.raises(InspectionError, match="not qualified") as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == "UNSUPPORTED_FILTER"


def _filtered_pdf(
    raw: bytes, filters: pikepdf.Name | pikepdf.Array, parameters: pikepdf.Object | None = None
) -> tuple[bytes, ObjectRef]:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(raw, filter=filters)
    if parameters is not None:
        stream["/DecodeParms"] = parameters
    page.Contents = stream
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    snapshot = output.getvalue()
    return snapshot, inspect_bytes(snapshot).page_contents[0].streams[0]


def _run_length_literal(data: bytes) -> bytes:
    return (
        b"".join(
            bytes((len(data[index : index + 128]) - 1,)) + data[index : index + 128]
            for index in range(0, len(data), 128)
        )
        + b"\x80"
    )


@pytest.mark.parametrize(
    ("raw", "filters"),
    [
        (b"30 20 30 20 6d 0a>", pikepdf.Name.ASCIIHexDecode),
        (a85encode(b"0 0 m\n", adobe=True)[2:], pikepdf.Name.ASCII85Decode),
        (_run_length_literal(b"0 0 m\n"), pikepdf.Name.RunLengthDecode),
        (
            zlib.compress(b"0 0 m\n").hex().encode() + b">",
            pikepdf.Array([pikepdf.Name.ASCIIHexDecode, pikepdf.Name.FlateDecode]),
        ),
        (
            _run_length_literal(zlib.compress(b"0 0 m\n")),
            pikepdf.Array([pikepdf.Name.RunLengthDecode, pikepdf.Name.FlateDecode]),
        ),
    ],
)
def test_decoder_qualifies_ascii_hex_and_run_length(
    raw: bytes, filters: pikepdf.Name | pikepdf.Array
) -> None:
    snapshot, ref = _filtered_pdf(raw, filters)

    assert decode_stream_bytes(snapshot, ref) == b"0 0 m\n"


@pytest.mark.parametrize(
    ("raw", "filters", "expected"),
    [
        (b"3>", pikepdf.Name.ASCIIHexDecode, b"0"),
        (b"4A>", pikepdf.Name.ASCIIHexDecode, b"J"),
        (b"\xff0\x80", pikepdf.Name.RunLengthDecode, b"00"),
    ],
)
def test_decoder_accepts_odd_hex_digit_and_repeated_run(
    raw: bytes, filters: pikepdf.Name, expected: bytes
) -> None:
    snapshot, ref = _filtered_pdf(raw, filters)

    assert decode_stream_bytes(snapshot, ref) == expected


@pytest.mark.parametrize(
    ("raw", "filters", "code"),
    [
        (b"30 20", pikepdf.Name.ASCIIHexDecode, "MALFORMED_INPUT"),
        (b"30x>", pikepdf.Name.ASCIIHexDecode, "MALFORMED_INPUT"),
        (b"30>junk", pikepdf.Name.ASCIIHexDecode, "MALFORMED_INPUT"),
        (b"123>", pikepdf.Name.ASCIIHexDecode, "RESOURCE_LIMIT"),
        (b"303030>", pikepdf.Name.ASCIIHexDecode, "RESOURCE_LIMIT"),
        (b"zz~>", pikepdf.Name.ASCII85Decode, "RESOURCE_LIMIT"),
        (b"!~>", pikepdf.Name.ASCII85Decode, "MALFORMED_INPUT"),
        (b"!z~>", pikepdf.Name.ASCII85Decode, "MALFORMED_INPUT"),
        (b"uuuuu~>", pikepdf.Name.ASCII85Decode, "MALFORMED_INPUT"),
        (b"!!!x~>", pikepdf.Name.ASCII85Decode, "MALFORMED_INPUT"),
        (b"z~>junk", pikepdf.Name.ASCII85Decode, "MALFORMED_INPUT"),
        (b"\x05abc", pikepdf.Name.RunLengthDecode, "MALFORMED_INPUT"),
        (b"\xff", pikepdf.Name.RunLengthDecode, "MALFORMED_INPUT"),
        (b"\x00a", pikepdf.Name.RunLengthDecode, "MALFORMED_INPUT"),
        (b"\x80junk", pikepdf.Name.RunLengthDecode, "MALFORMED_INPUT"),
        (b"\x01ab\x80", pikepdf.Name.RunLengthDecode, "RESOURCE_LIMIT"),
    ],
)
def test_decoder_rejects_malformed_ascii_hex_and_run_length(
    raw: bytes, filters: pikepdf.Name | pikepdf.Array, code: str
) -> None:
    snapshot, ref = _filtered_pdf(raw, filters)

    with pytest.raises(InspectionError) as error:
        decode_stream_bytes(
            snapshot,
            ref,
            policy=InspectionPolicy(
                max_page_content_bytes=(2 if raw == b"303030>" else 1)
                if code == "RESOURCE_LIMIT"
                else 100
            ),
        )

    assert error.value.code == code


@pytest.mark.parametrize("length", [0, 1, 2, 3, 4, 5, 31, 128])
def test_decoder_matches_ascii85_encoded_binary_content(length: int) -> None:
    content = bytes((index * 37) % 256 for index in range(length))
    raw = a85encode(content, adobe=True)[2:]
    snapshot, ref = _filtered_pdf(raw, pikepdf.Name.ASCII85Decode)

    assert decode_stream_bytes(snapshot, ref) == content


@pytest.mark.parametrize(
    ("filters", "parameters"),
    [
        (pikepdf.Name.ASCIIHexDecode, pikepdf.Dictionary(Unsupported=1)),
        (
            pikepdf.Array([pikepdf.Name.ASCIIHexDecode, pikepdf.Name.FlateDecode]),
            pikepdf.Array([pikepdf.Dictionary(Unsupported=1), None]),
        ),
    ],
)
def test_decoder_rejects_parameters_on_plain_filter(
    filters: pikepdf.Name | pikepdf.Array, parameters: pikepdf.Object
) -> None:
    snapshot, ref = _filtered_pdf(b"30>", filters, parameters)

    with pytest.raises(InspectionError, match="not qualified") as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == "UNSUPPORTED_FILTER"


def test_decoder_limits_run_length_expansion_before_flate() -> None:
    snapshot, ref = _filtered_pdf(
        b"\x81x\x80",
        pikepdf.Array([pikepdf.Name.RunLengthDecode, pikepdf.Name.FlateDecode]),
    )

    with pytest.raises(InspectionError, match="decoder work limit") as error:
        decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=16))

    assert error.value.code == "RESOURCE_LIMIT"


@pytest.mark.parametrize("length", [0, 6, 1_024, 4_096])
def test_decoder_qualifies_lzw_content(length: int) -> None:
    content = bytes((index * 37 + index // 13) % 256 for index in range(length))
    snapshot, ref = _filtered_pdf(LzwCodec().encode(content), pikepdf.Name.LZWDecode)

    assert (
        decode_stream_bytes(
            snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=max(length, 1))
        )
        == content
    )


@pytest.mark.parametrize("length", [0, 1, 255, 256, 500, 1_000, 5_000, 20_000])
def test_inline_lzw_encoder_roundtrips_across_widths_and_resets(length: int) -> None:
    samples = b"".join(
        hashlib.sha256(index.to_bytes(4, "big")).digest() for index in range((length + 31) // 32)
    )[:length]
    encoded = encode_lzw(samples, max_clear_codes=1_024)

    assert inline_lzw_length(encoded + b" EI", max_clear_codes=1_024) == len(encoded)
    assert decode_lzw(encoded, length, max_clear_codes=1_024) == samples
    assert LzwCodec().decode(encoded) == samples


def test_inline_lzw_encoder_enforces_clear_code_limit() -> None:
    samples = b"".join(hashlib.sha256(index.to_bytes(4, "big")).digest() for index in range(157))

    with pytest.raises(InspectionError, match="LZW clear-code limit exceeded"):
        encode_lzw(samples, max_clear_codes=1)


@pytest.mark.parametrize(
    "outer",
    [pikepdf.Name.ASCIIHexDecode, pikepdf.Name.ASCII85Decode, pikepdf.Name.RunLengthDecode],
)
def test_decoder_accepts_plain_lzw_chain(outer: pikepdf.Name) -> None:
    content = b"0 0 m\n"
    compressed = LzwCodec().encode(content)
    if outer == pikepdf.Name.ASCIIHexDecode:
        encoded = compressed.hex().encode("ascii") + b">"
    elif outer == pikepdf.Name.ASCII85Decode:
        encoded = a85encode(compressed, adobe=True)[2:]
    else:
        encoded = bytes((len(compressed) - 1,)) + compressed + b"\x80"
    snapshot, ref = _filtered_pdf(
        encoded,
        pikepdf.Array([outer, pikepdf.Name.LZWDecode]),
    )

    assert decode_stream_bytes(snapshot, ref) == content


def _pack_nine_bit_codes(*codes: int) -> bytes:
    bits = "".join(f"{code:09b}" for code in codes)
    return int(bits.ljust((len(bits) + 7) // 8 * 8, "0"), 2).to_bytes((len(bits) + 7) // 8, "big")


@pytest.mark.parametrize("tail", [b"", b"\n", b"\r\n", b"\r"])
def test_lzw_streams_may_end_with_padding_bits_and_an_end_of_line(tail: bytes) -> None:
    encoded = bytearray(_pack_nine_bit_codes(256, 65, 257))
    encoded[-1] |= 0x1F  # The five padding bits after the end code are not zero.

    assert decode_lzw(bytes(encoded) + tail, 1, max_clear_codes=1_024) == b"A"


def test_lzw_decoder_handles_reset_and_next_code_phrase() -> None:
    assert (
        decode_lzw(_pack_nine_bit_codes(256, 65, 258, 256, 66, 257), 4, max_clear_codes=1_024)
        == b"AAAB"
    )


def test_decoder_rejects_excessive_lzw_resets_before_secondary_decode() -> None:
    raw = _pack_nine_bit_codes(*([256] * 1025), 257)
    snapshot, ref = _filtered_pdf(raw, pikepdf.Name.LZWDecode)

    with pytest.raises(InspectionError, match="clear-code limit") as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == "RESOURCE_LIMIT"


def test_lzw_decoder_accepts_clear_code_limit() -> None:
    assert decode_lzw(_pack_nine_bit_codes(*([256] * 1024), 257), 1, max_clear_codes=1_024) == b""


def test_policy_sets_lzw_clear_code_limit() -> None:
    raw = _pack_nine_bit_codes(256, 256, 256, 257)
    snapshot, ref = _filtered_pdf(raw, pikepdf.Name.LZWDecode)

    assert decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_lzw_clear_codes=3)) == b""
    with pytest.raises(InspectionError, match="clear-code limit") as error:
        decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_lzw_clear_codes=2))
    assert error.value.code == "RESOURCE_LIMIT"


@pytest.mark.parametrize("factor", [1, 4])
def test_policy_sets_decoder_work_limit(factor: int) -> None:
    content = b" " * 64
    snapshot, ref = _filtered_pdf(content.hex().encode() + b">", pikepdf.Name.ASCIIHexDecode)
    policy = InspectionPolicy(max_page_content_bytes=len(content), decode_work_factor=factor)

    if factor == 1:
        with pytest.raises(InspectionError, match="work limit") as error:
            decode_stream_bytes(snapshot, ref, policy=policy)
        assert error.value.code == "RESOURCE_LIMIT"
    else:
        assert decode_stream_bytes(snapshot, ref, policy=policy) == content


def test_lzw_reset_invalidates_dynamic_codes() -> None:
    with pytest.raises(InspectionError, match="invalid LZW") as error:
        decode_lzw(_pack_nine_bit_codes(256, 65, 66, 256, 258, 257), 10, max_clear_codes=1_024)

    assert error.value.code == "MALFORMED_INPUT"


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (_pack_nine_bit_codes(256, 65, 257)[:-1], "MALFORMED_INPUT"),
        (_pack_nine_bit_codes(256, *([65] * 7)), "MALFORMED_INPUT"),
        (_pack_nine_bit_codes(256, 65, 257)[:-1] + b"\x01", "MALFORMED_INPUT"),
        (_pack_nine_bit_codes(256, 65, 257), "RESOURCE_LIMIT"),
    ],
)
def test_lzw_decoder_enforces_termination_and_output_limit(raw: bytes, code: str) -> None:
    with pytest.raises(InspectionError) as error:
        decode_lzw(raw, 0 if code == "RESOURCE_LIMIT" else 10, max_clear_codes=1_024)

    assert error.value.code == code


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (_pack_nine_bit_codes(65, 257), "clear code"),
        (_pack_nine_bit_codes(256, 300, 257), "invalid LZW"),
        (_pack_nine_bit_codes(256, 65), "incomplete LZW"),
        (_pack_nine_bit_codes(256, 65, 257) + b"junk", "trailing LZW"),
    ],
)
def test_decoder_rejects_malformed_lzw(raw: bytes, message: str) -> None:
    snapshot, ref = _filtered_pdf(raw, pikepdf.Name.LZWDecode)

    with pytest.raises(InspectionError, match=message) as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == "MALFORMED_INPUT"


def test_decoder_rejects_unqualified_lzw_parameters() -> None:
    snapshot, ref = _filtered_pdf(
        LzwCodec().encode(b"0 0 m\n"),
        pikepdf.Name.LZWDecode,
        pikepdf.Dictionary(EarlyChange=0),
    )

    with pytest.raises(InspectionError) as error:
        decode_stream_bytes(snapshot, ref)

    assert error.value.code == "UNSUPPORTED_FILTER"


@pytest.mark.parametrize(
    ("raw", "limit"),
    [(b"z~>", 3), (a85encode(b"abcdef") + b"~>", 5)],
)
def test_ascii85_decoder_enforces_page_limit(raw: bytes, limit: int) -> None:
    snapshot, ref = _filtered_pdf(raw, pikepdf.Name.ASCII85Decode)

    with pytest.raises(InspectionError, match="work limit") as error:
        decode_stream_bytes(snapshot, ref, policy=InspectionPolicy(max_page_content_bytes=limit))
    assert error.value.code == "RESOURCE_LIMIT"


@pytest.mark.parametrize(
    ("filters", "parameters", "message"),
    [
        (
            pikepdf.Array([pikepdf.Name.ASCIIHexDecode, pikepdf.Name.FlateDecode]),
            pikepdf.Dictionary(),
            "parameters do not match",
        ),
        (
            pikepdf.Array([pikepdf.Name.ASCIIHexDecode] * 3),
            None,
            "filter chain is not qualified",
        ),
        (pikepdf.Name.LZWDecode, pikepdf.Dictionary(Foo=1), "LZW parameters"),
        (pikepdf.Name.LZWDecode, pikepdf.Dictionary(EarlyChange=2), "LZW parameters"),
    ],
)
def test_decoder_rejects_unqualified_filter_parameters(
    filters: pikepdf.Name | pikepdf.Array, parameters: pikepdf.Object | None, message: str
) -> None:
    snapshot, ref = _filtered_pdf(b"00>", filters, parameters)

    with pytest.raises(InspectionError, match=message) as error:
        decode_stream_bytes(snapshot, ref)
    assert error.value.code == "UNSUPPORTED_FILTER"


def test_decoder_resolves_indirect_filter_parameters() -> None:
    content = b"q Q\n"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, zlib.compress(content))
    stream["/Filter"] = pikepdf.Name.FlateDecode
    stream["/DecodeParms"] = pdf.make_indirect(
        pikepdf.Dictionary(Predictor=pdf.make_indirect(pikepdf.Object.parse(b"1")))
    )
    page.Contents = stream
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    snapshot = output.getvalue()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    assert decode_stream_bytes(snapshot, ref) == content


def test_decoder_rejects_parameters_without_filter(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"q Q\n")
    unfiltered = source.with_name("unfiltered.pdf")
    with pikepdf.open(source) as pdf:
        contents = pdf.pages[0].Contents
        contents.write(b"q Q\n")
        contents["/DecodeParms"] = pikepdf.Dictionary(Predictor=1)
        pdf.save(unfiltered, compress_streams=False)
    snapshot = unfiltered.read_bytes()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    with pytest.raises(InspectionError, match="require a content filter") as error:
        decode_stream_bytes(snapshot, ref)
    assert error.value.code == "UNSUPPORTED_FILTER"


def test_decoder_rejects_unreadable_snapshot() -> None:
    with pytest.raises(InspectionError, match="cannot open PDF") as error:
        decode_stream_bytes(b"%PDF-1.7\nnot a document\n", ObjectRef(1, 0))
    assert error.value.code == "MALFORMED_INPUT"


@pytest.mark.parametrize("stage", ["open", "decode"])
def test_decoder_reports_pypdf_limits(
    make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    snapshot = make_pdf(b"q Q\n").read_bytes()
    ref = inspect_bytes(snapshot).page_contents[0].streams[0]

    def limited(*_args: object, **_kwargs: object) -> object:
        raise LimitReachedError("limit")

    if stage == "open":
        monkeypatch.setattr(decode, "strict_pypdf_reader", limited)
    else:
        monkeypatch.setattr(StreamObject, "get_data", limited)

    with pytest.raises(InspectionError) as error:
        decode_stream_bytes(snapshot, ref)
    assert error.value.code == "RESOURCE_LIMIT"


def test_decoder_rejects_disagreeing_decoders(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot, ref = _filtered_pdf(b"3031>", pikepdf.Name.ASCIIHexDecode)
    monkeypatch.setattr(StreamObject, "get_data", lambda _: b"02")

    with pytest.raises(InspectionError, match="decoders disagree") as error:
        decode_stream_bytes(snapshot, ref)
    assert error.value.code == "PARSER_DISAGREEMENT"


def test_ascii85_decoder_expands_zero_runs_and_skips_whitespace() -> None:
    snapshot, ref = _filtered_pdf(b"z\n z~>", pikepdf.Name.ASCII85Decode)

    assert decode_stream_bytes(snapshot, ref) == b"\x00" * 8
