import argparse
import json
import os
import subprocess
import sys
import tempfile
from io import BytesIO
from pathlib import Path

import pikepdf

from nvert.services.pdf_v2.errors import InspectionError
from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert_qa.corpus.store import MAX_PDF_BYTES, CorpusError, canonical_json, write_atomic

_TIMEOUT_SECONDS = 90


def _producer_family(value: str) -> str:
    folded = value.casefold()
    for needle, family in (
        ("pdftex", "pdftex"),
        ("microsoft", "word"),
        ("indesign", "indesign"),
        ("skia", "chrome"),
        ("chrome", "chrome"),
        ("libreoffice", "libreoffice"),
        ("quartz", "quartz"),
        ("ghostscript", "ghostscript"),
        ("scanner", "scanner"),
    ):
        if needle in folded:
            return family
    return "other"


def _bucket(value: int, cutoffs: tuple[int, ...]) -> str:
    for cutoff in cutoffs:
        if value <= cutoff:
            return f"le{cutoff}"
    return f"gt{cutoffs[-1]}"


def _color_name(value: pikepdf.Object) -> str:
    return str(value[0] if isinstance(value, pikepdf.Array) and value else value)


def _font_features(font: pikepdf.Object, features: set[str]) -> None:
    subtype = str(font.get("/Subtype", "unknown"))
    features.add(f"font:{subtype}")
    descriptor = font.get("/FontDescriptor")
    if descriptor is None and "/DescendantFonts" in font:
        descendants = font["/DescendantFonts"]
        if descendants:
            descriptor = descendants[0].get("/FontDescriptor")
    if subtype != "/Type3" and (
        descriptor is None
        or not any(key in descriptor for key in ("/FontFile", "/FontFile2", "/FontFile3"))
    ):
        features.add("font:nonembedded")


def _transparency_group(value: pikepdf.Object) -> bool:
    group = value.get("/Group")
    return group is not None and str(group.get("/S")) == "/Transparency"


def _graphics_features(resources: pikepdf.Object, features: set[str]) -> None:
    for state in resources.get("/ExtGState", {}).values():
        if "/SMask" in state:
            features.add("transparency:soft_mask")
        if "/BM" in state:
            features.add(f"transparency:blend:{state['/BM']}")
        if any(key in state for key in ("/CA", "/ca")):
            features.add("transparency:alpha")


def _image_features(image: pikepdf.Object, features: set[str]) -> None:
    filters = image.get("/Filter")
    for item in filters if isinstance(filters, pikepdf.Array) else (filters,):
        features.add(f"image:{item if item is not None else '/None'}")
    color = image.get("/ColorSpace")
    features.add(f"color:{_color_name(color) if color is not None else '/Unknown'}")


def _xobject_features(
    resources: pikepdf.Object, features: set[str], seen: set[tuple[int, int]]
) -> None:
    for value in resources.get("/XObject", {}).values():
        subtype = str(value.get("/Subtype", ""))
        if subtype == "/Image":
            _image_features(value, features)
        elif subtype == "/Form" and (value.objgen == (0, 0) or value.objgen not in seen):
            seen.add(value.objgen)
            if _transparency_group(value):
                features.add("transparency:group")
            _resource_features(value.get("/Resources", resources), features, seen)
            _content_features(value, features)


def _resource_features(
    resources: pikepdf.Object, features: set[str], seen: set[tuple[int, int]]
) -> None:
    for value in resources.get("/ColorSpace", {}).values():
        features.add(f"color:{_color_name(value)}")
    for value in resources.get("/Shading", {}).values():
        features.add(f"shading:{value.get('/ShadingType', 'unknown')}")
    for value in resources.get("/Pattern", {}).values():
        features.add(f"pattern:{value.get('/PatternType', 'unknown')}")
        if value.objgen == (0, 0) or value.objgen not in seen:
            seen.add(value.objgen)
            child = value.get("/Resources")
            if child is not None:
                _resource_features(child, features, seen)
    for font in resources.get("/Font", {}).values():
        _font_features(font, features)
    _graphics_features(resources, features)
    _xobject_features(resources, features, seen)


def _content_features(content: pikepdf.Page | pikepdf.Object, features: set[str]) -> None:
    try:
        for instruction in pikepdf.parse_content_stream(content):
            if isinstance(instruction, pikepdf.ContentStreamInlineImage):
                features.add("inline_image")
            elif str(instruction.operator) in {"k", "K"}:
                features.add("color:/DeviceCMYK")
    except pikepdf.PdfError:
        features.add("content_parse_error")


def _page_features(page: pikepdf.Page, features: set[str]) -> None:
    _resource_features(page.resources, features, set())
    if _transparency_group(page.obj):
        features.add("transparency:group")
    for value in page.obj.get("/Annots", []):
        features.add(f"annotation:{value.get('/Subtype', 'unknown')}")
    _content_features(page, features)


def _catalog_features(pdf: pikepdf.Pdf, features: set[str]) -> None:
    for key, feature in (
        ("/OCProperties", "optional_content"),
        ("/AcroForm", "acroform"),
        ("/StructTreeRoot", "tagged"),
        ("/OutputIntents", "output_intents"),
    ):
        if key in pdf.Root:
            features.add(feature)
    acroform = pdf.Root.get("/AcroForm")
    if acroform is not None and "/XFA" in acroform:
        features.add("xfa")
    metadata = pdf.Root.get("/Metadata")
    if metadata is not None:
        xmp = metadata.read_bytes()
        for marker, feature in (
            (b"pdfaid:part", "claim:pdfa"),
            (b"pdfuaid:part", "claim:pdfua"),
        ):
            if marker in xmp:
                features.add(feature)


