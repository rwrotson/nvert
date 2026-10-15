import hashlib
import json
from pathlib import Path

import pytest

from nvert_qa.corpus import fetch
from nvert_qa.corpus.select import select_candidates, select_lock
from nvert_qa.corpus.sources import Source, load_sources
from nvert_qa.corpus.store import Candidate, CorpusError, ObjectStore, load_pool


def _candidate(index: int, *features: str) -> Candidate:
    digest = hashlib.sha256(str(index).encode()).hexdigest()
    return Candidate(
        id=f"sample-{index}",
        source="fixture",
        sha256=digest,
        size=100,
        license="test",
        producer="word" if index % 2 else "pdftex",
        features=tuple(sorted(features)),
        origin="fixture",
    )


def test_selection_is_stable_and_covers_rare_features() -> None:
    candidates = (
        _candidate(1, "common"),
        _candidate(2, "common", "rare"),
        _candidate(3, "common"),
        _candidate(4, "rare"),
    )
    first = select_candidates(candidates, "smoke", 17)
    second = select_candidates(tuple(reversed(candidates)), "smoke", 17)
    assert tuple(item.sha256 for item in first) == tuple(item.sha256 for item in second)
    assert {item.id for item in first[:2]} == {"sample-2", "sample-4"}


def test_local_pool_lock_and_hash_recheck(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "input"
    source.mkdir()
    (source / "one.pdf").write_bytes(b"%PDF-1.4\nfirst")
    (source / "two.pdf").write_bytes(b"%PDF-1.7\nsecond")
    root = tmp_path / "cache"
    monkeypatch.setattr(fetch, "inspect_candidate", lambda path: ("fixture", ("font:Type1",)))
    pool = fetch.fetch_corpus(root, tier="smoke", seed=3, local_dir=source)
    assert len(pool) == 2
    assert load_pool(root) == tuple(
        sorted(pool, key=lambda item: (item.source, item.id, item.sha256))
    )
    first = select_lock(root, "smoke", 3)
    assert first == select_lock(root, "smoke", 3)
    assert len(json.loads(first)["entries"]) == 2
    target = ObjectStore(root).path(pool[0].sha256)
    target.write_bytes(b"%PDF-1.4\nwrong")
    with pytest.raises(CorpusError, match="stored PDF"):
        load_pool(root)


def test_source_manifest_is_pinned() -> None:
    path = Path(__file__).resolve().parents[2] / "qa/corpus/sources.toml"
    sources = load_sources(path)
    assert {source.id for source in sources} == {"pdfjs", "pdfium", "qpdf", "poppler", "verapdf"}
    with pytest.raises(ValueError, match="invalid pinned"):
        Source("bad", "git", "http://example.com/repo", "a" * 40, ".", "test", "local-only")
