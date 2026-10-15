import argparse
import hashlib
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from nvert.services.pdf_v2.inspect import InspectionError, inspect_document
from nvert.services.pdf_v2.publish import PublicationError, publish_comment_probe
from nvert.services.pdf_v2.verify import VerificationError
from nvert.services.pdf_v2.writer import WriterError
from nvert_qa.classify import classify_page
from nvert_qa.corpus.store import Candidate, CorpusError, ObjectStore, canonical_json, load_pool
from nvert_qa.engines import RenderedPage, environment_fingerprint
from nvert_qa.oracle import TierResult, geometry_tier, identity_tier
from nvert_qa.render import RenderError, render_isolated
from nvert_qa.report import artifact_key, save_images


@dataclass(frozen=True, slots=True)
class RunOptions:
    """Fix all inputs that affect one resumable corpus run."""

    checks: tuple[str, ...]
    dpis: tuple[int, ...]
    max_pages_per_file: int | None
    run_sha256: str
    lock_sha256: str
    artifacts: Path


def _error_code(error: Exception) -> str:
    code = getattr(error, "code", None)
    return code if isinstance(code, str) else type(error).__name__


def _load_lock(root: Path, tier: str) -> tuple[bytes, tuple[Candidate, ...]]:
    try:
        data = (root / "lock.json").read_bytes()
        payload = json.loads(data)
        pool_data = (root / "pool.json").read_bytes()
        if (
            payload["schema_version"] != 1
            or payload["tier"] != tier
            or payload["pool_sha256"] != hashlib.sha256(pool_data).hexdigest()
        ):
            raise ValueError("lock does not match the requested pool and tier")
        pool = {item.sha256: item for item in load_pool(root)}
        entries = tuple(
            Candidate(**{**item, "features": tuple(item["features"])})
            for item in payload["entries"]
        )
        if any(pool.get(item.sha256) != item for item in entries):
            raise ValueError("lock contains an unknown or changed PDF")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise CorpusError("LOCK_INVALID", "cannot use corpus lock") from error
    return data, entries


def _code_identity() -> dict[str, str]:
    repository = Path(__file__).resolve().parents[3]
    executable = shutil.which("git")
    if executable is None:
        raise CorpusError("RUN_INVALID", "git is required for run identity")
    process = subprocess.run(  # noqa: S603 - resolved executable and read-only command
        [executable, "rev-parse", "HEAD"],
        cwd=repository,
        capture_output=True,
        text=True,
        check=True,
    )
    digest = hashlib.sha256()
    for folder in (repository / "qa/nvert_qa", repository / "src/nvert/services/pdf_v2"):
        for path in sorted(folder.rglob("*.py")):
            digest.update(str(path.relative_to(repository)).encode())
            digest.update(path.read_bytes())
    return {"git_revision": process.stdout.strip(), "code_sha256": digest.hexdigest()}


def _record(  # noqa: PLR0913 - each explicit field is persisted in the JSONL schema
    candidate: Candidate,
    options: RunOptions,
    *,
    kind: str,
    page: int,
    check: str,
    tier: str,
    engine: str = "",
    dpi: int = 0,
    status: str,
    code: str = "",
    result: TierResult | None = None,
    rendered: RenderedPage | None = None,
    flags: tuple[str, ...] = (),
    artifacts: dict[str, str] | None = None,
) -> dict[str, object]:
    if rendered is not None and rendered.requested_dpi is not None:
        flags = (*flags, "DPI_REDUCED")
    item: dict[str, object] = {
        "schema_version": 1,
        "run_sha256": options.run_sha256,
        "lock_sha256": options.lock_sha256,
        "file_sha256": candidate.sha256,
        "source": candidate.source,
        "kind": kind,
        "page": page,
        "check": check,
        "tier": tier,
        "engine": engine,
        "dpi": dpi,
        "status": status,
        "code": code,
        "flags": flags,
    }
    if result is not None:
        item.update(
            {
                "failing_pixels": result.failing_pixels,
                "max_delta": result.max_delta,
                "failure_boxes": result.boxes,
                "reason": result.reason,
            }
        )
    if rendered is not None:
        item["engine_identity"] = rendered.identity.as_dict()
    if artifacts is not None:
        item["artifacts"] = artifacts
    return item


