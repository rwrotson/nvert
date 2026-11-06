from dataclasses import dataclass, field

from nvert.services.pdf.background import PageBackground
from nvert.services.pdf.errors import RejectionCode
from nvert.services.pdf.operations import CmykConversion, ColorOperation, ImagePolicy, PaintSelector
from nvert.services.pdf.profiles import ColorProfile
from nvert.services.pdf.types import (
    ContentRevision,
    ObjectRef,
    ObjectRevision,
    PageCanvas,
    ResourceIsolation,
)


@dataclass(frozen=True, slots=True)
class InvocationFrame:
    """Identify one nested content invocation and its call site."""

    kind: str
    stream: ObjectRef
    # None for an annotation appearance, which the page runs without an operator.
    caller_offset: int | None


@dataclass(frozen=True, slots=True)
class PlanBlocker:
    """Identify a feature that prevents the requested transformation."""

    code: RejectionCode
    page_index: int | None
    stream: ObjectRef | None
    offset: int | None
    message: str
    invocation_path: tuple[InvocationFrame, ...] | None = None


@dataclass(frozen=True, slots=True)
class PlanCounts:
    """Count the paint uses a plan inspected, selected, and changed."""

    paints: int = 0
    paints_selected: int = 0
    paints_changed: int = 0
    operands_changed: int = 0
    instructions_replaced: int = 0
    insertions: int = 0
    images_skipped: int = 0
    images_recolored: int = 0
    text_paints_in_forms: int = 0
    clones: int = 0
    resource_copies: int = 0
    canvases: int = 0
    backgrounds_recolored: int = 0
    # Pages where an opaque image, preserved by policy, hides any canvas beneath it.
    opaque_image_pages: int = 0


@dataclass(frozen=True, slots=True)
class TransformPlan:
    """An immutable, verifiable set of content edits for one input snapshot."""

    schema_version: int
    input_sha256: str
    operation: ColorOperation
    selector: PaintSelector
    images: ImagePolicy
    allow_partial: bool
    selected_pages: tuple[int, ...]
    requested_pages: tuple[int, ...]
    skipped_pages: tuple[int, ...]
    skipped_blockers: tuple[PlanBlocker, ...]
    assumptions: tuple[str, ...]
    qpdf_version: str
    lcms_version: int
    # Embedded ICC profiles of selected paints, by stream.
    profiles: tuple[ColorProfile, ...]
    # The supplied CMYK profile, which verification needs to convert the same colors.
    cmyk_profile: bytes | None = field(repr=False)
    cmyk_conversion: CmykConversion
    # Whether a selected color was converted by an approximation, the DeviceCMYK formula.
    approximate: bool
    revisions: tuple[ContentRevision, ...]
    object_revisions: tuple[ObjectRevision, ...]
    # Clones and copy-on-write resources that route selected invocations to edited copies.
    isolation: ResourceIsolation
    # New first content streams that paint authorized background fills, in page order.
    canvases: tuple[PageCanvas, ...]
    backgrounds: tuple[PageBackground, ...]
    affected_pages: tuple[int, ...]
    counts: PlanCounts
    blockers: tuple[PlanBlocker, ...]

    @property
    def rejected(self) -> bool:
        """Report whether a blocker prevents applying the plan."""
        return bool(self.blockers)

    @property
    def opaque_image_pages(self) -> tuple[int, ...]:
        """Return the pages whose preserved opaque images cover the page and hide any canvas."""
        if self.images != "skip":
            return ()
        return tuple(item.page_index for item in self.backgrounds if item.opaque_image)

    @property
    def partial(self) -> bool:
        """Report whether a verified plan skips requested pages."""
        return bool(self.skipped_pages) and not self.rejected

    @property
    def unchanged(self) -> bool:
        """Report whether an accepted plan leaves the document byte-identical."""
        return (
            not self.blockers
            and not self.revisions
            and not self.object_revisions
            and self.isolation.empty
            and not self.canvases
        )
