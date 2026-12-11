import argparse
import hashlib
import math
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Final

import pikepdf

from nvert.services.pdf.errors import InspectionError, PdfError
from nvert.services.pdf.inspect import inspect_bytes, inspect_document
from nvert.services.pdf.operations import CmykConversion, ImagePolicy
from nvert_qa.classify import classify_page
from nvert_qa.corpus.inspect import inspect_candidate
from nvert_qa.corpus.run import TransformRejectedError, canvas_pages, publish_check
from nvert_qa.corpus.store import (
    DEFAULT_CORPUS_DIR,
    CorpusError,
    ObjectStore,
    canonical_json,
    write_atomic,
)
from nvert_qa.engines import ENGINE_NAMES, OPTIONAL_ENGINE_NAMES
from nvert_qa.oracle import TierResult, color_tier, drift_tier, geometry_tier, identity_tier
from nvert_qa.render import RenderError, render_isolated

type Predicate = Callable[[bytes], bool]
type Instruction = pikepdf.ContentStreamInstruction | pikepdf.ContentStreamInlineImage
type Unit = tuple[Instruction, ...]

_OPENING = {"q": "Q", "BT": "ET"}
_TIERS = ("T0", "T1", "T2", "T3", "render")
_ENGINES: Final[tuple[str, ...]] = (*ENGINE_NAMES, *OPTIONAL_ENGINE_NAMES)
_ENGINE_PAIR_SIZE: Final[int] = 2


@dataclass(frozen=True, slots=True)
class Minimized:
    """Hold a one-page reproduction and how far reduction progressed."""

    data: bytes
    reproduced: bool
    units_before: int
    units_after: int
    timed_out: bool


def _saved(pdf: pikepdf.Pdf) -> bytes:
    output = BytesIO()
    pdf.save(output, deterministic_id=True)
    return output.getvalue()


def extract_page(pdf_bytes: bytes, page: int) -> bytes:
    """Copy one page into a new PDF; a rewrite used only to reproduce a failure."""
    with pikepdf.open(BytesIO(pdf_bytes)) as source, pikepdf.new() as target:
        target.pages.append(source.pages[page])
        return _saved(target)


def content_units(pdf_bytes: bytes) -> tuple[Unit, ...]:
    """Group page-zero operators into top-level `q…Q`/`BT…ET` blocks and single operators."""
    with pikepdf.open(BytesIO(pdf_bytes)) as pdf:
        instructions = pikepdf.parse_content_stream(pdf.pages[0])
    units: list[Unit] = []
    current: list[Instruction] = []
    stack: list[str] = []
    for instruction in instructions:
        operator = str(instruction.operator)
        current.append(instruction)
        if operator in _OPENING:
            stack.append(_OPENING[operator])
        elif stack and operator == stack[-1]:
            stack.pop()
        if not stack:
            units.append(tuple(current))
            current = []
    if current:
        units.append(tuple(current))
    return tuple(units)


def with_units(pdf_bytes: bytes, units: Sequence[Unit]) -> bytes:
    """Replace page-zero content with the given operator units."""
    with pikepdf.open(BytesIO(pdf_bytes)) as pdf:
        flat = [instruction for unit in units for instruction in unit]
        pdf.pages[0].obj.Contents = pdf.make_stream(pikepdf.unparse_content_stream(flat))
        return _saved(pdf)


class _DeadlineError(Exception):
    pass


def _first_failing(
    candidates: Sequence[tuple[int, ...]], test: Callable[[tuple[int, ...]], bool], deadline: float
) -> tuple[int, ...] | None:
    for candidate in candidates:
        if time.monotonic() > deadline:
            raise _DeadlineError
        if candidate and test(candidate):
            return candidate
    return None


def ddmin(
    count: int, test: Callable[[tuple[int, ...]], bool], deadline: float
) -> tuple[tuple[int, ...], bool]:
    """Reduce failing unit indices with delta debugging until the deadline."""
    current = tuple(range(count))
    granularity = 2
    try:
        while len(current) >= 2:  # noqa: PLR2004 - a single unit cannot be split further
            size = math.ceil(len(current) / granularity)
            subsets = [current[start : start + size] for start in range(0, len(current), size)]
            found = _first_failing(subsets, test, deadline)
            if found is not None:
                current, granularity = found, 2
                continue
            complements = [tuple(i for i in current if i not in subset) for subset in subsets]
            found = _first_failing(complements, test, deadline)
            if found is not None:
                current, granularity = found, max(granularity - 1, 2)
            elif granularity >= len(current):
                break
            else:
                granularity = min(len(current), granularity * 2)
    except _DeadlineError:
        return current, True
    return current, False


