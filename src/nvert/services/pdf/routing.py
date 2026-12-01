import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, final

from nvert.services.pdf.errors import RejectionCode
from nvert.services.pdf.native import NativeInvocation, NativePage, NativeSpan
from nvert.services.pdf.types import (
    ContentPatch,
    ContentRevision,
    DocumentInventory,
    ObjectRef,
    ResourceCopy,
    ResourceIsolation,
    ResourceUpdate,
    SourceSpan,
    StreamClone,
)

type PatchKey = tuple[int, int, str, bytes]
type RoutingBlocker = tuple[RejectionCode, ObjectRef | None, str]
# A binding target: the original object, or the clone of an occurrence key.
type _Target = ObjectRef | int

_EMPTY: Final[frozenset[PatchKey]] = frozenset()
# Streams that no resource copy rebinds, so a shared one keeps one variant.
_FIXED_KINDS: Final[Mapping[str, str]] = {
    "type3_glyph": "Type 3 glyph description",
    "pattern": "tiling pattern",
    "uncolored_pattern": "tiling pattern",
    # An annotation's /AP entry, not a resource dictionary, names its appearance.
    "appearance": "annotation appearance",
}
# Marked-content operators whose property list can hold an /MCID.
_PROPERTY_OPERATORS: Final[frozenset[bytes]] = frozenset({b"BDC", b"DP"})
_TOKEN_SEPARATORS: Final[frozenset[str]] = frozenset({"space", "comment"})


def _marks_structure(spans: Sequence[NativeSpan]) -> bool:
    """Report whether content may carry a marked-content ID, inline or through /Properties."""
    tokens = [span for span in spans if span.kind not in _TOKEN_SEPARATORS]
    if any(token.raw == b"/MCID" for token in tokens):
        return True
    for tag, properties, operator in zip(tokens, tokens[1:], tokens[2:], strict=False):
        # Optional-content property lists are OCG or OCMD dictionaries, never an /MCID.
        if (
            operator.kind == "word"
            and operator.raw in _PROPERTY_OPERATORS
            and properties.kind == "name"
            and tag.raw != b"/OC"
        ):
            return True
    return False


