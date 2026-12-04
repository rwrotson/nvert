import hashlib
import io
import itertools
import json
import os
import zipfile
from collections import Counter
from http.client import HTTPMessage
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

import pikepdf
import pytest

from nvert_qa.corpus import fetch, remote
from nvert_qa.corpus.inspect import inspect_candidate
from nvert_qa.corpus.select import select_candidates, select_lock
from nvert_qa.corpus.sources import Source, load_sources
from nvert_qa.corpus.store import Candidate, CorpusError, ObjectStore, load_pool

_SOURCES = Path(__file__).resolve().parents[2] / "qa/corpus/sources.toml"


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
    (source / "three.PDF").write_bytes(b"%PDF-1.7\nthird")
    (source / "notes.txt").write_bytes(b"%PDF-1.7\nignored")
    root = tmp_path / "cache"
    monkeypatch.setattr(fetch, "inspect_candidate", lambda path: ("fixture", ("font:Type1",)))
    pool = fetch.fetch_corpus(root, tier="smoke", seed=3, local_dir=source)
    assert len(pool) == 3
    assert load_pool(root) == tuple(
        sorted(pool, key=lambda item: (item.source, item.id, item.sha256))
    )
    first = select_lock(root, "smoke", 3)
    assert first == select_lock(root, "smoke", 3)
    assert len(json.loads(first)["entries"]) == 3
    target = ObjectStore(root).path(pool[0].sha256)
    target.write_bytes(b"%PDF-1.4\nwrong")
    with pytest.raises(CorpusError, match="stored PDF"):
        load_pool(root)


def test_local_fetch_obeys_total_byte_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = tmp_path / "input"
    local.mkdir()
    large = b"%PDF-1.4\n" + b"x" * 100
    small = b"%PDF-1.4\n" + b"y" * 5
    (local / "a-large.pdf").write_bytes(large)
    (local / "b-small.pdf").write_bytes(small)
    root = tmp_path / "cache"
    monkeypatch.setattr(fetch, "inspect_candidate", lambda path: ("fixture", ()))

    pool = fetch.fetch_corpus(root, tier="smoke", seed=0, local_dir=local, max_bytes=len(small))
    assert len(pool) == 1
    assert pool[0].size == len(small)
    assert sum(item.size for item in pool) == len(small)
    assert json.loads((root / "fetch-report.json").read_bytes())["rejections"] == {
        "local:BUDGET": 1
    }
    assert not ObjectStore(root).path(hashlib.sha256(large).hexdigest()).exists()
    with pytest.raises(CorpusError, match="existing corpus exceeds"):
        fetch.fetch_corpus(root, tier="smoke", seed=0, max_bytes=len(small) - 1)


def test_candidate_features_cover_document_resources_and_structure(tmp_path: Path) -> None:
    path = tmp_path / "features.pdf"
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        page.obj.Contents = pdf.make_stream(b"0 1 1 0 k 0 0 20 20 re f\n")
        image = pdf.make_stream(b"\x00")
        image.Subtype = pikepdf.Name.Image
        image.Width = image.Height = image.BitsPerComponent = 1
        image.ColorSpace = pikepdf.Name.DeviceGray
        page.obj.Resources = pikepdf.Dictionary(
            ColorSpace=pikepdf.Dictionary(CS1=pikepdf.Name.DeviceCMYK),
            ExtGState=pikepdf.Dictionary(GS1=pikepdf.Dictionary(BM=pikepdf.Name.Multiply, ca=0.5)),
            Font=pikepdf.Dictionary(
                F1=pikepdf.Dictionary(
                    Type=pikepdf.Name.Font,
                    Subtype=pikepdf.Name.Type1,
                    BaseFont=pikepdf.Name.Helvetica,
                )
            ),
            Shading=pikepdf.Dictionary(S1=pikepdf.Dictionary(ShadingType=2)),
            Pattern=pikepdf.Dictionary(P1=pikepdf.Dictionary(PatternType=2)),
            XObject=pikepdf.Dictionary(Im1=image),
        )
        page.obj.Annots = pikepdf.Array(
            [pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link)]
        )
        pdf.Root.AcroForm = pikepdf.Dictionary(XFA=pdf.make_stream(b"<xdp/>"))
        pdf.save(path, object_stream_mode=pikepdf.ObjectStreamMode.generate)

    _, features = inspect_candidate(path)
    assert {
        "object_stream",
        "acroform",
        "xfa",
        "annotation:/Link",
        "font:/Type1",
        "font:nonembedded",
        "color:/DeviceCMYK",
        "image:/FlateDecode",
        "transparency:blend:/Multiply",
        "transparency:alpha",
        "shading:2",
        "pattern:2",
    } <= set(features)


