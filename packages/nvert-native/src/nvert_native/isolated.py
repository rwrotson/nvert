import base64
import binascii
import ctypes
import hashlib
import json
import math
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from io import BufferedIOBase, BytesIO
from pathlib import Path
from typing import Final, final

from nvert_native import InterpretPolicy, ScanPolicy

_MIN_RESULT_BYTES: Final[int] = 256
_READ_BLOCK_SIZE: Final[int] = 1024**2
_INLINE_PREFIX_LENGTH: Final[int] = 2
_SPAN_KINDS: Final[frozenset[str]] = frozenset(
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
        "inline_image",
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

    @property
    def memory_budget(self) -> int:
        """Return the hard allocation budget a worker enforces, or 0 for none.

        An explicit max_memory_bytes wins; otherwise the RSS limit is also the hard budget.
        """
        return self.max_memory_bytes or self.max_rss_bytes or 0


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
        str(policy.memory_budget),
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


def _read_bounded(stream: BufferedIOBase, size: int) -> bytes:
    with BytesIO() as data:
        while size > 0 and (chunk := stream.read1(min(size, _READ_BLOCK_SIZE))):
            data.write(chunk)
            size -= len(chunk)
        return data.getvalue()


def _load_payload(path: Path, policy: WorkerPolicy) -> object:
    try:
        with path.open("rb") as stream:
            payload = _read_bounded(stream, policy.max_result_bytes + 1)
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
    for index, span in enumerate(spans):
        ref = (span.object_number, span.generation)
        if ref != current_ref or (span.offset == 0 and expected_offset != 0):
            stream_count += 1
            current_ref = ref
            expected_offset = 0
        if span.offset != expected_offset:
            raise NativeWorkerError("WORKER_PROTOCOL", "worker spans have a gap or overlap")
        if span.kind == "inline_image" and (
            index < _INLINE_PREFIX_LENGTH
            or spans[index - 1].kind != "space"
            or spans[index - 1].length != 1
            or spans[index - 2].kind != "word"
            or spans[index - 2].raw != b"ID"
        ):
            raise NativeWorkerError("WORKER_PROTOCOL", "invalid worker span")
        expected_offset += span.length
    if stream_count > max_streams:
        raise NativeWorkerError("WORKER_PROTOCOL", "worker exceeded stream limit")


_COLOR_OPERATORS: Final[frozenset[str]] = frozenset(
    {"g", "G", "rg", "RG", "k", "K", "cs", "CS", "sc", "SC", "scn", "SCN"}
)
# Operators that select or use a named color space, lowercased.
_SPACE_OPERATORS: Final[frozenset[str]] = frozenset({"cs", "sc", "scn"})
_PAINT_KINDS: Final[frozenset[str]] = frozenset(
    {"path_fill", "path_stroke", "path_fill_stroke", "text", "type3_text", "stencil_mask"}
)
_TEXT_KINDS: Final[frozenset[str]] = frozenset({"text", "type3_text"})
_PATTERN_CALLERS: Final[frozenset[bytes]] = frozenset(
    {b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"Tj", b"TJ", b"'", b'"', b"Do"}
)
_PROTECTED_KINDS: Final[frozenset[str]] = frozenset({"soft_mask", "uncolored_pattern"})
_CALLER_OPERATORS: Final[Mapping[str, frozenset[bytes]]] = {
    "form": frozenset({b"Do"}),
    "type3_glyph": frozenset({b"Tj", b"TJ", b"'", b'"'}),
    "soft_mask": frozenset({b"gs"}),
    # A pattern cell runs when the first paint that uses the pattern does.
    "pattern": _PATTERN_CALLERS,
    "uncolored_pattern": _PATTERN_CALLERS,
}
_INHERITED_COLOR: Final[int] = -2
_MAX_OBJECT_NUMBER: Final[int] = 2**31 - 1
_MAX_GENERATION: Final[int] = 65_535
_BLOCKER_CODES: Final[frozenset[str]] = frozenset(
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
_MAX_RECORDED_BLOCKERS: Final[int] = 64
_MAX_LABEL_LENGTH: Final[int] = 256
_PAGE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "page_index",
        "spans",
        "invocations",
        "color_ops",
        "paints",
        "text_coverage",
        "shadings",
        "blends",
        "blockers",
        "blocker_count",
        "images_skipped",
        "graphics_state_uses",
        "background",
        "images",
    }
)
_BACKGROUND_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "kind",
        "paint",
        "geometry_known",
        "ctm",
        "single_rect",
        "rect",
        "clips",
        "clipped",
        "transparent",
        "optional",
        "grouped",
    }
)
_BOUNDED_PAINT_KINDS: Final[frozenset[str]] = frozenset(
    {"path_fill", "path_stroke", "path_fill_stroke", "stencil_mask"}
)
_IDENTITY: Final[tuple[float, ...]] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_ZERO_BOX: Final[tuple[float, ...]] = (0.0, 0.0, 0.0, 0.0)

# An affine matrix (a, b, c, d, e, f) and an axis-aligned box (x0, y0, x1, y1).
type Matrix = tuple[float, float, float, float, float, float]
type Box = tuple[float, float, float, float]
_INTENTS: Final[frozenset[str]] = frozenset(
    {"AbsoluteColorimetric", "Perceptual", "RelativeColorimetric", "Saturation"}
)
_FILL_MODES: Final[frozenset[int]] = frozenset({0, 2, 4, 6})
_STROKE_MODES: Final[frozenset[int]] = frozenset({1, 2, 5, 6})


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
    invocation: int
    # The ICC profile stream of an ICCBased family, otherwise None.
    profile: tuple[int, int] | None = None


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
    invocation: int
    # Default user space bounds of path points or the stencil unit square, when known.
    bbox: Box | None = None
    intent: str = "RelativeColorimetric"
    # Overprint is enabled for the channel when the paint runs.
    fill_overprint: bool = False
    stroke_overprint: bool = False
    transfer_function: bool = False


@dataclass(frozen=True, slots=True)
class IsolatedTextCoverage:
    """Bound one text show across a page axis when its font metrics permit it."""

    operator_span: int
    invocation: int
    axis: str
    extent: float


