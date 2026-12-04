import argparse
import hashlib
import importlib.metadata
import json
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from contextlib import closing, contextmanager
from dataclasses import dataclass
from io import BytesIO
from itertools import combinations
from pathlib import Path

import pikepdf
from nvert_native import _core

from nvert.services.pdf.errors import PdfError
from nvert.services.pdf.inspect import inspect_document
from nvert.services.pdf.operations import CmykConversion, ImagePolicy, Invert, TransformPolicy
from nvert.services.pdf.planner import plan_transform
from nvert.services.pdf.publish import apply_transform, publish_comment_probe
from nvert.services.pdf.types import DocumentInventory, ObjectRef
from nvert_qa.classify import PageClass, classify_pages
from nvert_qa.corpus.store import (
    CORPUS_TIERS,
    DEFAULT_CORPUS_DIR,
    Candidate,
    CorpusError,
    ObjectStore,
    canonical_json,
    load_pool,
)
from nvert_qa.engines import (
    ENGINE_NAMES,
    OPTIONAL_ENGINE_NAMES,
    RenderedPage,
    selected_environment_fingerprint,
)
from nvert_qa.oracle import TierResult, color_tier, drift_tier, geometry_tier, identity_tier
from nvert_qa.render import RenderError, RenderPolicy, RenderResult, render_batch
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
    images: ImagePolicy = "skip"
    engines: tuple[str, ...] = ENGINE_NAMES
    cmyk_conversion: CmykConversion = "profile"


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
    for folder in (
        repository / "qa/nvert_qa",
        repository / "src/nvert/services/pdf",
        repository / "packages/nvert-native/src/nvert_native",
    ):
        for path in sorted(folder.rglob("*")):
            if path.suffix not in {".py", ".cc", ".h"}:
                continue
            digest.update(str(path.relative_to(repository)).encode())
            digest.update(path.read_bytes())
    for name in ("qa/tolerances.toml", "pyproject.toml", "uv.lock"):
        path = repository / name
        digest.update(name.encode())
        digest.update(path.read_bytes())
    return {
        "git_revision": process.stdout.strip(),
        "code_sha256": digest.hexdigest(),
        "native_extension_sha256": hashlib.sha256(Path(_core.__file__).read_bytes()).hexdigest(),
        "pikepdf_version": importlib.metadata.version("pikepdf"),
        "pypdf_version": importlib.metadata.version("pypdf"),
        "pyhanko_version": importlib.metadata.version("pyhanko"),
    }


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
    reason: str = "",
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
    if reason:
        item["reason"] = reason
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


# Oracle tiers per rendered output. The no-op output is byte-identical to the source, so it is
# checked structurally instead of rendered. Inversion adds a canvas to some pages.
_OUTPUT_TIERS: dict[str, tuple[str, ...]] = {
    "comment": ("T0", "T1", "T3"),
    "invert": ("T1", "T2", "T3"),
}
_PASSING = frozenset({"PASS", "SKIPPED"})
# pikepdf's PasswordError does not derive from PdfError.
_PIKEPDF_OPEN_ERRORS = (pikepdf.PdfError, pikepdf.PasswordError)
# A comparison between renders of different identities is a broken run, not a pass.
_FAILING = frozenset(
    {"FAIL", "CRASH", "ENGINE_MISMATCH", "RENDER_UNAVAILABLE", "UNSTABLE", "TIMEOUT"}
)
DEFAULT_JOBS = 6
_SHA256_HEX_LENGTH = 64

type _Renders = dict[str, list[RenderResult]]


