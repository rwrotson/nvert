import contextlib
from io import BytesIO

import pikepdf
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from pypdf.errors import PdfReadError

from nvert.services.pdf_v2 import Invert, TransformPolicy, inspect_bytes, plan_bytes
from nvert.services.pdf_v2.errors import InspectionError, VerificationError
from nvert.services.pdf_v2.inline_images import _encode_samples
from nvert.services.pdf_v2.inline_syntax import scan_inline_images
from nvert.services.pdf_v2.lzw import (
    INLINE_MAX_CLEAR_CODES,
    decode_lzw,
    encode_lzw,
    inline_lzw_length,
)
from nvert.services.pdf_v2.native import interpret_document
from nvert.services.pdf_v2.verify_transform import _raw_color_ops

# Each example of the differential test starts a native worker process.
_NATIVE = settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
_PLAIN = ("/AHx", "/ASCIIHexDecode", "/A85", "/ASCII85Decode", "/RL", "/RunLengthDecode")
_COMPRESSED = ("/Fl", "/FlateDecode", "/LZW", "/LZWDecode")


@given(st.binary(max_size=4096), st.integers(min_value=1, max_value=4))
def test_lzw_round_trips_within_the_clear_code_limit(data: bytes, clear_codes: int) -> None:
    try:
        encoded = encode_lzw(data, max_clear_codes=clear_codes)
    except InspectionError:
        return
    assert decode_lzw(encoded, len(data), max_clear_codes=clear_codes) == data


@given(st.binary(max_size=2048), st.binary(max_size=64))
def test_inline_lzw_length_ends_at_the_end_code(data: bytes, tail: bytes) -> None:
    encoded = encode_lzw(data, max_clear_codes=INLINE_MAX_CLEAR_CODES)

    assert inline_lzw_length(encoded + tail, max_clear_codes=INLINE_MAX_CLEAR_CODES) == len(encoded)


@given(st.binary(max_size=512), st.integers(min_value=0, max_value=4096))
def test_lzw_decoder_rejects_arbitrary_bytes_with_inspection_errors(
    data: bytes, limit: int
) -> None:
    with contextlib.suppress(InspectionError):
        decode_lzw(data, limit, max_clear_codes=INLINE_MAX_CLEAR_CODES)


_CONTENT_TOKENS = st.sampled_from(
    (
        *(b"BI", b"ID", b"EI", b"/W", b"/H", b"/CS", b"/G", b"/BPC", b"/F", b"/Fl", b"/AHx"),
        *(b"1", b"8", b"q", b"Q", b"(", b")", b"<", b">", b"[", b"]", b"%", b"\n", b"<<", b">>"),
    )
)


@example(b"q 1 0 R Q")
@given(
    st.one_of(
        st.binary(max_size=256),
        st.lists(_CONTENT_TOKENS, max_size=40).map(b" ".join),
    )
)
def test_inline_parser_rejects_arbitrary_content_with_parser_errors(content: bytes) -> None:
    with contextlib.suppress(ValueError, PdfReadError):
        scan_inline_images(content)


@st.composite
def _inline_images(draw: st.DrawFn) -> tuple[bytes, bytes]:
    """Draw one qualified inline image; return its content stream and its encoded data."""
    rgb = draw(st.booleans())
    bits = 8 if rgb else draw(st.sampled_from((1, 2, 4, 8)))
    width = draw(st.integers(min_value=1, max_value=9))
    height = draw(st.integers(min_value=1, max_value=4))
    channels = 3 if rgb else 1
    length = ((width * channels * bits + 7) // 8) * height
    samples = draw(st.binary(min_size=length, max_size=length))
    chain = draw(
        st.one_of(
            st.just(()),
            st.tuples(st.sampled_from(_PLAIN + _COMPRESSED)),
            st.tuples(st.sampled_from(_PLAIN), st.sampled_from(_PLAIN + _COMPRESSED)),
        )
    )
    data = _encode_samples(samples, chain, INLINE_MAX_CLEAR_CODES)
    space = b"/RGB" if rgb else b"/G"
    header = b"BI /W %d /H %d /CS %s /BPC %d" % (width, height, space, bits)
    if len(chain) == 1:
        header += b" /F " + chain[0].encode()
    elif chain:
        header += b" /F [" + b" ".join(name.encode() for name in chain) + b"]"
    return b"0.2 g " + header + b" ID " + data + b" EI 0 0 1 1 re f", data


def _single_page(content: bytes) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(10, 10))
    page.obj.Contents = pdf.make_stream(content)
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    return output.getvalue()


@_NATIVE
@given(_inline_images())
def test_native_and_python_inline_scanners_agree(image: tuple[bytes, bytes]) -> None:
    content, data = image
    source = _single_page(content)
    inventory = inspect_bytes(source)
    native = interpret_document(source, inventory, TransformPolicy())

    spans = [span.raw for span in native.pages[0].spans if span.kind == "inline_image"]
    parsed = [item.data for item in scan_inline_images(content)]

    assert spans == parsed == [data]


_REFERENCE = b"1 0 R 0.2 g BI /W 1 /H 1 /CS /G /BPC 8 ID x EI"


def test_indirect_reference_operand_is_a_parser_error() -> None:
    with pytest.raises(ValueError, match="indirect reference"):
        scan_inline_images(_REFERENCE)
    with pytest.raises(VerificationError, match="indirect reference"):
        _raw_color_ops(_REFERENCE)


def test_plan_blocks_inline_images_after_an_indirect_reference_operand() -> None:
    plan = plan_bytes(
        _single_page(_REFERENCE), Invert(canvas="preserve"), TransformPolicy(images="recolor")
    )

    assert any("indirect reference" in blocker.message for blocker in plan.blockers)