@dataclass(frozen=True, slots=True)
class IsolatedShading:
    """Carry one validated direct or pattern shading use."""

    instruction: int
    kind: str
    resource: bytes
    # The shading object, or 0 0 for a direct shading inside a shading pattern.
    shading: tuple[int, int]
    pattern: tuple[int, int] | None
    operator_span: int
    invocation: int
    intent: str
    overprint: bool
    transparent: bool
    protected_role: bool
    # Default user space bounds of the clip that a direct shading fills.
    bbox: Box | None = None
    transfer_function: bool = False


@dataclass(frozen=True, slots=True)
class IsolatedBlend:
    """Carry one validated ExtGState use that selects a non-normal blend mode."""

    instruction: int
    resource: bytes
    # The ExtGState object, or None when the dictionary is direct.
    state: tuple[int, int] | None
    modes: tuple[str, ...]
    operator_span: int
    invocation: int
    protected_role: bool


@dataclass(frozen=True, slots=True)
class IsolatedClip:
    """Carry one enclosing Form /BBox and the matrix that maps it to default user space."""

    matrix: Matrix
    box: Box


@dataclass(frozen=True, slots=True)
class IsolatedBackground:
    """Carry the graphics conditions of a page's first visible mark."""

    kind: str = "none"
    paint: int = -1
    geometry_known: bool = False
    ctm: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    single_rect: bool = False
    # The x, y, width, and height operands of the single re.
    rect: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    clips: tuple[IsolatedClip, ...] = ()
    clipped: bool = False
    transparent: bool = False
    optional: bool = False
    grouped: bool = False


@dataclass(frozen=True, slots=True)
class IsolatedImage:
    """Carry one non-stencil image use; object 0 denotes inline data."""

    instruction: int
    operator_span: int
    invocation: int
    object_number: int
    generation: int
    resource: bytes
    bbox: Box | None
    ctm: Matrix
    opaque: bool
    canvas_cover_eligible: bool
    transfer_function: bool = False


@dataclass(frozen=True, slots=True)
class IsolatedInvocation:
    """Carry one validated content invocation: the page, a Form, an appearance, a mask, a glyph."""

    kind: str
    parent: int
    object_number: int
    generation: int
    resource: bytes
    caller_span: int
    first_span: int
    span_count: int
    depth: int
    # A soft-mask group and everything it invokes define coverage and are never edited.
    protected: bool = False
    # Runs inside an annotation appearance, which starts from its own default state.
    annotation: bool = False

    @property
    def end_span(self) -> int:
        """Return the index after the invocation's last span."""
        return self.first_span + self.span_count

    def owns(self, span: int) -> bool:
        """Report whether a page span index belongs to this invocation."""
        return self.first_span <= span < self.end_span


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
    invocations: tuple[IsolatedInvocation, ...]
    background: IsolatedBackground = IsolatedBackground()
    images: tuple[IsolatedImage, ...] = ()
    shadings: tuple[IsolatedShading, ...] = ()
    blends: tuple[IsolatedBlend, ...] = ()
    text_coverage: tuple[IsolatedTextCoverage, ...] = ()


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
        str(limits.max_form_depth),
        str(limits.max_invocations),
        str(policy.max_cpu_seconds),
        str(policy.memory_budget),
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


def _floats(record: dict[str, object], name: str, count: int) -> tuple[float, ...]:
    value = _field(record, name)
    if (
        not isinstance(value, list)
        or len(value) != count
        or not all(type(item) in (int, float) and math.isfinite(item) for item in value)
    ):
        raise _protocol(f"invalid worker {name}")
    return tuple(float(item) for item in value)


def _quad(record: dict[str, object], name: str) -> tuple[float, float, float, float]:
    first, second, third, fourth = _floats(record, name, 4)
    return (first, second, third, fourth)


def _box(record: dict[str, object], name: str) -> Box:
    box = _quad(record, name)
    if box[0] > box[2] or box[1] > box[3]:
        raise _protocol(f"invalid worker {name}")
    return box


def _optional_box(record: dict[str, object]) -> Box | None:
    if not _boolean(record, "has_bbox"):
        if _floats(record, "bbox", 4) != _ZERO_BOX:
            raise _protocol("invalid worker bbox")
        return None
    return _box(record, "bbox")


def _matrix(record: dict[str, object], name: str) -> Matrix:
    a, b, c, d, e, f = _floats(record, name, 6)
    return (a, b, c, d, e, f)


def _records(value: object, name: str, limit: int) -> list[dict[str, object]]:
    if not isinstance(value, list) or len(value) > limit:
        raise _protocol(f"invalid worker {name}")
    if not all(isinstance(item, dict) for item in value):
        raise _protocol(f"invalid worker {name}")
    return value


def _is_operator(spans: tuple[IsolatedSpan, ...], index: int, op: str | None = None) -> bool:
    span = spans[index]
    return span.kind == "word" and (op is None or span.raw == op.encode("ascii"))


def _resource(record: dict[str, object], name: str) -> bytes:
    text = _field(record, name)
    if not isinstance(text, str):
        raise _protocol(f"invalid worker {name}")
    try:
        value = base64.b64decode(text, validate=True)
    except binascii.Error as error:
        raise _protocol(f"invalid worker {name}") from error
    if len(value) > _MAX_LABEL_LENGTH:
        raise _protocol(f"invalid worker {name}")
    return value


def _parse_page_invocation(record: dict[str, object], span_count: int) -> IsolatedInvocation:
    invocation = IsolatedInvocation(
        kind=_label(record, "kind", frozenset({"page"})),
        parent=_integer(record, "parent", -1, -1),
        object_number=_integer(record, "object_number", 0, 0),
        generation=_integer(record, "generation", 0, 0),
        resource=_resource(record, "resource"),
        caller_span=_integer(record, "caller_span", -1, -1),
        first_span=_integer(record, "first_span", 0, 0),
        span_count=_integer(record, "span_count", 0, span_count),
        depth=_integer(record, "depth", 0, 0),
    )
    if invocation.resource:
        raise _protocol("worker page invocation has a resource name")
    return invocation