@dataclass(frozen=True, slots=True)
class _PageRun:
    candidate: Candidate
    options: RunOptions
    page: int
    dpi: int
    flags: tuple[str, ...]

    def record(  # noqa: PLR0913 - mirrors the persisted page record fields
        self,
        *,
        check: str,
        tier: str,
        status: str,
        engine: str = "",
        code: str = "",
        result: TierResult | None = None,
        rendered: RenderedPage | None = None,
        artifacts: dict[str, str] | None = None,
        reason: str = "",
    ) -> dict[str, object]:
        return _record(
            self.candidate,
            self.options,
            kind="page",
            page=self.page,
            check=check,
            tier=tier,
            engine=engine,
            dpi=self.dpi,
            status=status,
            code=code,
            result=result,
            rendered=rendered,
            flags=self.flags,
            artifacts=artifacts,
            reason=reason,
        )

    def compared(
        self,
        check: str,
        engine: str,
        result: TierResult,
        pair: tuple[RenderedPage, RenderedPage],
    ) -> dict[str, object]:
        images = None
        if result.status == "FAIL":
            key = artifact_key(
                self.candidate.sha256, self.page, check, result.tier, engine, self.dpi
            )
            images = save_images(self.options.artifacts, key, *pair)
        return self.record(
            check=check,
            tier=result.tier,
            status=result.status,
            engine=engine,
            result=result,
            rendered=pair[1],
            artifacts=images,
        )


def _stable_original(
    run: _PageRun, engine: str, original: RenderResult, repeat: RenderResult
) -> tuple[RenderedPage | None, dict[str, object]]:
    if isinstance(original, RenderError) or isinstance(repeat, RenderError):
        error = next(item for item in (original, repeat) if isinstance(item, RenderError))
        return None, run.record(
            check="stability",
            tier="T0",
            status="RENDER_UNAVAILABLE",
            engine=engine,
            code=error.code,
            reason=str(error),
        )
    stable = identity_tier(original, repeat)
    if stable.status != "PASS":
        return None, run.record(
            check="stability",
            tier="T0",
            status="UNSTABLE",
            engine=engine,
            result=stable,
            rendered=original,
        )
    return original, run.record(
        check="stability", tier="T0", status="PASS", engine=engine, result=stable, rendered=original
    )


def _compare_output(
    run: _PageRun,
    check: str,
    rendered_outputs: dict[str, RenderResult],
    originals: dict[str, RenderedPage],
    *,
    canvas: bool = False,
) -> list[dict[str, object]]:
    tiers = _OUTPUT_TIERS[check]
    records: list[dict[str, object]] = []
    outputs: dict[str, RenderedPage] = {}
    for engine, original in originals.items():
        rendered = rendered_outputs[engine]
        if isinstance(rendered, RenderError):
            records.append(
                run.record(
                    check=check,
                    tier="render",
                    status="FAIL",
                    engine=engine,
                    code=rendered.code,
                    reason=str(rendered),
                )
            )
            continue
        outputs[engine] = rendered
        pair = (original, rendered)
        if "T0" in tiers:
            records.append(run.compared(check, engine, identity_tier(*pair), pair))
        if "T1" in tiers:
            result = geometry_tier(
                *pair, background_added=canvas, require_coverage=check == "invert"
            )
            records.append(run.compared(check, engine, result, pair))
        if "T2" in tiers:
            # Only independently classified simple pages must match; others are observed.
            observe = "SIMPLE" not in run.flags
            result = color_tier(*pair, canvas=True, exclude_edges=True, observe=observe)
            records.append(run.compared(check, engine, result, pair))
    if "T3" in tiers:
        records.extend(_drift_records(run, check, originals, outputs))
    return records


def _drift_records(
    run: _PageRun,
    check: str,
    originals: dict[str, RenderedPage],
    outputs: dict[str, RenderedPage],
) -> list[dict[str, object]]:
    records = []
    for first, second in combinations(run.options.engines, 2):
        pair_name = f"{first}+{second}"
        if first in outputs and second in outputs:
            result = drift_tier(
                originals[first], outputs[first], originals[second], outputs[second]
            )
            records.append(
                run.compared(check, pair_name, result, (originals[first], outputs[first]))
            )
        else:
            missing = ",".join(sorted({first, second} - set(outputs)))
            records.append(
                run.record(
                    check=check,
                    tier="T3",
                    status="SKIPPED",
                    engine=pair_name,
                    code=f"NO_RENDER:{missing}",
                )
            )
    return records


