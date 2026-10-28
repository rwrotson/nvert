import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import pikepdf
from pypdf import PdfReader

from nvert_qa.engines import RenderedPage, selected_environment_fingerprint
from nvert_qa.oracle import TierResult, color_tier, geometry_tier, identity_tier
from nvert_qa.render import render_isolated


@dataclass(frozen=True, slots=True)
class Scenario:
    """Define a CLI operation and independently drawn expected colors."""

    name: str
    options: tuple[str, ...]
    background: bytes
    foreground: bytes


@dataclass(frozen=True, slots=True)
class Case:
    """Pair one fixture with a color operation."""

    fixture: str
    scenario: Scenario
    preservation: dict[str, object]
    page_count: int


@dataclass(frozen=True, slots=True)
class FixtureDocuments:
    """Hold the original, transformed, and independently drawn PDFs."""

    source: Path
    output: Path
    expected: Path


_SCENARIOS = (
    Scenario("invert", ("--canvas", "preserve"), b"0.8 g", b"0 g"),
    Scenario("background", ("--color", "#202020"), b"0.12549 g", b"1 g"),
    Scenario(
        "replace",
        ("--from", "#333333", "--to", "#404040"),
        b"0.25098 g",
        b"1 g",
    ),
    Scenario(
        "set",
        ("--target", "paths", "--color", "#202020"),
        b"0.12549 g",
        b"0.12549 g",
    ),
)
_ENGINES = ("pdfium", "mupdf")
_DPIS = (72, 144)
_HIGH_DPI = 300
_FIXTURES = (
    "solid",
    "mixed",
    "annotation",
    "rotated",
    "alpha",
    "shared_form",
    "tiling_pattern",
    "uncolored_pattern",
    "axial_shading",
    "radial_shading",
    "lattice_mesh",
    "soft_mask_image",
    "icc_indexed",
    "type3_glyphs",
)
_PAGE_ROTATION = 90
_SHARED_PAGE_COUNT = 2
_ALPHA = 0.5
_IMAGE_SIDE = 2
_IMAGE_BITS = 8
_MESH_SHADING_TYPE = 5
_UNCOLORED_CELL = b"0 0 5 5 re f\n"
_UNCOLORED_RGB = (0.2, 0.4, 0.6)
_COMPLEX_FIXTURES = frozenset(
    {
        "tiling_pattern",
        "uncolored_pattern",
        "axial_shading",
        "radial_shading",
        "lattice_mesh",
        "soft_mask_image",
        "icc_indexed",
        "type3_glyphs",
    }
)
_D50 = (0.9642, 1.0, 0.8249)
# Red and green sRGB primaries adapted to D50; blue is derived in _colorants().
_RED_GREEN_COLORANTS = (
    (0.4361, 0.2225, 0.0139),
    (0.3851, 0.7169, 0.0971),
)
_ICC_GAMMA = 2.2
_ICC_RGB = (1, 1, 1)
_PALETTE = bytes((51, 102, 153, 204, 153, 102, 0, 0, 0, 255, 255, 255))
_PALETTE_SOURCE = 0
_PALETTE_INVERTED = 1
_GLYPH_COLOR = re.compile(rb"\b[0-9.]+ g\b")
_UNCOLORED_GLYPH = b"1000 0 0 0 800 800 d1 0 0 800 800 re f\n"
_FUNCTION_SHADINGS = {
    "axial_shading": (2, (72, 72, 272, 172)),
    "radial_shading": (3, (172, 122, 0, 172, 122, 80)),
}
_IMAGE_SAMPLES = bytes((32, 64, 96, 192, 128, 16, 240, 80, 160, 16, 224, 112))


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _fixture_scenarios(fixture: str) -> tuple[Scenario, ...]:
    return tuple(
        scenario
        for scenario in _SCENARIOS
        if (fixture not in {"annotation", "alpha"} or scenario.name != "background")
        and (fixture not in _COMPLEX_FIXTURES or scenario.name == "invert")
    )


def _add_annotation(pdf: pikepdf.Pdf, page: pikepdf.Page, gray: float) -> None:
    appearance = pdf.make_stream(f"{gray} g 0 0 100 100 re f".encode())
    appearance.Type = pikepdf.Name.XObject
    appearance.Subtype = pikepdf.Name.Form
    appearance.BBox = pikepdf.Array([0, 0, 100, 100])
    annotation = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name.Square,
        Rect=pikepdf.Array([100, 72, 200, 172]),
        F=4,
        C=pikepdf.Array([gray]),
        AP=pikepdf.Dictionary(N=pdf.make_indirect(appearance)),
    )
    page.obj.Annots = pikepdf.Array([pdf.make_indirect(annotation)])