def _parse_appearance(
    record: dict[str, object],
    previous: list[IsolatedInvocation],
    spans: tuple[IsolatedSpan, ...],
) -> IsolatedInvocation:
    """Validate an annotation appearance, which the page runs after its own content."""
    cursor = previous[-1].end_span
    invocation = IsolatedInvocation(
        kind="appearance",
        parent=_integer(record, "parent", 0, 0),
        object_number=_integer(record, "object_number", 1, _MAX_OBJECT_NUMBER),
        generation=_integer(record, "generation", 0, _MAX_GENERATION),
        resource=_resource(record, "resource"),
        caller_span=_integer(record, "caller_span", -1, -1),
        first_span=_integer(record, "first_span", cursor, cursor),
        span_count=_integer(record, "span_count", 0, len(spans) - cursor),
        depth=_integer(record, "depth", 1, 1),
        annotation=True,
    )
    if not invocation.resource.startswith((b"/N", b"/R", b"/D")):
        raise _protocol("worker appearance has no appearance entry")
    _check_owned_spans(invocation, spans)
    return invocation


def _check_owned_spans(invocation: IsolatedInvocation, spans: tuple[IsolatedSpan, ...]) -> None:
    ref = (invocation.object_number, invocation.generation)
    owned = spans[invocation.first_span : invocation.end_span]
    if any((span.object_number, span.generation) != ref for span in owned):
        raise _protocol("worker invocation spans belong to another stream")
    _check_span_sequence(owned, 1)


def _parse_nested_invocation(
    record: dict[str, object],
    index: int,
    previous: list[IsolatedInvocation],
    spans: tuple[IsolatedSpan, ...],
    policy: WorkerPolicy,
) -> IsolatedInvocation:
    kind = _label(record, "kind", frozenset(_CALLER_OPERATORS))
    parent_index = _integer(record, "parent", 0, index - 1)
    parent = previous[parent_index]
    if parent.kind == "type3_glyph":
        raise _protocol("worker glyph invokes content")
    cursor = previous[-1].end_span
    invocation = IsolatedInvocation(
        kind=kind,
        parent=parent_index,
        object_number=_integer(record, "object_number", 1, _MAX_OBJECT_NUMBER),
        generation=_integer(record, "generation", 0, _MAX_GENERATION),
        resource=_resource(record, "resource"),
        caller_span=_integer(record, "caller_span", parent.first_span, parent.end_span - 1),
        first_span=_integer(record, "first_span", cursor, cursor),
        span_count=_integer(record, "span_count", 0, len(spans) - cursor),
        depth=_integer(
            record,
            "depth",
            parent.depth + 1,
            min(parent.depth + 1, policy.interpret.max_form_depth),
        ),
        protected=parent.protected or kind in _PROTECTED_KINDS,
        annotation=parent.annotation,
    )
    caller = spans[invocation.caller_span]
    if caller.kind != "word" or caller.raw not in _CALLER_OPERATORS[kind]:
        raise _protocol("worker invocation caller is not an invoking operator")
    _check_owned_spans(invocation, spans)
    return invocation


def _parse_invocations(
    value: object, spans: tuple[IsolatedSpan, ...], policy: WorkerPolicy
) -> tuple[IsolatedInvocation, ...]:
    records = _records(value, "invocations", policy.interpret.max_invocations)
    if not records:
        raise _protocol("worker page has no invocations")
    invocations = [_parse_page_invocation(records[0], len(spans))]
    _check_span_sequence(spans[: invocations[0].span_count], policy.interpret.scan.max_streams)
    appearance = 0
    for index, record in enumerate(records[1:], start=1):
        if _field(record, "kind") == "appearance":
            invocations.append(_parse_appearance(record, invocations, spans))
            appearance = index
            continue
        # Content after the first appearance belongs to the latest one.
        if appearance and _integer(record, "parent", 0, index - 1) < appearance:
            raise _protocol("worker invocation runs outside its annotation appearance")
        invocations.append(_parse_nested_invocation(record, index, invocations, spans, policy))
    if invocations[-1].end_span != len(spans):
        raise _protocol("worker invocations do not cover the spans")
    return tuple(invocations)


def _visible_invocations(invocations: tuple[IsolatedInvocation, ...]) -> list[frozenset[int]]:
    """Return the invocations whose color state each invocation can inherit."""
    visible: list[frozenset[int]] = []
    for index, invocation in enumerate(invocations):
        if invocation.kind == "type3_glyph":
            # A glyph runs once per page; the colors of the text that shows it are -2.
            visible.append(frozenset({index}))
        elif invocation.parent < 0 or invocation.kind == "appearance":
            visible.append(frozenset({index}))
        else:
            visible.append(visible[invocation.parent] | {index})
    return visible


@final
@dataclass(frozen=True, slots=True)
class _PageRecords:
    spans: tuple[IsolatedSpan, ...]
    invocations: tuple[IsolatedInvocation, ...]
    visible: list[frozenset[int]]


def _parse_color_op(
    record: dict[str, object], index: int, page: _PageRecords, previous: list[IsolatedColorOp]
) -> IsolatedColorOp:
    spans = page.spans
    last_span = len(spans) - 1
    op = _label(record, "op", _COLOR_OPERATORS)
    target = _label(record, "target", frozenset({"fill", "stroke"}))
    if (target == "stroke") != op[0].isupper():
        raise _protocol("worker color op target differs from its operator")
    resource = _resource(record, "resource")
    operand_values = _field(record, "operand_spans")
    if not isinstance(operand_values, list):
        raise _protocol("invalid worker color op")
    operator_span = _integer(record, "operator_span", 0, last_span)
    operand_spans = tuple(operand_values)
    if (
        not all(type(item) is int for item in operand_spans)
        or list(operand_spans) != sorted(set(operand_spans))
        or any(not 0 <= item < operator_span for item in operand_spans)
        or any(spans[item].kind in {"space", "comment"} for item in operand_spans)
        or not _is_operator(spans, operator_span, op)
    ):
        raise _protocol("invalid worker color op spans")
    first_span = _integer(record, "first_span", 0, operator_span)
    if first_span != (operand_spans[0] if operand_spans else operator_span):
        raise _protocol("invalid worker color op first span")
    after = previous[-1].instruction + 1 if previous else 0
    invocation = _integer(record, "invocation", 0, len(page.invocations) - 1)
    owner = page.invocations[invocation]
    if not owner.owns(first_span) or not owner.owns(operator_span) or owner.protected:
        raise _protocol("worker color op spans belong to another invocation")
    color_op = IsolatedColorOp(
        instruction=_integer(record, "instruction", after, len(spans)),
        target=target,
        op=op,
        family=_label(record, "family"),
        resource=resource,
        operand_spans=operand_spans,
        first_span=first_span,
        operator_span=operator_span,
        space_source=_integer(record, "space_source", -1, index),
        invocation=invocation,
        profile=_profile(record),
    )
    # An unsupported ICCBased space, such as one with a nondefault Range, has no profile.
    if color_op.profile is not None and (
        color_op.family != "ICCBased" or op.lower() not in _SPACE_OPERATORS
    ):
        raise _protocol("worker color op profile differs from its family")
    _check_space_source(color_op, index, page, previous)
    return color_op