def _page_flags(page_class: PageClass | None) -> tuple[str, ...]:
    if page_class is None:
        return ("class:unreadable",)
    flags = ("SIMPLE",) if page_class.simple else tuple(f"class:{r}" for r in page_class.reasons)
    return (*flags, "FONT_SUBSTITUTION") if page_class.font_substitution else flags


def _render_all(
    source: Path, requests: list[tuple[int, int]], engines: tuple[str, ...]
) -> _Renders:
    renders: _Renders = {}
    for engine in engines:
        try:
            renders[engine] = render_batch(source, engine, requests)
        except RenderError as error:
            renders[engine] = [error] * len(requests)
    return renders


def canvas_pages(source: bytes, output: bytes) -> frozenset[int]:
    """Return the pages whose output runs a new first content stream, the added canvas."""
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(output)) as after:
        known = set(before.get_xref_table())
        added = set()
        for index, page in enumerate(after.pages):
            contents = page.obj.get("/Contents")
            first = contents[0] if isinstance(contents, pikepdf.Array) and contents else contents
            if (
                isinstance(first, pikepdf.Object)
                and first.is_indirect
                and first.objgen not in known
            ):
                added.add(index)
        return frozenset(added)


def _render_chunk(  # noqa: PLR0913 - one chunk of one file's render qualification
    candidate: Candidate,
    options: RunOptions,
    *,
    source: Path,
    outputs: dict[str, Path],
    classes: dict[int, PageClass | None],
    canvases: Mapping[str, frozenset[int]],
    pages: Sequence[int],
) -> list[dict[str, object]]:
    requests = [(page, dpi) for page in pages for dpi in options.dpis]
    # The repeat runs in separate worker processes, so stability covers process-level state.
    originals = _render_all(source, requests, options.engines)
    repeats = _render_all(source, requests, options.engines)
    rendered_outputs = {
        check: _render_all(path, requests, options.engines) for check, path in outputs.items()
    }
    records: list[dict[str, object]] = []
    for index, (page, dpi) in enumerate(requests):
        run = _PageRun(candidate, options, page, dpi, _page_flags(classes[page]))
        stable: dict[str, RenderedPage] = {}
        for engine in options.engines:
            original, record = _stable_original(
                run, engine, originals[engine][index], repeats[engine][index]
            )
            records.append(record)
            if original is not None:
                stable[engine] = original
        for check, renders in rendered_outputs.items():
            current = {engine: renders[engine][index] for engine in options.engines}
            canvas = page in canvases[check]
            records.extend(_compare_output(run, check, current, stable, canvas=canvas))
    return records


def _classes(source: bytes, pages: Sequence[int]) -> dict[int, PageClass | None]:
    try:
        return dict(classify_pages(source, pages))
    except _PIKEPDF_OPEN_ERRORS:
        return dict.fromkeys(pages)


def _render_pages(
    candidate: Candidate,
    options: RunOptions,
    source: Path,
    outputs: dict[str, Path],
    page_count: int,
) -> list[dict[str, object]]:
    pages = range(min(page_count, options.max_pages_per_file or page_count))
    if not pages:
        return []
    original = source.read_bytes()
    classes = _classes(original, pages)
    # Parsed once per file: every chunk reads the same outputs.
    canvases = {check: canvas_pages(original, path.read_bytes()) for check, path in outputs.items()}
    size = RenderPolicy().batch_pages
    records: list[dict[str, object]] = []
    for start in range(0, len(pages), size):
        chunk = pages[start : start + size]
        records.extend(
            _render_chunk(
                candidate,
                options,
                source=source,
                outputs=outputs,
                classes=classes,
                canvases=canvases,
                pages=chunk,
            )
        )
    return records


def comment_target(inventory: DocumentInventory) -> ObjectRef | None:
    """Return the first page content stream that the comment probe edits."""
    return next(
        (content.streams[0] for content in inventory.page_contents if content.streams), None
    )