def _add_complex_color(
    pdf: pikepdf.Pdf, page: pikepdf.Page, fixture: str, *, inverted: bool
) -> bytes:
    if (builder := _SURFACE_BUILDERS.get(fixture)) is not None:
        return builder(pdf, page, inverted=inverted)
    if fixture == "tiling_pattern":
        cell = pdf.make_stream(
            (b"0.6 g" if inverted else b"0.4 g") + b" 0 0 5 5 re f\n",
            PatternType=1,
            PaintType=1,
            TilingType=1,
            BBox=[0, 0, 10, 10],
            XStep=10,
            YStep=10,
            Resources=pikepdf.Dictionary(),
        )
        page.obj.Resources = pikepdf.Dictionary(Pattern=pikepdf.Dictionary(P0=cell))
        return b"/Pattern cs /P0 scn 72 72 200 100 re f\n"
    if fixture == "uncolored_pattern":
        cell = pdf.make_stream(
            _UNCOLORED_CELL,
            PatternType=1,
            PaintType=2,
            TilingType=1,
            BBox=[0, 0, 10, 10],
            XStep=10,
            YStep=10,
            Resources=pikepdf.Dictionary(),
        )
        page.obj.Resources = pikepdf.Dictionary(
            Pattern=pikepdf.Dictionary(P0=cell),
            ColorSpace=pikepdf.Dictionary(
                Cs0=pikepdf.Array([pikepdf.Name.Pattern, pikepdf.Name.DeviceRGB])
            ),
        )
        rgb = tuple(round(1 - c, 1) for c in _UNCOLORED_RGB) if inverted else _UNCOLORED_RGB
        operands = " ".join(str(component) for component in rgb).encode()
        return b"/Cs0 cs " + operands + b" /P0 scn 72 72 200 100 re f\n"
    if fixture == "lattice_mesh":
        vertices = bytes(
            (
                72,
                72,
                51,
                102,
                153,
                172,
                72,
                204,
                153,
                102,
                72,
                172,
                51,
                102,
                153,
                172,
                172,
                204,
                153,
                102,
            )
        )
        mesh = pdf.make_stream(
            vertices,
            ShadingType=_MESH_SHADING_TYPE,
            ColorSpace=pikepdf.Name.DeviceRGB,
            BitsPerCoordinate=8,
            BitsPerComponent=8,
            VerticesPerRow=2,
            Decode=[0, 255, 0, 255, *((1, 0) * 3 if inverted else (0, 1) * 3)],
        )
        page.obj.Resources = pikepdf.Dictionary(Shading=pikepdf.Dictionary(S0=mesh))
        return b"q 72 72 200 100 re W n /S0 sh Q\n"
    function = pdf.make_indirect(
        pikepdf.Dictionary(
            FunctionType=2,
            Domain=[0, 1],
            C0=[0.8 if inverted else 0.2],
            C1=[0.2 if inverted else 0.8],
            N=1,
        )
    )
    shading_type, coords = _FUNCTION_SHADINGS[fixture]
    shading = pdf.make_indirect(
        pikepdf.Dictionary(
            ShadingType=shading_type,
            ColorSpace=pikepdf.Name.DeviceGray,
            Coords=list(coords),
            Function=function,
            Extend=[True, True],
        )
    )
    page.obj.Resources = pikepdf.Dictionary(Shading=pikepdf.Dictionary(S0=shading))
    return b"q 72 72 200 100 re W n /S0 sh Q\n"


def _fixed(value: float) -> int:
    return round(value * 65536)


def _colorants() -> tuple[tuple[int, ...], ...]:
    # The encoded columns sum exactly to D50, so profile white is PCS white and inverts to black.
    red, green = (tuple(_fixed(item) for item in colorant) for colorant in _RED_GREEN_COLORANTS)
    blue = tuple(_fixed(white) - r - g for white, r, g in zip(_D50, red, green, strict=True))
    return red, green, blue


def _icc_tag(signature: bytes, values: tuple[int, ...]) -> bytes:
    return signature + b"\0\0\0\0" + struct.pack(f">{len(values)}i", *values)


