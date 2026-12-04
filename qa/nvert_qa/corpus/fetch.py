import argparse
import hashlib
import os
import selectors
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from nvert_qa.corpus.inspect import inspect_candidate
from nvert_qa.corpus.remote import (
    RangeFile,
    arxiv_ids,
    download,
    is_pdf,
    sample_archive,
    sample_archive_numbers,
)
from nvert_qa.corpus.sources import Source, load_sources
from nvert_qa.corpus.store import (
    CORPUS_TIERS,
    DEFAULT_CORPUS_DIR,
    MAX_PDF_BYTES,
    Candidate,
    CorpusError,
    ObjectStore,
    canonical_json,
    write_atomic,
)

_MAX_LINK_BYTES = 2048
_MAX_TREE_BYTES = 16 * 1024 * 1024
_MAX_PER_SOURCE = {"smoke": 500, "full": 2_500}
_ARXIV_ATTEMPT_FACTOR = 3
_BLOB_BATCH = 250
_BLOB_FETCH_SECONDS = 3600
_MAX_RUN_BYTES = {"smoke": 4 * 1024**3, "full": 60 * 1024**3}


@dataclass(frozen=True, slots=True)
class _FetchLimits:
    seed: int
    tier: str
    remaining_bytes: int


def _git_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1",
        }
    )
    return environment