def publish_check(  # noqa: PLR0913 - the color policies apply only to the invert check
    source: Path,
    sha256: str,
    inventory: DocumentInventory | None,
    check: str,
    folder: Path,
    *,
    images: ImagePolicy = "skip",
    cmyk_conversion: CmykConversion = "profile",
) -> Path:
    """Publish the no-op, comment-probe, or inverted output that a corpus check compares."""
    if check not in {"noop", "comment", "invert"}:
        raise ValueError(f"unknown publication check: {check}")
    if check == "invert":
        destination = folder / "invert.pdf"
        policy = TransformPolicy(images=images, cmyk_conversion=cmyk_conversion)
        plan = plan_transform(source, Invert(), policy)
        if plan.input_sha256 != sha256:
            raise CorpusError("SOURCE_CHANGED", "corpus file differs from its recorded hash")
        if plan.rejected:
            raise TransformRejectedError(plan.blockers[0].code)
        if plan.unchanged:
            raise TransformRejectedError("UNCHANGED")
        apply_transform(source, plan, destination)
        return destination
    if inventory is None:
        raise ValueError("no-op and comment checks need the inventory")
    edited = comment_target(inventory) if check == "comment" else None
    if check == "comment" and edited is None:
        raise ValueError("document has no content stream to edit")
    destination = folder / f"{check}.pdf"
    publish_comment_probe(source, destination, sha256, edited)
    return destination


def _document(  # noqa: PLR0913 - mirrors the persisted document record fields
    candidate: Candidate,
    options: RunOptions,
    check: str,
    status: str,
    *,
    code: str = "",
    reason: str = "",
) -> dict[str, object]:
    return _record(
        candidate,
        options,
        kind="document",
        page=-1,
        check=check,
        tier="structure",
        status=status,
        code=code,
        reason=reason,
    )


def _rejection(
    candidate: Candidate, options: RunOptions, check: str, error: Exception
) -> dict[str, object]:
    return _document(candidate, options, check, "REJECTED", code=_error_code(error))