def _rgb_profile() -> bytes:
    gamma = b"curv\0\0\0\0" + struct.pack(">IH", 1, round(_ICC_GAMMA * 256)) + b"\0\0"
    white = tuple(_fixed(item) for item in _D50)
    tags = [
        (b"wtpt", _icc_tag(b"XYZ ", white)),
        *(
            (name, _icc_tag(b"XYZ ", colorant))
            for name, colorant in zip((b"rXYZ", b"gXYZ", b"bXYZ"), _colorants(), strict=True)
        ),
        *((name, gamma) for name in (b"rTRC", b"gTRC", b"bTRC")),
    ]
    offset = 128 + 4 + 12 * len(tags)
    table, data = bytearray(struct.pack(">I", len(tags))), bytearray()
    for name, body in tags:
        table += name + struct.pack(">II", offset + len(data), len(body))
        data += body + b"\0" * (-len(body) % 4)
    header = (
        struct.pack(">I4sI", 128 + len(table) + len(data), b"\0" * 4, 0x02100000)
        + b"mntrRGB XYZ "
        + b"\0" * 12
        + b"acsp"
        + b"\0" * 28
        + struct.pack(">3i", *white)
        + b"\0" * 48
    )
    return header + bytes(table) + bytes(data)


def _add_icc_indexed(pdf: pikepdf.Pdf, page: pikepdf.Page, *, inverted: bool) -> bytes:
    profile = pdf.make_stream(_rgb_profile(), N=3, Alternate=pikepdf.Name.DeviceRGB)
    page.obj.Resources = pikepdf.Dictionary(
        ColorSpace=pikepdf.Dictionary(
            CsI=pikepdf.Array([pikepdf.Name.ICCBased, profile]),
            CsX=pikepdf.Array(
                [
                    pikepdf.Name.Indexed,
                    pikepdf.Name.DeviceRGB,
                    len(_PALETTE) // 3 - 1,
                    pikepdf.String(_PALETTE),
                ]
            ),
        )
    )
    rgb = tuple(1 - component for component in _ICC_RGB) if inverted else _ICC_RGB
    index = _PALETTE_INVERTED if inverted else _PALETTE_SOURCE
    return (
        b"/CsI cs "
        + " ".join(str(component) for component in rgb).encode()
        + b" sc 320 300 120 80 re f\n/CsX cs "
        + str(index).encode()
        + b" sc 320 450 120 80 re f\n"
    )


def _add_type3_glyphs(pdf: pikepdf.Pdf, page: pikepdf.Page, *, inverted: bool) -> bytes:
    colored = pdf.make_stream(
        b"1000 0 d0 " + (b"0.8 g" if inverted else b"0.2 g") + b" 0 0 800 800 re f\n"
    )
    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type3,
        FontBBox=[0, 0, 1000, 1000],
        FontMatrix=[0.001, 0, 0, 0.001, 0, 0],
        CharProcs=pikepdf.Dictionary(a=colored, b=pdf.make_stream(_UNCOLORED_GLYPH)),
        Encoding=pikepdf.Dictionary(
            Type=pikepdf.Name.Encoding,
            Differences=[97, pikepdf.Name.a, pikepdf.Name.b],
        ),
        FirstChar=97,
        LastChar=98,
        Widths=[1000, 1000],
        Resources=pikepdf.Dictionary(),
    )
    page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(T3=pdf.make_indirect(font)))
    text_color = b"0.7 g" if inverted else b"0.3 g"
    return text_color + b" BT /T3 60 Tf 320 300 Td (abab) Tj ET\n"


def _add_soft_mask_image(pdf: pikepdf.Pdf, page: pikepdf.Page, *, inverted: bool) -> bytes:
    samples = bytes(255 - component for component in _IMAGE_SAMPLES) if inverted else _IMAGE_SAMPLES
    image = pdf.make_stream(
        samples,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=_IMAGE_SIDE,
        Height=_IMAGE_SIDE,
        BitsPerComponent=_IMAGE_BITS,
        ColorSpace=pikepdf.Name.DeviceRGB,
    )
    image.SMask = pdf.make_stream(
        bytes((255, 128, 64, 0)),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=_IMAGE_SIDE,
        Height=_IMAGE_SIDE,
        BitsPerComponent=_IMAGE_BITS,
        ColorSpace=pikepdf.Name.DeviceGray,
    )
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im1=image))
    return b"q 160 0 0 160 320 100 cm /Im1 Do Q\n"


class _SurfaceBuilder(Protocol):
    def __call__(self, pdf: pikepdf.Pdf, page: pikepdf.Page, *, inverted: bool) -> bytes: ...


_SURFACE_BUILDERS: dict[str, _SurfaceBuilder] = {
    "soft_mask_image": _add_soft_mask_image,
    "icc_indexed": _add_icc_indexed,
    "type3_glyphs": _add_type3_glyphs,
}