@dataclass(frozen=True, slots=True)
class RoutedPage:
    """One interpreted page with its decoded streams and planned patches per occurrence."""

    page: NativePage
    # The occurrence of each span, as numbered by the planner.
    occurrences: tuple[int, ...]
    # The stream of each occurrence and the span range that holds its decoded bytes.
    streams: dict[int, tuple[ObjectRef, int, int]]
    patches: dict[int, frozenset[PatchKey]]
    shadings: dict[int, tuple[tuple[str, bytes], ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Routing:
    """In-place revisions, copy-on-write records, and routing rejections of one document."""

    revisions: tuple[ContentRevision, ...]
    isolation: ResourceIsolation
    blockers: tuple[RoutingBlocker, ...]
    affected_pages: tuple[int, ...]


@final
@dataclass(frozen=True, slots=True)
class _Key:
    """The result an occurrence needs: its patches and the targets of names in its scope."""

    ref: ObjectRef
    patches: frozenset[PatchKey]
    children: tuple[tuple[str, int], ...]
    shadings: tuple[tuple[str, bytes], ...]
    # Soft-mask content and streams that other uses reference must keep the original object.
    pinned: bool


@final
@dataclass(slots=True)
class _Use:
    page_index: int
    invocation: int
    key: int


@final
@dataclass(slots=True)
class _Page:
    index: int
    ref: ObjectRef
    bindings: list[tuple[str, int]] = field(default_factory=list)
    shadings: tuple[tuple[str, bytes], ...] = ()


def _patches(ref: ObjectRef, patch_set: frozenset[PatchKey]) -> tuple[ContentPatch, ...]:
    return tuple(
        ContentPatch(SourceSpan(ref, offset, length, "color", sha), replacement)
        for offset, length, sha, replacement in sorted(patch_set)
    )


def _sorted_refs(refs: set[ObjectRef]) -> list[ObjectRef]:
    return sorted(refs, key=lambda ref: (ref.number, ref.generation))


@final
class _Router:
    """Choose which occurrences keep each original stream and which get a clone."""

    def __init__(self, inventory: DocumentInventory) -> None:
        self._inventory = inventory
        self._resources = {item.stream: item for item in inventory.resource_streams}
        self._keys: list[_Key] = []
        self._ids: dict[_Key, int] = {}
        self._uses: dict[ObjectRef, list[_Use]] = defaultdict(list)
        # The first page and span range of each stream; its digest is computed only when needed.
        self._sources: dict[ObjectRef, tuple[NativePage, int, int]] = {}
        self._digests: dict[ObjectRef, str] = {}
        # Page Contents and glyph descriptions cannot be rebound, so they are never cloned.
        self._fixed: dict[ObjectRef, str] = {}
        self._pages: list[_Page] = []
        self._spans: dict[ObjectRef, tuple[NativePage, NativeInvocation]] = {}
        self._choices: dict[ObjectRef, int | None] = {}
        self.blockers: list[RoutingBlocker] = []

    def _intern(self, key: _Key) -> int:
        if key not in self._ids:
            self._ids[key] = len(self._keys)
            self._keys.append(key)
        return self._ids[key]

    def _digest(self, ref: ObjectRef) -> str:
        if ref not in self._digests:
            page, first, end = self._sources[ref]
            digest = hashlib.sha256()
            for span in page.spans[first:end]:
                digest.update(span.raw)
            self._digests[ref] = digest.hexdigest()
        return self._digests[ref]

    def _owns_scope(self, invocation: NativeInvocation) -> bool:
        # Only appearances, Forms, soft-mask groups, and pattern cells invoke content, so every
        # ancestor is one of them; an appearance never uses the page's resources.
        if invocation.kind == "appearance":
            return True
        ref = ObjectRef(invocation.object_number, invocation.generation)
        item = self._resources.get(ref)
        return item is not None and item.resources_present

    def _scope(self, invocations: tuple[NativeInvocation, ...], index: int) -> int:
        """Return the invocation whose resources bind this invocation's name; 0 is the page."""
        scope = invocations[index].parent
        while scope != 0 and not self._owns_scope(invocations[scope]):
            scope = invocations[scope].parent
        return scope

    def add_page(self, routed: RoutedPage) -> None:
        """Record every occurrence of one page and the names its scopes bind."""
        page = routed.page
        invocations = page.invocations
        root = invocations[0]
        root_occurrences = {routed.occurrences[i] for i in range(root.first_span, root.end_span)}
        for occurrence in sorted(root_occurrences):
            ref, first, end = routed.streams[occurrence]
            self._fixed[ref] = "page content stream"
            self._sources.setdefault(ref, (page, first, end))
            key = _Key(ref, routed.patches.get(occurrence, _EMPTY), (), (), pinned=False)
            self._uses[ref].append(_Use(page.page_index, 0, self._intern(key)))
        bound: dict[int, list[tuple[str, int]]] = defaultdict(list)
        for index, invocation in enumerate(invocations[1:], 1):
            if invocation.kind == "form":
                bound[self._scope(invocations, index)].append(
                    (invocation.resource.decode("latin-1"), index)
                )
        keys: dict[int, int] = {}
        for index in range(len(invocations) - 1, 0, -1):
            invocation = invocations[index]
            ref = ObjectRef(invocation.object_number, invocation.generation)
            patches = _EMPTY
            # An empty stream has no occurrence; it can never need a clone or a revision.
            if invocation.span_count:
                occurrence = routed.occurrences[invocation.first_span]
                patches = routed.patches.get(occurrence, _EMPTY)
                _, first, end = routed.streams[occurrence]
                self._sources.setdefault(ref, (page, first, end))
            if invocation.kind in _FIXED_KINDS:
                self._fixed[ref] = _FIXED_KINDS[invocation.kind]
            children = tuple(sorted((name, keys[child]) for name, child in bound[index]))
            keys[index] = self._intern(
                _Key(
                    ref,
                    patches,
                    children,
                    routed.shadings.get(index, ()),
                    pinned=invocation.protected,
                )
            )
            self._spans.setdefault(ref, (page, invocation))
        for index, invocation in enumerate(invocations[1:], 1):
            ref = ObjectRef(invocation.object_number, invocation.generation)
            self._uses[ref].append(_Use(page.page_index, index, keys[index]))
        self._pages.append(
            _Page(
                page.page_index,
                self._inventory.page_refs[page.page_index],
                [(name, keys[child]) for name, child in bound[0]],
                routed.shadings.get(0, ()),
            )
        )

    def _choice(self, ref: ObjectRef) -> int | None:
        """Return the key the original object takes, or None when it stays unchanged."""
        # Recursion ends: a stream's own resources bind the same children on every page, so
        # a cycle of scopes would be a recursive invocation, which the interpreter blocks.
        if ref in self._choices:
            return self._choices[ref]
        keys = list(dict.fromkeys(use.key for use in self._uses[ref]))
        fitting = [key for key in keys if self._fits(key)]
        pinned = any(self._keys[key].pinned for key in keys)
        identity = any(not self._keys[key].patches for key in fitting)
        choice = None if pinned or identity or not fitting else fitting[0]
        self._choices[ref] = choice
        return choice

    def _fits(self, key: int) -> bool:
        """Report whether a key can use the original object without rebinding its children."""
        return not self._keys[key].shadings and all(
            not self.cloned(child) for _, child in self._keys[key].children
        )

    def cloned(self, key: int) -> bool:
        """Report whether an occurrence key needs a clone of its stream."""
        item = self._keys[key]
        choice = self._choice(item.ref)
        if choice == key:
            return False
        return choice is not None or bool(item.patches) or not self._fits(key)

    def _target(self, key: int) -> _Target:
        return key if self.cloned(key) else self._keys[key].ref

    def _check_scope(self, bindings: Sequence[tuple[str, int]]) -> bool:
        targets: dict[str, _Target] = {}
        for name, key in bindings:
            target = self._target(key)
            if targets.setdefault(name, target) != target:
                self.blockers.append(
                    (
                        RejectionCode.UNSAFE_RESOURCE_ISOLATION,
                        self._keys[key].ref,
                        f"one scope needs two variants under {name}",
                    )
                )
                return False
        return True

    def _check_clone(self, key: int) -> None:
        ref = self._keys[key].ref
        if ref in self._fixed:
            self.blockers.append(
                (
                    RejectionCode.UNSAFE_RESOURCE_ISOLATION,
                    ref,
                    f"{self._fixed[ref]} is shared by uses that need different edits",
                )
            )
            return
        if not self._inventory.catalog_features.structure_tree:
            return
        page, invocation = self._spans[ref]
        spans = page.spans[invocation.first_span : invocation.end_span]
        if self._resources[ref].struct_parent or _marks_structure(spans):
            self.blockers.append(
                (
                    RejectionCode.UNSAFE_TAGGED_CLONE,
                    ref,
                    "a clone would duplicate structure references",
                )
            )

    def route(self) -> Routing:
        """Build revisions and isolation records once every page is added."""
        cloned = [use.key for uses in self._uses.values() for use in uses if self.cloned(use.key)]
        for key in dict.fromkeys(cloned):
            self._check_clone(key)
        for item in self._keys:
            self._check_scope(item.children)
        for page in self._pages:
            self._check_scope(page.bindings)
        if self.blockers:
            return Routing((), ResourceIsolation(), tuple(self.blockers), ())
        revisions, revised = self._revisions()
        isolation, updated = self._isolation()
        if not isolation.empty and self._inventory.encrypted:
            self.blockers.append(
                (
                    RejectionCode.UNSAFE_RESOURCE_ISOLATION,
                    None,
                    "copy-on-write isolation in an encrypted document is not qualified",
                )
            )
            return Routing((), ResourceIsolation(), tuple(self.blockers), ())
        affected = updated | {use.page_index for ref in revised for use in self._uses[ref]}
        return Routing(revisions, isolation, (), tuple(sorted(affected)))

    def _revisions(self) -> tuple[tuple[ContentRevision, ...], set[ObjectRef]]:
        revisions = []
        revised = set()
        for ref in _sorted_refs(set(self._uses)):
            choice = self._choice(ref)
            if choice is None or not self._keys[choice].patches:
                continue
            digest = self._digest(ref)
            patches = _patches(ref, self._keys[choice].patches)
            revisions.append(ContentRevision(ref, digest, patches))
            revised.add(ref)
        return tuple(revisions), revised

    def _isolation(self) -> tuple[ResourceIsolation, set[int]]:
        """Allocate clones in document order, then their resource copies, then page copies."""
        allocator = _Allocator(self._inventory.next_object_number)
        uses = sorted(
            (use for items in self._uses.values() for use in items),
            key=lambda use: (use.page_index, use.invocation),
        )
        for use in uses:
            if self.cloned(use.key):
                allocator.clone(use.key)
        clones = []
        for key, new in allocator.clones.items():
            item = self._keys[key]
            resources = allocator.copy(item.ref, item.ref, item.children, item.shadings)
            digest = self._digest(item.ref)
            patches = _patches(item.ref, item.patches)
            clones.append(StreamClone(item.ref, new, digest, patches, resources))
        updates = []
        for page in self._pages:
            effective = self._inventory.page_resources[page.index]
            identity = effective.dictionary or effective.owner or page.ref
            page_copy = allocator.copy(page.ref, identity, page.bindings, page.shadings)
            if page_copy is not None:
                updates.append(ResourceUpdate(page.ref, page_copy))
        isolation = ResourceIsolation(
            tuple(clones), tuple(allocator.copies.values()), tuple(updates)
        )
        updated_refs = {update.page for update in updates}
        return isolation, {page.index for page in self._pages if page.ref in updated_refs}


@final
class _Allocator:
    """Number new objects deterministically and share equal resource copies."""

    def __init__(self, first: int) -> None:
        self._next = first
        self.clones: dict[int, ObjectRef] = {}
        self.copies: dict[
            tuple[ObjectRef, tuple[tuple[str, ObjectRef], ...], tuple[tuple[str, bytes], ...]],
            ResourceCopy,
        ] = {}

    def _allocate(self) -> ObjectRef:
        ref = ObjectRef(self._next, 0)
        self._next += 1
        return ref

    def clone(self, key: int) -> None:
        """Give a cloned occurrence key its object number once."""
        if key not in self.clones:
            self.clones[key] = self._allocate()

    def copy(
        self,
        owner: ObjectRef,
        identity: ObjectRef,
        children: Sequence[tuple[str, int]],
        shadings: tuple[tuple[str, bytes], ...],
    ) -> ObjectRef | None:
        """Return the resource copy that rebinds cloned children, or None when none is."""
        bindings = tuple(
            sorted({(name, self.clones[key]) for name, key in children if key in self.clones})
        )
        if not bindings and not shadings:
            return None
        key = (identity, bindings, shadings)
        if key not in self.copies:
            self.copies[key] = ResourceCopy(self._allocate(), owner, bindings, shadings)
        return self.copies[key].new


def route_streams(pages: list[RoutedPage], inventory: DocumentInventory) -> Routing:
    """Plan in-place revisions and copy-on-write clones for pages without blockers."""
    router = _Router(inventory)
    for page in pages:
        router.add_page(page)
    return router.route()