def _profile(record: dict[str, object]) -> tuple[int, int] | None:
    number = _integer(record, "profile_object", 0, _MAX_OBJECT_NUMBER)
    generation = _integer(record, "profile_generation", 0, _MAX_GENERATION)
    if number == 0:
        if generation != 0:
            raise _protocol("invalid worker profile reference")
        return None
    return number, generation


def _check_space_source(
    color_op: IsolatedColorOp, index: int, page: _PageRecords, previous: list[IsolatedColorOp]
) -> None:
    source = color_op.space_source
    if source == index:
        return
    if source >= 0 and (
        previous[source].family != color_op.family or previous[source].profile != color_op.profile
    ):
        raise _protocol("worker color op family differs from its space source")
    if source < 0:
        if page.invocations[color_op.invocation].kind == "type3_glyph":
            raise _protocol("worker glyph color op uses the initial color space")
    elif previous[source].invocation not in page.visible[color_op.invocation]:
        raise _protocol("worker color space source is not visible to its invocation")


def _check_source(
    source: int,
    target: str,
    paint: IsolatedPaint,
    ops: tuple[IsolatedColorOp, ...],
    page: _PageRecords,
) -> None:
    glyph = page.invocations[paint.invocation].kind == "type3_glyph"
    if source == _INHERITED_COLOR:
        if not glyph:
            raise _protocol("worker paint inherits text color outside a glyph")
        return
    if source < 0:
        if glyph:
            raise _protocol("worker glyph paint uses the initial color")
        return
    if source >= len(ops) or ops[source].target != target:
        raise _protocol("worker paint source has the wrong target")
    if ops[source].invocation not in page.visible[paint.invocation]:
        raise _protocol("worker paint source is not visible to its invocation")


def _expected_uses(kind: str, render_mode: int) -> tuple[bool, bool]:
    # A Type 3 text paint carries the text colors its glyph descriptions use.
    if kind == "text":
        return render_mode in _FILL_MODES, render_mode in _STROKE_MODES
    if kind == "path_fill_stroke":
        return True, True
    return kind != "path_stroke", kind == "path_stroke"


def _check_paint_kind(paint: IsolatedPaint, page: _PageRecords) -> None:
    glyph = page.invocations[paint.invocation].kind == "type3_glyph"
    uses = (paint.uses_fill, paint.uses_stroke)
    if paint.kind == "type3_text":
        if paint.render_mode != 0 or uses == (False, False) or glyph:
            raise _protocol("invalid worker Type 3 text paint")
    elif uses != _expected_uses(paint.kind, paint.render_mode):
        raise _protocol("worker paint uses differ from its kind")
    elif glyph and paint.kind == "text":
        raise _protocol("worker glyph paints text")
    own_fill = paint.uses_fill and paint.fill_source != _INHERITED_COLOR
    own_stroke = paint.uses_stroke and paint.stroke_source != _INHERITED_COLOR
    if glyph and not own_fill and not own_stroke:
        raise _protocol("worker glyph paint uses only the text color")


def _parse_paint(
    record: dict[str, object], page: _PageRecords, ops: tuple[IsolatedColorOp, ...]
) -> IsolatedPaint:
    spans = page.spans
    kind = _label(record, "kind", _PAINT_KINDS)
    render_mode = _integer(record, "render_mode", -1, 7)
    if (render_mode >= 0) != (kind in _TEXT_KINDS):
        raise _protocol("invalid worker paint render mode")
    paint = IsolatedPaint(
        instruction=_integer(record, "instruction", 0, len(spans)),
        kind=kind,
        render_mode=render_mode,
        uses_fill=_boolean(record, "uses_fill"),
        uses_stroke=_boolean(record, "uses_stroke"),
        fill_source=_integer(record, "fill_source", _INHERITED_COLOR, len(ops) - 1),
        stroke_source=_integer(record, "stroke_source", _INHERITED_COLOR, len(ops) - 1),
        start_span=_integer(record, "start_span", 0, len(spans) - 1),
        operator_span=_integer(record, "operator_span", 0, len(spans) - 1),
        invocation=_integer(record, "invocation", 0, len(page.invocations) - 1),
        bbox=_optional_box(record),
        intent=_label(record, "intent", _INTENTS),
        fill_overprint=_boolean(record, "fill_overprint"),
        stroke_overprint=_boolean(record, "stroke_overprint"),
        transfer_function=_boolean(record, "transfer_function"),
    )
    if paint.bbox is not None and paint.kind not in _BOUNDED_PAINT_KINDS:
        raise _protocol("worker text paint has bounds")
    _check_paint_kind(paint, page)
    invocation = page.invocations[paint.invocation]
    if (
        invocation.protected
        or paint.start_span > paint.operator_span
        or not invocation.owns(paint.start_span)
        or not invocation.owns(paint.operator_span)
        or not _is_operator(spans, paint.operator_span)
    ):
        raise _protocol("invalid worker paint spans")
    _check_source(paint.fill_source, "fill", paint, ops, page)
    _check_source(paint.stroke_source, "stroke", paint, ops, page)
    return paint


