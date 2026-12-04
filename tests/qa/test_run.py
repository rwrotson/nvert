import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import numpy as np
import pikepdf
import pytest
from nvert_native import _core

from nvert.services.pdf import (
    ImagePolicy,
    Invert,
    TransformPlan,
    TransformPolicy,
    plan_transform,
)
from nvert.services.pdf.errors import InspectionError, RejectionCode
from nvert_qa.corpus import run
from nvert_qa.corpus.run import run_corpus
from nvert_qa.corpus.select import select_lock
from nvert_qa.corpus.store import Candidate, ObjectStore, canonical_json, save_pool
from nvert_qa.engines import EngineIdentity, RenderedPage
from nvert_qa.render import RenderError, RenderResult, render_batch
from nvert_qa.report import build_report, save_images

_PDFJS_BUNDLE = (
    Path(__file__).resolve().parents[2] / "qa/pdfjs/node_modules/pdfjs-dist/legacy/build/pdf.mjs"
)
_PDFKIT_RENDERER = Path(__file__).resolve().parents[2] / "qa/pdfkit/build/pdfkit-render"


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
    assert path.with_suffix(".sqlite3").is_file()
    records = [json.loads(line) for line in first.splitlines()]
    assert records[-1]["kind"] == "file_end"
    assert records[-1]["status"] == "PASS"
    assert {item["check"] for item in records if item["kind"] == "document"} == {
        "inventory",
        "noop",
        "comment",
        "invert",
    }
    pages = [item for item in records if item["kind"] == "page"]
    assert {(item["engine"], item["dpi"]) for item in pages} == {
        ("pdfium", 72),
        ("pdfium", 144),
        ("mupdf", 72),
        ("mupdf", 144),
        ("pdfium+mupdf", 72),
        ("pdfium+mupdf", 144),
    }
    assert {item["tier"] for item in pages} == {"T0", "T1", "T2", "T3"}
    assert {(item["check"], item["tier"]) for item in pages if item["tier"] == "T3"} == {
        ("comment", "T3"),
        ("invert", "T3"),
    }
    assert all(item["reason"] == "" for item in pages if item["tier"] == "T2")
    assert not any(item["check"] == "noop" for item in pages)
    noop = next(item for item in records if item["check"] == "noop")
    assert (noop["status"], noop["reason"]) == ("PASS", "byte-identical")
    assert all(item["status"] == "PASS" for item in pages)
    assert all("SIMPLE" in item["flags"] for item in pages)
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
    assert summary["documents"] == {
        "comment:PASS": 1,
        "invert:PASS": 1,
        "inventory:PASS": 1,
        "noop:PASS": 1,
    }
    assert summary["files"] == {"PASS": 1}
    assert summary["lock_sha256"] == records[0]["lock_sha256"]
    assert summary["pages"] == {"UNSTABLE": 0, "FONT_SUBSTITUTION": 0, "DPI_REDUCED": 0}
    identities = summary["engine_identities"]
    assert isinstance(identities, list)
    assert {item["name"] for item in identities} == {"pdfium", "mupdf"}
    assert path.with_suffix(".html").is_file()


