import logging
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from typing import Final

from nvert_native import InterpretPolicy, ScanPolicy, _core
from nvert_native.isolated import (
    ColorRequest,
    ColorResult,
    IsolatedBackground,
    IsolatedColorOp,
    IsolatedImage,
    IsolatedInvocation,
    IsolatedPage,
    IsolatedPaint,
    IsolatedShading,
    IsolatedSpan,
    NativeWorkerError,
    WorkerPolicy,
    convert_colors_isolated,
    open_isolated_document,
)

from nvert.services.pdf.errors import InspectionError, RejectionCode
from nvert.services.pdf.lexical import validate_page_spans
from nvert.services.pdf.operations import TransformPolicy
from nvert.services.pdf.types import DocumentInventory, InspectionPolicy, ObjectRef

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class InlineHeaderNames:
    """Hold the inline image names the native scanner accepts, by full name."""

    keys: dict[str, str]
    color_spaces: dict[str, tuple[str, int]]
    filters: dict[str, str]
    bit_depths: frozenset[int]


def _names(value: object) -> list[tuple[str, str, int]]:
    if not isinstance(value, list) or not all(
        isinstance(item, tuple)
        and len(item) == 3  # noqa: PLR2004 - abbreviation, name, and channels
        and isinstance(item[0], str)
        and isinstance(item[1], str)
        and isinstance(item[2], int)
        for item in value
    ):
        raise TypeError("native inline name table is malformed")
    return value


@cache
def inline_header_names() -> InlineHeaderNames:
    """Return the native scanner's inline image name table, keyed by both spellings."""
    table = _core.inline_header_names()
    depths = table["bit_depths"]
    if not isinstance(depths, list) or not all(isinstance(item, int) for item in depths):
        raise TypeError("native inline bit depth table is malformed")

    def spellings(name: str) -> dict[str, str]:
        return {
            spelling: full for short, full, _ in _names(table[name]) for spelling in (short, full)
        }

    return InlineHeaderNames(
        keys=spellings("keys"),
        color_spaces={
            spelling: (full, channels)
            for short, full, channels in _names(table["color_spaces"])
            for spelling in (short, full)
        },
        filters=spellings("filters"),
        bit_depths=frozenset(item for item in depths if isinstance(item, int)),
    )


# The planner reads native records through these aliases; only this module imports nvert_native.
type NativeSpan = IsolatedSpan
type NativeColorOp = IsolatedColorOp
type NativeInvocation = IsolatedInvocation
type NativePaint = IsolatedPaint
type NativeShading = IsolatedShading
type NativePage = IsolatedPage
type NativeBackground = IsolatedBackground
type NativeImage = IsolatedImage
type NativeColorRequest = ColorRequest
type NativeColorResult = ColorResult

_PASSTHROUGH_CODES: Final[Mapping[str, RejectionCode]] = {
    "INPUT_IO": RejectionCode.INPUT_IO,
    "MALFORMED_INPUT": RejectionCode.MALFORMED_INPUT,
    "RESOURCE_LIMIT": RejectionCode.RESOURCE_LIMIT,
    "SOURCE_CHANGED": RejectionCode.SOURCE_CHANGED,
    "UNSUPPORTED_FILTER": RejectionCode.UNSUPPORTED_FILTER,
}
_LIMIT_CODES: Final[frozenset[str]] = frozenset(
    {
        "RESULT_LIMIT",
        "WORKER_CPU_LIMIT",
        "WORKER_MEMORY_LIMIT",
        "WORKER_RSS_LIMIT",
        "WORKER_TIMEOUT",
    }
)


@dataclass(frozen=True, slots=True)
class NativeInterpretation:
    """Validated native page interpretations and the engine versions that produced them."""

    pages: tuple[NativePage, ...]
    qpdf_version: str
    lcms_version: int


def rejection_code(native_code: str) -> RejectionCode:
    """Map a native worker failure code to a stable rejection code."""
    if native_code in _PASSTHROUGH_CODES:
        return _PASSTHROUGH_CODES[native_code]
    if native_code in _LIMIT_CODES:
        return RejectionCode.RESOURCE_LIMIT
    return RejectionCode.NATIVE_WORKER_FAILED