def _git(
    directory: Path,
    *arguments: str,
    limit: int = _MAX_TREE_BYTES,
    stdin: bytes = b"",
    timeout: float = 120,
) -> bytes:
    command = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "filter.lfs.smudge=",
        "-c",
        "filter.lfs.process=",
        "-c",
        "filter.lfs.required=false",
        *arguments,
    ]
    with subprocess.Popen(  # noqa: S603 - fixed executable and validated source fields
        command,
        cwd=directory,
        env=_git_environment(),
        stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        if process.stdout is None:
            raise CorpusError("SOURCE_IO", "git produced no output stream")
        if process.stdin is not None:
            # Object-ID batches stay well below the pipe buffer, so writing first cannot block.
            process.stdin.write(stdin)
            process.stdin.close()
        deadline = time.monotonic() + timeout
        chunks = []
        size = 0
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    process.kill()
                    process.wait()
                    raise CorpusError("TIMEOUT", "pinned source command timed out")
                chunk = os.read(process.stdout.fileno(), min(65536, limit + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > limit:
                    process.kill()
                    process.wait()
                    raise CorpusError("RESOURCE_LIMIT", "git output exceeds byte limit")
        if process.wait(timeout=5) != 0:
            raise CorpusError("SOURCE_IO", "cannot read pinned source")
        return b"".join(chunks)


def _rank(seed: int, source: Source, name: str) -> str:
    return hashlib.sha256(f"{seed}:{source.pin}:{name}".encode()).hexdigest()


def _candidate_from_data(
    store: ObjectStore, data: bytes, *, source: str, license_name: str, origin: str
) -> Candidate:
    digest, size = store.import_bytes(data)
    producer, features = inspect_candidate(store.verify(digest, size))
    return Candidate(
        id=f"{source}-{digest[:16]}",
        source=source,
        sha256=digest,
        size=size,
        license=license_name,
        producer=producer,
        features=features,
        origin=origin,
    )


def _tree_entries(listing: bytes) -> list[tuple[str, str]]:
    """Return `(path, blob ID)` pairs from `git ls-tree -r -z` output."""
    entries = []
    for record in listing.split(b"\0"):
        if not record:
            continue
        header, _, name = record.partition(b"\t")
        fields = header.split()
        if len(fields) == 3 and fields[1] == b"blob":  # noqa: PLR2004 - mode, type, object ID
            entries.append((name.decode("utf-8", errors="surrogateescape"), fields[2].decode()))
    return entries


def _fetch_blobs(checkout: Path, url: str, blob_ids: list[str]) -> None:
    """Fetch selected blobs in batches instead of one lazy partial-clone fetch per file."""
    for start in range(0, len(blob_ids), _BLOB_BATCH):
        batch = "".join(f"{blob}\n" for blob in blob_ids[start : start + _BLOB_BATCH])
        _git(
            checkout,
            "-c",
            "fetch.negotiationAlgorithm=noop",
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--recurse-submodules=no",
            "--filter=blob:none",
            "--stdin",
            url,
            stdin=batch.encode(),
            timeout=_BLOB_FETCH_SECONDS,
        )


def _git_candidates(
    store: ObjectStore,
    source: Source,
    outcomes: Counter[str],
    limits: _FetchLimits,
) -> tuple[Candidate, ...]:
    with tempfile.TemporaryDirectory(prefix=f"nvert-{source.id}-", dir=store.root) as directory:
        checkout = Path(directory)
        _git(checkout, "init", "-q")
        _git(checkout, "fetch", "--filter=blob:none", "--depth=1", source.url, source.revision)
        actual = _git(checkout, "rev-parse", "FETCH_HEAD").decode().strip()
        if actual != source.revision:
            raise CorpusError("SOURCE_MOVED", "source revision differs from pin")
        listing = _git(checkout, "ls-tree", "-r", "-z", "FETCH_HEAD", source.path)
        blobs = dict(_tree_entries(listing))
        paths = sorted(
            (path for path in blobs if path.lower().endswith((".pdf", ".link"))),
            key=lambda name: (_rank(limits.seed, source, name), name),
        )
        selected = paths[: _MAX_PER_SOURCE[limits.tier]]
        _fetch_blobs(checkout, source.url, [blobs[name] for name in selected])
        candidates = []
        used = 0
        for name in selected:
            limit = _MAX_LINK_BYTES if name.endswith(".link") else MAX_PDF_BYTES
            try:
                data = _git(checkout, "show", f"FETCH_HEAD:{name}", limit=limit)
                origin = f"{source.revision}:{name}"
                license_name = source.license
                if name.endswith(".link"):
                    data = download(data.decode().strip())
                    license_name = "unknown"
                if used + len(data) > limits.remaining_bytes:
                    break
                candidate = _candidate_from_data(
                    store, data, source=source.id, license_name=license_name, origin=origin
                )
                candidates.append(candidate)
                used += len(data)
            except CorpusError as error:
                outcomes[f"{source.id}:{error.code}"] += 1
            except OSError, UnicodeError:
                outcomes[f"{source.id}:SOURCE_IO"] += 1
        return tuple(candidates)


def _zip_candidates(
    store: ObjectStore,
    source: Source,
    outcomes: Counter[str],
    limits: _FetchLimits,
) -> tuple[Candidate, ...]:
    candidates: list[Candidate] = []
    used = 0
    for number in sample_archive_numbers(source, limits.seed, source.samples[limits.tier]):
        url = source.archive_url(number)
        try:
            archive = RangeFile(url)
            members = sample_archive(
                archive,
                seed_key=f"{limits.seed}:{source.pin}:{number}",
                count=source.members[limits.tier],
                remaining=limits.remaining_bytes - used,
                outcomes=outcomes,
                source_id=source.id,
            )
            for name, data in members:
                try:
                    candidates.append(
                        _candidate_from_data(
                            store,
                            data,
                            source=source.id,
                            license_name=source.license,
                            origin=f"{url}#{archive.etag}:{name}",
                        )
                    )
                    used += len(data)
                except CorpusError as error:
                    outcomes[f"{source.id}:{error.code}"] += 1
        except CorpusError as error:
            outcomes[f"{source.id}:{error.code}"] += 1
        _progress(f"{source.id}: archive {number:0{source.digits}d}, {len(candidates)} PDFs")
    return tuple(candidates)


def _arxiv_candidates(
    store: ObjectStore,
    source: Source,
    outcomes: Counter[str],
    limits: _FetchLimits,
) -> tuple[Candidate, ...]:
    wanted = source.samples[limits.tier]
    candidates: list[Candidate] = []
    used = 0
    for attempt, identifier in enumerate(arxiv_ids(source, limits.seed)):
        if len(candidates) == wanted or attempt == wanted * _ARXIV_ATTEMPT_FACTOR:
            break
        time.sleep(source.delay_seconds)
        url = source.url.format(id=identifier)
        try:
            data = download(url)
            if not is_pdf(data):
                raise CorpusError("NOT_PDF", "arXiv response is not a PDF")
            if used + len(data) > limits.remaining_bytes:
                break
            candidates.append(
                _candidate_from_data(
                    store, data, source=source.id, license_name=source.license, origin=url
                )
            )
            used += len(data)
        except CorpusError as error:
            outcomes[f"{source.id}:{error.code}"] += 1
        if attempt % 25 == 0:
            _progress(f"{source.id}: {len(candidates)}/{wanted} PDFs after {attempt + 1} requests")
    return tuple(candidates)


def _source_candidates(
    store: ObjectStore,
    source: Source,
    outcomes: Counter[str],
    limits: _FetchLimits,
) -> tuple[Candidate, ...]:
    fetchers = {"git": _git_candidates, "zip-sample": _zip_candidates, "arxiv": _arxiv_candidates}
    candidates = fetchers[source.kind](store, source, outcomes, limits)
    _progress(f"{source.id}: {len(candidates)} candidates")
    return candidates


def _progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)  # noqa: T201 - local long-running fetch progress


def _import_local(
    store: ObjectStore,
    local_dir: Path,
    by_hash: dict[str, Candidate],
    budget: int,
    outcomes: Counter[str],
) -> int:
    used = 0
    for path in sorted(item for item in local_dir.iterdir() if item.suffix.lower() == ".pdf"):
        if used >= budget:
            break
        try:
            if path.stat().st_size > budget - used:
                outcomes["local:BUDGET"] += 1
                continue
            digest, size = store.import_file(path)
            if digest in by_hash:
                continue
            if size > budget - used:
                outcomes["local:BUDGET"] += 1
                continue
            producer, features = inspect_candidate(store.verify(digest, size))
            by_hash[digest] = Candidate(
                f"local-{digest[:16]}",
                "local",
                digest,
                size,
                "local-only",
                producer,
                features,
                "local",
            )
            used += size
        except CorpusError as error:
            outcomes[f"local:{error.code}"] += 1
    return used


def _existing_pool(store: ObjectStore, budget: int) -> tuple[dict[str, Candidate], int]:
    existing = store.load_pool() if (store.root / "pool.json").exists() else ()
    used = sum(item.size for item in existing)
    if used > budget:
        raise CorpusError("BUDGET", "existing corpus exceeds the requested byte limit")
    return {item.sha256: item for item in existing}, used


def fetch_corpus(  # noqa: PLR0913 - each source and limit is an explicit keyword
    root: Path,
    *,
    tier: str,
    seed: int,
    sources: tuple[Source, ...] = (),
    local_dir: Path | None = None,
    max_bytes: int | None = None,
) -> tuple[Candidate, ...]:
    """Fetch pinned source PDFs and merge them into a verified local pool."""
    if tier not in _MAX_PER_SOURCE or seed < 0 or (max_bytes is not None and max_bytes <= 0):
        raise ValueError("invalid tier, seed, or byte limit")
    budget = min(_MAX_RUN_BYTES[tier], max_bytes or _MAX_RUN_BYTES[tier])
    root.mkdir(parents=True, exist_ok=True)
    store = ObjectStore(root, reuse_verified=True)
    by_hash, used = _existing_pool(store, budget)
    outcomes: Counter[str] = Counter()
    if local_dir is not None:
        used += _import_local(store, local_dir, by_hash, budget - used, outcomes)
        _checkpoint(store, by_hash, outcomes)
    for source in sources:
        if used >= budget:
            break
        try:
            fetched = _source_candidates(
                store,
                source,
                outcomes,
                _FetchLimits(seed, tier, budget - used),
            )
        except CorpusError as error:
            outcomes[f"{source.id}:{error.code}"] += 1
            continue
        for item in fetched:
            if item.sha256 not in by_hash:
                by_hash[item.sha256] = item
                used += item.size
        # A long fetch keeps every completed source if a later source is interrupted.
        _checkpoint(store, by_hash, outcomes)
    return _checkpoint(store, by_hash, outcomes)


def _checkpoint(
    store: ObjectStore, by_hash: dict[str, Candidate], outcomes: Counter[str]
) -> tuple[Candidate, ...]:
    pool = tuple(by_hash.values())
    store.save_pool(pool)
    write_atomic(
        store.root / "fetch-report.json",
        canonical_json(
            {
                "schema_version": 1,
                "candidates": len(pool),
                "rejections": dict(sorted(outcomes.items())),
            }
        ),
    )
    return pool


def main() -> None:
    """Populate a local hash-verified PDF candidate pool."""
    parser = argparse.ArgumentParser(description="Fetch local-only PDF corpus candidates")
    parser.add_argument("--corpus-dir", type=Path, default=DEFAULT_CORPUS_DIR)
    parser.add_argument(
        "--sources", type=Path, default=Path(__file__).resolve().parents[2] / "corpus/sources.toml"
    )
    parser.add_argument("--source", action="append", default=[])
    parser.add_argument("--local-dir", type=Path)
    parser.add_argument("--tier", choices=CORPUS_TIERS, default="smoke")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--max-gib", type=float, help="cap total corpus bytes below the tier limit")
    args = parser.parse_args()
    try:
        sources = load_sources(args.sources)
        requested = set(args.source)
        known = {item.id for item in sources} | {"local"}
        if requested - known:
            parser.error("unknown source ID")
        if "local" in requested and args.local_dir is None:
            parser.error("--source local requires --local-dir")
        selected = tuple(item for item in sources if item.id in requested) if requested else sources
        pool = fetch_corpus(
            args.corpus_dir,
            tier=args.tier,
            seed=args.seed,
            sources=selected,
            local_dir=args.local_dir,
            max_bytes=None if args.max_gib is None else int(args.max_gib * 1024**3),
        )
    except CorpusError as error:
        print(f"{error.code}: {error}", file=sys.stderr)  # noqa: T201 - local CLI diagnostic
        raise SystemExit(1) from error
    print(f"{len(pool)} verified candidates")  # noqa: T201 - local CLI summary


if __name__ == "__main__":
    main()
