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
from http.client import HTTPMessage
from pathlib import Path
from typing import IO
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from nvert_qa.corpus.inspect import inspect_candidate
from nvert_qa.corpus.sources import Source, load_sources
from nvert_qa.corpus.store import (
    Candidate,
    CorpusError,
    ObjectStore,
    canonical_json,
    load_pool,
    save_pool,
    write_atomic,
)

_MAX_PDF_BYTES = 128 * 1024 * 1024
_MAX_LINK_BYTES = 2048
_MAX_TREE_BYTES = 16 * 1024 * 1024
_MAX_PER_SOURCE = {"smoke": 500, "full": 2_500}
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


def _git(directory: Path, *arguments: str, limit: int = _MAX_TREE_BYTES) -> bytes:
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
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        if process.stdout is None:
            raise CorpusError("SOURCE_IO", "git produced no output stream")
        deadline = time.monotonic() + 120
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


class _HttpsRedirects(HTTPRedirectHandler):
    def redirect_request(  # noqa: PLR0913, PLR0917 - inherited urllib callback signature
        self,
        request: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request:
        if urlparse(newurl).scheme != "https":
            raise CorpusError("SOURCE_INVALID", "linked PDF redirected outside HTTPS")
        redirected = super().redirect_request(request, fp, code, msg, headers, newurl)
        if redirected is None:
            raise CorpusError("UNAVAILABLE", "linked PDF redirect was refused")
        return redirected


def _download_link(url: str) -> bytes:
    if urlparse(url).scheme != "https":
        raise CorpusError("SOURCE_INVALID", "linked PDF requires HTTPS")
    request = Request(  # noqa: S310 - HTTPS validated above and on redirects
        url, headers={"User-Agent": "nvert-local-qa/1"}
    )
    try:
        with build_opener(_HttpsRedirects()).open(request, timeout=30) as response:
            data: bytes = response.read(_MAX_PDF_BYTES + 1)
    except (HTTPError, URLError, TimeoutError) as error:
        raise CorpusError("UNAVAILABLE", "linked PDF cannot be fetched") from error
    if len(data) > _MAX_PDF_BYTES:
        raise CorpusError("EXPECTED_REJECT", "linked PDF exceeds qualified input size")
    return data


def _rank(seed: int, source: Source, name: str) -> str:
    return hashlib.sha256(f"{seed}:{source.revision}:{name}".encode()).hexdigest()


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


def _source_candidates(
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
        listing = _git(checkout, "ls-tree", "-r", "-z", "--name-only", "FETCH_HEAD", source.path)
        paths = [
            part.decode("utf-8", errors="surrogateescape") for part in listing.split(b"\0") if part
        ]
        paths = [path for path in paths if path.lower().endswith((".pdf", ".link"))]
        paths.sort(key=lambda name: (_rank(limits.seed, source, name), name))
        selected = paths[: _MAX_PER_SOURCE[limits.tier]]
        candidates = []
        used = 0
        for name in selected:
            limit = _MAX_LINK_BYTES if name.endswith(".link") else _MAX_PDF_BYTES
            try:
                data = _git(checkout, "show", f"FETCH_HEAD:{name}", limit=limit)
                origin = f"{source.revision}:{name}"
                license_name = source.license
                if name.endswith(".link"):
                    data = _download_link(data.decode().strip())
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


def _import_local(
    store: ObjectStore,
    local_dir: Path,
    by_hash: dict[str, Candidate],
    budget: int,
    outcomes: Counter[str],
) -> int:
    used = 0
    for path in sorted(local_dir.glob("*.pdf")):
        if used >= budget:
            break
        try:
            digest, size = store.import_file(path)
            if digest in by_hash:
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


def fetch_corpus(
    root: Path,
    *,
    tier: str,
    seed: int,
    sources: tuple[Source, ...] = (),
    local_dir: Path | None = None,
) -> tuple[Candidate, ...]:
    """Fetch pinned source PDFs and merge them into a verified local pool."""
    if tier not in _MAX_PER_SOURCE or seed < 0:
        raise ValueError("invalid tier or seed")
    root.mkdir(parents=True, exist_ok=True)
    store = ObjectStore(root)
    existing = load_pool(root) if (root / "pool.json").exists() else ()
    by_hash = {item.sha256: item for item in existing}
    used = sum(item.size for item in existing)
    outcomes: Counter[str] = Counter()
    if local_dir is not None:
        used += _import_local(store, local_dir, by_hash, _MAX_RUN_BYTES[tier] - used, outcomes)
    for source in sources:
        if used >= _MAX_RUN_BYTES[tier]:
            break
        try:
            fetched = _source_candidates(
                store,
                source,
                outcomes,
                _FetchLimits(seed, tier, _MAX_RUN_BYTES[tier] - used),
            )
        except CorpusError as error:
            outcomes[f"{source.id}:{error.code}"] += 1
            continue
        for item in fetched:
            if item.sha256 not in by_hash:
                by_hash[item.sha256] = item
                used += item.size
    pool = tuple(by_hash.values())
    save_pool(root, pool)
    write_atomic(
        root / "fetch-report.json",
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
    parser.add_argument("--corpus-dir", type=Path, default=Path.home() / ".cache/nvert-corpus")
    parser.add_argument(
        "--sources", type=Path, default=Path(__file__).resolve().parents[2] / "corpus/sources.toml"
    )
    parser.add_argument("--source", action="append", default=[])
    parser.add_argument("--local-dir", type=Path)
    parser.add_argument("--tier", choices=("smoke", "full"), default="smoke")
    parser.add_argument("--seed", type=int, default=0)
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
        )
    except CorpusError as error:
        print(f"{error.code}: {error}", file=sys.stderr)  # noqa: T201 - local CLI diagnostic
        raise SystemExit(1) from error
    print(f"{len(pool)} verified candidates")  # noqa: T201 - local CLI summary


if __name__ == "__main__":
    main()
