import base64
import binascii
import hashlib
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from nvert_native import ScanPolicy

_MIN_RESULT_BYTES = 256
_SPAN_KINDS = frozenset(
    {
        "array_close",
        "array_open",
        "bool",
        "brace_close",
        "brace_open",
        "comment",
        "dict_close",
        "dict_open",
        "integer",
        "name",
        "null",
        "real",
        "space",
        "string",
        "word",
    }
)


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
    max_memory_bytes: int | None = None
    max_rss_bytes: int | None = 512 * 1024 * 1024

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("worker timeout must be finite and positive")
        if type(self.max_cpu_seconds) is not int or self.max_cpu_seconds <= 0:
            raise ValueError("worker CPU limit must be a positive integer")
        if self.max_memory_bytes is not None and (
            type(self.max_memory_bytes) is not int or self.max_memory_bytes <= 0
        ):
            raise ValueError("worker memory limit must be a positive integer")
        if self.max_rss_bytes is not None and (
            type(self.max_rss_bytes) is not int or self.max_rss_bytes <= 0
        ):
            raise ValueError("worker RSS limit must be a positive integer")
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


@dataclass(frozen=True, slots=True)
class IsolatedSummary:
    """Carry validated PDF structure from a worker inspection."""

    pdf_version: str
    page_count: int
    approximate_object_count: int
    encrypted: bool
    qpdf_version: str
    lcms_version: int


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
        str(policy.max_memory_bytes or 0),
        str(policy.max_result_bytes),
        expected_sha256,
        str(result),
    ]


def _parse_span(value: object, remaining: int) -> IsolatedSpan:
    if not isinstance(value, dict):
        raise NativeWorkerError("WORKER_PROTOCOL", "worker span is not an object")
    try:
        length = value["length"]
        encoded = value["raw"]
        if type(length) is not int or length <= 0:
            raise NativeWorkerError("WORKER_PROTOCOL", "invalid worker span")
        if length > remaining:
            raise NativeWorkerError("WORKER_PROTOCOL", "worker exceeded decoded-byte limit")
        if not isinstance(encoded, str) or len(encoded) > 4 * ((length + 2) // 3):
            raise NativeWorkerError("WORKER_PROTOCOL", "invalid worker span")
        raw = base64.b64decode(encoded, validate=True)
        span = IsolatedSpan(
            object_number=value["object_number"],
            generation=value["generation"],
            offset=value["offset"],
            length=length,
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
        or span.kind not in _SPAN_KINDS
        or span.object_number <= 0
        or span.generation < 0
        or span.offset < 0
        or span.length <= 0
        or span.length != len(span.raw)
    ):
        raise NativeWorkerError("WORKER_PROTOCOL", "invalid worker span")
    return span


def _load_payload(path: Path, policy: WorkerPolicy) -> object:
    try:
        with path.open("rb") as stream:
            payload = stream.read(policy.max_result_bytes + 1)
        if len(payload) > policy.max_result_bytes:
            raise NativeWorkerError("RESULT_LIMIT", "worker result exceeds byte limit")
        return json.loads(payload)
    except (OSError, ValueError) as error:
        raise NativeWorkerError("WORKER_PROTOCOL", "cannot read worker result") from error


def _read_response(path: Path, policy: WorkerPolicy, expected_sha256: str) -> dict[str, object]:
    response = _load_payload(path, policy)
    if not isinstance(response, dict):
        raise NativeWorkerError("WORKER_PROTOCOL", "worker result is not an object")
    if response.get("status") == "rejected":
        message = response.get("message")
        if not isinstance(message, str):
            raise NativeWorkerError("WORKER_PROTOCOL", "worker rejection has no message")
        raise NativeWorkerError(message.split(":", maxsplit=1)[0], message)
    if response.get("input_sha256") != expected_sha256:
        raise NativeWorkerError("WORKER_PROTOCOL", "worker result has wrong input hash")
    return response


def _read_result(
    path: Path, policy: WorkerPolicy, expected_sha256: str
) -> tuple[IsolatedSpan, ...]:
    response = _read_response(path, policy, expected_sha256)
    values = response.get("spans")
    if response.get("status") != "ok" or not isinstance(values, list):
        raise NativeWorkerError("WORKER_PROTOCOL", "worker result has no spans")
    if len(values) > policy.scan.max_tokens:
        raise NativeWorkerError("WORKER_PROTOCOL", "worker exceeded token limit")
    remaining = policy.scan.max_decoded_bytes
    spans_list = []
    for value in values:
        span = _parse_span(value, remaining)
        remaining -= span.length
        spans_list.append(span)
    spans = tuple(spans_list)
    _check_span_sequence(spans, policy)
    return spans


def _check_span_sequence(spans: tuple[IsolatedSpan, ...], policy: WorkerPolicy) -> None:
    current_ref: tuple[int, int] | None = None
    expected_offset = 0
    stream_count = 0
    for span in spans:
        ref = (span.object_number, span.generation)
        if ref != current_ref or (span.offset == 0 and expected_offset != 0):
            stream_count += 1
            current_ref = ref
            expected_offset = 0
        if span.offset != expected_offset:
            raise NativeWorkerError("WORKER_PROTOCOL", "worker spans have a gap or overlap")
        expected_offset += span.length
    if stream_count > policy.scan.max_streams:
        raise NativeWorkerError("WORKER_PROTOCOL", "worker exceeded stream limit")


def _read_summary(path: Path, policy: WorkerPolicy, expected_sha256: str) -> IsolatedSummary:
    response = _read_response(path, policy, expected_sha256)
    value = response.get("summary")
    if response.get("status") != "summary" or not isinstance(value, dict):
        raise NativeWorkerError("WORKER_PROTOCOL", "worker result has no summary")
    fields = (
        "pdf_version",
        "page_count",
        "approximate_object_count",
        "encrypted",
        "qpdf_version",
        "lcms_version",
    )
    if set(value) != set(fields):
        raise NativeWorkerError("WORKER_PROTOCOL", "worker summary has invalid fields")
    summary = IsolatedSummary(**value)
    if (
        not isinstance(summary.pdf_version, str)
        or not isinstance(summary.qpdf_version, str)
        or not summary.pdf_version
        or not summary.qpdf_version
        or type(summary.page_count) is not int
        or type(summary.approximate_object_count) is not int
        or type(summary.encrypted) is not bool
        or type(summary.lcms_version) is not int
        or summary.page_count < 0
        or summary.approximate_object_count < 0
        or summary.lcms_version < 0
    ):
        raise NativeWorkerError("WORKER_PROTOCOL", "worker summary has invalid values")
    return summary


def _exit_status(code: int) -> str:
    if code >= 0:
        return "WORKER_FAILED"
    cpu_signal = getattr(signal, "SIGXCPU", None)
    if cpu_signal is not None and code == -cpu_signal:
        return "WORKER_CPU_LIMIT"
    return "NATIVE_CRASH"


def _worker_rss_bytes(pid: int) -> int:
    executable = shutil.which("ps")
    if executable is None:
        raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "cannot measure worker RSS")
    try:
        result = subprocess.run(  # noqa: S603 - resolved executable and fixed arguments
            [executable, "-o", "rss=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=1,
            check=True,
        )
        return int(result.stdout.strip()) * 1024
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "cannot measure worker RSS") from error


