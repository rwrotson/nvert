import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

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
_FIXTURES = ("solid", "mixed", "annotation", "rotated", "alpha")
_PAGE_ROTATION = 90
_ALPHA = 0.5
_IMAGE_SAMPLES = bytes((32, 64, 96, 192, 128, 16, 240, 80, 160, 16, 224, 112))


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _fixture_scenarios(fixture: str) -> tuple[Scenario, ...]:
    return tuple(
        scenario
        for scenario in _SCENARIOS
        if fixture not in {"annotation", "alpha"} or scenario.name != "background"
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


def _document(
    path: Path,
    background: bytes,
    foreground: bytes,
    *,
    fixture: str,
    invert_image: bool = False,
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
                if invert_image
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
            text_color = b"0 g" if invert_image else b"1 g"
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
        *(("--images", "recolor") if fixture == "mixed" and scenario.name == "invert" else ()),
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
    page = reader.pages[0]
    annotations = tuple(annotation.get_object() for annotation in page.get("/Annots", ()))
    links = tuple(str(node["/A"]["/URI"]) for node in annotations if "/A" in node)
    shapes = tuple(
        (str(node["/Subtype"]), tuple(str(value) for value in node["/Rect"]))
        for node in annotations
    )
    return {
        "pages": len(reader.pages),
        "media_box": tuple(str(value) for value in page.mediabox),
        "crop_box": tuple(str(value) for value in page.cropbox),
        "rotation": int(page.get("/Rotate", 0)),
        "text": page.extract_text(),
        "links": links,
        "annotations": shapes,
        "title": reader.metadata.title if reader.metadata is not None else None,
    }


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
    source: Path,
    output: Path,
    expected: Path,
    case: Case,
    setting: tuple[str, int],
) -> dict[str, object]:
    engine, dpi = setting
    original: RenderedPage = render_isolated(source.read_bytes(), engine, 0, dpi)
    transformed = render_isolated(output.read_bytes(), engine, 0, dpi)
    reference = render_isolated(expected.read_bytes(), engine, 0, dpi)
    geometry = geometry_tier(original, transformed)
    pixels = identity_tier(reference, transformed)
    entry: dict[str, object] = {
        "scenario": case.scenario.name,
        "fixture": case.fixture,
        "engine": engine,
        "dpi": dpi,
        "output_sha256": _sha256(output),
        "expected_sha256": _sha256(expected),
        "identity": transformed.identity.as_dict(),
        "preservation": case.preservation,
        "geometry": _result(geometry),
        "expected_color": _result(pixels),
    }
    if case.scenario.name == "invert" and case.fixture in {"solid", "rotated"}:
        entry["inversion_oracle"] = _result(color_tier(original, transformed, canvas=False))
    elif case.scenario.name == "invert":
        reason = {
            "mixed": "image samples use renderer color conversion",
            "annotation": "annotation appearance uses independent expected pixels",
            "alpha": "constant alpha uses independent expected pixels",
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
        "the annotation, page rotation and crop, alpha coverage, and the link where present.",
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
                case = Case(fixture, scenario, _preservation(source, transformed, fixture))
                expected = root / f"{fixture}-{scenario.name}-expected.pdf"
                _document(
                    expected,
                    scenario.background,
                    scenario.foreground,
                    fixture=fixture,
                    invert_image=scenario.name == "invert",
                )
                if fixture == "annotation" and _annotation_color(transformed) != _annotation_color(
                    expected
                ):
                    raise RuntimeError(f"{scenario.name} failed annotation color comparison")
                for engine in engines:
                    entries.extend(
                        _entry(source, transformed, expected, case, (engine, dpi)) for dpi in dpis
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