def _render_operation(  # noqa: PLR0913 - page comparison needs its snapshots and labels
    candidate: Candidate,
    options: RunOptions,
    output: bytes,
    *,
    page: int,
    check: str,
    engine: str,
    dpi: int,
    original_render: RenderedPage,
    flags: tuple[str, ...],
) -> list[dict[str, object]]:
    try:
        output_render = render_isolated(output, engine, page, dpi)
    except RenderError as error:
        return [
            _record(
                candidate,
                options,
                kind="page",
                page=page,
                check=check,
                tier="render",
                engine=engine,
                dpi=dpi,
                status="FAIL",
                code=error.code,
                flags=flags,
            )
        ]
    results = (
        identity_tier(original_render, output_render),
        geometry_tier(original_render, output_render),
    )
    records = []
    for result in results:
        images = None
        if result.status == "FAIL":
            key = artifact_key(candidate.sha256, page, check, result.tier, engine, dpi)
            images = save_images(options.artifacts, key, original_render, output_render)
        records.append(
            _record(
                candidate,
                options,
                kind="page",
                page=page,
                check=check,
                tier=result.tier,
                engine=engine,
                dpi=dpi,
                status=result.status,
                result=result,
                rendered=output_render,
                flags=flags,
                artifacts=images,
            )
        )
    return records


def _render_page(
    candidate: Candidate,
    options: RunOptions,
    source: bytes,
    outputs: dict[str, bytes],
    page: int,
) -> list[dict[str, object]]:
    records = []
    page_class = classify_page(source, page)
    flags = ("FONT_SUBSTITUTION",) if page_class.font_substitution else ()
    for dpi in options.dpis:
        for engine in ("pdfium", "mupdf"):
            try:
                original = render_isolated(source, engine, page, dpi)
                repeat = render_isolated(source, engine, page, dpi)
            except RenderError as error:
                records.append(
                    _record(
                        candidate,
                        options,
                        kind="page",
                        page=page,
                        check="stability",
                        tier="T0",
                        engine=engine,
                        dpi=dpi,
                        status="RENDER_UNAVAILABLE",
                        code=error.code,
                        flags=flags,
                    )
                )
                continue
            stable = identity_tier(original, repeat)
            if stable.status != "PASS":
                records.append(
                    _record(
                        candidate,
                        options,
                        kind="page",
                        page=page,
                        check="stability",
                        tier="T0",
                        engine=engine,
                        dpi=dpi,
                        status="UNSTABLE",
                        result=stable,
                        rendered=original,
                        flags=flags,
                    )
                )
                continue
            records.append(
                _record(
                    candidate,
                    options,
                    kind="page",
                    page=page,
                    check="stability",
                    tier="T0",
                    engine=engine,
                    dpi=dpi,
                    status="PASS",
                    result=stable,
                    rendered=original,
                    flags=flags,
                )
            )
            for check, output in outputs.items():
                records.extend(
                    _render_operation(
                        candidate,
                        options,
                        output,
                        page=page,
                        check=check,
                        engine=engine,
                        dpi=dpi,
                        original_render=original,
                        flags=flags,
                    )
                )
    return records


def _run_file(candidate: Candidate, root: Path, options: RunOptions) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    store = ObjectStore(root)
    try:
        source_path = store.verify(candidate.sha256, candidate.size)
        inventory = inspect_document(source_path)
        records.append(
            _record(
                candidate,
                options,
                kind="document",
                page=-1,
                check="inventory",
                tier="structure",
                status="PASS",
            )
        )
        with tempfile.TemporaryDirectory(prefix="nvert-qa-output-") as directory:
            folder = Path(directory)
            noop = folder / "noop.pdf"
            publish_comment_probe(source_path, noop, candidate.sha256, None)
            outputs = {"noop": noop.read_bytes()}
            records.append(
                _record(
                    candidate,
                    options,
                    kind="document",
                    page=-1,
                    check="noop",
                    tier="structure",
                    status="PASS",
                )
            )
            edited = next(
                (content.streams[0] for content in inventory.page_contents if content.streams), None
            )
            if edited is not None:
                try:
                    probe = folder / "comment.pdf"
                    publish_comment_probe(source_path, probe, candidate.sha256, edited)
                    outputs["comment"] = probe.read_bytes()
                    records.append(
                        _record(
                            candidate,
                            options,
                            kind="document",
                            page=-1,
                            check="comment",
                            tier="structure",
                            status="PASS",
                        )
                    )
                except (PublicationError, WriterError, VerificationError) as error:
                    records.append(
                        _record(
                            candidate,
                            options,
                            kind="document",
                            page=-1,
                            check="comment",
                            tier="structure",
                            status="REJECTED",
                            code=_error_code(error),
                        )
                    )
            if "render" in options.checks:
                source = source_path.read_bytes()
                page_limit = options.max_pages_per_file or inventory.page_count
                for page in range(min(inventory.page_count, page_limit)):
                    records.extend(_render_page(candidate, options, source, outputs, page))
    except (
        CorpusError,
        InspectionError,
        PublicationError,
        WriterError,
        VerificationError,
    ) as error:
        records.append(
            _record(
                candidate,
                options,
                kind="document",
                page=-1,
                check="structure",
                tier="structure",
                status="REJECTED",
                code=_error_code(error),
            )
        )
    except Exception as error:  # noqa: BLE001 - corpus failures are reported per file
        records.append(
            _record(
                candidate,
                options,
                kind="document",
                page=-1,
                check="worker",
                tier="structure",
                status="CRASH",
                code=type(error).__name__,
            )
        )
    status = "PASS" if all(item["status"] == "PASS" for item in records) else "REJECTED"
    if any(item["status"] in {"FAIL", "CRASH"} for item in records):
        status = "FAIL"
    records.append(
        _record(
            candidate,
            options,
            kind="file_end",
            page=-1,
            check="complete",
            tier="run",
            status=status,
        )
    )
    return records