def test_candidate_features_include_engine_structure(tmp_path: Path) -> None:
    path = tmp_path / "simple.pdf"
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(path)
    _, features = inspect_candidate(path)
    assert {"xref:classic", "revision:single"} <= set(features)


def test_candidate_features_include_form_colors_and_xmp_claims(tmp_path: Path) -> None:
    path = tmp_path / "form.pdf"
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        form = pdf.make_stream(b"0 1 1 0 k 0 0 20 20 re f\n")
        form.Type = pikepdf.Name.XObject
        form.Subtype = pikepdf.Name.Form
        form.BBox = pikepdf.Array([0, 0, 20, 20])
        form.Resources = pikepdf.Dictionary()
        page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(F1=form))
        page.obj.Contents = pdf.make_stream(b"q /F1 Do Q\n")
        with pdf.open_metadata(set_pikepdf_as_editor=False) as metadata:
            metadata["pdfaid:part"] = "2"
            metadata["pdfuaid:part"] = "1"
        pdf.save(path)

    _, features = inspect_candidate(path)
    assert {"color:/DeviceCMYK", "claim:pdfa", "claim:pdfua"} <= set(features)


def test_source_manifest_is_pinned() -> None:
    path = Path(__file__).resolve().parents[2] / "qa/corpus/sources.toml"
    sources = load_sources(path)
    assert {source.id for source in sources} == {
        "pdfjs",
        "pdfium",
        "qpdf",
        "poppler",
        "verapdf",
        "commoncrawl",
        "govdocs1",
        "arxiv",
    }
    by_id = {source.id: source for source in sources}
    assert by_id["commoncrawl"].archive_url(7932).endswith("/zipfiles/7000-7999/7932.zip")
    assert by_id["commoncrawl"].archive_url(5).endswith("/zipfiles/0000-0999/0005.zip")
    assert by_id["govdocs1"].archive_url(5).endswith("/govdocs1/zipfiles/005.zip")
    with pytest.raises(ValueError, match="out of range"):
        by_id["govdocs1"].archive_url(1000)
    with pytest.raises(ValueError, match="invalid pinned"):
        Source("arxiv2", "arxiv", "https://example.com/{id}", license="x", policy="local-only")
    with pytest.raises(ValueError, match="invalid pinned"):
        Source("bad", "git", "http://example.com/repo", "a" * 40, ".", "test", "local-only")


def _zip(members: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
    return output.getvalue()


def test_sample_archive_filters_and_bounds_members(monkeypatch: pytest.MonkeyPatch) -> None:
    members = {f"dir/{index}.pdf": b"%PDF-1.4\n" + bytes([index]) * 10 for index in range(6)}
    members["dir/notes.txt"] = b"%PDF-1.4 but not a pdf name"
    members["dir/html.pdf"] = b"<html>not a pdf</html>"
    members["dir/huge.pdf"] = b"%PDF-1.7\n" + b"0" * 5000
    data = _zip(members)
    monkeypatch.setattr(remote, "MAX_PDF_BYTES", 1000)
    outcomes: Counter[str] = Counter()
    first = list(
        remote.sample_archive(
            io.BytesIO(data),
            seed_key="s",
            count=10,
            remaining=10**6,
            outcomes=outcomes,
            source_id="z",
        )
    )
    names = {name for name, _ in first}
    assert names == {f"dir/{index}.pdf" for index in range(6)}
    assert outcomes == Counter({"z:NOT_PDF": 1, "z:EXPECTED_REJECT": 1})
    again = list(
        remote.sample_archive(
            io.BytesIO(data),
            seed_key="s",
            count=3,
            remaining=10**6,
            outcomes=Counter(),
            source_id="z",
        )
    )
    assert [name for name, _ in again] == [name for name, _ in first if name in dict(again)]
    budget: Counter[str] = Counter()
    limited = list(
        remote.sample_archive(
            io.BytesIO(data), seed_key="s", count=10, remaining=25, outcomes=budget, source_id="z"
        )
    )
    assert len(limited) == 1
    assert budget["z:BUDGET"] >= 1
    with pytest.raises(CorpusError, match="readable zip"):
        list(
            remote.sample_archive(
                io.BytesIO(b"not a zip"),
                seed_key="s",
                count=1,
                remaining=10,
                outcomes=Counter(),
                source_id="z",
            )
        )


class _Response:
    def __init__(self, data: bytes, start: int, end: int, etag: str) -> None:
        self.status = 206
        self._data = data[start : end + 1]
        self.headers = HTTPMessage()
        self.headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
        self.headers["ETag"] = etag

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, size: int) -> bytes:
        return self._data[:size]