def _document(
    path: Path,
    background: bytes,
    foreground: bytes,
    *,
    fixture: str,
    inverted: bool = False,
) -> None:
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(612, 792))
        content = background + b" 0 0 612 792 re f\n" + foreground + b" 72 72 200 100 re f\n"
        if fixture == "mixed":
            form = pdf.make_stream(foreground + b" 0 0 100 100 re f\n")
            form.Type = pikepdf.Name.XObject
            form.Subtype = pikepdf.Name.Form
            form.BBox = pikepdf.Array([0, 0, 100, 100])
            form.Resources = pikepdf.Dictionary()
            samples = (
                bytes(255 - component for component in _IMAGE_SAMPLES)
                if inverted
                else _IMAGE_SAMPLES
            )
            image = pdf.make_stream(samples)
            image.Type = pikepdf.Name.XObject
            image.Subtype = pikepdf.Name.Image
            image.Width = 2
            image.Height = 2
            image.BitsPerComponent = 8
            image.ColorSpace = pikepdf.Name.DeviceRGB
            page.obj.Resources = pikepdf.Dictionary(
                XObject=pikepdf.Dictionary(Fm1=form, Im1=image),
                Font=pikepdf.Dictionary(
                    F1=pikepdf.Dictionary(
                        Type=pikepdf.Name.Font,
                        Subtype=pikepdf.Name.Type1,
                        BaseFont=pikepdf.Name.Helvetica,
                    )
                ),
            )
            text_color = b"0 g" if inverted else b"1 g"
            content += (
                b"q 1 0 0 1 320 300 cm /Fm1 Do Q\n"
                b"q 128 0 0 128 320 100 cm /Im1 Do Q\n"
                + text_color
                + b" BT /F1 32 Tf 72 380 Td (nvert) Tj ET\n"
            )
            page.obj.Annots = pikepdf.Array(
                [
                    pdf.make_indirect(
                        pikepdf.Dictionary(
                            Type=pikepdf.Name.Annot,
                            Subtype=pikepdf.Name.Link,
                            Rect=pikepdf.Array([72, 72, 272, 172]),
                            Border=pikepdf.Array([0, 0, 0]),
                            A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.test/"),
                        )
                    )
                ]
            )
            pdf.docinfo["/Title"] = "Release viewer fixture"
        elif fixture == "annotation":
            _add_annotation(pdf, page, float(background.split()[0]))
        elif fixture == "rotated":
            page.obj.MediaBox = pikepdf.Array([30, 40, 642, 832])
            page.obj.CropBox = pikepdf.Array([60, 80, 582, 752])
            page.obj.Rotate = _PAGE_ROTATION
        elif fixture == "alpha":
            page.obj.Resources = pikepdf.Dictionary(
                ExtGState=pikepdf.Dictionary(
                    GS0=pikepdf.Dictionary(Type=pikepdf.Name.ExtGState, ca=_ALPHA)
                )
            )
            content += b"q /GS0 gs " + background + b" 170 110 220 200 re f Q\n"
        elif fixture == "shared_form":
            form = pdf.make_stream(foreground + b" 0 0 80 80 re f\n")
            form.Type = pikepdf.Name.XObject
            form.Subtype = pikepdf.Name.Form
            form.BBox = pikepdf.Array([0, 0, 80, 80])
            form.Resources = pikepdf.Dictionary()
            shared = pdf.make_indirect(form)
            page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm1=shared))
            content += b"q 1 0 0 1 320 300 cm /Fm1 Do Q\n"
            second = pdf.add_blank_page(page_size=(612, 792))
            second.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm1=shared))
            second.obj.Contents = pdf.make_stream(
                background
                + b" 0 0 612 792 re f\n"
                + foreground
                + b" 180 240 160 120 re f\n"
                + b"q 1 0 0 1 72 480 cm /Fm1 Do Q\n"
            )
        elif fixture in _COMPLEX_FIXTURES:
            content += _add_complex_color(pdf, page, fixture, inverted=inverted)
        page.obj.Contents = pdf.make_stream(content)
        pdf.save(path)


