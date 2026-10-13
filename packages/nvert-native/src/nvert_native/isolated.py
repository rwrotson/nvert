import base64
import binascii
import hashlib
import json
import math
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from nvert_native import ScanPolicy

_MIN_RESULT_BYTES = 256


class NativeWorkerError(Exception):
    """Report a rejected, crashed, or timed-out native scan."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class WorkerPolicy:
    """Bound one isolated native page scan and its serialized result."""

    scan: ScanPolicy = field(default_factory=ScanPolicy)
    timeout_seconds: float = 30.0
    max_cpu_seconds: int = 30
    max_input_bytes: int = 128 * 1024 * 1024
    max_result_bytes: int = 64 * 1024 * 1024

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("worker timeout must be finite and positive")
        if type(self.max_cpu_seconds) is not int or self.max_cpu_seconds <= 0:
            raise ValueError("worker CPU limit must be a positive integer")
        if self.max_input_bytes <= 0:
            raise ValueError("worker input limit must be positive")
        if self.max_result_bytes < _MIN_RESULT_BYTES:
            raise ValueError("worker result limit must be at least 256 bytes")


@dataclass(frozen=True, slots=True)
class IsolatedSpan:
    """Carry a validated lexical span across the worker boundary."""

    object_number: int
    generation: int
    offset: int
    length: int
    kind: str
    raw: bytes


def _command(
    path: Path, page_index: int, policy: WorkerPolicy, result: Path, expected_sha256: str
) -> list[str]:
    return [
        sys.executable,
        "-m",
        "nvert_native._worker",
        str(path),
        str(page_index),
        str(policy.scan.max_decoded_bytes),
        str(policy.scan.max_tokens),
        str(policy.scan.max_streams),
        str(policy.max_cpu_seconds),
        str(policy.max_result_bytes),
        expected_sha256,
        str(result),
    ]


def _parse_span(value: object) -> IsolatedSpan:
    if not isinstance(value, dict):
        raise NativeWorkerError("WORKER_PROTOCOL", "worker span is not an object")
    try:
        raw = base64.b64decode(value["raw"], validate=True)
        span = IsolatedSpan(
            object_number=value["object_number"],
            generation=value["generation"],
            offset=value["offset"],
            length=value["length"],
            kind=value["kind"],
            raw=raw,
        )
    except (binascii.Error, KeyError, TypeError, ValueError) as error:
        raise NativeWorkerError("WORKER_PROTOCOL", "invalid worker span") from error
    if (
        type(span.object_number) is not int
        or type(span.generation) is not int
        or type(span.offset) is not int
        or type(span.length) is not int
        or not isinstance(span.kind, str)
        or span.object_number <= 0
        or span.generation < 0
        or span.offset < 0
        or span.length != len(span.raw)
    ):
        raise NativeWorkerError("WORKER_PROTOCOL", "invalid worker span")
    return span


def _load_payload(path: Path, policy: WorkerPolicy) -> object:
    try:
        if path.stat().st_size > policy.max_result_bytes:
            raise NativeWorkerError("RESULT_LIMIT", "worker result exceeds byte limit")
        return json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        raise NativeWorkerError("WORKER_PROTOCOL", "cannot read worker result") from error


def _read_result(
    path: Path, policy: WorkerPolicy, expected_sha256: str
) -> tuple[IsolatedSpan, ...]:
    response = _load_payload(path, policy)
    if not isinstance(response, dict):
        raise NativeWorkerError("WORKER_PROTOCOL", "worker result is not an object")
    if response.get("status") == "rejected":
        message = response.get("message")
        if not isinstance(message, str):
            raise NativeWorkerError("WORKER_PROTOCOL", "worker rejection has no message")
        raise NativeWorkerError(message.split(":", maxsplit=1)[0], message)
    values = response.get("spans")
    if response.get("status") != "ok" or not isinstance(values, list):
        raise NativeWorkerError("WORKER_PROTOCOL", "worker result has no spans")
    if response.get("input_sha256") != expected_sha256:
        raise NativeWorkerError("WORKER_PROTOCOL", "worker result has wrong input hash")
    if len(values) > policy.scan.max_tokens:
        raise NativeWorkerError("WORKER_PROTOCOL", "worker exceeded token limit")
    spans = tuple(_parse_span(value) for value in values)
    if sum(span.length for span in spans) > policy.scan.max_decoded_bytes:
        raise NativeWorkerError("WORKER_PROTOCOL", "worker exceeded decoded-byte limit")
    return spans


def _exit_status(code: int) -> str:
    if code >= 0:
        return "WORKER_FAILED"
    cpu_signal = getattr(signal, "SIGXCPU", None)
    if cpu_signal is not None and code == -cpu_signal:
        return "WORKER_CPU_LIMIT"
    return "NATIVE_CRASH"


def _run_worker(
    snapshot: Path, result: Path, page_index: int, policy: WorkerPolicy, expected_sha256: str
) -> tuple[IsolatedSpan, ...]:
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed module argv, no shell
            _command(snapshot, page_index, policy, result, expected_sha256),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        raise NativeWorkerError("WORKER_START_FAILED", "cannot start native worker") from error
    try:
        code = process.wait(timeout=policy.timeout_seconds)
    except subprocess.TimeoutExpired as error:
        process.kill()
        process.wait()
        raise NativeWorkerError("WORKER_TIMEOUT", "native worker timed out") from error
    except BaseException:
        process.kill()
        process.wait()
        raise
    if code != 0:
        raise NativeWorkerError(_exit_status(code), "native worker exited without a result")
    return _read_result(result, policy, expected_sha256)


@dataclass(frozen=True, slots=True)
class IsolatedDocument:
    """Scan pages from one private PDF snapshot in separate workers."""

    snapshot: Path
    result: Path
    policy: WorkerPolicy
    input_sha256: str

    def scan_page(self, page_index: int) -> tuple[IsolatedSpan, ...]:
        """Run one page scan without re-copying the PDF snapshot."""
        try:
            self.result.unlink(missing_ok=True)
        except OSError as error:
            raise NativeWorkerError(
                "WORKER_PROTOCOL", "cannot clear prior worker result"
            ) from error
        return _run_worker(self.snapshot, self.result, page_index, self.policy, self.input_sha256)


@contextmanager
def open_isolated_document(
    source: bytes, policy: WorkerPolicy | None = None
) -> Iterator[IsolatedDocument]:
    """Keep one bounded private snapshot for sequential isolated page scans."""
    limits = policy or WorkerPolicy()
    if len(source) > limits.max_input_bytes:
        raise NativeWorkerError("RESOURCE_LIMIT", "input exceeds byte limit")
    with tempfile.TemporaryDirectory(prefix="nvert-native-") as directory:
        snapshot = Path(directory) / "input.pdf"
        result = Path(directory) / "result.json"
        try:
            snapshot.write_bytes(source)
        except OSError as error:
            raise NativeWorkerError("INPUT_IO", "cannot write input snapshot") from error
        yield IsolatedDocument(snapshot, result, limits, hashlib.sha256(source).hexdigest())


def scan_bytes_isolated(
    source: bytes, page_index: int, policy: WorkerPolicy | None = None
) -> tuple[IsolatedSpan, ...]:
    """Scan immutable PDF bytes in a bounded worker and validate the spans."""
    with open_isolated_document(source, policy) as document:
        return document.scan_page(page_index)


def scan_page_isolated(
    path: Path, page_index: int, policy: WorkerPolicy | None = None
) -> tuple[IsolatedSpan, ...]:
    """Snapshot a PDF path before scanning its page in a bounded worker."""
    limits = policy or WorkerPolicy()
    try:
        with path.open("rb") as stream:
            if stream.seek(0, 2) > limits.max_input_bytes:
                raise NativeWorkerError("RESOURCE_LIMIT", "input exceeds byte limit")
            stream.seek(0)
            source = stream.read(limits.max_input_bytes + 1)
    except OSError as error:
        raise NativeWorkerError("INPUT_IO", "cannot read input") from error
    return scan_bytes_isolated(source, page_index, limits)
