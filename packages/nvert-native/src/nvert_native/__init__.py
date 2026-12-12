import os
import sys
from dataclasses import dataclass
from pathlib import Path

if sys.platform == "win32" and (prefix := os.environ.get("NVERT_NATIVE_PREFIX")):
    # Keep the DLL search directory registered for this process.
    _dll_directory = os.add_dll_directory(Path(prefix) / "bin")

from nvert_native._core import (
    BackgroundCandidate,
    Blocker,
    ClipBox,
    ColorOp,
    ImagePlacement,
    Invocation,
    LexicalSpan,
    PageInterpretation,
    PaintUse,
    ReaderSummary,
    convert_profile_colors,
    convert_space_colors,
    inspect_file,
    interpret_pages,
    scan_page_contents,
    scan_stream,
)


@dataclass(frozen=True, slots=True)
class ScanPolicy:
    """Bound decoded content and token records produced by a native scan."""

    max_decoded_bytes: int = 4 * 1024 * 1024
    max_tokens: int = 250_000
    max_streams: int = 64

    def __post_init__(self) -> None:
        if min(self.max_decoded_bytes, self.max_tokens, self.max_streams) <= 0:
            raise ValueError("scan limits must be positive")


@dataclass(frozen=True, slots=True)
class InterpretPolicy:
    """Bound one page interpretation: its scan, stacks, and Form and glyph invocations."""

    scan: ScanPolicy = ScanPolicy()
    max_stack_depth: int = 256
    max_operands: int = 4_096
    max_form_depth: int = 12
    max_invocations: int = 4_096

    def __post_init__(self) -> None:
        limits = (self.max_stack_depth, self.max_operands, self.max_form_depth)
        if min(*limits, self.max_invocations) <= 0:
            raise ValueError("interpretation limits must be positive")


def scan_page(path: str, page_index: int, policy: ScanPolicy | None = None) -> list[LexicalSpan]:
    """Scan one page with bounded decoded bytes, tokens, and stream count."""
    limits = policy or ScanPolicy()
    return scan_page_contents(
        path, page_index, limits.max_decoded_bytes, limits.max_tokens, limits.max_streams
    )


def scan_object_stream(
    path: str,
    object_number: int,
    generation: int,
    policy: ScanPolicy | None = None,
) -> list[LexicalSpan]:
    """Scan one indirect stream with bounded decoded bytes and tokens."""
    limits = policy or ScanPolicy()
    return scan_stream(path, object_number, generation, limits.max_decoded_bytes, limits.max_tokens)


def interpret_document_pages(
    path: str, page_indexes: list[int], policy: InterpretPolicy | None = None
) -> list[PageInterpretation]:
    """Interpret color state and paint uses of pages with bounded native work."""
    limits = policy or InterpretPolicy()
    return interpret_pages(
        path,
        page_indexes,
        limits.scan.max_decoded_bytes,
        limits.scan.max_tokens,
        limits.scan.max_streams,
        limits.max_stack_depth,
        limits.max_operands,
        limits.max_form_depth,
        limits.max_invocations,
    )


__all__ = [
    "BackgroundCandidate",
    "Blocker",
    "ClipBox",
    "ColorOp",
    "ImagePlacement",
    "InterpretPolicy",
    "Invocation",
    "LexicalSpan",
    "PageInterpretation",
    "PaintUse",
    "ReaderSummary",
    "ScanPolicy",
    "convert_profile_colors",
    "convert_space_colors",
    "inspect_file",
    "interpret_document_pages",
    "interpret_pages",
    "scan_object_stream",
    "scan_page",
    "scan_page_contents",
    "scan_stream",
]