def _parse_blocker(record: dict[str, object], span_count: int) -> IsolatedBlocker:
    return IsolatedBlocker(
        code=_label(record, "code", _BLOCKER_CODES),
        span=_integer(record, "span", -1, span_count - 1),
        message=_label(record, "message"),
    )


def _parse_image(record: dict[str, object], page: _PageRecords) -> IsolatedImage:
    image = IsolatedImage(
        instruction=_integer(record, "instruction", 0, len(page.spans)),
        operator_span=_integer(record, "operator_span", 0, len(page.spans) - 1),
        invocation=_integer(record, "invocation", 0, len(page.invocations) - 1),
        object_number=_integer(record, "object_number", 0, _MAX_OBJECT_NUMBER),
        generation=_integer(record, "generation", 0, _MAX_GENERATION),
        resource=_resource(record, "resource"),
        bbox=_optional_box(record),
        ctm=_matrix(record, "ctm"),
        opaque=_boolean(record, "opaque"),
        canvas_cover_eligible=_boolean(record, "canvas_cover_eligible"),
        transfer_function=_boolean(record, "transfer_function"),
    )
    if image.bbox is None:
        if image.ctm != _IDENTITY:
            raise _protocol("worker image transform lacks bounds")
    else:
        a, b, c, d, e, f = image.ctm
        points = ((e, f), (a + e, b + f), (c + e, d + f), (a + c + e, b + d + f))
        expected = (
            min(point[0] for point in points),
            min(point[1] for point in points),
            max(point[0] for point in points),
            max(point[1] for point in points),
        )
        if not all(
            math.isclose(actual, expected_value, rel_tol=1e-12, abs_tol=1e-12)
            for actual, expected_value in zip(image.bbox, expected, strict=True)
        ):
            raise _protocol("worker image bounds differ from transform")
    invocation = page.invocations[image.invocation]
    inline = image.object_number == 0
    if invocation.protected or not invocation.owns(image.operator_span):
        raise _protocol("invalid worker image placement")
    if inline:
        valid = (
            image.generation == 0
            and image.resource == b""
            and _is_operator(page.spans, image.operator_span, "BI")
            and any(
                span.kind == "inline_image"
                for span in page.spans[image.operator_span + 1 : invocation.end_span]
            )
        )
    else:
        valid = _is_operator(page.spans, image.operator_span, "Do") and image.resource.startswith(
            b"/"
        )
    if not valid:
        raise _protocol("invalid worker image placement")
    return image


def _check_images(images: tuple[IsolatedImage, ...], skipped: int) -> None:
    instructions = [image.instruction for image in images]
    if len(images) != skipped or instructions != sorted(set(instructions)):
        raise _protocol("worker image placements differ from skipped images")


def _parse_shading(record: dict[str, object], page: _PageRecords) -> IsolatedShading:
    kind = _label(record, "kind", frozenset({"direct", "pattern"}))
    invocation = _integer(record, "invocation", 0, len(page.invocations) - 1)
    operator_span = _integer(record, "operator_span", 0, len(page.spans) - 1)
    owner = page.invocations[invocation]
    allowed = frozenset({b"sh"}) if kind == "direct" else _PATTERN_CALLERS
    if not owner.owns(operator_span) or page.spans[operator_span].raw not in allowed:
        raise _protocol("invalid worker shading caller")
    shading_number = _integer(record, "shading_object", 0, _MAX_OBJECT_NUMBER)
    shading_generation = _integer(record, "shading_generation", 0, _MAX_GENERATION)
    pattern_number = _integer(record, "pattern_object", 0, _MAX_OBJECT_NUMBER)
    pattern_generation = _integer(record, "pattern_generation", 0, _MAX_GENERATION)
    if (kind == "pattern") != (pattern_number != 0) or (
        pattern_number == 0 and pattern_generation != 0
    ):
        raise _protocol("invalid worker shading pattern reference")
    if shading_number == 0 and shading_generation != 0:
        raise _protocol("invalid worker shading reference")
    protected_role = _boolean(record, "protected_role")
    if protected_role != owner.protected:
        raise _protocol("worker shading protection differs from invocation")
    bbox = _optional_box(record)
    if bbox is not None and kind != "direct":
        raise _protocol("worker shading pattern has clip bounds")
    return IsolatedShading(
        instruction=_integer(record, "instruction", 0, len(page.spans)),
        kind=kind,
        resource=_resource(record, "resource"),
        shading=(shading_number, shading_generation),
        pattern=(pattern_number, pattern_generation) if pattern_number else None,
        operator_span=operator_span,
        invocation=invocation,
        intent=_label(record, "intent", _INTENTS),
        overprint=_boolean(record, "overprint"),
        transparent=_boolean(record, "transparent"),
        protected_role=protected_role,
        bbox=bbox,
        transfer_function=_boolean(record, "transfer_function"),
    )


_BLEND_MODES: Final[frozenset[str]] = frozenset(
    {
        "/Normal",
        "/Compatible",
        "/Multiply",
        "/Screen",
        "/Darken",
        "/Lighten",
        "/ColorDodge",
        "/ColorBurn",
        "/Overlay",
        "/HardLight",
        "/Hue",
        "/Saturation",
        "/Color",
        "/Luminosity",
    }
)
_MAX_BLEND_MODES: Final[int] = 16


def _parse_blend(record: dict[str, object], page: _PageRecords) -> IsolatedBlend:
    invocation = _integer(record, "invocation", 0, len(page.invocations) - 1)
    operator_span = _integer(record, "operator_span", 0, len(page.spans) - 1)
    owner = page.invocations[invocation]
    if not owner.owns(operator_span) or page.spans[operator_span].raw != b"gs":
        raise _protocol("invalid worker blend caller")
    number = _integer(record, "state_object", 0, _MAX_OBJECT_NUMBER)
    generation = _integer(record, "state_generation", 0, _MAX_GENERATION)
    if number == 0 and generation != 0:
        raise _protocol("invalid worker blend state reference")
    modes = _field(record, "modes")
    if (
        not isinstance(modes, list)
        or not 0 < len(modes) <= _MAX_BLEND_MODES
        or not all(isinstance(mode, str) and mode in _BLEND_MODES for mode in modes)
        or all(mode in ("/Normal", "/Compatible") for mode in modes)
    ):
        raise _protocol("invalid worker blend modes")
    protected_role = _boolean(record, "protected_role")
    if protected_role != owner.protected:
        raise _protocol("worker blend protection differs from invocation")
    return IsolatedBlend(
        instruction=_integer(record, "instruction", 0, len(page.spans)),
        resource=_resource(record, "resource"),
        state=(number, generation) if number else None,
        modes=tuple(modes),
        operator_span=operator_span,
        invocation=invocation,
        protected_role=protected_role,
    )


