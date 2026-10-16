import argparse
import hashlib
import sys
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

from nvert_qa.corpus.store import (
    CORPUS_TIERS,
    DEFAULT_CORPUS_DIR,
    Candidate,
    CorpusError,
    canonical_json,
    load_pool,
    write_atomic,
)

_QUOTA = {"smoke": 3, "full": 30}
_TARGET = {"smoke": 300, "full": 5_000}


def _seed_rank(seed: int, candidate: Candidate) -> str:
    return hashlib.sha256(f"{seed}:{candidate.sha256}".encode()).hexdigest()


def _cover_features(
    candidates: tuple[Candidate, ...], quota: int, target: int, seed: int
) -> tuple[list[Candidate], dict[str, Candidate]]:
    counts: Counter[str] = Counter()
    remaining = {candidate.sha256: candidate for candidate in candidates}
    selected: list[Candidate] = []
    while remaining and len(selected) < target:
        scores = {
            digest: sum(counts[feature] < quota for feature in candidate.features)
            for digest, candidate in remaining.items()
        }
        maximum = max(scores.values())
        if maximum == 0:
            break
        best = min(
            (candidate for digest, candidate in remaining.items() if scores[digest] == maximum),
            key=lambda item: (_seed_rank(seed, item), item.sha256),
        )
        selected.append(best)
        counts.update(best.features)
        del remaining[best.sha256]
    return selected, remaining


def _fill_producers(
    selected: list[Candidate], remaining: dict[str, Candidate], target: int, seed: int
) -> None:
    groups: dict[str, list[Candidate]] = defaultdict(list)
    for candidate in remaining.values():
        groups[candidate.producer].append(candidate)
    for group in groups.values():
        group.sort(key=lambda item: (_seed_rank(seed, item), item.sha256))
    while groups and len(selected) < target:
        for producer in sorted(groups):
            selected.append(groups[producer].pop(0))
            if not groups[producer]:
                del groups[producer]
            if len(selected) == target:
                break


def select_candidates(
    candidates: tuple[Candidate, ...], tier: str, seed: int
) -> tuple[Candidate, ...]:
    """Cover rare feature values, then fill by producer family deterministically."""
    if tier not in _QUOTA:
        raise ValueError("tier must be smoke or full")
    if seed < 0:
        raise ValueError("seed must be nonnegative")
    target = min(_TARGET[tier], len(candidates))
    selected, remaining = _cover_features(candidates, _QUOTA[tier], target, seed)
    _fill_producers(selected, remaining, target, seed)
    return tuple(selected)


def select_lock(root: Path, tier: str, seed: int) -> bytes:
    """Select a verified pool and atomically write its reproducible lock."""
    candidates = load_pool(root)
    pool_data = (root / "pool.json").read_bytes()
    selected = select_candidates(candidates, tier, seed)
    payload = {
        "schema_version": 1,
        "tier": tier,
        "seed": seed,
        "pool_sha256": hashlib.sha256(pool_data).hexdigest(),
        "entries": [asdict(candidate) for candidate in selected],
    }
    data = canonical_json(payload)
    write_atomic(root / "lock.json", data)
    return data


def main() -> None:
    """Write a deterministic selection from the verified local pool."""
    parser = argparse.ArgumentParser(description="Select a local PDF corpus lock")
    parser.add_argument("--corpus-dir", type=Path, default=DEFAULT_CORPUS_DIR)
    parser.add_argument("--tier", choices=CORPUS_TIERS, default="smoke")
    parser.add_argument("--seed", type=int, required=True)
    args = parser.parse_args()
    try:
        data = select_lock(args.corpus_dir, args.tier, args.seed)
    except CorpusError as error:
        print(f"{error.code}: {error}", file=sys.stderr)  # noqa: T201 - local CLI diagnostic
        raise SystemExit(1) from error
    print(hashlib.sha256(data).hexdigest())  # noqa: T201 - local CLI lock identifier


if __name__ == "__main__":
    main()