class TransformRejectedError(Exception):
    """Report that a planned transformation produced no rendered output."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _publish_invert(
    candidate: Candidate,
    options: RunOptions,
    source_path: Path,
    folder: Path,
    records: list[dict[str, object]],
) -> Path | None:
    try:
        output = publish_check(
            source_path,
            candidate.sha256,
            None,
            "invert",
            folder,
            images=options.images,
            cmyk_conversion=options.cmyk_conversion,
        )
    except TransformRejectedError as error:
        status = "PASS" if error.code == "UNCHANGED" else "REJECTED"
        records.append(_document(candidate, options, "invert", status, code=error.code))
        return None
    except PdfError as error:
        records.append(_rejection(candidate, options, "invert", error))
        return None
    records.append(_document(candidate, options, "invert", "PASS"))
    return output


def _publish_outputs(
    candidate: Candidate,
    options: RunOptions,
    source_path: Path,
    folder: Path,
    records: list[dict[str, object]],
) -> tuple[int | None, dict[str, Path]]:
    """Inspect and publish the checked outputs; return the page count and rendered outputs."""
    outputs: dict[str, Path] = {}
    try:
        inventory = inspect_document(source_path)
        records.append(_document(candidate, options, "inventory", "PASS"))
        noop = publish_check(source_path, candidate.sha256, inventory, "noop", folder)
    except (CorpusError, PdfError) as error:
        records.append(_rejection(candidate, options, "structure", error))
        return None, outputs
    identical = noop.read_bytes() == source_path.read_bytes()
    records.append(
        _document(
            candidate,
            options,
            "noop",
            "PASS" if identical else "FAIL",
            reason="byte-identical" if identical else "no-op output differs from source",
        )
    )
    if comment_target(inventory) is not None:
        try:
            outputs["comment"] = publish_check(
                source_path, candidate.sha256, inventory, "comment", folder
            )
            records.append(_document(candidate, options, "comment", "PASS"))
        except PdfError as error:
            records.append(_rejection(candidate, options, "comment", error))
    inverted = _publish_invert(candidate, options, source_path, folder, records)
    if inverted is not None:
        outputs["invert"] = inverted
    return inventory.page_count, outputs


def _fallback_page_count(source: bytes) -> int:
    """Count pages with pikepdf so a rejected original still gets stability checks."""
    with pikepdf.open(BytesIO(source)) as pdf:
        return len(pdf.pages)


def _run_file(candidate: Candidate, root: Path, options: RunOptions) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    store = ObjectStore(root)
    try:
        source_path = store.verify(candidate.sha256, candidate.size)
        with tempfile.TemporaryDirectory(prefix="nvert-qa-output-") as directory:
            page_count, outputs = _publish_outputs(
                candidate, options, source_path, Path(directory), records
            )
            if "render" in options.checks:
                if page_count is None:
                    try:
                        page_count = _fallback_page_count(source_path.read_bytes())
                    except _PIKEPDF_OPEN_ERRORS as error:
                        records.append(
                            _document(
                                candidate, options, "pages", "REJECTED", code=_error_code(error)
                            )
                        )
                        page_count = 0
                records.extend(_render_pages(candidate, options, source_path, outputs, page_count))
    except CorpusError as error:
        records.append(_rejection(candidate, options, "structure", error))
    except Exception as error:  # noqa: BLE001 - corpus failures are reported per file
        records.append(_document(candidate, options, "worker", "CRASH", code=type(error).__name__))
    status = "PASS" if all(item["status"] in _PASSING for item in records) else "REJECTED"
    if any(item["status"] in _FAILING for item in records):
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


def _indexed_completed(path: Path, run_sha256: str) -> set[str] | None:
    index = path.with_suffix(".sqlite3")
    if not index.exists():
        return None
    try:
        with closing(sqlite3.connect(index)) as connection:
            row = connection.execute("SELECT run_sha256, offset, last_line FROM state").fetchone()
            # A longer log can contain completed files synced before an index update failed.
            if row is None or row[0] != run_sha256 or row[1] != path.stat().st_size:
                return None
            with path.open("rb") as stream:
                stream.seek(row[1] - len(row[2]))
                if stream.read(len(row[2])) != row[2]:
                    return None
            return {item[0] for item in connection.execute("SELECT file_sha256 FROM completed")}
    except OSError, sqlite3.DatabaseError, TypeError, ValueError:
        return None


def _scan_completed(path: Path, run_sha256: str) -> tuple[set[str], int, bytes]:
    completed: set[str] = set()
    last_end = 0
    last_line = b""
    with path.open("r+b") as stream:
        while line := stream.readline():
            if not line.endswith(b"\n"):
                break
            try:
                record = json.loads(line)
            except (ValueError, TypeError) as error:
                raise CorpusError("RUN_INVALID", "existing run has an invalid record") from error
            if not isinstance(record, dict) or record.get("run_sha256") != run_sha256:
                raise CorpusError("RUN_INVALID", "existing records have a different run identity")
            if record.get("kind") == "file_end":
                completed.add(str(record["file_sha256"]))
                last_end = stream.tell()
                last_line = line
        stream.truncate(last_end)
    return completed, last_end, last_line


def _write_index(
    path: Path, run_sha256: str, completed: set[str], offset: int, line: bytes
) -> None:
    index = path.with_suffix(".sqlite3")
    index.unlink(missing_ok=True)
    with closing(sqlite3.connect(index)) as connection, connection:
        connection.execute("CREATE TABLE state (run_sha256 TEXT, offset INTEGER, last_line BLOB)")
        connection.execute("CREATE TABLE completed (file_sha256 TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO state VALUES (?, ?, ?)", (run_sha256, offset, line))
        connection.executemany(
            "INSERT INTO completed VALUES (?)", ((item,) for item in sorted(completed))
        )


def _existing_records(path: Path, run_sha256: str) -> set[str]:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    indexed = _indexed_completed(path, run_sha256)
    if indexed is not None:
        return indexed
    completed, offset, line = _scan_completed(path, run_sha256)
    _write_index(path, run_sha256, completed, offset, line)
    return completed


def _append_records(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = b"".join(canonical_json(item) for item in records)
    with path.open("ab") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
        offset = stream.tell()
    final = records[-1]
    with closing(sqlite3.connect(path.with_suffix(".sqlite3"))) as connection, connection:
        connection.execute(
            "UPDATE state SET offset = ?, last_line = ?", (offset, canonical_json(final))
        )
        connection.execute(
            "INSERT OR REPLACE INTO completed VALUES (?)", (str(final["file_sha256"]),)
        )


def _crash_records(candidate: Candidate, options: RunOptions, code: str) -> list[dict[str, object]]:
    return [
        _document(candidate, options, "worker", "CRASH", code=code),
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


def _run_pool(
    pending: list[Candidate], root: Path, options: RunOptions, path: Path, jobs: int
) -> list[Candidate]:
    """Append each finished file and return files whose worker pool broke."""
    broken: list[Candidate] = []
    with ProcessPoolExecutor(
        max_workers=jobs, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        futures = {pool.submit(_run_file, item, root, options): item for item in pending}
        for future in as_completed(futures):
            candidate = futures[future]
            try:
                records = future.result()
            except BrokenProcessPool:
                # One dead worker fails every unfinished future in the pool.
                broken.append(candidate)
                continue
            except Exception as error:  # noqa: BLE001 - process failure is a corpus result
                records = _crash_records(candidate, options, type(error).__name__)
            _append_records(path, records)
    return sorted(broken, key=lambda item: item.sha256)


@contextmanager
def _run_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the lock database separate from the replaceable resume index.
    with closing(sqlite3.connect(path.with_suffix(".lock.sqlite3"), timeout=0)) as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise CorpusError("RUN_BUSY", f"run {path.stem} is already active") from error
            raise
        yield


def run_corpus(  # noqa: PLR0913 - one argument per run identity field
    root: Path,
    *,
    tier: str,
    checks: tuple[str, ...],
    jobs: int = DEFAULT_JOBS,
    max_pages_per_file: int | None = None,
    images: ImagePolicy = "skip",
    engines: tuple[str, ...] = ENGINE_NAMES,
    cmyk_conversion: CmykConversion = "profile",
    subset: frozenset[str] | None = None,
) -> Path:
    """Run resumable structural and render checks on a selected corpus."""
    _validate_run_options(checks, jobs, max_pages_per_file, images, engines)
    if cmyk_conversion not in ("profile", "formula"):
        raise ValueError("CMYK conversion must be profile or formula")
    lock, entries = _load_lock(root, tier)
    entries = _subset_entries(entries, subset)
    lock_sha256 = hashlib.sha256(lock).hexdigest()
    dpis = (72, 144) if tier == "smoke" else (144,)
    identity: dict[str, object] = {
        "lock_sha256": lock_sha256,
        "code": _code_identity(),
        "renderers": selected_environment_fingerprint(engines) if "render" in checks else {},
        "checks": sorted(set(checks)),
        "dpis": dpis if "render" in checks else (),
        "max_pages_per_file": max_pages_per_file,
    }
    identity.update(_optional_identity(images, engines, cmyk_conversion, subset))
    run_sha256 = hashlib.sha256(canonical_json(identity)).hexdigest()
    path = root / "runs" / f"{run_sha256}.jsonl"
    options = RunOptions(
        checks,
        dpis,
        max_pages_per_file,
        run_sha256,
        lock_sha256,
        path.parent,
        images,
        engines,
        cmyk_conversion,
    )
    with _run_lock(path):
        completed = _existing_records(path, run_sha256)
        # Largest files first, so a huge file does not start last and form the tail of the run.
        pending = sorted(
            (item for item in entries if item.sha256 not in completed),
            key=lambda item: (-item.size, item.sha256),
        )
        if not pending:
            return path
        suspects = _run_pool(pending, root, options, path, jobs)
        for candidate in suspects:
            # Retry files alone to identify which file killed a worker.
            for retried in _run_pool([candidate], root, options, path, 1):
                _append_records(path, _crash_records(retried, options, "BrokenProcessPool"))
    return path


def _subset_entries(
    entries: tuple[Candidate, ...], subset: frozenset[str] | None
) -> tuple[Candidate, ...]:
    """Keep the lock entries a file subset names; every named file must be in the lock."""
    if subset is None:
        return entries
    if not subset or subset - {item.sha256 for item in entries}:
        raise ValueError("the file subset must name files of the selected lock")
    return tuple(item for item in entries if item.sha256 in subset)


def _optional_identity(
    images: ImagePolicy,
    engines: tuple[str, ...],
    cmyk_conversion: CmykConversion,
    subset: frozenset[str] | None,
) -> dict[str, object]:
    # Default options stay out of the identity, so earlier runs resume and compare as before.
    identity: dict[str, object] = {}
    if images != "skip":
        identity["images"] = images
    if engines != ENGINE_NAMES:
        identity["engines"] = engines
    if cmyk_conversion != "profile":
        identity["cmyk_conversion"] = cmyk_conversion
    if subset is not None:
        identity["subset_sha256"] = hashlib.sha256("\n".join(sorted(subset)).encode()).hexdigest()
    return identity


def _validate_run_options(
    checks: tuple[str, ...],
    jobs: int,
    max_pages_per_file: int | None,
    images: ImagePolicy,
    engines: tuple[str, ...],
) -> None:
    if not checks or set(checks) - {"structure", "render"} or jobs <= 0:
        raise ValueError("invalid checks or worker count")
    if max_pages_per_file is not None and max_pages_per_file <= 0:
        raise ValueError("page limit must be positive")
    if images not in ("skip", "recolor"):
        raise ValueError("image policy must be skip or recolor")
    supported = {*ENGINE_NAMES, *OPTIONAL_ENGINE_NAMES}
    if not engines or len(set(engines)) != len(engines) or set(engines) - supported:
        raise ValueError("engines must be distinct supported renderer names")


def read_sha_file(path: Path) -> frozenset[str]:
    """Read SHA-256 hashes, one per line; blank lines and # comments are ignored."""
    hashes = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        value = line.split("#", 1)[0].strip().lower()
        if not value:
            continue
        if len(value) != _SHA256_HEX_LENGTH or any(
            char not in "0123456789abcdef" for char in value
        ):
            raise ValueError(f"invalid SHA-256 in file subset: {value[:16]}")
        hashes.add(value)
    return frozenset(hashes)


