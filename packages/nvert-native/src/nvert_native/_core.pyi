class ReaderSummary:
    pdf_version: str
    page_count: int
    approximate_object_count: int
    encrypted: bool
    qpdf_version: str
    lcms_version: int

class LexicalSpan:
    object_number: int
    generation: int
    offset: int
    length: int
    kind: str
    raw: bytes

class ColorOp:
    instruction: int
    target: str
    op: str
    family: str
    resource: bytes
    operand_spans: list[int]
    first_span: int
    operator_span: int
    space_source: int
    invocation: int
    profile_object: int
    profile_generation: int

class PaintUse:
    instruction: int
    kind: str
    render_mode: int
    intent: str
    fill_overprint: bool
    stroke_overprint: bool
    transfer_function: bool
    uses_fill: bool
    uses_stroke: bool
    fill_source: int
    stroke_source: int
    start_span: int
    operator_span: int
    invocation: int
    has_bbox: bool
    bbox: list[float]

class TextCoverage:
    operator_span: int
    invocation: int
    axis: str
    extent: float

class ShadingUse:
    instruction: int
    kind: str
    resource: bytes
    shading_object: int
    shading_generation: int
    pattern_object: int
    pattern_generation: int
    operator_span: int
    invocation: int
    intent: str
    overprint: bool
    transparent: bool
    transfer_function: bool
    protected_role: bool
    has_bbox: bool
    bbox: list[float]

class BlendUse:
    instruction: int
    resource: bytes
    state_object: int
    state_generation: int
    modes: list[str]
    operator_span: int
    invocation: int
    protected_role: bool

class ClipBox:
    matrix: list[float]
    box: list[float]

class BackgroundCandidate:
    kind: str
    paint: int
    geometry_known: bool
    ctm: list[float]
    single_rect: bool
    rect: list[float]
    clips: list[ClipBox]
    clipped: bool
    transparent: bool
    optional: bool
    grouped: bool

class ImagePlacement:
    instruction: int
    operator_span: int
    invocation: int
    object_number: int
    generation: int
    resource: bytes
    has_bbox: bool
    bbox: list[float]
    ctm: list[float]
    opaque: bool
    canvas_cover_eligible: bool
    transfer_function: bool

class Invocation:
    kind: str
    parent: int
    object_number: int
    generation: int
    resource: bytes
    caller_span: int
    first_span: int
    span_count: int
    depth: int

class Blocker:
    code: str
    span: int
    message: str

class PageInterpretation:
    page_index: int
    spans: list[LexicalSpan]
    invocations: list[Invocation]
    color_ops: list[ColorOp]
    paints: list[PaintUse]
    text_coverage: list[TextCoverage]
    shadings: list[ShadingUse]
    blends: list[BlendUse]
    blockers: list[Blocker]
    blocker_count: int
    images_skipped: int
    graphics_state_uses: int
    background: BackgroundCandidate
    images: list[ImagePlacement]

def inspect_file(path: str) -> ReaderSummary: ...
def set_allocation_budget(budget: int) -> bool: ...
def inline_header_names() -> dict[str, list[tuple[str, str, int]] | list[int]]: ...
def convert_profile_colors(
    profile: bytes, channels: int, to_screen: bool, values: list[list[float]]
) -> list[list[float]]: ...
def scan_stream(
    path: str,
    object_number: int,
    generation: int,
    max_decoded_bytes: int,
    max_tokens: int,
) -> list[LexicalSpan]: ...
def scan_page_contents(
    path: str,
    page_index: int,
    max_decoded_bytes: int,
    max_tokens: int,
    max_streams: int,
) -> list[LexicalSpan]: ...
def convert_space_colors(
    kind: str,
    profile: bytes,
    channels: int,
    parameters: list[float],
    to_screen: bool,
    values: list[list[float]],
) -> list[list[float]]: ...
def interpret_pages(
    path: str,
    page_indexes: list[int],
    max_decoded_bytes: int,
    max_tokens: int,
    max_streams: int,
    max_stack_depth: int,
    max_operands: int,
    max_form_depth: int,
    max_invocations: int,
) -> list[PageInterpretation]: ...