@final
@dataclass(frozen=True, slots=True)
class _BackgroundRecords:
    paints: tuple[IsolatedPaint, ...]
    ops: tuple[IsolatedColorOp, ...]
    images: tuple[IsolatedImage, ...]
    shadings: tuple[IsolatedShading, ...]
    invocations: tuple[IsolatedInvocation, ...]


def _first_mark(records: _BackgroundRecords) -> str:
    """Return the kind the background candidate must have."""
    invocations = records.invocations
    # Annotation appearances draw above the page and never show its background.
    paints = tuple(use for use in records.paints if not invocations[use.invocation].annotation)
    images = tuple(use for use in records.images if not invocations[use.invocation].annotation)
    shadings = tuple(use for use in records.shadings if not invocations[use.invocation].annotation)
    ops = records.ops
    if not paints and not images and not shadings:
        return "none"
    first_shading = min((use.instruction for use in shadings), default=float("inf"))
    first_paint = paints[0].instruction if paints else float("inf")
    first_image = images[0].instruction if images else float("inf")
    if first_shading < min(first_paint, first_image):
        return "other"
    if not paints or (images and images[0].instruction < paints[0].instruction):
        return "other"
    first = paints[0]
    glyph = invocations[first.invocation].kind == "type3_glyph"
    # A pattern fill is never a provable solid background.
    pattern = first.fill_source >= 0 and ops[first.fill_source].family == "Pattern"
    return "path_fill" if first.kind == "path_fill" and not glyph and not pattern else "other"


def _parse_background(value: object, records: _BackgroundRecords) -> IsolatedBackground:
    if not isinstance(value, dict) or set(value) != _BACKGROUND_FIELDS:
        raise _protocol("worker background has invalid fields")
    clips = tuple(
        IsolatedClip(_matrix(clip, "matrix"), _box(clip, "box"))
        for clip in _records(value["clips"], "clips", len(records.invocations))
    )
    candidate = IsolatedBackground(
        kind=_label(value, "kind", frozenset({"none", "path_fill", "other"})),
        paint=_integer(value, "paint", -1, len(records.paints) - 1),
        geometry_known=_boolean(value, "geometry_known"),
        ctm=_matrix(value, "ctm"),
        single_rect=_boolean(value, "single_rect"),
        rect=_quad(value, "rect"),
        clips=clips,
        clipped=_boolean(value, "clipped"),
        transparent=_boolean(value, "transparent"),
        optional=_boolean(value, "optional"),
        grouped=_boolean(value, "grouped"),
    )
    if candidate.kind != _first_mark(records):
        raise _protocol("worker background candidate is not the first mark")
    if candidate.paint != (0 if candidate.kind == "path_fill" else -1):
        raise _protocol("worker background candidate names another paint")
    if candidate.single_rect and not (candidate.kind == "path_fill" and candidate.geometry_known):
        raise _protocol("worker background rectangle has no known geometry")
    if not candidate.single_rect and candidate.rect != _ZERO_BOX:
        raise _protocol("worker background rectangle is not a single re")
    if not candidate.geometry_known and (candidate.ctm != _IDENTITY or candidate.clips):
        raise _protocol("worker background geometry is unknown")
    return candidate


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
    invocations = _parse_invocations(value["invocations"], spans, policy)
    page = _PageRecords(spans, invocations, _visible_invocations(invocations))
    op_list: list[IsolatedColorOp] = []
    for index, record in enumerate(_records(value["color_ops"], "color_ops", len(spans))):
        op_list.append(_parse_color_op(record, index, page, op_list))
    ops = tuple(op_list)
    paints = tuple(
        _parse_paint(record, page, ops)
        for record in _records(value["paints"], "paints", len(spans))
    )
    text_coverage = []
    for record in _records(value["text_coverage"], "text_coverage", len(spans)):
        operator_span = _integer(record, "operator_span", 0, len(spans) - 1)
        invocation = _integer(record, "invocation", 0, len(invocations) - 1)
        axis = _label(record, "axis", frozenset({"x", "y", "unknown"}))
        extent = _floats(record, "extent", 1)[0]
        if (
            spans[operator_span].raw not in _CALLER_OPERATORS["type3_glyph"]
            or not invocations[invocation].first_span
            <= operator_span
            < invocations[invocation].end_span
            or (axis == "unknown") != (extent == 0)
            or extent < 0
        ):
            raise _protocol("invalid worker text coverage")
        text_coverage.append(IsolatedTextCoverage(operator_span, invocation, axis, extent))
    shadings = tuple(
        _parse_shading(record, page)
        for record in _records(value["shadings"], "shadings", len(spans))
    )
    blends = tuple(
        _parse_blend(record, page) for record in _records(value["blends"], "blends", len(spans))
    )
    blockers = tuple(
        _parse_blocker(record, len(spans))
        for record in _records(value["blockers"], "blockers", _MAX_RECORDED_BLOCKERS)
    )
    images_skipped = _integer(value, "images_skipped", 0, len(spans))
    images = tuple(
        _parse_image(record, page) for record in _records(value["images"], "images", len(spans))
    )
    _check_images(images, images_skipped)
    # An operator reports a few conditions; an invocation reports its own at its caller.
    blocker_limit = 8 * (len(spans) + len(invocations))
    blocker_count = _integer(value, "blocker_count", len(blockers), blocker_limit)
    if blocker_count != len(blockers) and len(blockers) != _MAX_RECORDED_BLOCKERS:
        raise _protocol("worker blocker count differs from its records")
    return IsolatedPage(
        page_index=page_index,
        spans=spans,
        color_ops=ops,
        paints=paints,
        text_coverage=tuple(text_coverage),
        blockers=blockers,
        blocker_count=blocker_count,
        images_skipped=images_skipped,
        graphics_state_uses=_integer(value, "graphics_state_uses", 0, len(spans)),
        invocations=invocations,
        background=_parse_background(
            value["background"], _BackgroundRecords(paints, ops, images, shadings, invocations)
        ),
        images=images,
        shadings=shadings,
        blends=blends,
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


_WINDOWS_FATAL_STATUS: Final[int] = 0xC0000000


def _exit_status(code: int) -> str:
    # Windows reports fatal NTSTATUS codes as unsigned process exit codes.
    if sys.platform == "win32" and code >= _WINDOWS_FATAL_STATUS:
        return "NATIVE_CRASH"
    if code >= 0:
        return "WORKER_FAILED"
    cpu_signal = getattr(signal, "SIGXCPU", None)
    if cpu_signal is not None and code == -cpu_signal:
        return "WORKER_CPU_LIMIT"
    return "NATIVE_CRASH"


def _worker_rss_bytes(pid: int) -> int:
    try:
        if sys.platform == "darwin":
            return _darwin_rss_bytes(pid)
        if sys.platform == "win32":
            return _windows_rss_bytes(pid)
        if sys.platform.startswith("linux"):
            for line in Path(f"/proc/{pid}/status").read_bytes().splitlines():
                if line.startswith(b"VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError) as error:
        raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "cannot measure worker RSS") from error
    raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "cannot measure worker RSS")