def _completed_worker_with_peak(process: subprocess.Popen[bytes], limit: int) -> int | None:
    pid, status, usage = os.wait4(process.pid, os.WNOHANG)
    if pid == 0:
        return None
    code = os.waitstatus_to_exitcode(status)
    process.returncode = code
    # Linux reports KiB; the tested macOS wait4 result is in bytes.
    peak_bytes = usage.ru_maxrss * (1024 if sys.platform.startswith("linux") else 1)
    if peak_bytes > limit:
        raise NativeWorkerError("WORKER_RSS_LIMIT", "native worker exceeded RSS limit")
    return code


def _wait_worker_with_peak(
    process: subprocess.Popen[bytes], limit: int, timeout_seconds: float
) -> int:
    deadline = time.monotonic() + timeout_seconds
    while True:
        code = _completed_worker_with_peak(process, limit)
        if code is not None:
            return code
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NativeWorkerError("WORKER_TIMEOUT", "native worker timed out")
        try:
            rss = _worker_rss_bytes(process.pid)
        except NativeWorkerError:
            code = _completed_worker_with_peak(process, limit)
            if code is not None:
                return code
            raise
        if rss > limit:
            raise NativeWorkerError("WORKER_RSS_LIMIT", "native worker exceeded RSS limit")
        time.sleep(min(remaining, 0.05))


def _wait_worker_polling(process: subprocess.Popen[bytes], policy: WorkerPolicy) -> int:
    deadline = time.monotonic() + policy.timeout_seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NativeWorkerError("WORKER_TIMEOUT", "native worker timed out")
        try:
            return process.wait(timeout=min(remaining, 0.05 if policy.max_rss_bytes else remaining))
        except subprocess.TimeoutExpired:
            if policy.max_rss_bytes is not None:
                try:
                    rss = _worker_rss_bytes(process.pid)
                except NativeWorkerError:
                    if process.poll() is not None:
                        return process.returncode or 0
                    raise
                if rss > policy.max_rss_bytes:
                    raise NativeWorkerError(
                        "WORKER_RSS_LIMIT", "native worker exceeded RSS limit"
                    ) from None


def _wait_worker(process: subprocess.Popen[bytes], policy: WorkerPolicy) -> int:
    if (
        policy.max_rss_bytes is not None
        and sys.platform in ("darwin", "linux")
        and hasattr(os, "wait4")
    ):
        return _wait_worker_with_peak(process, policy.max_rss_bytes, policy.timeout_seconds)
    return _wait_worker_polling(process, policy)


def _start_worker(
    snapshot: Path, result: Path, page_index: int, policy: WorkerPolicy, expected_sha256: str
) -> None:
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
        code = _wait_worker(process, policy)
    except BaseException:
        process.kill()
        process.wait()
        raise
    if code != 0:
        raise NativeWorkerError(_exit_status(code), "native worker exited without a result")


@dataclass(frozen=True, slots=True)
class IsolatedDocument:
    """Inspect and scan one private PDF snapshot in separate workers."""

    snapshot: Path
    result: Path
    policy: WorkerPolicy
    input_sha256: str

    def _execute(self, page_index: int) -> None:
        try:
            self.result.unlink(missing_ok=True)
        except OSError as error:
            raise NativeWorkerError(
                "WORKER_PROTOCOL", "cannot clear prior worker result"
            ) from error
        _start_worker(self.snapshot, self.result, page_index, self.policy, self.input_sha256)

    def inspect(self) -> IsolatedSummary:
        """Read bounded PDF structure without loading the native reader in the parent."""
        self._execute(-1)
        return _read_summary(self.result, self.policy, self.input_sha256)

    def scan_page(self, page_index: int) -> tuple[IsolatedSpan, ...]:
        """Run one page scan without re-copying the PDF snapshot."""
        if page_index < 0:
            raise ValueError("page index must be nonnegative")
        self._execute(page_index)
        return _read_result(self.result, self.policy, self.input_sha256)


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