def test_range_file_reads_zip_and_detects_changed_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _zip({"a.pdf": b"%PDF-1.4\n" + b"x" * 3_000_000})
    etags = ['"one"']
    requests: list[str] = []

    def urlopen(request: Request) -> _Response:
        requests.append(request.full_url)
        span = str(request.get_header("Range")).split("=")[1]
        start, end = (int(part) for part in span.split("-"))
        match = request.get_header("If-match")
        if match is not None and match != etags[-1]:
            raise HTTPError(
                request.full_url, 412, "Precondition Failed", HTTPMessage(), io.BytesIO()
            )
        return _Response(data, start, min(end, len(data) - 1), etags[-1])

    monkeypatch.setattr(remote, "_urlopen", urlopen)
    archive = remote.RangeFile("https://example.com/a.zip")
    assert archive.size == len(data)
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.read("a.pdf").startswith(b"%PDF-1.4")
    assert len(requests) < 10
    etags.append('"two"')
    archive.seek(0)
    archive._blocks.clear()
    with pytest.raises(CorpusError, match="changed"):
        archive.read(10)
    with pytest.raises(CorpusError, match="HTTPS"):
        remote.RangeFile("http://example.com/a.zip")


def test_archive_and_arxiv_sampling_are_seeded() -> None:
    sources = {item.id: item for item in load_sources(_SOURCES)}
    archives = remote.sample_archive_numbers(sources["commoncrawl"], 0, 4)
    assert archives == remote.sample_archive_numbers(sources["commoncrawl"], 0, 4)
    assert archives != remote.sample_archive_numbers(sources["commoncrawl"], 1, 4)
    assert len(set(archives)) == 4
    first = list(itertools.islice(remote.arxiv_ids(sources["arxiv"], 0), 50))
    assert first == list(itertools.islice(remote.arxiv_ids(sources["arxiv"], 0), 50))
    assert len(set(first)) == 50
    for identifier in first:
        month, number = identifier.split(".")
        assert "0704" <= month <= "2512"
        assert len(number) == (4 if month <= "1412" else 5)


def test_fetch_remote_sources_with_byte_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = {item.id: item for item in load_sources(_SOURCES)}
    archive = _zip({f"{index}.pdf": b"%PDF-1.5\n" + bytes([index]) * 100 for index in range(80)})

    class FakeRange(io.BytesIO):
        def __init__(self, url: str) -> None:
            super().__init__(archive)
            self.etag = '"fixed"'

    downloads: list[str] = []

    def fake_download(url: str, limit: int = 0) -> bytes:
        downloads.append(url)
        return b"%PDF-1.6\n" + url.encode()

    monkeypatch.setattr(fetch, "RangeFile", FakeRange)
    monkeypatch.setattr(fetch, "download", fake_download)
    monkeypatch.setattr("nvert_qa.corpus.fetch.time.sleep", lambda seconds: None)
    monkeypatch.setattr(fetch, "inspect_candidate", lambda path: ("fixture", ("font:Type1",)))
    pool = fetch.fetch_corpus(
        tmp_path, tier="smoke", seed=0, sources=(sources["govdocs1"], sources["arxiv"])
    )
    by_source = Counter(item.source for item in pool)
    assert by_source == {"govdocs1": 40, "arxiv": 20}
    assert all('#"fixed":' in item.origin for item in pool if item.source == "govdocs1")
    assert all(url.startswith("https://export.arxiv.org/pdf/") for url in downloads)
    capped = fetch.fetch_corpus(
        tmp_path / "capped", tier="smoke", seed=0, sources=(sources["govdocs1"],), max_bytes=500
    )
    assert sum(item.size for item in capped) <= 500
    assert len(capped) == 4


def test_tree_entries_keep_only_blobs() -> None:
    listing = (
        b"100644 blob " + b"a" * 40 + b"\ttest/one.pdf\0"
        b"040000 tree " + b"b" * 40 + b"\ttest/dir\0"
        b"160000 commit " + b"c" * 40 + b"\tsub\0"
    )
    assert fetch._tree_entries(listing) == [("test/one.pdf", "a" * 40)]