@final
class _DarwinTaskInfo(ctypes.Structure):
    _fields_ = [
        ("virtual_size", ctypes.c_uint64),
        ("resident_size", ctypes.c_uint64),
        ("times", ctypes.c_uint64 * 4),
        ("counts", ctypes.c_int32 * 12),
    ]


def _darwin_rss_bytes(pid: int) -> int:
    try:
        library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        query = library.proc_pidinfo
        query.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        query.restype = ctypes.c_int
        info = _DarwinTaskInfo()
        returned = query(pid, 4, 0, ctypes.byref(info), ctypes.sizeof(info))
        if returned != ctypes.sizeof(info):
            raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "cannot measure worker RSS")
        return int(info.resident_size)
    except (AttributeError, OSError) as error:
        raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "cannot measure worker RSS") from error


@final
class _WindowsMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


_WINDOWS_QUERY_LIMITED_INFORMATION: Final[int] = 0x1000


def _windows_rss_bytes(pid: int) -> int:
    try:
        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "cannot measure worker RSS")
        kernel32 = win_dll("kernel32", use_last_error=True)
        psapi = win_dll("psapi", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        open_process.restype = ctypes.c_void_p
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int
        get_memory = psapi.GetProcessMemoryInfo
        get_memory.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_WindowsMemoryCounters),
            ctypes.c_uint32,
        ]
        get_memory.restype = ctypes.c_int
        handle = open_process(_WINDOWS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "cannot measure worker RSS")
        try:
            counters = _WindowsMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            if not get_memory(handle, ctypes.byref(counters), counters.cb):
                raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "cannot measure worker RSS")
            return int(counters.WorkingSetSize)
        finally:
            close_handle(handle)
    except (AttributeError, OSError) as error:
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


_RSS_PROBE_GRACE_SECONDS: Final[float] = 0.25


def _sample_rss_or_exit(
    process: subprocess.Popen[bytes], limit: int, unavailable_since: float | None
) -> tuple[int | None, int | None, float | None]:
    try:
        return _worker_rss_bytes(process.pid), None, None
    except NativeWorkerError:
        code = _completed_worker_with_peak(process, limit)
        if code is not None:
            return None, code, None
        now = time.monotonic()
        if unavailable_since is not None and now - unavailable_since >= _RSS_PROBE_GRACE_SECONDS:
            raise
        return None, None, now if unavailable_since is None else unavailable_since


def _wait_worker_with_peak(
    process: subprocess.Popen[bytes], limit: int, timeout_seconds: float
) -> int:
    deadline = time.monotonic() + timeout_seconds
    unavailable_since: float | None = None
    while True:
        code = _completed_worker_with_peak(process, limit)
        if code is not None:
            return code
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NativeWorkerError("WORKER_TIMEOUT", "native worker timed out")
        rss, code, unavailable_since = _sample_rss_or_exit(process, limit, unavailable_since)
        if code is not None:
            return code
        if rss is not None and rss > limit:
            raise NativeWorkerError("WORKER_RSS_LIMIT", "native worker exceeded RSS limit")
        time.sleep(min(remaining, 0.01 if rss is None else 0.05))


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
    executable = None
    environment = None
    if (
        sys.platform == "win32"
        and command[0] == sys.executable
        and sys._base_executable != sys.executable
    ):
        # Track the Python process rather than the Windows venv redirector.
        executable = sys._base_executable
        environment = {**os.environ, "__PYVENV_LAUNCHER__": sys.executable}
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed module argv, no shell
            command,
            executable=executable,
            env=environment,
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


