from dataclasses import replace
from pathlib import Path

import pikepdf
import pytest
from nvert_native import _core
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    NameObject,
    NumberObject,
    PdfObject,
    TextStringObject,
)

from nvert.services.pdf import native
from nvert.services.pdf.inline_syntax import resolve_named_inline, scan_inline_images

# One header list for both inline parsers: they must accept and reject the same images.
_HEADERS = [
    (b"/W 1 /H 1 /CS /G /BPC 8", b"x", True),
    (b"/Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8", b"x", True),
    (b"/W 1 /H 1 /CS /RGB /BPC 8", b"xyz", True),
    (b"/W 1 /H 1 /CS /CMYK /BPC 8", b"wxyz", True),
    (b"/W 2 /H 1 /CS /G /BPC 4", b"\xab", True),
    (b"/W 1 /H 1 /CS [/I /RGB 0 <010203>] /BPC 8", b"\x00", True),
    (b"/W 1 /H 1 /CS [/Indexed /DeviceRGB 0 <010203>] /BPC 8", b"\x00", True),
    (b"/IM true /W 8 /H 1 /BPC 1", b"\x0f", True),
    (b"/W 8 /H 1 /BPC 1 /ImageMask true", b"\x0f", True),
    (b"/W 1 /H 1 /CS /G /BPC 8 /I true", b"x", True),
    (b"/W 1 /H 1 /CS /G /BPC 8 /Interpolate false", b"x", True),
    (b"/W 1 /H 1 /CS /G /BPC 8 /F /AHx", b"78>", True),
    (b"/W 1 /H 1 /CS /G /BPC 8 /Filter /ASCIIHexDecode", b"78>", True),
    (b"/W 1 /H 1 /CS /G /BPC 1 /F [/AHx /CCF]", b"00>", True),
    (b"/W 1 /H 1 /CS /G /BPC 1 /F [/A85 /JBIG2Decode]", b"z~>", True),
    (b"/W 1 /Width 1 /H 1 /CS /G /BPC 8", b"x", False),
    (b"/W 1 /H 1 /CS /G /BPC 3", b"x", False),
    (b"/W 1 /H 1 /CS /G /BPC 8 /BPC 8", b"x", False),
    (b"/W 1 /H 1 /CS /G /BPC 8 /I 1", b"x", False),
    (b"/W 1 /H 1 /CS /G /BPC 8 /I true /Interpolate true", b"x", False),
    (b"/W 1 /H 1 /CS /Lab /BPC 8", b"x", False),
    (b"/W 1 /H 1 /CS /G /BPC 8 /Foo 1", b"x", False),
    (b"/IM true /W 8 /H 1 /BPC 8", b"\x0f", False),
    (b"/W 1 /H 1 /CS /G /IM true", b"\x0f", False),
    (b"/W 1 /H 1 /CS /G /BPC 8 /F /CCF", b"x", False),
    (b"/W 1 /H 1 /CS /G /BPC 1 /F /JBIG2Decode", b"x", False),
    (b"/W 1 /H 1 /CS /R1 /BPC 8 /F /AHx", b"78>", True),
    (b"/W 1 /H 1 /ColorSpace /R1 /BPC 8 /F /AHx", b"78>", True),
    (b"/W 1 /H 1 /CS /R1 /BPC 8", b"x", False),
    (b"/W 1 /H 1 /CS /R1 /BPC 8 /F /AHx /D [1 0]", b"78>", False),
    (b"/W 1 /H 1 /CS /R1 /BPC 8 /F /AHx /DP null", b"78>", False),
    (b"/W 8 /H 1 /CS /R1 /IM true /F /AHx", b"0f>", False),
    (b"/W 1 /H 1 /CS /Indexed /BPC 8 /F /AHx", b"78>", False),
    (b"/W 1 /H 1 /CS [/I /Lab 0 <010203>] /BPC 8", b"\x00", False),
    (b"/W 1 /H 1 /CS [/I /RGB 0 <0102>] /BPC 8", b"\x00", False),
    (b"/W 1 /H 1 /CS [/I /RGB 300 <010203>] /BPC 8", b"\x00", False),
    (b"/W 8 /H 1 /IM 1", b"\x0f", False),
]


def _native_accepts(tmp_path: Path, content: bytes) -> bool:
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(10, 10))
    pdf.pages[0].obj.Contents = pdf.make_stream(content)
    path = tmp_path / "inline.pdf"
    pdf.save(path)
    with pikepdf.open(path) as saved:
        number, generation = saved.pages[0].obj.Contents.objgen
    try:
        spans = _core.scan_stream(str(path), number, generation, 1 << 20, 10_000)
    except RuntimeError as error:
        message = str(error)
    else:
        return any(span.kind == "inline_image" for span in spans)
    assert message.startswith("UNSUPPORTED_INLINE_IMAGE"), message
    return False


def _python_accepts(content: bytes) -> bool:
    try:
        return bool(scan_inline_images(content))
    except ValueError:
        return False


@pytest.mark.parametrize(("header", "data", "accepted"), _HEADERS)
def test_inline_parsers_agree_on_headers(
    tmp_path: Path, header: bytes, data: bytes, accepted: bool
) -> None:
    content = b"q BI " + header + b" ID " + data + b" EI Q"

    assert _native_accepts(tmp_path, content) is accepted
    assert _python_accepts(content) is accepted


def test_named_inline_accepts_text_lookup_in_resource_palette() -> None:
    image = scan_inline_images(b"BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 00> EI")[0]
    resource = ArrayObject(
        [NameObject("/Indexed"), NameObject("/DeviceGray"), NumberObject(0), TextStringObject("A")]
    )

    qualified = resolve_named_inline(image, resource)

    assert qualified.family == "Indexed"
    assert qualified.palette == ("DeviceGray", 0, b"A")
    assert qualified.samples == 1


@pytest.mark.parametrize(
    "resource",
    [
        NumberObject(1),
        NameObject("/Unknown"),
        ArrayObject(
            [
                NameObject("/Indexed"),
                NameObject("/DeviceGray"),
                NumberObject(1),
                ByteStringObject(b"\x00"),
            ]
        ),
    ],
)
def test_named_inline_rejects_unqualified_resource_syntax(resource: PdfObject) -> None:
    image = scan_inline_images(b"BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 00> EI")[0]

    with pytest.raises(ValueError, match=r"unsupported|length"):
        resolve_named_inline(image, resource)


def test_named_inline_resolution_requires_resource_name() -> None:
    image = scan_inline_images(b"BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 00> EI")[0]

    with pytest.raises(ValueError, match="no named color space"):
        resolve_named_inline(replace(image, resource_name=None), NameObject("/DeviceGray"))


@pytest.mark.parametrize(
    "table",
    [
        {"keys": [("/W",)], "color_spaces": [], "filters": [], "bit_depths": [1]},
        {"keys": [], "color_spaces": [], "filters": [], "bit_depths": ["8"]},
    ],
)
def test_malformed_native_name_tables_are_rejected(
    monkeypatch: pytest.MonkeyPatch, table: dict[str, object]
) -> None:
    class _Core:
        @staticmethod
        def inline_header_names() -> dict[str, object]:
            return table

    monkeypatch.setattr(native, "_core", _Core)
    native.inline_header_names.cache_clear()
    try:
        with pytest.raises(TypeError, match="malformed"):
            native.inline_header_names()
    finally:
        native.inline_header_names.cache_clear()
