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
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from nvert_native import InterpretPolicy, ScanPolicy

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
    interpret: InterpretPolicy = field(default_factory=InterpretPolicy)
    max_pages_per_worker: int = 32

    def __post_init__(self) -> None:
        if type(self.max_pages_per_worker) is not int or self.max_pages_per_worker <= 0:
            raise ValueError("worker page chunk must be a positive integer")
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
    _check_span_sequence(spans, policy.scan.max_streams)
    return spans


def _check_span_sequence(spans: tuple[IsolatedSpan, ...], max_streams: int) -> None:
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
    if stream_count > max_streams:
        raise NativeWorkerError("WORKER_PROTOCOL", "worker exceeded stream limit")


_COLOR_OPERATORS = frozenset({"g", "G", "rg", "RG", "k", "K", "cs", "CS", "sc", "SC", "scn", "SCN"})
_PAINT_KINDS = frozenset({"path_fill", "path_stroke", "path_fill_stroke", "text", "stencil_mask"})
_BLOCKER_CODES = frozenset(
    {
        "INVALID_CONTENT",
        "MISSING_RESOURCE",
        "MISSING_SOURCE_PROFILE",
        "UNSUPPORTED_BLEND_MODE",
        "UNSUPPORTED_COLOR_SPACE",
        "UNSUPPORTED_FORM_CONTEXT",
        "UNSUPPORTED_INLINE_IMAGE",
        "UNSUPPORTED_OPERATOR",
        "UNSUPPORTED_PATTERN",
        "UNSUPPORTED_SHADING",
        "UNSUPPORTED_TYPE3_FONT",
    }
)
_MAX_RECORDED_BLOCKERS = 64
_MAX_LABEL_LENGTH = 256
_PAGE_FIELDS = frozenset(
    {
        "page_index",
        "spans",
        "color_ops",
        "paints",
        "blockers",
        "blocker_count",
        "images_skipped",
        "graphics_state_uses",
    }
)
_FILL_MODES = frozenset({0, 2, 4, 6})
_STROKE_MODES = frozenset({1, 2, 5, 6})


@dataclass(frozen=True, slots=True)
class IsolatedColorOp:
    """Carry one validated color-setting instruction across the worker boundary."""

    instruction: int
    target: str
    op: str
    family: str
    resource: bytes
    operand_spans: tuple[int, ...]
    first_span: int
    operator_span: int
    space_source: int


@dataclass(frozen=True, slots=True)
class IsolatedPaint:
    """Carry one validated paint use and its defining color ops."""

    instruction: int
    kind: str
    render_mode: int
    uses_fill: bool
    uses_stroke: bool
    fill_source: int
    stroke_source: int
    start_span: int
    operator_span: int


@dataclass(frozen=True, slots=True)
class IsolatedBlocker:
    """Carry one validated page blocker."""

    code: str
    span: int
    message: str


@dataclass(frozen=True, slots=True)
class IsolatedPage:
    """Carry one validated page interpretation."""

    page_index: int
    spans: tuple[IsolatedSpan, ...]
    color_ops: tuple[IsolatedColorOp, ...]
    paints: tuple[IsolatedPaint, ...]
    blockers: tuple[IsolatedBlocker, ...]
    blocker_count: int
    images_skipped: int
    graphics_state_uses: int


def _interpret_command(
    path: Path, pages: Sequence[int], policy: WorkerPolicy, result: Path, expected_sha256: str
) -> list[str]:
    limits = policy.interpret
    return [
        sys.executable,
        "-m",
        "nvert_native._interpret_worker",
        str(path),
        ",".join(str(page) for page in pages),
        str(limits.scan.max_decoded_bytes),
        str(limits.scan.max_tokens),
        str(limits.scan.max_streams),
        str(limits.max_stack_depth),
        str(limits.max_operands),
        str(policy.max_cpu_seconds),
        str(policy.max_memory_bytes or 0),
        str(policy.max_result_bytes),
        expected_sha256,
        str(result),
    ]


def _protocol(message: str) -> NativeWorkerError:
    return NativeWorkerError("WORKER_PROTOCOL", message)


def _field(record: dict[str, object], name: str) -> object:
    try:
        return record[name]
    except KeyError as error:
        raise _protocol(f"worker record has no {name}") from error


def _integer(record: dict[str, object], name: str, minimum: int, maximum: int) -> int:
    value = _field(record, name)
    if type(value) is not int or not minimum <= value <= maximum:
        raise _protocol(f"invalid worker {name}")
    return value


