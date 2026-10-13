import base64
import binascii
import json
import math
import subprocess
import sys
import tempfile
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
    max_input_bytes: int = 128 * 1024 * 1024
    max_result_bytes: int = 64 * 1024 * 1024

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("worker timeout must be finite and positive")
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


def _command(path: Path, page_index: int, policy: WorkerPolicy, result: Path) -> list[str]:
    return [
        sys.executable,
        "-m",
        "nvert_native._worker",
        str(path),
        str(page_index),
        str(policy.scan.max_decoded_bytes),
        str(policy.scan.max_tokens),
        str(policy.scan.max_streams),
        str(policy.max_result_bytes),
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


def _read_result(path: Path, policy: WorkerPolicy) -> tuple[IsolatedSpan, ...]:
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
    if len(values) > policy.scan.max_tokens:
        raise NativeWorkerError("WORKER_PROTOCOL", "worker exceeded token limit")
    spans = tuple(_parse_span(value) for value in values)
    if sum(span.length for span in spans) > policy.scan.max_decoded_bytes:
        raise NativeWorkerError("WORKER_PROTOCOL", "worker exceeded decoded-byte limit")
    return spans


def _run_worker(
    snapshot: Path, result: Path, page_index: int, policy: WorkerPolicy
) -> tuple[IsolatedSpan, ...]:
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed module argv, no shell
            _command(snapshot, page_index, policy, result),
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
        status = "NATIVE_CRASH" if code < 0 else "WORKER_FAILED"
        raise NativeWorkerError(status, "native worker exited without a result")
    return _read_result(result, policy)


def scan_bytes_isolated(
    source: bytes, page_index: int, policy: WorkerPolicy | None = None
) -> tuple[IsolatedSpan, ...]:
    """Scan immutable PDF bytes in a bounded worker and validate the spans."""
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
        return _run_worker(snapshot, result, page_index, limits)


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