def minimize(
    pdf_bytes: bytes, page: int, predicate: Predicate, *, deadline_seconds: float = 300
) -> Minimized:
    """Extract the failing page and remove content units while the failure persists."""
    single = extract_page(pdf_bytes, page)
    if not predicate(single):
        return Minimized(single, reproduced=False, units_before=0, units_after=0, timed_out=False)
    units = content_units(single)
    cache: dict[tuple[int, ...], bool] = {}

    def test(indices: tuple[int, ...]) -> bool:
        if indices not in cache:
            cache[indices] = predicate(with_units(single, [units[index] for index in indices]))
        return cache[indices]

    kept, timed_out = ddmin(len(units), test, time.monotonic() + deadline_seconds)
    data = with_units(single, [units[index] for index in kept]) if units else single
    return Minimized(
        data, reproduced=True, units_before=len(units), units_after=len(kept), timed_out=timed_out
    )


def _tier(tier: str, original: bytes, output: bytes, dpi: int, engines: tuple[str, ...]) -> bool:
    renders = {}
    for engine in engines:
        try:
            before = render_isolated(original, engine, 0, dpi)
        except RenderError:
            return False
        try:
            after = render_isolated(output, engine, 0, dpi)
        except RenderError:
            return tier == "render"
        renders[engine] = (before, after)
    canvas = 0 in canvas_pages(original, output)
    if tier == "T3":
        first, second = engines
        result: TierResult = drift_tier(*renders[first], *renders[second])
    elif tier == "T2":
        # As in corpus runs, only independently classified simple pages must match; pages with
        # images or other unclassified content are observed, so they never reproduce a failure.
        observe = not classify_page(original, 0).simple
        result = color_tier(*renders[engines[0]], canvas=True, exclude_edges=True, observe=observe)
    else:
        before, after = renders[engines[0]]
        result = (
            identity_tier(before, after)
            if tier == "T0"
            else geometry_tier(before, after, background_added=canvas, require_coverage=True)
        )
    return result.status == "FAIL"


def _selected_engines(
    tier: str, engine: str, engine_pair: tuple[str, ...] | None
) -> tuple[str, ...]:
    if tier not in _TIERS:
        raise ValueError(f"cannot minimize tier {tier}")
    if engine_pair is not None and tier != "T3":
        raise ValueError("an engine pair requires tier T3")
    if tier == "T3":
        engines = ENGINE_NAMES if engine_pair is None else engine_pair
        if (
            len(engines) != _ENGINE_PAIR_SIZE
            or len(set(engines)) != _ENGINE_PAIR_SIZE
            or any(name not in _ENGINES for name in engines)
        ):
            raise ValueError("tier T3 requires two distinct supported engines")
        return engines
    if engine not in _ENGINES:
        raise ValueError(f"unknown render engine {engine}")
    return (engine,)


def failure_predicate(  # noqa: PLR0913 - replay all parameters of the corpus check
    check: str,
    tier: str,
    engine: str,
    dpi: int,
    *,
    engine_pair: tuple[str, ...] | None = None,
    images: ImagePolicy = "skip",
    cmyk_conversion: CmykConversion = "profile",
) -> Predicate:
    """Repeat one corpus page check on a candidate one-page PDF."""
    engines = _selected_engines(tier, engine, engine_pair)

    def predicate(data: bytes) -> bool:
        with tempfile.TemporaryDirectory(prefix="nvert-qa-minimize-") as directory:
            folder = Path(directory)
            source = folder / "source.pdf"
            source.write_bytes(data)
            try:
                inventory = inspect_document(source)
                output = publish_check(
                    source,
                    hashlib.sha256(data).hexdigest(),
                    inventory,
                    check,
                    folder,
                    images=images,
                    cmyk_conversion=cmyk_conversion,
                ).read_bytes()
            except PdfError, ValueError, TransformRejectedError:
                return False
            return _tier(tier, data, output, dpi, engines)

    return predicate