def _worker_policy(policy: TransformPolicy) -> WorkerPolicy:
    limits = policy.inspection
    scan = ScanPolicy(
        max_decoded_bytes=limits.max_page_content_bytes, max_streams=limits.max_page_streams
    )
    return WorkerPolicy(
        scan=scan,
        interpret=InterpretPolicy(scan=scan),
        max_input_bytes=limits.max_input_bytes,
        max_pages_per_worker=policy.max_pages_per_worker,
    )


def _validate_invocations(inventory: DocumentInventory, page: NativePage) -> None:
    """Check page spans and every invoked stream against the independent inventory."""
    root = page.invocations[0]
    validate_page_spans(
        inventory, page.page_index, inventory.input_sha256, page.spans[: root.span_count]
    )
    streams = {
        "form": {item.stream for item in inventory.resource_streams if item.kind == "form"},
        "pattern": {
            item.stream for item in inventory.resource_streams if item.kind == "tiling_pattern"
        },
        "type3_glyph": set(inventory.glyph_streams),
    }
    appearances = [
        ObjectRef(invocation.object_number, invocation.generation)
        for invocation in page.invocations
        if invocation.kind == "appearance"
    ]
    expected = [
        use.stream
        for annotation in inventory.page_annotations[page.page_index].annotations
        for use in annotation.appearances
    ]
    if appearances != expected:
        raise InspectionError(
            RejectionCode.PARSER_DISAGREEMENT, "native annotation appearances differ"
        )
    for invocation in page.invocations[1:]:
        if invocation.kind == "appearance":
            continue
        ref = ObjectRef(invocation.object_number, invocation.generation)
        kind = {"soft_mask": "form", "uncolored_pattern": "pattern"}.get(
            invocation.kind, invocation.kind
        )
        if ref not in streams[kind]:
            raise InspectionError(
                RejectionCode.PARSER_DISAGREEMENT, "native invocation stream is not inventoried"
            )
    _check_reachable(inventory, page)


def _check_reachable(inventory: DocumentInventory, page: NativePage) -> None:
    """Check that native shading and blend resources are inventoried objects."""
    reachable = set(inventory.reachable_refs)
    for use in page.shadings:
        if (use.shading != (0, 0) and ObjectRef(*use.shading) not in reachable) or (
            use.pattern is not None and ObjectRef(*use.pattern) not in reachable
        ):
            raise InspectionError(
                RejectionCode.PARSER_DISAGREEMENT, "native shading resource is not inventoried"
            )
    for blend in page.blends:
        if blend.state is not None and ObjectRef(*blend.state) not in reachable:
            raise InspectionError(
                RejectionCode.PARSER_DISAGREEMENT, "native blend state is not inventoried"
            )


def interpret_document(
    source: bytes, inventory: DocumentInventory, policy: TransformPolicy
) -> NativeInterpretation:
    """Interpret every page natively and check span ownership against the inventory."""
    try:
        with open_isolated_document(source, _worker_policy(policy)) as document:
            if document.input_sha256 != inventory.input_sha256:
                raise InspectionError(
                    RejectionCode.SOURCE_CHANGED, "native input differs from inventory"
                )
            summary = document.inspect()
            if summary.page_count != inventory.page_count:
                raise InspectionError(
                    RejectionCode.PARSER_DISAGREEMENT, "native page count differs"
                )
            pages = document.interpret_pages(range(inventory.page_count))
    except NativeWorkerError as error:
        logger.info("native interpretation rejected: %s", error.code)
        raise InspectionError(rejection_code(error.code), str(error)) from error
    for page in pages:
        _validate_invocations(inventory, page)
    return NativeInterpretation(pages, summary.qpdf_version, summary.lcms_version)


def color_request(  # noqa: PLR0913 - one argument per request field
    profile: bytes,
    kind: str,
    channels: int,
    parameters: tuple[float, ...],
    *,
    to_screen: bool,
    values: list[tuple[float, ...]],
) -> NativeColorRequest:
    """Build one validated color conversion request."""
    return ColorRequest(profile, channels, to_screen, tuple(values), kind, parameters)


def convert_profile_colors(
    requests: list[NativeColorRequest], policy: InspectionPolicy
) -> tuple[NativeColorResult, ...]:
    """Convert colors of CIE-based spaces in one bounded native worker."""
    try:
        limits = WorkerPolicy(max_input_bytes=policy.max_input_bytes)
        return convert_colors_isolated(requests, limits)
    except NativeWorkerError as error:
        logger.info("native color conversion rejected: %s", error.code)
        raise InspectionError(rejection_code(error.code), str(error)) from error