def _existing_records(path: Path, run_sha256: str) -> set[str]:
    if not path.exists():
        return set()
    data = path.read_bytes()
    complete = data[: data.rfind(b"\n") + 1] if not data.endswith(b"\n") else data
    records = [json.loads(line) for line in complete.splitlines()]
    if any(item.get("run_sha256") != run_sha256 for item in records):
        raise CorpusError("RUN_INVALID", "existing records have a different run identity")
    last_end = max(
        (index for index, item in enumerate(records) if item.get("kind") == "file_end"),
        default=-1,
    )
    valid = b"".join(canonical_json(item) for item in records[: last_end + 1])
    if valid != data:
        path.write_bytes(valid)
    return {
        str(item["file_sha256"])
        for item in records[: last_end + 1]
        if item.get("kind") == "file_end"
    }


def _append_records(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as stream:
        for item in records:
            stream.write(canonical_json(item))
        stream.flush()
        os.fsync(stream.fileno())


def run_corpus(
    root: Path,
    *,
    tier: str,
    checks: tuple[str, ...],
    jobs: int = 2,
    max_pages_per_file: int | None = None,
) -> Path:
    """Run resumable structural and render checks on a selected corpus."""
    if not checks or set(checks) - {"structure", "render"} or jobs <= 0:
        raise ValueError("invalid checks or worker count")
    if max_pages_per_file is not None and max_pages_per_file <= 0:
        raise ValueError("page limit must be positive")
    lock, entries = _load_lock(root, tier)
    lock_sha256 = hashlib.sha256(lock).hexdigest()
    dpis = (72, 144) if tier == "smoke" else (144,)
    identity = {
        "lock_sha256": lock_sha256,
        "code": _code_identity(),
        "renderers": environment_fingerprint() if "render" in checks else {},
        "checks": sorted(set(checks)),
        "dpis": dpis if "render" in checks else (),
        "max_pages_per_file": max_pages_per_file,
    }
    run_sha256 = hashlib.sha256(canonical_json(identity)).hexdigest()
    path = root / "runs" / f"{run_sha256}.jsonl"
    options = RunOptions(checks, dpis, max_pages_per_file, run_sha256, lock_sha256, path.parent)
    completed = _existing_records(path, run_sha256)
    pending = [item for item in entries if item.sha256 not in completed]
    if not pending:
        return path
    with ProcessPoolExecutor(
        max_workers=jobs, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        futures = {pool.submit(_run_file, item, root, options): item for item in pending}
        for future in as_completed(futures):
            candidate = futures[future]
            try:
                records = future.result()
            except Exception as error:  # noqa: BLE001 - process crash is a corpus result
                records = [
                    _record(
                        candidate,
                        options,
                        kind="document",
                        page=-1,
                        check="worker",
                        tier="structure",
                        status="CRASH",
                        code=type(error).__name__,
                    ),
                    _record(
                        candidate,
                        options,
                        kind="file_end",
                        page=-1,
                        check="complete",
                        tier="run",
                        status="FAIL",
                    ),
                ]
            _append_records(path, records)
    return path


def main() -> None:
    """Run local qualification for the selected corpus lock."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus-dir", type=Path, default=Path.home() / ".cache/nvert-corpus")
    parser.add_argument("--tier", choices=("smoke", "full"), default="smoke")
    parser.add_argument("--checks", default="structure,render")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--max-pages-per-file", type=int)
    args = parser.parse_args()
    try:
        path = run_corpus(
            args.corpus_dir,
            tier=args.tier,
            checks=tuple(args.checks.split(",")),
            jobs=args.jobs,
            max_pages_per_file=args.max_pages_per_file,
        )
    except (CorpusError, ValueError) as error:
        code = error.code if isinstance(error, CorpusError) else "RUN_INVALID"
        print(f"{code}: {error}", file=sys.stderr)  # noqa: T201 - local CLI diagnostic
        raise SystemExit(1) from error
    print(path)  # noqa: T201 - local CLI output path


if __name__ == "__main__":
    main()
