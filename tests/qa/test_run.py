import json
from collections.abc import Callable
from pathlib import Path

import numpy as np

from nvert_qa.corpus.run import run_corpus
from nvert_qa.corpus.select import select_lock
from nvert_qa.corpus.store import Candidate, ObjectStore, canonical_json, save_pool
from nvert_qa.engines import EngineIdentity, RenderedPage
from nvert_qa.report import build_report, save_images


def _lock_fixture(root: Path, source: Path) -> Candidate:
    digest, size = ObjectStore(root).import_file(source)
    candidate = Candidate(
        id="one",
        source="fixture",
        sha256=digest,
        size=size,
        license="test",
        producer="fixture",
        features=("paint:fill",),
        origin="local",
    )
    save_pool(root, (candidate,))
    select_lock(root, "smoke", 1)
    return candidate


def test_corpus_run_resumes_and_reports(tmp_path: Path, make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"1 0 0 rg 0 0 20 20 re f\n")
    root = tmp_path / "corpus"
    candidate = _lock_fixture(root, source)
    path = run_corpus(
        root, tier="smoke", checks=("structure", "render"), jobs=1, max_pages_per_file=1
    )
    first = path.read_bytes()
    records = [json.loads(line) for line in first.splitlines()]
    assert records[-1]["kind"] == "file_end"
    assert records[-1]["status"] == "PASS"
    assert {item["check"] for item in records if item["kind"] == "document"} == {
        "inventory",
        "noop",
        "comment",
    }
    pages = [item for item in records if item["kind"] == "page"]
    assert {(item["engine"], item["dpi"]) for item in pages} == {
        ("pdfium", 72),
        ("pdfium", 144),
        ("mupdf", 72),
        ("mupdf", 144),
    }
    assert {item["tier"] for item in pages} == {"T0", "T1"}
    assert all(item["status"] == "PASS" for item in pages)
    assert all(item["file_sha256"] == candidate.sha256 for item in records)
    path.write_bytes(first + canonical_json({**records[0], "kind": "page"}) + b'{"partial":')
    assert (
        run_corpus(root, tier="smoke", checks=("structure", "render"), jobs=1, max_pages_per_file=1)
        == path
    )
    assert path.read_bytes() == first
    summary = build_report(path, path)
    assert summary["new_failures"] == 0
    assert summary["counts"] == {"PASS": len(pages)}
    assert path.with_suffix(".html").is_file()


def test_report_highlights_new_failure_and_writes_images(tmp_path: Path) -> None:
    identity = EngineIdentity(
        name="test",
        version="1",
        library_sha256="lib",
        dpi=72,
        antialiasing="fixed",
        icc=True,
        annotations=True,
        forms=True,
        font_list_sha256="fonts",
    )
    original = RenderedPage(np.full((2, 2, 4), 255, dtype=np.uint8), identity, (), ())
    output = RenderedPage(np.zeros((2, 2, 4), dtype=np.uint8), identity, (), ())
    artifacts = save_images(tmp_path, "case", original, output)
    assert all((tmp_path / path).is_file() for path in artifacts.values())
    record = {
        "file_sha256": "a" * 64,
        "kind": "page",
        "page": 0,
        "check": "noop",
        "tier": "T0",
        "engine": "pdfium",
        "dpi": 72,
        "status": "FAIL",
        "artifacts": artifacts,
    }
    path = tmp_path / "run.jsonl"
    path.write_bytes(canonical_json(record))
    assert build_report(path)["new_failures"] == 1
    assert 'class="new"' in path.with_suffix(".html").read_text()
    assert "artifacts/case/heatmap.png" in path.with_suffix(".html").read_text()
    assert build_report(path, path)["new_failures"] == 0


def test_report_includes_document_failures(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    path.write_bytes(
        canonical_json(
            {
                "file_sha256": "b" * 64,
                "kind": "document",
                "page": -1,
                "check": "structure",
                "tier": "structure",
                "status": "CRASH",
                "code": "RuntimeError",
            }
        )
        + canonical_json({"kind": "file_end", "status": "FAIL"})
    )
    assert build_report(path)["new_failures"] == 1
    assert "RuntimeError" in path.with_suffix(".html").read_text()