def test_corpus_run_rejects_another_process_until_last_write(
    tmp_path: Path, make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "corpus"
    candidate = _lock_fixture(root, make_pdf(b"0 0 10 10 re f\n"))
    recover = run._existing_records
    append = run._append_records
    contention_points = []

    def run_contender(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - run the corpus CLI with the test interpreter
            [
                sys.executable,
                "-m",
                "nvert_qa.corpus.run",
                "--corpus-dir",
                str(root),
                "--checks",
                "structure",
                "--jobs",
                "1",
                *args,
            ],
            cwd=Path(__file__).resolve().parents[2] / "qa",
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def assert_busy() -> None:
        contender = run_contender()
        assert contender.returncode == 1, contender.stdout + contender.stderr
        assert contender.stderr.startswith("RUN_BUSY:"), contender.stderr
        assert contender.stdout == ""

    def recover_with_contender(path: Path, run_sha256: str) -> set[str]:
        assert_busy()
        assert not path.exists()
        assert not path.with_suffix(".sqlite3").exists()
        independent = run_contender("--max-pages-per-file", "1")
        assert independent.returncode == 0, independent.stderr
        assert Path(independent.stdout.strip()) != path
        contention_points.append("recovery")
        return recover(path, run_sha256)

    def append_with_contender(path: Path, records: list[dict[str, object]]) -> None:
        append(path, records)
        index = path.with_suffix(".sqlite3")
        before = (path.read_bytes(), index.read_bytes())
        assert_busy()
        assert (path.read_bytes(), index.read_bytes()) == before
        contention_points.append("write")

    with monkeypatch.context() as patch:
        patch.setattr(run, "_existing_records", recover_with_contender)
        patch.setattr(run, "_append_records", append_with_contender)
        path = run_corpus(root, tier="smoke", checks=("structure",), jobs=1)

    assert contention_points == ["recovery", "write"]
    before = path.read_bytes()
    records = [json.loads(line) for line in before.splitlines()]
    assert [item["file_sha256"] for item in records if item["kind"] == "file_end"] == [
        candidate.sha256
    ]
    path.write_bytes(before + b'{"partial":')
    resumed = run_contender()
    assert resumed.returncode == 0, resumed.stderr
    assert Path(resumed.stdout.strip()) == path
    assert path.read_bytes() == before


def test_run_identity_tracks_native_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = tmp_path / "native.so"
    binary.write_bytes(b"first")
    monkeypatch.setattr(_core, "__file__", str(binary))
    original = run._code_identity()
    binary.write_bytes(b"second")
    changed = run._code_identity()
    assert original["native_extension_sha256"] != changed["native_extension_sha256"]
    assert original["code_sha256"] == changed["code_sha256"]


def test_run_identity_tracks_selected_engines(
    tmp_path: Path, make_pdf: Callable[..., Path]
) -> None:
    root = tmp_path / "corpus"
    _lock_fixture(root, make_pdf(b"0 0 10 10 re f\n"))
    default = run_corpus(root, tier="smoke", checks=("structure",), jobs=1)
    selected = run_corpus(
        root, tier="smoke", checks=("structure",), jobs=1, engines=("pdfium", "poppler")
    )

    assert selected != default
    assert selected.is_file()


@pytest.mark.parametrize("status", ["UNSTABLE", "RENDER_UNAVAILABLE", "TIMEOUT"])
def test_run_file_marks_render_failure(
    tmp_path: Path, make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    candidate = _lock_fixture(tmp_path, source)
    options = run.RunOptions(("render",), (72,), 1, "run", "lock", tmp_path)
    monkeypatch.setattr(run, "_publish_outputs", lambda *_: (1, {}))
    monkeypatch.setattr(run, "_render_pages", lambda *_: [{"status": status}])
    assert run._run_file(candidate, tmp_path, options)[-1]["status"] == "FAIL"


def test_run_cli_exits_on_failed_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "run.jsonl"
    path.write_bytes(canonical_json({"kind": "file_end", "status": "FAIL"}))
    monkeypatch.setattr(run, "run_corpus", lambda *_args, **_kwargs: path)
    monkeypatch.setattr(sys, "argv", ["corpus-run"])
    with pytest.raises(SystemExit, match="1"):
        run.main()


def test_report_streams_jsonl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "run.jsonl"
    path.write_bytes(canonical_json({"kind": "file_end", "status": "PASS"}))
    original = Path.read_bytes

    def no_jsonl_read_bytes(source: Path) -> bytes:
        if source.suffix == ".jsonl":
            raise AssertionError("JSONL must be streamed")
        return original(source)

    monkeypatch.setattr(Path, "read_bytes", no_jsonl_read_bytes)
    assert build_report(path)["files"] == {"PASS": 1}


def test_corrupt_resume_index_falls_back_to_jsonl(
    tmp_path: Path, make_pdf: Callable[..., Path]
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    root = tmp_path / "corpus"
    _lock_fixture(root, source)
    path = run_corpus(root, tier="smoke", checks=("structure",), jobs=1)
    with closing(sqlite3.connect(path.with_suffix(".sqlite3"))) as connection, connection:
        connection.execute("UPDATE state SET last_line = ?", (b"wrong\n",))
    before = path.read_bytes()
    assert run_corpus(root, tier="smoke", checks=("structure",), jobs=1) == path
    assert path.read_bytes() == before


@pytest.mark.parametrize("unfinished_suffix", [False, True])
def test_corpus_run_recovers_synced_records_after_index_failure(
    tmp_path: Path,
    make_pdf: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    *,
    unfinished_suffix: bool,
) -> None:
    root = tmp_path / "corpus"
    candidate = _lock_fixture(root, make_pdf(b"0 0 10 10 re f\n"))
    write_index = run._write_index

    def write_failing_index(
        path: Path, run_sha256: str, completed: set[str], offset: int, line: bytes
    ) -> None:
        write_index(path, run_sha256, completed, offset, line)
        with closing(sqlite3.connect(path.with_suffix(".sqlite3"))) as connection, connection:
            connection.execute(
                "CREATE TRIGGER fail_update BEFORE UPDATE ON state "
                "BEGIN SELECT RAISE(ABORT, 'index update failed'); END"
            )

    with monkeypatch.context() as patch:
        patch.setattr(run, "_write_index", write_failing_index)
        with pytest.raises(sqlite3.IntegrityError, match="index update failed"):
            run_corpus(root, tier="smoke", checks=("structure",), jobs=1)

    (path,) = (root / "runs").glob("*.jsonl")
    before = path.read_bytes()
    last_line = before.splitlines(keepends=True)[-1]
    final = json.loads(last_line)
    assert (final["kind"], final["file_sha256"]) == ("file_end", candidate.sha256)
    if unfinished_suffix:
        unfinished = {**final, "kind": "document", "file_sha256": "0" * 64}
        path.write_bytes(before + canonical_json(unfinished) + b'{"partial":')

    def unexpected_work(*args: object) -> None:
        pytest.fail("completed files must not be reprocessed")

    monkeypatch.setattr(run, "_run_pool", unexpected_work)
    assert run_corpus(root, tier="smoke", checks=("structure",), jobs=1) == path
    assert path.read_bytes() == before
    with closing(sqlite3.connect(path.with_suffix(".sqlite3"))) as connection:
        assert connection.execute("SELECT offset, last_line FROM state").fetchone() == (
            len(before),
            last_line,
        )
        assert connection.execute("SELECT file_sha256 FROM completed").fetchall() == [
            (candidate.sha256,),
        ]

    def unexpected_scan(*args: object) -> None:
        pytest.fail("the current index must avoid scanning the log")

    monkeypatch.setattr(run, "_scan_completed", unexpected_scan)
    assert run_corpus(root, tier="smoke", checks=("structure",), jobs=1) == path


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


def test_drift_is_skipped_without_both_engines(
    tmp_path: Path, make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"0 0 1 rg 0 0 20 20 re f\n")
    root = tmp_path / "corpus"
    candidate = _lock_fixture(root, make_pdf(b"", name="other.pdf"))
    real = render_batch

    def render(path: Path, engine: str, requests: list[tuple[int, int]]) -> list[RenderResult]:
        if engine == "mupdf":
            return [RenderError("CRASH", "unavailable")] * len(requests)
        return real(path, engine, requests)

    monkeypatch.setattr("nvert_qa.corpus.run.render_batch", render)
    options = run.RunOptions(("render",), (72,), 1, "r" * 64, "l" * 64, tmp_path / "runs")
    records = run._render_chunk(
        candidate,
        options,
        source=source,
        outputs={"comment": source},
        classes={0: None},
        canvases={"comment": frozenset()},
        pages=[0],
    )
    statuses = {(item["check"], item["tier"], item["engine"]): item["status"] for item in records}
    assert statuses[("stability", "T0", "mupdf")] == "RENDER_UNAVAILABLE"
    assert statuses[("comment", "T0", "pdfium")] == "PASS"
    assert statuses[("comment", "T3", "pdfium+mupdf")] == "SKIPPED"
    assert all(item["flags"] == ("class:unreadable",) for item in records)


@pytest.mark.skipif(
    shutil.which("pdftocairo") is None
    or shutil.which("node") is None
    or not _PDFJS_BUNDLE.is_file(),
    reason="optional corpus renderers are absent",
)
def test_corpus_render_chunk_compares_all_four_engines(
    tmp_path: Path, make_pdf: Callable[..., Path]
) -> None:
    source = make_pdf(b"1 0 0 rg 0 0 20 20 re f\n")
    candidate = _lock_fixture(tmp_path / "corpus", source)
    options = run.RunOptions(
        ("render",),
        (72,),
        1,
        "r" * 64,
        "l" * 64,
        tmp_path / "runs",
        engines=("pdfium", "mupdf", "poppler", "pdfjs"),
    )

    records = run._render_chunk(
        candidate,
        options,
        source=source,
        outputs={"comment": source},
        classes={0: None},
        canvases={"comment": frozenset()},
        pages=[0],
    )

    stability = [item for item in records if item["check"] == "stability"]
    drift = [item for item in records if item["tier"] == "T3"]
    assert {item["engine"] for item in stability} == set(options.engines)
    assert {item["engine"] for item in drift} == {
        "pdfium+mupdf",
        "pdfium+poppler",
        "pdfium+pdfjs",
        "mupdf+poppler",
        "mupdf+pdfjs",
        "poppler+pdfjs",
    }
    assert all(item["status"] == "PASS" for item in records)


@pytest.mark.skipif(
    shutil.which("pdftocairo") is None
    or shutil.which("node") is None
    or not _PDFJS_BUNDLE.is_file(),
    reason="optional corpus renderers are absent",
)
def test_corpus_run_records_optional_engine_identity(
    tmp_path: Path, make_pdf: Callable[..., Path]
) -> None:
    source = make_pdf(b"1 0 0 rg 0 0 20 20 re f\n")
    root = tmp_path / "corpus"
    _lock_fixture(root, source)

    path = run_corpus(
        root,
        tier="smoke",
        checks=("structure", "render"),
        jobs=1,
        max_pages_per_file=1,
        engines=("pdfium", "mupdf", "poppler", "pdfjs"),
    )
    records = [json.loads(line) for line in path.read_bytes().splitlines()]
    pages = [item for item in records if item["kind"] == "page"]
    assert records[-1]["status"] == "PASS"
    assert {item["engine"] for item in pages if item["check"] == "stability"} == {
        "pdfium",
        "mupdf",
        "poppler",
        "pdfjs",
    }
    assert len([item for item in pages if item["tier"] == "T3"]) == 24
    assert {item["engine_identity"]["name"] for item in pages if "engine_identity" in item} == {
        "pdfium",
        "mupdf",
        "poppler",
        "pdfjs",
    }
    assert (
        run_corpus(
            root,
            tier="smoke",
            checks=("structure", "render"),
            jobs=1,
            max_pages_per_file=1,
            engines=("pdfium", "mupdf", "poppler", "pdfjs"),
        )
        == path
    )


@pytest.mark.skipif(
    sys.platform != "darwin"
    or not _PDFKIT_RENDERER.is_file()
    or shutil.which("pdftocairo") is None
    or shutil.which("node") is None
    or not _PDFJS_BUNDLE.is_file(),
    reason="five local corpus renderers are absent",
)
def test_corpus_render_chunk_compares_pdfkit_with_every_engine(
    tmp_path: Path, make_pdf: Callable[..., Path]
) -> None:
    source = make_pdf(b"1 0 0 rg 0 0 20 20 re f\n")
    candidate = _lock_fixture(tmp_path / "corpus", source)
    options = run.RunOptions(
        ("render",),
        (72,),
        1,
        "r" * 64,
        "l" * 64,
        tmp_path / "runs",
        engines=("pdfium", "mupdf", "poppler", "pdfjs", "pdfkit"),
    )

    records = run._render_chunk(
        candidate,
        options,
        source=source,
        outputs={"comment": source},
        classes={0: None},
        canvases={"comment": frozenset()},
        pages=[0],
    )

    drift = [item for item in records if item["tier"] == "T3"]
    assert len(drift) == 10
    assert all(item["status"] == "PASS" for item in records)


def test_chunks_cover_every_page_once(
    tmp_path: Path, make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = _lock_fixture(tmp_path / "corpus", make_pdf(b""))
    seen: list[list[tuple[int, int]]] = []

    def chunk(  # noqa: PLR0913 - mirrors the replaced function's signature
        candidate_arg: Candidate,
        options_arg: run.RunOptions,
        *,
        source: Path,
        outputs: dict[str, Path],
        classes: dict[int, object],
        canvases: dict[str, frozenset[int]],
        pages: range,
    ) -> list[dict[str, object]]:
        seen.append([(page, dpi) for page in pages for dpi in options_arg.dpis])
        return []

    monkeypatch.setattr(run, "_render_chunk", chunk)
    monkeypatch.setattr(run, "_classes", lambda source, pages: dict.fromkeys(pages))
    options = run.RunOptions(("render",), (72, 144), None, "r" * 64, "l" * 64, tmp_path / "runs")
    run._render_pages(candidate, options, make_pdf(b""), {}, 19)

    assert [len(requests) for requests in seen] == [16, 16, 6]
    assert sorted(page for requests in seen for page, _ in requests[::2]) == list(range(19))


def test_report_lists_unstable_and_flagged_pages(tmp_path: Path) -> None:
    base = {"file_sha256": "c" * 64, "kind": "page", "page": 3, "dpi": 72, "check": "stability"}
    path = tmp_path / "run.jsonl"
    path.write_bytes(
        canonical_json({**base, "tier": "T0", "status": "UNSTABLE", "flags": []})
        + canonical_json(
            {**base, "tier": "T0", "status": "PASS", "flags": ["FONT_SUBSTITUTION", "DPI_REDUCED"]}
        )
        + canonical_json(
            {
                "file_sha256": "d" * 64,
                "kind": "document",
                "check": "structure",
                "status": "REJECTED",
                "code": "ENCRYPTED",
            }
        )
        + canonical_json(
            {"file_sha256": "d" * 64, "kind": "file_end", "check": "complete", "status": "REJECTED"}
        )
    )
    summary = build_report(path)
    assert summary["pages"] == {"UNSTABLE": 1, "FONT_SUBSTITUTION": 1, "DPI_REDUCED": 1}
    assert summary["rejections"] == {"ENCRYPTED": 1}
    assert summary["files"] == {"REJECTED": 1}
    assert summary["documents"] == {"structure:REJECTED": 1}
    assert summary["document_rejections"] == {"structure:ENCRYPTED": 1}
    assert summary["tier_counts"] == {"T0:PASS": 1, "T0:UNSTABLE": 1}
    text = path.with_suffix(".html").read_text()
    assert "UNSTABLE (1)" in text
    assert f"{'c' * 64} p3 72dpi" in text


def test_rejected_original_still_gets_stability_checks(
    tmp_path: Path, make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "corpus"
    candidate = _lock_fixture(root, make_pdf(b"1 0 0 rg 0 0 20 20 re f\n"))

    def reject(path: Path) -> object:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "fixture")

    monkeypatch.setattr(run, "inspect_document", reject)
    options = run.RunOptions(("render",), (72,), 1, "r" * 64, "l" * 64, tmp_path / "runs")
    records = run._run_file(candidate, root, options)
    statuses = {(item["check"], item["engine"]): item["status"] for item in records}
    assert statuses[("structure", "")] == "REJECTED"
    assert statuses[("stability", "pdfium")] == "PASS"
    assert statuses[("stability", "mupdf")] == "PASS"
    assert not any(item["check"] in {"noop", "comment"} for item in records)
    assert records[-1]["status"] == "REJECTED"


def test_password_protected_original_is_rejected_without_a_crash(tmp_path: Path) -> None:
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(50, 50))
    source = tmp_path / "locked.pdf"
    pdf.save(source, encryption=pikepdf.Encryption(owner="owner", user="user", R=6))
    root = tmp_path / "corpus"
    candidate = _lock_fixture(root, source)
    options = run.RunOptions(("render",), (72,), 1, "r" * 64, "l" * 64, tmp_path / "runs")

    records = run._run_file(candidate, root, options)

    statuses = {item["check"]: (item["status"], item["code"]) for item in records}
    assert statuses["structure"] == ("REJECTED", "UNSUPPORTED_ENCRYPTION")
    assert statuses["pages"] == ("REJECTED", "PasswordError")
    assert records[-1]["status"] == "REJECTED"


def test_broken_pool_files_are_retried_alone(
    tmp_path: Path, make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "corpus"
    good = _lock_fixture(root, make_pdf(b""))
    bad = Candidate("bad", "fixture", "f" * 64, 1, "test", "fixture", (), "local")
    calls: list[tuple[list[str], int]] = []

    def fake_pool(
        pending: list[Candidate], root_arg: Path, options: run.RunOptions, path: Path, jobs: int
    ) -> list[Candidate]:
        calls.append(([item.id for item in pending], jobs))
        if len(calls) == 1:
            return [bad, good]
        return [item for item in pending if item.id == "bad"]

    monkeypatch.setattr(run, "_run_pool", fake_pool)
    path = run_corpus(root, tier="smoke", checks=("structure",), jobs=2)
    assert calls == [(["one"], 2), (["bad"], 1), (["one"], 1)]
    records = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert [(item["file_sha256"], item["status"]) for item in records] == [
        ("f" * 64, "CRASH"),
        ("f" * 64, "FAIL"),
    ]
    assert records[0]["code"] == "BrokenProcessPool"


def test_pending_files_run_largest_first_with_six_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = tuple(
        Candidate(name, "fixture", digit * 64, size, "test", "fixture", (), "local")
        for name, digit, size in (("small", "a", 1), ("tie-b", "c", 5), ("tie-a", "b", 5))
    )
    calls: list[tuple[list[str], int]] = []

    def fake_pool(
        pending: list[Candidate], root_arg: Path, options: run.RunOptions, path: Path, jobs: int
    ) -> list[Candidate]:
        calls.append(([item.id for item in pending], jobs))
        return []

    monkeypatch.setattr(run, "_load_lock", lambda root, tier: (b"lock", entries))
    monkeypatch.setattr(run, "_run_pool", fake_pool)
    run_corpus(tmp_path, tier="smoke", checks=("structure",))
    assert calls == [(["tie-a", "tie-b", "small"], 6)]


def test_report_counts_engine_mismatch_as_failure(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    record = {"file_sha256": "e" * 64, "kind": "page", "page": 0, "check": "noop"}
    path.write_bytes(canonical_json({**record, "tier": "T0", "status": "ENGINE_MISMATCH"}))
    assert build_report(path)["new_failures"] == 1


def test_recolor_run_has_its_own_identity(tmp_path: Path, make_pdf: Callable[..., Path]) -> None:
    root = tmp_path / "corpus"
    _lock_fixture(root, make_pdf(b"0 0 10 10 re f\n"))

    skipped = run_corpus(root, tier="smoke", checks=("structure",), jobs=1)
    recolored = run_corpus(root, tier="smoke", checks=("structure",), jobs=1, images="recolor")

    assert skipped != recolored


@pytest.mark.parametrize("images", ["skip", "recolor"])
def test_invert_check_plans_with_the_run_image_policy(
    tmp_path: Path,
    make_pdf: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    images: ImagePolicy,
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    policies: list[str] = []

    def recording(
        path: Path, operation: Invert, policy: TransformPolicy | None = None
    ) -> TransformPlan:
        policies.append(policy.images if policy is not None else "default")
        return plan_transform(path, operation, policy)

    monkeypatch.setattr(run, "plan_transform", recording)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    run.publish_check(source, digest, None, "invert", tmp_path, images=images)

    assert policies == [images]


def test_formula_run_has_its_own_identity_and_converts_cmyk(
    tmp_path: Path, make_pdf: Callable[..., Path]
) -> None:
    root = tmp_path / "corpus"
    _lock_fixture(root, make_pdf(b"0 0 0 1 k 0 0 10 10 re f\n"))

    strict = run_corpus(root, tier="smoke", checks=("structure",), jobs=1)
    formula = run_corpus(
        root, tier="smoke", checks=("structure",), jobs=1, cmyk_conversion="formula"
    )

    assert strict != formula
    statuses = [
        {
            record["check"]: record["status"]
            for record in map(json.loads, path.read_text().splitlines())
        }
        for path in (strict, formula)
    ]
    assert [item["invert"] for item in statuses] == ["REJECTED", "PASS"]
    with pytest.raises(ValueError, match="CMYK conversion"):
        run_corpus(root, tier="smoke", checks=("structure",), cmyk_conversion="naive")  # type: ignore[arg-type]  # checks the runtime guard


def test_run_rejects_an_unknown_image_policy(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="image policy"):
        run_corpus(tmp_path, tier="smoke", checks=("structure",), images="decode")  # type: ignore[arg-type]  # checks the runtime guard


def test_run_subset_has_its_own_identity_and_rejects_unknown_files(
    tmp_path: Path, make_pdf: Callable[..., Path]
) -> None:
    root = tmp_path / "corpus"
    candidate = _lock_fixture(root, make_pdf(b"0 0 10 10 re f\n"))
    default = run_corpus(root, tier="smoke", checks=("structure",), jobs=1)
    subset = run_corpus(
        root, tier="smoke", checks=("structure",), jobs=1, subset=frozenset({candidate.sha256})
    )

    assert subset != default
    assert candidate.sha256 in subset.read_text()
    with pytest.raises(ValueError, match="subset"):
        run_corpus(root, tier="smoke", checks=("structure",), jobs=1, subset=frozenset({"0" * 64}))
    with pytest.raises(ValueError, match="subset"):
        run_corpus(root, tier="smoke", checks=("structure",), jobs=1, subset=frozenset())


def test_sha_file_ignores_comments_and_rejects_invalid_hashes(tmp_path: Path) -> None:
    listing = tmp_path / "files.txt"
    listing.write_text(f"# rerun\n{'A' * 64}  # upper case\n\n{'b' * 64}\n", encoding="utf-8")

    assert run.read_sha_file(listing) == frozenset({"a" * 64, "b" * 64})
    listing.write_text("not-a-hash\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid SHA-256"):
        run.read_sha_file(listing)