def test_interrupted_fetch_keeps_completed_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = {item.id: item for item in load_sources(_SOURCES)}
    store = ObjectStore(tmp_path)

    def fake_source(
        store_arg: ObjectStore,
        source: Source,
        outcomes: Counter[str],
        limits: object,
    ) -> tuple[Candidate, ...]:
        if source.id == "arxiv":
            raise KeyboardInterrupt
        digest, size = store.import_bytes(b"%PDF-1.4\nfirst source")
        return (Candidate(f"qpdf-{digest[:16]}", "qpdf", digest, size, "x", "p", (), "o"),)

    monkeypatch.setattr(fetch, "_source_candidates", fake_source)
    with pytest.raises(KeyboardInterrupt):
        fetch.fetch_corpus(
            tmp_path, tier="smoke", seed=0, sources=(sources["qpdf"], sources["arxiv"])
        )
    assert [item.source for item in load_pool(tmp_path)] == ["qpdf"]


def test_fetch_reuses_verified_objects_across_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = {item.id: item for item in load_sources(_SOURCES)}
    root = tmp_path / "cache"
    local = tmp_path / "input"
    local.mkdir()
    (local / "existing.pdf").write_bytes(b"%PDF-1.4\nexisting")
    monkeypatch.setattr(fetch, "inspect_candidate", lambda path: ("fixture", ()))
    (existing,) = fetch.fetch_corpus(root, tier="smoke", seed=0, local_dir=local)
    (local / "new.pdf").write_bytes(b"%PDF-1.4\nnew")

    hashed: Counter[Path] = Counter()
    file_digest = hashlib.file_digest

    def record_digest(stream: io.BufferedReader, algorithm: str) -> object:
        hashed[Path(stream.name)] += 1
        return file_digest(stream, algorithm)

    def fake_source(
        store: ObjectStore, source: Source, outcomes: Counter[str], limits: object
    ) -> tuple[Candidate, ...]:
        data = b"%PDF-1.4\n" + source.id.encode()
        return (
            fetch._candidate_from_data(
                store, data, source=source.id, license_name="fixture", origin="fixture"
            ),
        )

    monkeypatch.setattr(hashlib, "file_digest", record_digest)
    monkeypatch.setattr(fetch, "_source_candidates", fake_source)
    pool = fetch.fetch_corpus(
        root, tier="smoke", seed=0, local_dir=local, sources=(sources["qpdf"], sources["arxiv"])
    )

    assert len(pool) == 4
    assert existing in pool
    store = ObjectStore(root)
    assert hashed == {store.path(item.sha256): 1 for item in pool}
    assert load_pool(root) == tuple(sorted(pool, key=lambda item: (item.source, item.id)))
    assert json.loads((root / "fetch-report.json").read_bytes())["candidates"] == 4


@pytest.mark.parametrize("replace", [False, True], ids=["rewrite", "replace"])
def test_fetch_rechecks_changed_objects_before_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, replace: bool
) -> None:
    sources = {item.id: item for item in load_sources(_SOURCES)}
    root = tmp_path / "cache"
    data = b"%PDF-1.4\nsource"
    corrupt = b"%PDF-1.4\nbroken"

    def fake_source(
        store: ObjectStore, source: Source, outcomes: Counter[str], limits: object
    ) -> tuple[Candidate, ...]:
        if source.id == "qpdf":
            digest, size = store.import_bytes(data)
            return (Candidate("first", "qpdf", digest, size, "x", "p", (), "o"),)

        path = store.path(hashlib.sha256(data).hexdigest())
        original = path.stat()
        destination = path.with_suffix(".tmp") if replace else path
        destination.write_bytes(corrupt)
        if replace:
            os.utime(destination, ns=(original.st_atime_ns, original.st_mtime_ns))
            destination.replace(path)
        else:
            os.utime(destination, ns=(original.st_atime_ns, original.st_mtime_ns - 1_000_000_000))
        return ()

    monkeypatch.setattr(fetch, "_source_candidates", fake_source)
    with pytest.raises(CorpusError, match="stored PDF hash changed"):
        fetch.fetch_corpus(root, tier="smoke", seed=0, sources=(sources["qpdf"], sources["arxiv"]))
    saved_pool = (root / "pool.json").read_bytes()
    assert [item["id"] for item in json.loads(saved_pool)["candidates"]] == ["first"]

    with pytest.raises(CorpusError, match="stored PDF hash changed"):
        fetch.fetch_corpus(root, tier="smoke", seed=0)