def _document_features(pdf: pikepdf.Pdf, features: set[str]) -> None:
    features.add(f"pdf:{pdf.pdf_version}")
    features.add(f"pages:{_bucket(len(pdf.pages), (1, 10, 100, 1000))}")
    if pdf.is_linearized:
        features.add("linearized")
    if pdf.get_warnings():
        features.add("qpdf_warning")
    if pdf.is_encrypted:
        features.add("encrypted")
    if any(
        str(obj.get("/Type", "")) == "/ObjStm"
        for obj in pdf.objects
        if isinstance(obj, pikepdf.Stream)
    ):
        features.add("object_stream")
    _catalog_features(pdf, features)


def _light_features(data: bytes) -> tuple[str, set[str]]:
    features: set[str] = set()
    with pikepdf.open(BytesIO(data)) as pdf:
        producer = _producer_family(str(pdf.docinfo.get("/Producer", "")))
        features.add(f"producer:{producer}")
        _document_features(pdf, features)
        for page in pdf.pages:
            _page_features(page, features)
    return producer, features


def _v2_features(data: bytes) -> set[str]:
    try:
        inventory = inspect_bytes(data)
    except InspectionError as error:
        return {f"v2_reject:{error.code}"}
    features = {
        "xref:stream_or_hybrid" if inventory.has_xref_stream else "xref:classic",
        "revision:incremental" if inventory.revision_count > 1 else "revision:single",
    }
    if inventory.signed:
        features.add("signed")
    if inventory.encrypted:
        features.add("encrypted")
    return features


def _worker(path: Path, output: Path) -> None:
    from nvert_native.isolated import (  # noqa: PLC0415 - only the QA worker imports native code
        NativeWorkerError,
        WorkerPolicy,
        open_isolated_document,
    )

    data = path.read_bytes()
    features = {f"size:{_bucket(len(data), (1024 * 1024, 16 * 1024 * 1024))}"}
    producer = "unknown"
    try:
        with open_isolated_document(data, WorkerPolicy(max_input_bytes=MAX_PDF_BYTES)) as document:
            summary = document.inspect()
            features.update(
                {
                    f"version:{summary.pdf_version}",
                    f"pages:{_bucket(summary.page_count, (1, 10, 100, 1000))}",
                    f"objects:{_bucket(summary.approximate_object_count, (100, 1000, 10000))}",
                }
            )
            if summary.encrypted:
                features.add("encrypted")
            if summary.page_count:
                spans = document.scan_page(0)
                if any(span.raw == b"BI" for span in spans):
                    features.add("inline_image")
    except (NativeWorkerError, RuntimeError) as error:
        code = error.code if isinstance(error, NativeWorkerError) else "INSPECTION_REJECTED"
        features.add(f"reject:{code}")
    try:
        producer, light = _light_features(data)
        features.update(light)
    except pikepdf.PdfError, RuntimeError, ValueError:
        features.add("light_reject")
    features.update(_v2_features(data))
    write_atomic(output, canonical_json({"producer": producer, "features": sorted(features)}))


def inspect_candidate(path: Path) -> tuple[str, tuple[str, ...]]:
    """Extract bounded features without parsing the PDF in the caller."""
    if path.stat().st_size > MAX_PDF_BYTES:
        raise CorpusError("EXPECTED_REJECT", "PDF exceeds qualified input size")
    with tempfile.TemporaryDirectory(prefix="nvert-corpus-inspect-") as directory:
        result = Path(directory) / "result.json"
        environment = os.environ.copy()
        qa_root = str(Path(__file__).resolve().parents[2])
        environment["PYTHONPATH"] = os.pathsep.join(
            part for part in (qa_root, environment.get("PYTHONPATH", "")) if part
        )
        try:
            completed = subprocess.run(  # noqa: S603 - fixed interpreter and module
                [sys.executable, "-m", "nvert_qa.corpus.inspect", str(path), str(result)],
                capture_output=True,
                text=True,
                timeout=_TIMEOUT_SECONDS,
                check=False,
                env=environment,
            )
        except subprocess.TimeoutExpired as error:
            raise CorpusError("TIMEOUT", "candidate inspection timed out") from error
        if completed.returncode:
            raise CorpusError("CRASH", "candidate inspection worker failed")
        try:
            payload = json.loads(result.read_bytes())
            producer = payload["producer"]
            features = payload["features"]
            if not isinstance(producer, str) or not isinstance(features, list):
                raise ValueError("invalid candidate features")
            if not all(isinstance(feature, str) for feature in features):
                raise ValueError("invalid candidate feature")
            return producer, tuple(sorted(set(features)))
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise CorpusError("WORKER_PROTOCOL", "invalid candidate inspection result") from error


def main() -> None:
    """Run the private candidate feature worker."""
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("result", type=Path)
    args = parser.parse_args()
    _worker(args.source, args.result)


if __name__ == "__main__":
    main()
