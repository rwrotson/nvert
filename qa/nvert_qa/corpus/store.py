import hashlib
import json
import os
import re
import secrets
import stat
from dataclasses import asdict, dataclass
from pathlib import Path

from nvert.services.pdf import InspectionPolicy

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
# The corpus admits exactly the inputs the product's inspection policy admits.
MAX_PDF_BYTES = InspectionPolicy().max_input_bytes
DEFAULT_CORPUS_DIR = Path.home() / ".cache/nvert-corpus"
CORPUS_TIERS = ("smoke", "full")

type _ObjectMetadata = tuple[int, int, int, int, int]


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


def _object_stat(path: Path, size: int) -> os.stat_result:
    try:
        info = path.stat()
    except OSError as error:
        raise CorpusError("HASH_MISMATCH", "stored PDF size changed") from error
    if not stat.S_ISREG(info.st_mode) or info.st_size != size:
        raise CorpusError("HASH_MISMATCH", "stored PDF size changed")
    return info


def _object_metadata(info: os.stat_result) -> _ObjectMetadata:
    # Access time can change when reading an otherwise unchanged object.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class ObjectStore:
    """Keep immutable PDFs by SHA-256 outside the repository."""

    def __init__(self, root: Path, *, reuse_verified: bool = False) -> None:
        self.root = root
        self._verified: dict[str, _ObjectMetadata] | None = {} if reuse_verified else None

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
        if not target.exists():
            write_atomic(target, data)
        self.verify(digest, len(data))
        return digest, len(data)

    def verify(self, sha256: str, size: int) -> Path:
        """Check the stored hash, optionally reusing verification within this store."""
        path = self.path(sha256)
        metadata = _object_metadata(_object_stat(path, size))
        verified = self._verified
        if verified is not None and verified.get(sha256) == metadata:
            return path
        with path.open("rb") as stream:
            if _object_metadata(os.fstat(stream.fileno())) != metadata:
                raise CorpusError("HASH_MISMATCH", "stored PDF changed during verification")
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if _object_metadata(os.fstat(stream.fileno())) != metadata:
                raise CorpusError("HASH_MISMATCH", "stored PDF changed during verification")
        if digest != sha256:
            raise CorpusError("HASH_MISMATCH", "stored PDF hash changed")
        if _object_metadata(_object_stat(path, size)) != metadata:
            raise CorpusError("HASH_MISMATCH", "stored PDF changed during verification")
        if verified is not None:
            verified[sha256] = metadata
        return path

    def load_pool(self) -> tuple[Candidate, ...]:
        """Read and validate the local candidate pool."""
        try:
            payload = json.loads((self.root / "pool.json").read_bytes())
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
        for item in entries:
            self.verify(item.sha256, item.size)
        return entries

    def save_pool(self, entries: tuple[Candidate, ...]) -> None:
        """Write candidates in a stable order after verifying every object."""
        ordered = sorted(entries, key=lambda item: (item.source, item.id, item.sha256))
        if len({item.sha256 for item in ordered}) != len(ordered):
            raise CorpusError("POOL_INVALID", "duplicate PDF hash in candidate pool")
        for item in ordered:
            self.verify(item.sha256, item.size)
        write_atomic(
            self.root / "pool.json",
            canonical_json({"schema_version": 1, "candidates": [asdict(item) for item in ordered]}),
        )


def load_pool(root: Path) -> tuple[Candidate, ...]:
    """Read and validate the local candidate pool."""
    return ObjectStore(root).load_pool()


def save_pool(root: Path, entries: tuple[Candidate, ...]) -> None:
    """Write candidates in a stable order after verifying every object."""
    ObjectStore(root).save_pool(entries)