def _run_cli(executable: str, source: Path, scenario: Scenario, root: Path, fixture: str) -> Path:
    output = root / f"{fixture}-{scenario.name}.pdf"
    report = root / f"{fixture}-{scenario.name}.json"
    environment = {key: value for key, value in os.environ.items() if not key.startswith("NVERT_")}
    environment["NVERT_LOG__DIR"] = str(root / "logs")
    environment["NVERT_LOG__LEVEL"] = "ERROR"
    command = [
        executable,
        "-f",
        "json",
        scenario.name,
        str(source),
        *scenario.options,
        *(
            ("--images", "recolor")
            if fixture in {"mixed", "soft_mask_image"} and scenario.name == "invert"
            else ()
        ),
        "-o",
        str(output),
        "--report",
        str(report),
    ]
    result = subprocess.run(  # noqa: S603 - resolved CLI and fixed scenario arguments
        command, cwd=root, env=environment, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"{scenario.name} failed: {result.stderr[-1000:]}")
    payload = json.loads(report.read_text())
    if (
        json.loads(result.stdout)["status"] != "complete"
        or payload["status"] != "complete"
        or payload["preservation"]["verified"] is not True
        or payload["input_sha256"] != _sha256(source)
        or payload["output_sha256"] != _sha256(output)
        or not output.read_bytes().startswith(source.read_bytes())
    ):
        raise RuntimeError(f"{scenario.name} failed verified incremental publication")
    return output


def _structure(path: Path) -> dict[str, object]:
    reader = PdfReader(path)
    page_structures: list[dict[str, object]] = []
    for page in reader.pages:
        annotations = tuple(annotation.get_object() for annotation in page.get("/Annots", ()))
        page_structures.append(
            {
                "media_box": tuple(str(value) for value in page.mediabox),
                "crop_box": tuple(str(value) for value in page.cropbox),
                "rotation": int(page.get("/Rotate", 0)),
                "text": page.extract_text(),
                "links": tuple(str(node["/A"]["/URI"]) for node in annotations if "/A" in node),
                "annotations": tuple(
                    (str(node["/Subtype"]), tuple(str(value) for value in node["/Rect"]))
                    for node in annotations
                ),
            }
        )
    return {
        "pages": len(reader.pages),
        **page_structures[0],
        "page_structures": tuple(page_structures),
        "title": reader.metadata.title if reader.metadata is not None else None,
    }


def _shared_form(path: Path) -> bool:
    with pikepdf.open(path) as pdf:
        if len(pdf.pages) != _SHARED_PAGE_COUNT:
            return False
        first = pdf.pages[0].obj.Resources.XObject.Fm1
        second = pdf.pages[1].obj.Resources.XObject.Fm1
        return first.objgen == second.objgen and first.objgen[0] > 0


def _soft_mask_samples(path: Path) -> bytes:
    with pikepdf.open(path) as pdf:
        mask = pdf.pages[0].obj.Resources.XObject.Im1.SMask
        if (
            int(mask.Width) != _IMAGE_SIDE
            or int(mask.Height) != _IMAGE_SIDE
            or int(mask.BitsPerComponent) != _IMAGE_BITS
        ):
            raise RuntimeError("soft mask fixture has invalid coverage geometry")
        return mask.read_bytes()


def _mesh_vertices(path: Path) -> bytes:
    with pikepdf.open(path) as pdf:
        shading = pdf.pages[0].obj.Resources.Shading.S0
        if int(shading.ShadingType) != _MESH_SHADING_TYPE or tuple(
            float(v) for v in shading.Decode[:4]
        ) != (
            0.0,
            255.0,
            0.0,
            255.0,
        ):
            raise RuntimeError("mesh fixture has invalid geometry")
        return shading.read_bytes()


def _shading_geometry(path: Path) -> tuple[object, ...]:
    with pikepdf.open(path) as pdf:
        shading = pdf.pages[0].obj.Resources.Shading.S0
        return (
            int(shading.ShadingType),
            tuple(float(value) for value in shading.Coords),
            tuple(bool(value) for value in shading.Extend),
            tuple(float(value) for value in shading.Function.Domain),
        )


def _uncolored_cell(path: Path) -> tuple[object, ...]:
    with pikepdf.open(path) as pdf:
        resources = pdf.pages[0].obj.Resources
        cell = resources.Pattern.P0
        return (
            cell.read_bytes(),
            int(cell.PaintType),
            tuple(float(value) for value in cell.BBox),
            float(cell.XStep),
            float(cell.YStep),
            tuple(str(value) for value in resources.ColorSpace.Cs0),
        )


def _icc_indexed_spaces(path: Path) -> tuple[object, ...]:
    with pikepdf.open(path) as pdf:
        spaces = pdf.pages[0].obj.Resources.ColorSpace
        profile = spaces.CsI[1]
        indexed = spaces.CsX
        return (
            profile.read_bytes(),
            int(profile.N),
            str(indexed[1]),
            int(indexed[2]),
            bytes(indexed[3]),
        )