def _run_failed(path: Path) -> bool:
    with path.open("rb") as stream:
        return any(
            record.get("kind") == "file_end" and record.get("status") == "FAIL"
            for record in (json.loads(line) for line in stream)
        )


def main() -> None:
    """Run local qualification for the selected corpus lock."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus-dir", type=Path, default=DEFAULT_CORPUS_DIR)
    parser.add_argument("--tier", choices=CORPUS_TIERS, default="smoke")
    parser.add_argument("--checks", default="structure,render")
    parser.add_argument("--jobs", type=int, default=DEFAULT_JOBS)
    parser.add_argument("--max-pages-per-file", type=int)
    parser.add_argument("--images", choices=("skip", "recolor"), default="skip")
    parser.add_argument("--engines", default=",".join(ENGINE_NAMES))
    parser.add_argument("--cmyk-conversion", choices=("profile", "formula"), default="profile")
    parser.add_argument(
        "--sha-file", type=Path, help="run only the files named, one SHA-256 per line"
    )
    args = parser.parse_args()
    try:
        subset = None if args.sha_file is None else read_sha_file(args.sha_file)
        path = run_corpus(
            args.corpus_dir,
            tier=args.tier,
            checks=tuple(args.checks.split(",")),
            jobs=args.jobs,
            max_pages_per_file=args.max_pages_per_file,
            images=args.images,
            engines=tuple(args.engines.split(",")),
            cmyk_conversion=args.cmyk_conversion,
            subset=subset,
        )
    except (CorpusError, ValueError, OSError, sqlite3.Error) as error:
        code = error.code if isinstance(error, CorpusError) else "RUN_INVALID"
        print(f"{code}: {error}", file=sys.stderr)  # noqa: T201 - local CLI diagnostic
        raise SystemExit(1) from error
    print(path)  # noqa: T201 - local CLI output path
    if _run_failed(path):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
