import hashlib
from dataclasses import dataclass

from nvert.services.pdf_v2.appearance_syntax import appearance_ref_roles, qualified_appearance
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.operations import Background, ColorOperation, TransformPolicy
from nvert.services.pdf_v2.types import DocumentInventory, ObjectRef, ObjectRevision


@dataclass(frozen=True, slots=True)
class AppearanceEdits:
    """Collect revised appearance streams and their page uses."""

    revisions: tuple[ObjectRevision, ...]
    qualified_refs: frozenset[ObjectRef]
    affected_pages: tuple[int, ...]


def plan_appearances(
    decoder: IndependentContentDecoder,
    inventory: DocumentInventory,
    operation: ColorOperation,
    policy: TransformPolicy,
) -> AppearanceEdits:
    """Recolor qualified painted annotation appearances."""
    if isinstance(operation, Background) or not policy.selector.paths:
        return AppearanceEdits((), frozenset(), ())
    roles = appearance_ref_roles(inventory)
    revisions = []
    qualified = set()
    affected = []
    for page_index in policy.pages or range(len(inventory.page_annotations)):
        page = inventory.page_annotations[page_index]
        for annotation in page.annotations:
            for use in annotation.appearances:
                try:
                    program = qualified_appearance(decoder, annotation, use.stream, roles)
                except ValueError:
                    continue
                qualified.add(use.stream)
                targets = tuple(operation.apply(paint.color) for paint in program.paints)
                if any(
                    target != paint.color
                    for target, paint in zip(targets, program.paints, strict=True)
                ):
                    data = decoder.decode_stream(use.stream)
                    revisions.append(
                        ObjectRevision(
                            use.stream,
                            (),
                            hashlib.sha256(data).hexdigest(),
                            program.render(targets),
                        )
                    )
                    affected.append(page_index)
    return AppearanceEdits(tuple(revisions), frozenset(qualified), tuple(sorted(set(affected))))
