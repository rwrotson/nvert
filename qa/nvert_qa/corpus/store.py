import hashlib
import json
import os
import re
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path

from nvert.services.pdf_v2 import InspectionPolicy

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
# The corpus admits exactly the inputs the product's inspection policy admits.
MAX_PDF_BYTES = InspectionPolicy().max_input_bytes
DEFAULT_CORPUS_DIR = Path.home() / ".cache/nvert-corpus"
CORPUS_TIERS = ("smoke", "full")


class CorpusError(Exception):
    """Report an invalid or changed local corpus item."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Candidate:
    """Describe a hash-verified PDF available for deterministic selection."""

    id: str
    source: str
    sha256: str
    size: int
    license: str
    producer: str
    features: tuple[str, ...]
    origin: str

    def __post_init__(self) -> None:
        if not self.id or not self.source or not _SHA256.fullmatch(self.sha256):
            raise ValueError("invalid candidate identity")
        if self.size <= 0 or self.size > MAX_PDF_BYTES:
            raise ValueError("candidate exceeds qualified input size")
        if tuple(sorted(set(self.features))) != self.features:
            raise ValueError("features must be sorted and unique")


def canonical_json(value: object) -> bytes:
    """Serialize corpus metadata without incidental ordering or whitespace."""
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode()


def write_atomic(path: Path, data: bytes) -> None:
    """Atomically replace one local corpus metadata file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class ObjectStore:
    """Keep immutable PDFs by SHA-256 outside the repository."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, sha256: str) -> Path:
        """Locate a previously validated object hash."""
        if not _SHA256.fullmatch(sha256):
            raise ValueError("invalid PDF hash")
        return self.root / "objects" / sha256[:2] / f"{sha256}.pdf"

    def import_file(self, source: Path) -> tuple[str, int]:
        """Copy a bounded PDF while hashing and verify the stored copy."""
        if not source.is_file():
            raise CorpusError("INPUT_IO", "source is not a file")
        if source.stat().st_size > MAX_PDF_BYTES:
            raise CorpusError("EXPECTED_REJECT", "PDF exceeds qualified input size")
        with source.open("rb") as stream:
            data = stream.read(MAX_PDF_BYTES + 1)
        if len(data) > MAX_PDF_BYTES:
            raise CorpusError("EXPECTED_REJECT", "PDF exceeds qualified input size")
        return self.import_bytes(data)

    def import_bytes(self, data: bytes) -> tuple[str, int]:
        """Store one bounded PDF byte snapshot by its verified hash."""
        if len(data) > MAX_PDF_BYTES:
            raise CorpusError("EXPECTED_REJECT", "PDF exceeds qualified input size")
        if not data.startswith(b"%PDF-"):
            raise CorpusError("MALFORMED_INPUT", "source has no PDF header")
        digest = hashlib.sha256(data).hexdigest()
        target = self.path(digest)
        if target.exists():
            self.verify(digest, len(data))
        else:
            write_atomic(target, data)
            self.verify(digest, len(data))
        return digest, len(data)

    def verify(self, sha256: str, size: int) -> Path:
        """Rehash an object before it is used by another corpus command."""
        path = self.path(sha256)
        if not path.is_file() or path.stat().st_size != size:
            raise CorpusError("HASH_MISMATCH", "stored PDF size changed")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != sha256:
            raise CorpusError("HASH_MISMATCH", "stored PDF hash changed")
        return path


def load_pool(root: Path) -> tuple[Candidate, ...]:
    """Read and validate the local candidate pool."""
    try:
        payload = json.loads((root / "pool.json").read_bytes())
        if payload["schema_version"] != 1 or not isinstance(payload["candidates"], list):
            raise ValueError("invalid pool schema")
        entries = tuple(
            Candidate(**{**item, "features": tuple(item["features"])})
            for item in payload["candidates"]
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise CorpusError("POOL_INVALID", "cannot read candidate pool") from error
    if len({item.sha256 for item in entries}) != len(entries):
        raise CorpusError("POOL_INVALID", "duplicate PDF hash in candidate pool")
    store = ObjectStore(root)
    for item in entries:
        store.verify(item.sha256, item.size)
    return entries


def save_pool(root: Path, entries: tuple[Candidate, ...]) -> None:
    """Write candidates in a stable order after verifying every object."""
    store = ObjectStore(root)
    ordered = sorted(entries, key=lambda item: (item.source, item.id, item.sha256))
    if len({item.sha256 for item in ordered}) != len(ordered):
        raise CorpusError("POOL_INVALID", "duplicate PDF hash in candidate pool")
    for item in ordered:
        store.verify(item.sha256, item.size)
    write_atomic(
        root / "pool.json",
        canonical_json({"schema_version": 1, "candidates": [asdict(item) for item in ordered]}),
    )