# Limits that grow with the number of pages in one worker, so a smaller chunk can pass them.
_SPLITTABLE_CODES: Final[frozenset[str]] = frozenset(
    {"WORKER_RSS_LIMIT", "WORKER_MEMORY_LIMIT", "RESULT_LIMIT"}
)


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
        """Interpret pages in bounded workers of at most max_pages_per_worker pages each.

        A chunk that exceeds a memory or result limit is split and retried; a single page that
        exceeds one is rejected.
        """
        if any(type(page) is not int or page < 0 for page in page_indexes):
            raise ValueError("page indexes must be nonnegative integers")
        chunk = self.policy.max_pages_per_worker
        pages: list[IsolatedPage] = []
        for start in range(0, len(page_indexes), chunk):
            pages.extend(self._interpret_chunk(tuple(page_indexes[start : start + chunk])))
        return tuple(pages)

    def _interpret_chunk(self, requested: tuple[int, ...]) -> list[IsolatedPage]:
        try:
            self.result.unlink(missing_ok=True)
        except OSError as error:
            raise NativeWorkerError(
                "WORKER_PROTOCOL", "cannot clear prior worker result"
            ) from error
        try:
            _run_worker(
                _interpret_command(
                    self.snapshot, requested, self.policy, self.result, self.input_sha256
                ),
                self.policy,
            )
            return list(
                _read_interpretation(self.result, self.policy, self.input_sha256, requested)
            )
        except NativeWorkerError as error:
            if len(requested) == 1 or error.code not in _SPLITTABLE_CODES:
                raise
        middle = len(requested) // 2
        return [
            *self._interpret_chunk(requested[:middle]),
            *self._interpret_chunk(requested[middle:]),
        ]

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
    """Snapshot a regular PDF file before scanning its page in a bounded worker."""
    limits = policy or WorkerPolicy()

    def open_nonblocking(filename: str, flags: int) -> int:
        return os.open(filename, flags | getattr(os, "O_NONBLOCK", 0))

    try:
        with open(path, "rb", opener=open_nonblocking) as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise NativeWorkerError("INPUT_IO", "input is not a regular file")
            if opened.st_size > limits.max_input_bytes:
                raise NativeWorkerError("RESOURCE_LIMIT", "input exceeds byte limit")
            source = _read_bounded(stream, limits.max_input_bytes + 1)
    except OSError as error:
        raise NativeWorkerError("INPUT_IO", "cannot read input") from error
    return scan_bytes_isolated(source, page_index, limits)


# Per-request color rejections; any other failure rejects the whole batch.
_COLOR_REJECTIONS: Final[tuple[str, ...]] = ("UNSUPPORTED_COLOR_SPACE:", "RESOURCE_LIMIT:")
# Channel counts and parameter counts of each CIE-based space kind.
_SPACE_KINDS: Final[Mapping[str, tuple[frozenset[int], int]]] = {
    "icc": (frozenset({1, 3, 4}), 0),
    "calgray": (frozenset({1}), 4),
    "calrgb": (frozenset({3}), 15),
    "lab": (frozenset({3}), 7),
}


@dataclass(frozen=True, slots=True)
class ColorRequest:
    """Convert colors of one CIE-based space to or from screen colors.

    ICC requests carry the profile; CalGray, CalRGB, and Lab requests carry the flat parameters
    of `nvert_native.convert_space_colors`.
    """

    profile: bytes
    channels: int
    to_screen: bool
    values: tuple[tuple[float, ...], ...]
    kind: str = "icc"
    parameters: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        channels, count = _SPACE_KINDS.get(self.kind, (frozenset(), -1))
        if self.channels not in channels:
            raise ValueError("channel count does not match the color space kind")
        if len(self.parameters) != count or not all(map(math.isfinite, self.parameters)):
            raise ValueError("color space parameters do not match the kind")
        if any(
            len(color) != self.input_channels or not all(math.isfinite(item) for item in color)
            for color in self.values
        ):
            raise ValueError("color values must be finite components")

    @property
    def screen_channels(self) -> int:
        """Return the component count of screen colors: one for gray, three otherwise."""
        return 1 if self.channels == 1 else 3

    @property
    def input_channels(self) -> int:
        """Return the component count of the request's values."""
        return self.channels if self.to_screen else self.screen_channels

    @property
    def output_channels(self) -> int:
        """Return the component count of the converted values."""
        return self.screen_channels if self.to_screen else self.channels


@dataclass(frozen=True, slots=True)
class ColorResult:
    """Carry converted colors, or the rejection of their profile."""

    values: tuple[tuple[float, ...], ...]
    # Empty when converted; otherwise a message that starts with a rejection code.
    rejection: str = ""


def _color_command(path: Path, policy: WorkerPolicy, result: Path, digest: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "nvert_native._color_worker",
        str(path),
        str(policy.max_cpu_seconds),
        str(policy.memory_budget),
        str(policy.max_result_bytes),
        digest,
        str(result),
    ]


def _parse_color_result(value: object, request: ColorRequest) -> ColorResult:
    if not isinstance(value, dict):
        raise _protocol("invalid worker color result")
    if set(value) == {"rejection"}:
        rejection = value["rejection"]
        if not isinstance(rejection, str) or not rejection.startswith(_COLOR_REJECTIONS):
            raise _protocol("invalid worker color rejection")
        return ColorResult((), rejection)
    colors = value.get("values")
    if set(value) != {"values"} or not isinstance(colors, list):
        raise _protocol("invalid worker color result")
    if len(colors) != len(request.values):
        raise _protocol("worker returned another color count")
    record: dict[str, object] = {}
    parsed = []
    for color in colors:
        record["color"] = color
        parsed.append(_floats(record, "color", request.output_channels))
    return ColorResult(tuple(parsed))


def convert_colors_isolated(
    requests: Sequence[ColorRequest], policy: WorkerPolicy | None = None
) -> tuple[ColorResult, ...]:
    """Convert ICC colors in one bounded worker and validate every result."""
    limits = policy or WorkerPolicy()
    if not requests:
        return ()
    payload = json.dumps(
        {
            "requests": [
                {
                    "profile": base64.b64encode(request.profile).decode("ascii"),
                    "kind": request.kind,
                    "channels": request.channels,
                    "parameters": list(request.parameters),
                    "to_screen": request.to_screen,
                    "values": [list(color) for color in request.values],
                }
                for request in requests
            ]
        },
        separators=(",", ":"),
    ).encode("utf-8")
    if len(payload) > limits.max_input_bytes:
        raise NativeWorkerError("RESOURCE_LIMIT", "color payload exceeds byte limit")
    digest = hashlib.sha256(payload).hexdigest()
    with tempfile.TemporaryDirectory(prefix="nvert-color-") as directory:
        source = Path(directory) / "colors.json"
        result = Path(directory) / "result.json"
        try:
            source.write_bytes(payload)
        except OSError as error:
            raise NativeWorkerError("INPUT_IO", "cannot write color payload") from error
        _run_worker(_color_command(source, limits, result, digest), limits)
        response = _read_response(result, limits, digest)
    values = response.get("results")
    if response.get("status") != "converted" or not isinstance(values, list):
        raise _protocol("worker result has no colors")
    if len(values) != len(requests):
        raise _protocol("worker returned another request count")
    return tuple(
        _parse_color_result(value, request) for value, request in zip(values, requests, strict=True)
    )
