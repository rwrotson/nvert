import argparse
import json
import os
import subprocess
import sys
import tempfile
from io import BytesIO
from pathlib import Path

import pikepdf

from nvert_qa.corpus.store import CorpusError, canonical_json, write_atomic

_MAX_INPUT_BYTES = 128 * 1024 * 1024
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


def _page_features(page: pikepdf.Page, features: set[str]) -> None:
    resources: pikepdf.Object = page.obj.get("/Resources", pikepdf.Dictionary())
    for value in resources.get("/ColorSpace", {}).values():
        named = str(value[0] if isinstance(value, pikepdf.Array) else value)
        features.add(f"color:{named}")
    if "/Pattern" in resources:
        features.add("pattern")
    if "/Shading" in resources:
        features.add("shading")
    for value in resources.get("/Font", {}).values():
        features.add(f"font:{value.get('/Subtype', 'unknown')}")
    for value in resources.get("/XObject", {}).values():
        if str(value.get("/Subtype", "")) == "/Image":
            features.add(f"image:{value.get('/Filter', 'none')}")
    for value in page.obj.get("/Annots", []):
        features.add(f"annotation:{value.get('/Subtype', 'unknown')}")


def _light_features(data: bytes) -> tuple[str, set[str]]:
    features: set[str] = set()
    with pikepdf.open(BytesIO(data)) as pdf:
        features.add(f"pdf:{pdf.pdf_version}")
        producer = _producer_family(str(pdf.docinfo.get("/Producer", "")))
        features.add(f"producer:{producer}")
        features.add(f"pages:{_bucket(len(pdf.pages), (1, 10, 100, 1000))}")
        for key, feature in (
            ("/OCProperties", "optional_content"),
            ("/AcroForm", "acroform"),
            ("/StructTreeRoot", "tagged"),
            ("/OutputIntents", "output_intents"),
        ):
            if key in pdf.Root:
                features.add(feature)
        for page in pdf.pages:
            _page_features(page, features)
    return producer, features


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
        with open_isolated_document(data, WorkerPolicy()) as document:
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
        producer, light = _light_features(data)
        features.update(light)
    except (NativeWorkerError, pikepdf.PdfError, RuntimeError, ValueError) as error:
        code = error.code if isinstance(error, NativeWorkerError) else "INSPECTION_REJECTED"
        features.add(f"reject:{code}")
    write_atomic(output, canonical_json({"producer": producer, "features": sorted(features)}))


def inspect_candidate(path: Path) -> tuple[str, tuple[str, ...]]:
    """Extract bounded features without parsing the PDF in the caller."""
    if path.stat().st_size > _MAX_INPUT_BYTES:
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
