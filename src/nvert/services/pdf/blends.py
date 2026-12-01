from collections import defaultdict
from dataclasses import dataclass, field
from typing import Final, final

from nvert.services.pdf.blend_syntax import dual_blend_value
from nvert.services.pdf.errors import RejectionCode
from nvert.services.pdf.native import NativePage
from nvert.services.pdf.operations import (
    ColorOperation,
    Invert,
    PaintSelector,
    TransformPolicy,
)
from nvert.services.pdf.types import DocumentInventory, ObjectRef, ObjectRevision
from nvert.services.pdf.writer import (
    _entry,
    _object_entries,
    _open_source,
    _raw_dict,
    _raw_entries_at,
    _SourceSnapshot,
)

# Invocations that run a stream over the resources in its own dictionary.
_OWN_RESOURCE_KINDS: Final[frozenset[str]] = frozenset({"form", "appearance"})


@dataclass(frozen=True, slots=True)
class BlendFailure:
    """Identify a blend mode use that the operation cannot preserve."""

    code: RejectionCode
    page_index: int | None
    span_index: int | None
    message: str


@dataclass(frozen=True, slots=True)
class BlendEdits:
    """Collect revisions that swap blend modes for their inversion duals."""

    revisions: tuple[ObjectRevision, ...]
    affected_pages: tuple[int, ...]
    failures: tuple[BlendFailure, ...]


@final
@dataclass(slots=True)
class _Uses:
    # Protection roles and inverted pages of each indirect ExtGState, or of the Form or
    # appearance stream whose own resources hold a direct ExtGState.
    roles: dict[ObjectRef, set[bool]] = field(default_factory=lambda: defaultdict(set))
    pages: dict[ObjectRef, set[int]] = field(default_factory=lambda: defaultdict(set))
    # Resource names of the direct ExtGState dictionaries that each stream selects.
    direct: dict[ObjectRef, set[str]] = field(default_factory=lambda: defaultdict(set))
    failures: list[BlendFailure] = field(default_factory=list)

    def fail(self, page: NativePage, span: int, message: str) -> None:
        """Reject one blend mode use."""
        self.failures.append(
            BlendFailure(RejectionCode.UNSUPPORTED_BLEND_MODE, page.page_index, span, message)
        )


def _backdrop_failure(operation: Invert, policy: TransformPolicy) -> str | None:
    """Return why the blend backdrop would not invert with the source colors."""
    if operation.canvas != "invert":
        return "a preserved canvas leaves the blend backdrop unchanged"
    if policy.selector != PaintSelector():
        return "selective inversion leaves the blend backdrop unchanged"
    return None


def _collect(pages: tuple[NativePage, ...], message: str | None) -> _Uses:
    uses = _Uses()
    for page in pages:
        for use in page.blends:
            if message is not None and not use.protected_role:
                uses.fail(page, use.operator_span, message)
                continue
            if use.state is not None:
                ref = ObjectRef(*use.state)
            else:
                owner = page.invocations[use.invocation]
                if owner.kind not in _OWN_RESOURCE_KINDS:
                    if not use.protected_role:
                        uses.fail(page, use.operator_span, "blend mode needs an indirect ExtGState")
                    continue
                ref = ObjectRef(owner.object_number, owner.generation)
                uses.direct[ref].add(use.resource.decode("latin-1"))
            uses.roles[ref].add(use.protected_role)
            if not use.protected_role:
                uses.pages[ref].add(page.page_index)
    return uses


def _direct_child(entries: tuple[tuple[bytes, bytes], ...], name: str) -> bytes:
    raw = _entry(entries, name)
    if raw is None or not raw.startswith(b"<<"):
        raise ValueError("blend mode resources are not direct dictionaries")
    return raw


def _resources_value(snapshot: _SourceSnapshot, ref: ObjectRef, names: set[str]) -> bytes:
    """Return a stream's direct /Resources with each named ExtGState's dual blend mode."""
    resources = _raw_entries_at(_direct_child(_object_entries(snapshot, ref), "/Resources"), 0)
    states = _raw_entries_at(_direct_child(resources, "/ExtGState"), 0)
    changed = {}
    for name in sorted(names):
        state = _raw_entries_at(_direct_child(states, name), 0)
        mode = _entry(state, "/BM")
        if mode is None:
            raise ValueError("ExtGState has no blend mode entry")
        changed[name] = _raw_dict(state, {"/BM": dual_blend_value(mode)})
    return _raw_dict(resources, {"/ExtGState": _raw_dict(states, changed)})


def _revision(
    snapshot: _SourceSnapshot, ref: ObjectRef, uses: _Uses
) -> ObjectRevision | BlendFailure | None:
    if len(uses.roles[ref]) > 1:
        return BlendFailure(
            RejectionCode.UNSAFE_RESOURCE_ISOLATION,
            None,
            None,
            f"blend state {ref} serves both a soft mask and inverted content",
        )
    try:
        if ref in uses.direct:
            value = _resources_value(snapshot, ref, uses.direct[ref])
            original = _entry(_object_entries(snapshot, ref), "/Resources")
            return ObjectRevision(ref, (("/Resources", value),)) if value != original else None
        raw = _entry(_object_entries(snapshot, ref), "/BM")
        if raw is None:
            raise ValueError("ExtGState has no blend mode entry")
        dual = dual_blend_value(raw)
    except ValueError as error:
        return BlendFailure(
            RejectionCode.UNSUPPORTED_BLEND_MODE, min(uses.pages[ref]), None, str(error)
        )
    return ObjectRevision(ref, (("/BM", dual),)) if dual != raw else None


def plan_blends(
    source: bytes,
    inventory: DocumentInventory,
    operation: ColorOperation,
    policy: TransformPolicy,
    pages: tuple[NativePage, ...],
) -> BlendEdits:
    """Swap the blend modes of inverted content for their duals; other operations keep them."""
    if not isinstance(operation, Invert) or not any(page.blends for page in pages):
        return BlendEdits((), (), ())
    uses = _collect(pages, _backdrop_failure(operation, policy))
    if uses.failures or not uses.pages:
        return BlendEdits((), (), tuple(uses.failures))
    snapshot = _open_source(source, inventory.input_sha256, policy.inspection)
    revisions: list[ObjectRevision] = []
    affected: set[int] = set()
    for ref in sorted(uses.pages, key=lambda item: (item.number, item.generation)):
        result = _revision(snapshot, ref, uses)
        if isinstance(result, BlendFailure):
            uses.failures.append(result)
        elif result is not None:
            revisions.append(result)
            affected.update(uses.pages[ref])
    if uses.failures:
        return BlendEdits((), (), tuple(uses.failures))
    return BlendEdits(tuple(revisions), tuple(sorted(affected)), ())