def _type3_font(path: Path) -> tuple[object, ...]:
    """Return Type 3 font properties with the colored glyph's color operator removed."""
    with pikepdf.open(path) as pdf:
        font = pdf.pages[0].obj.Resources.Font.T3
        procs = font.CharProcs
        return (
            tuple(float(value) for value in font.FontMatrix),
            tuple(float(value) for value in font.FontBBox),
            tuple(int(value) for value in font.Widths),
            tuple(str(value) for value in font.Encoding.Differences),
            _GLYPH_COLOR.sub(b"", procs.a.read_bytes()),
            procs.b.read_bytes(),
        )


def _preserve_complex_surfaces(source: Path, output: Path, fixture: str) -> None:
    if fixture == "soft_mask_image" and (
        _soft_mask_samples(source) != bytes((255, 128, 64, 0))
        or _soft_mask_samples(output) != _soft_mask_samples(source)
    ):
        raise RuntimeError("soft mask fixture failed coverage preservation")
    if fixture == "lattice_mesh" and _mesh_vertices(source) != _mesh_vertices(output):
        raise RuntimeError("mesh fixture failed vertex preservation")
    if fixture == "icc_indexed" and (
        _icc_indexed_spaces(source)[1:] != (3, "/DeviceRGB", len(_PALETTE) // 3 - 1, _PALETTE)
        or _icc_indexed_spaces(output) != _icc_indexed_spaces(source)
    ):
        raise RuntimeError("ICC and Indexed fixture failed color space preservation")
    if fixture == "type3_glyphs" and (
        _type3_font(source)[2:]
        != ((1000, 1000), ("97", "/a", "/b"), b"1000 0 d0  0 0 800 800 re f\n", _UNCOLORED_GLYPH)
        or _type3_font(output) != _type3_font(source)
    ):
        raise RuntimeError("Type 3 fixture failed glyph program preservation")
    if fixture == "uncolored_pattern" and (
        _uncolored_cell(source)[:2] != (_UNCOLORED_CELL, 2)
        or _uncolored_cell(output) != _uncolored_cell(source)
    ):
        raise RuntimeError("uncolored pattern fixture failed cell preservation")
    if fixture in _FUNCTION_SHADINGS:
        shading_type, coords = _FUNCTION_SHADINGS[fixture]
        geometry = _shading_geometry(source)
        if (
            geometry
            != (
                shading_type,
                tuple(float(value) for value in coords),
                (True, True),
                (0.0, 1.0),
            )
            or _shading_geometry(output) != geometry
        ):
            raise RuntimeError(f"{fixture} fixture failed shading geometry preservation")


def _preservation(source: Path, output: Path, fixture: str) -> dict[str, object]:
    original = _structure(source)
    transformed = _structure(output)
    if original != transformed:
        raise RuntimeError(f"{fixture} failed independent structure preservation")
    if fixture == "mixed" and (
        original["text"] != "nvert"
        or original["links"] != ("https://example.test/",)
        or original["title"] != "Release viewer fixture"
    ):
        raise RuntimeError("mixed fixture lacks its required protected properties")
    if fixture == "annotation" and original["annotations"] != (
        ("/Square", ("100", "72", "200", "172")),
    ):
        raise RuntimeError("annotation fixture lacks its required Square annotation")
    if fixture == "rotated" and (
        original["media_box"] != ("30", "40", "642", "832")
        or original["crop_box"] != ("60", "80", "582", "752")
        or original["rotation"] != _PAGE_ROTATION
    ):
        raise RuntimeError("rotated fixture lacks its required page geometry")
    if fixture == "alpha" and (_alpha_value(source) != _ALPHA or _alpha_value(output) != _ALPHA):
        raise RuntimeError("alpha fixture failed graphics-state preservation")
    if fixture == "shared_form" and (not _shared_form(source) or not _shared_form(output)):
        raise RuntimeError("shared Form fixture failed resource-sharing preservation")
    if fixture in _COMPLEX_FIXTURES:
        _preserve_complex_surfaces(source, output, fixture)
    return {"status": "PASS", **transformed}


def _alpha_value(path: Path) -> float:
    with pikepdf.open(path) as pdf:
        return float(pdf.pages[0].obj.Resources.ExtGState.GS0.ca)


def _annotation_color(path: Path) -> tuple[float, ...]:
    with pikepdf.open(path) as pdf:
        annotation = pdf.pages[0].obj.Annots[0]
        return tuple(float(component) for component in annotation.C)


def _result(result: TierResult) -> dict[str, object]:
    return {
        "status": result.status,
        "failing_pixels": result.failing_pixels,
        "max_delta": result.max_delta,
        "reason": result.reason,
    }


def _entry(
    documents: FixtureDocuments,
    case: Case,
    setting: tuple[str, int],
    *,
    page: int,
) -> dict[str, object]:
    engine, dpi = setting
    original: RenderedPage = render_isolated(documents.source.read_bytes(), engine, page, dpi)
    transformed = render_isolated(documents.output.read_bytes(), engine, page, dpi)
    reference = render_isolated(documents.expected.read_bytes(), engine, page, dpi)
    geometry = geometry_tier(original, transformed)
    pixels = identity_tier(reference, transformed)
    entry: dict[str, object] = {
        "scenario": case.scenario.name,
        "fixture": case.fixture,
        "page": page + 1,
        "engine": engine,
        "dpi": dpi,
        "output_sha256": _sha256(documents.output),
        "expected_sha256": _sha256(documents.expected),
        "identity": transformed.identity.as_dict(),
        "preservation": case.preservation,
        "geometry": _result(geometry),
        "expected_color": _result(pixels),
    }
    if case.scenario.name == "invert" and case.fixture in {"solid", "rotated", "shared_form"}:
        entry["inversion_oracle"] = _result(color_tier(original, transformed, canvas=False))
    elif case.scenario.name == "invert":
        reason = {
            "mixed": "image samples use renderer color conversion",
            "annotation": "annotation appearance uses independent expected pixels",
            "alpha": "constant alpha uses independent expected pixels",
            "tiling_pattern": "tiling pattern uses independent expected pixels",
            "uncolored_pattern": "uncolored pattern uses independent expected pixels",
            "axial_shading": "axial shading uses independent expected pixels",
            "radial_shading": "radial shading uses independent expected pixels",
            "lattice_mesh": "mesh shading uses independent expected pixels",
            "soft_mask_image": "soft mask image uses independent expected pixels",
            "icc_indexed": "ICCBased and Indexed paints use independent expected pixels",
            "type3_glyphs": "Type 3 glyphs use independent expected pixels",
        }[case.fixture]
        entry["inversion_oracle"] = _result(TierResult("T2", "SKIPPED", reason=reason))
    return entry


def _failures(entries: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        entry
        for entry in entries
        if any(
            isinstance(check, dict) and check["status"] not in {"PASS", "SKIPPED"}
            for check in (entry["geometry"], entry["expected_color"], entry.get("inversion_oracle"))
        )
    ]


def _manual_checklist() -> str:
    rows = [
        "# Manual viewer qualification",
        "",
        "Compare each output with its expected PDF at the same zoom in Preview, Acrobat Reader,",
        "and a representative mobile viewer. Inspect colors, shapes, text, the Form, the image,",
        "Inspect annotations, page rotation and crop, alpha and image-mask coverage, shared",
        "Forms, patterns, shadings, and links where present.",
        "Record the viewer version, device, date, and any difference.",
        "These checkboxes are intentionally blank; automated results are in `matrix.json`.",
        "",
        "| Fixture | Command | Source | Output | Expected | Report | Preview | Acrobat | Mobile |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for fixture in _FIXTURES:
        for scenario in _fixture_scenarios(fixture):
            stem = f"{fixture}-{scenario.name}"
            rows.append(
                f"| {fixture} | {scenario.name} | [{fixture}-source.pdf]({fixture}-source.pdf) "
                f"| [{stem}.pdf]({stem}.pdf) | [{stem}-expected.pdf]({stem}-expected.pdf) "
                f"| [{stem}.json]({stem}.json) | ☐ | ☐ | ☐ |"
            )
    return "\n".join((*rows, ""))


def _export_package(root: Path, destination: Path, matrix: bytes) -> None:
    """Publish synthetic viewer fixtures without replacing earlier manual notes."""
    if destination.exists():
        raise FileExistsError(f"manual viewer package already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".nvert-viewer-", dir=destination.parent))
    try:
        filenames = {"matrix.json"}
        for fixture in _FIXTURES:
            filenames.add(f"{fixture}-source.pdf")
            for scenario in _fixture_scenarios(fixture):
                stem = f"{fixture}-{scenario.name}"
                filenames.update((f"{stem}.pdf", f"{stem}-expected.pdf", f"{stem}.json"))
        (stage / "matrix.json").write_bytes(matrix)
        for name in sorted(filenames - {"matrix.json"}):
            shutil.copyfile(root / name, stage / name)
        hashes = {name: _sha256(stage / name) for name in sorted(filenames)}
        (stage / "manifest.json").write_text(
            json.dumps({"schema_version": 1, "files": hashes}, indent=2) + "\n"
        )
        (stage / "SHA256SUMS").write_text(
            "".join(f"{digest}  {name}\n" for name, digest in hashes.items())
        )
        (stage / "README.md").write_text(_manual_checklist())
        stage.rename(destination)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def run_matrix(
    output: Path,
    engines: tuple[str, ...] = _ENGINES,
    *,
    dpis: tuple[int, ...] = _DPIS,
    export_dir: Path | None = None,
) -> list[dict[str, object]]:
    """Qualify installed CLI colors against independently rendered fixtures."""
    executable = shutil.which("nvert")
    if executable is None:
        raise RuntimeError("installed nvert CLI is required")
    if export_dir is not None and export_dir.exists():
        raise FileExistsError(f"manual viewer package already exists: {export_dir}")
    with tempfile.TemporaryDirectory(prefix="nvert-release-matrix-") as directory:
        root = Path(directory)
        entries: list[dict[str, object]] = []
        sources: dict[str, str] = {}
        for fixture in _FIXTURES:
            source = root / f"{fixture}-source.pdf"
            _document(source, b"0.2 g", b"1 g", fixture=fixture)
            sources[fixture] = _sha256(source)
            for scenario in _fixture_scenarios(fixture):
                transformed = _run_cli(executable, source, scenario, root, fixture)
                case = Case(
                    fixture,
                    scenario,
                    _preservation(source, transformed, fixture),
                    len(PdfReader(source).pages),
                )
                expected = root / f"{fixture}-{scenario.name}-expected.pdf"
                _document(
                    expected,
                    scenario.background,
                    scenario.foreground,
                    fixture=fixture,
                    inverted=scenario.name == "invert",
                )
                if fixture == "annotation" and _annotation_color(transformed) != _annotation_color(
                    expected
                ):
                    raise RuntimeError(f"{scenario.name} failed annotation color comparison")
                documents = FixtureDocuments(source, transformed, expected)
                for engine in engines:
                    entries.extend(
                        _entry(documents, case, (engine, dpi), page=page)
                        for page in range(case.page_count)
                        for dpi in dpis
                    )
        result: dict[str, object] = {
            "schema_version": 2,
            "platform": platform.platform(),
            "python": platform.python_version(),
            "nvert": importlib.metadata.version("nvert"),
            "nvert_native": importlib.metadata.version("nvert-native"),
            "source_sha256": sources,
            "engines": selected_environment_fingerprint(engines),
            "selected_engines": engines,
            "dpis": dpis,
            "entries": entries,
        }
        matrix = (json.dumps(result, indent=2) + "\n").encode()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(matrix)
        if export_dir is not None and not _failures(entries):
            _export_package(root, export_dir, matrix)
    return entries


def main() -> None:
    """Write the local release viewer matrix and fail when a scenario diverges."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--output", type=Path, default=Path("qa-reports/release-matrix.json"))
    parser.add_argument("--with-poppler", action="store_true")
    parser.add_argument("--with-pdfjs", action="store_true")
    parser.add_argument("--with-pdfkit", action="store_true")
    parser.add_argument("--with-300-dpi", action="store_true")
    parser.add_argument("--export-dir", type=Path)
    arguments = parser.parse_args()
    if arguments.with_poppler and shutil.which("pdftocairo") is None:
        parser.error("--with-poppler requires pdftocairo on PATH")
    pdfjs_bundle = (
        Path(__file__).resolve().parents[1] / "pdfjs/node_modules/pdfjs-dist/legacy/build/pdf.mjs"
    )
    if arguments.with_pdfjs and (shutil.which("node") is None or not pdfjs_bundle.is_file()):
        parser.error("--with-pdfjs requires Node.js and npm ci --prefix qa/pdfjs")
    pdfkit_binary = Path(__file__).resolve().parents[1] / "pdfkit/build/pdfkit-render"
    if arguments.with_pdfkit and (sys.platform != "darwin" or not pdfkit_binary.is_file()):
        parser.error("--with-pdfkit requires macOS and a built qa/pdfkit renderer")
    engines = (
        *_ENGINES,
        *(("poppler",) if arguments.with_poppler else ()),
        *(("pdfjs",) if arguments.with_pdfjs else ()),
        *(("pdfkit",) if arguments.with_pdfkit else ()),
    )
    dpis = (*_DPIS, _HIGH_DPI) if arguments.with_300_dpi else _DPIS
    try:
        entries = run_matrix(arguments.output, engines, dpis=dpis, export_dir=arguments.export_dir)
    except FileExistsError as error:
        parser.error(str(error))
    failures = _failures(entries)
    sys.stdout.write(f"{len(entries) - len(failures)}/{len(entries)} viewer cases passed\n")
    sys.stdout.write(f"{arguments.output}\n")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