def _boolean(record: dict[str, object], name: str) -> bool:
    value = _field(record, name)
    if type(value) is not bool:
        raise _protocol(f"invalid worker {name}")
    return value


def _label(record: dict[str, object], name: str, allowed: frozenset[str] | None = None) -> str:
    value = _field(record, name)
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_LABEL_LENGTH
        or (allowed is not None and value not in allowed)
    ):
        raise _protocol(f"invalid worker {name}")
    return value


def _records(value: object, name: str, limit: int) -> list[dict[str, object]]:
    if not isinstance(value, list) or len(value) > limit:
        raise _protocol(f"invalid worker {name}")
    if not all(isinstance(item, dict) for item in value):
        raise _protocol(f"invalid worker {name}")
    return value


def _is_operator(spans: tuple[IsolatedSpan, ...], index: int, op: str | None = None) -> bool:
    span = spans[index]
    return span.kind == "word" and (op is None or span.raw == op.encode("ascii"))


def _parse_color_op(
    record: dict[str, object], index: int, spans: tuple[IsolatedSpan, ...], previous: int
) -> IsolatedColorOp:
    last_span = len(spans) - 1
    op = _label(record, "op", _COLOR_OPERATORS)
    target = _label(record, "target", frozenset({"fill", "stroke"}))
    if (target == "stroke") != op[0].isupper():
        raise _protocol("worker color op target differs from its operator")
    resource_text = _field(record, "resource")
    operand_values = _field(record, "operand_spans")
    if not isinstance(resource_text, str) or not isinstance(operand_values, list):
        raise _protocol("invalid worker color op")
    try:
        resource = base64.b64decode(resource_text, validate=True)
    except binascii.Error as error:
        raise _protocol("invalid worker color op resource") from error
    operator_span = _integer(record, "operator_span", 0, last_span)
    operand_spans = tuple(operand_values)
    if (
        len(resource) > _MAX_LABEL_LENGTH
        or not all(type(item) is int for item in operand_spans)
        or list(operand_spans) != sorted(set(operand_spans))
        or any(not 0 <= item < operator_span for item in operand_spans)
        or any(spans[item].kind in {"space", "comment"} for item in operand_spans)
        or not _is_operator(spans, operator_span, op)
    ):
        raise _protocol("invalid worker color op spans")
    first_span = _integer(record, "first_span", 0, operator_span)
    if first_span != (operand_spans[0] if operand_spans else operator_span):
        raise _protocol("invalid worker color op first span")
    instruction = _integer(record, "instruction", previous + 1, len(spans))
    return IsolatedColorOp(
        instruction=instruction,
        target=target,
        op=op,
        family=_label(record, "family"),
        resource=resource,
        operand_spans=operand_spans,
        first_span=first_span,
        operator_span=operator_span,
        space_source=_integer(record, "space_source", -1, index),
    )


def _check_source(source: int, target: str, ops: tuple[IsolatedColorOp, ...]) -> None:
    if source >= 0 and ops[source].target != target:
        raise _protocol("worker paint source has the wrong target")


def _expected_uses(kind: str, render_mode: int) -> tuple[bool, bool]:
    if kind == "text":
        return render_mode in _FILL_MODES, render_mode in _STROKE_MODES
    if kind == "path_fill_stroke":
        return True, True
    return kind != "path_stroke", kind == "path_stroke"


def _parse_paint(
    record: dict[str, object], spans: tuple[IsolatedSpan, ...], ops: tuple[IsolatedColorOp, ...]
) -> IsolatedPaint:
    kind = _label(record, "kind", _PAINT_KINDS)
    render_mode = _integer(record, "render_mode", -1, 7)
    if (render_mode >= 0) != (kind == "text"):
        raise _protocol("invalid worker paint render mode")
    paint = IsolatedPaint(
        instruction=_integer(record, "instruction", 0, len(spans)),
        kind=kind,
        render_mode=render_mode,
        uses_fill=_boolean(record, "uses_fill"),
        uses_stroke=_boolean(record, "uses_stroke"),
        fill_source=_integer(record, "fill_source", -1, len(ops) - 1),
        stroke_source=_integer(record, "stroke_source", -1, len(ops) - 1),
        start_span=_integer(record, "start_span", 0, len(spans) - 1),
        operator_span=_integer(record, "operator_span", 0, len(spans) - 1),
    )
    if (paint.uses_fill, paint.uses_stroke) != _expected_uses(kind, render_mode):
        raise _protocol("worker paint uses differ from its kind")
    if paint.start_span > paint.operator_span or not _is_operator(spans, paint.operator_span):
        raise _protocol("invalid worker paint spans")
    _check_source(paint.fill_source, "fill", ops)
    _check_source(paint.stroke_source, "stroke", ops)
    return paint