def feature_inventory(data: bytes) -> dict[str, object]:
    """Describe a minimized page with corpus features and the engine inventory."""
    inventory: dict[str, object] = {}
    with tempfile.TemporaryDirectory(prefix="nvert-qa-features-") as directory:
        path = Path(directory) / "page.pdf"
        path.write_bytes(data)
        try:
            producer, features = inspect_candidate(path)
            inventory.update({"producer": producer, "features": list(features)})
        except CorpusError as error:
            inventory["features_error"] = error.code
    try:
        document = inspect_bytes(data)
    except InspectionError as error:
        inventory["engine_inventory_error"] = error.code
        return inventory
    inventory["engine_inventory"] = {
        "effective_version": document.effective_version,
        "resource_categories": sorted(
            {category for item in document.page_resources for category in item.categories}
        ),
        "resource_streams": sorted({item.kind for item in document.resource_streams}),
        "annotation_subtypes": sorted(
            {
                str(annotation.subtype)
                for page in document.page_annotations
                for annotation in page.annotations
            }
        ),
        "content_forms": sorted({item.form for item in document.page_contents}),
        "revision_count": document.revision_count,
        "has_xref_stream": document.has_xref_stream,
    }
    return inventory


def write_minimized(  # noqa: PLR0913 - the report records every reproduction parameter
    root: Path,
    sha256: str,
    page: int,
    result: Minimized,
    *,
    check: str,
    tier: str,
    engine: str,
    dpi: int,
    engine_pair: tuple[str, ...] | None = None,
    images: ImagePolicy = "skip",
    cmyk_conversion: CmykConversion = "profile",
) -> Path:
    """Write the local minimized page and its JSON report under the corpus directory."""
    engines = _selected_engines(tier, engine, engine_pair)
    folder = root / "minimized" / f"{sha256}-p{page}"
    folder.mkdir(parents=True, exist_ok=True)
    write_atomic(folder / "page.pdf", result.data)
    report = {
        "schema_version": 1,
        "file_sha256": sha256,
        "page": page,
        "check": check,
        "tier": tier,
        "engine": "+".join(engines),
        "dpi": dpi,
        "images": images,
        "cmyk_conversion": cmyk_conversion,
        "status": "MINIMIZED" if result.reproduced else "NOT_REPRODUCED",
        "units_before": result.units_before,
        "units_after": result.units_after,
        "timed_out": result.timed_out,
        "inventory": feature_inventory(result.data),
    }
    write_atomic(folder / "report.json", canonical_json(report))
    return folder


def main() -> None:
    """Minimize one failing corpus page to a local one-page reproduction."""
    parser = argparse.ArgumentParser()
    parser.add_argument("sha256")
    parser.add_argument("page", type=int)
    parser.add_argument("--corpus-dir", type=Path, default=DEFAULT_CORPUS_DIR)
    parser.add_argument("--check", choices=("noop", "comment", "invert"), default="noop")
    parser.add_argument("--tier", choices=_TIERS, default="T0")
    parser.add_argument("--engine", choices=_ENGINES, default="pdfium")
    parser.add_argument("--engine-pair", metavar="FIRST,SECOND", help="renderer pair for tier T3")
    parser.add_argument("--images", choices=("skip", "recolor"), default="skip")
    parser.add_argument("--cmyk-conversion", choices=("profile", "formula"), default="profile")
    parser.add_argument("--dpi", type=int, default=72)
    parser.add_argument("--deadline", type=float, default=300)
    args = parser.parse_args()
    try:
        engine_pair = (
            tuple(name.strip() for name in args.engine_pair.split(","))
            if args.engine_pair is not None
            else None
        )
        predicate = failure_predicate(
            args.check,
            args.tier,
            args.engine,
            args.dpi,
            engine_pair=engine_pair,
            images=args.images,
            cmyk_conversion=args.cmyk_conversion,
        )
        store = ObjectStore(args.corpus_dir)
        path = store.verify(args.sha256, store.path(args.sha256).stat().st_size)
        result = minimize(
            path.read_bytes(),
            args.page,
            predicate,
            deadline_seconds=args.deadline,
        )
        folder = write_minimized(
            args.corpus_dir,
            args.sha256,
            args.page,
            result,
            check=args.check,
            tier=args.tier,
            engine=args.engine,
            dpi=args.dpi,
            engine_pair=engine_pair,
            images=args.images,
            cmyk_conversion=args.cmyk_conversion,
        )
    except (CorpusError, OSError, ValueError, IndexError, pikepdf.PdfError) as error:
        code = error.code if isinstance(error, CorpusError) else "MINIMIZE_INVALID"
        print(f"{code}: {error}", file=sys.stderr)  # noqa: T201 - local CLI diagnostic
        raise SystemExit(1) from error
    print(folder)  # noqa: T201 - local CLI output path


if __name__ == "__main__":
    main()