def _parse_blocker(record: dict[str, object], span_count: int) -> IsolatedBlocker:
    return IsolatedBlocker(
        code=_label(record, "code", _BLOCKER_CODES),
        span=_integer(record, "span", -1, span_count - 1),
        message=_label(record, "message"),
    )


def _parse_page(value: dict[str, object], policy: WorkerPolicy, page_index: int) -> IsolatedPage:
    if set(value) != _PAGE_FIELDS:
        raise _protocol("worker page has invalid fields")
    if _integer(value, "page_index", page_index, page_index) != page_index:
        raise _protocol("worker returned another page")
    scan = policy.interpret.scan
    remaining = scan.max_decoded_bytes
    span_list = []
    for item in _records(value["spans"], "spans", scan.max_tokens):
        span = _parse_span(item, remaining)
        remaining -= span.length
        span_list.append(span)
    spans = tuple(span_list)
    _check_span_sequence(spans, scan.max_streams)
    op_list: list[IsolatedColorOp] = []
    for index, record in enumerate(_records(value["color_ops"], "color_ops", len(spans))):
        previous = op_list[-1].instruction if op_list else -1
        op_list.append(_parse_color_op(record, index, spans, previous))
    ops = tuple(op_list)
    paints = tuple(
        _parse_paint(record, spans, ops)
        for record in _records(value["paints"], "paints", len(spans))
    )
    blockers = tuple(
        _parse_blocker(record, len(spans))
        for record in _records(value["blockers"], "blockers", _MAX_RECORDED_BLOCKERS)
    )
    # Each blocker names an operator span, or is one of at most four page-level conditions.
    blocker_count = _integer(value, "blocker_count", len(blockers), len(spans) + 4)
    if blocker_count != len(blockers) and len(blockers) != _MAX_RECORDED_BLOCKERS:
        raise _protocol("worker blocker count differs from its records")
    return IsolatedPage(
        page_index=page_index,
        spans=spans,
        color_ops=ops,
        paints=paints,
        blockers=blockers,
        blocker_count=blocker_count,
        images_skipped=_integer(value, "images_skipped", 0, len(spans)),
        graphics_state_uses=_integer(value, "graphics_state_uses", 0, len(spans)),
    )


def _read_interpretation(
    path: Path, policy: WorkerPolicy, expected_sha256: str, pages: Sequence[int]
) -> tuple[IsolatedPage, ...]:
    response = _read_response(path, policy, expected_sha256)
    values = response.get("pages")
    if response.get("status") != "interpreted" or not isinstance(values, list):
        raise _protocol("worker result has no pages")
    records = _records(values, "pages", len(pages))
    if len(records) != len(pages):
        raise _protocol("worker returned another page count")
    return tuple(
        _parse_page(record, policy, page) for record, page in zip(records, pages, strict=True)
    )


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
    _run_worker(_command(snapshot, page_index, policy, result, expected_sha256), policy)


def _run_worker(command: list[str], policy: WorkerPolicy) -> None:
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed module argv, no shell
            command,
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

    def interpret_pages(self, page_indexes: Sequence[int]) -> tuple[IsolatedPage, ...]:
        """Interpret pages in bounded workers of at most max_pages_per_worker pages each."""
        if any(type(page) is not int or page < 0 for page in page_indexes):
            raise ValueError("page indexes must be nonnegative integers")
        chunk = self.policy.max_pages_per_worker
        pages: list[IsolatedPage] = []
        for start in range(0, len(page_indexes), chunk):
            requested = tuple(page_indexes[start : start + chunk])
            try:
                self.result.unlink(missing_ok=True)
            except OSError as error:
                raise NativeWorkerError(
                    "WORKER_PROTOCOL", "cannot clear prior worker result"
                ) from error
            _run_worker(
                _interpret_command(
                    self.snapshot, requested, self.policy, self.result, self.input_sha256
                ),
                self.policy,
            )
            pages.extend(
                _read_interpretation(self.result, self.policy, self.input_sha256, requested)
            )
        return tuple(pages)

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
