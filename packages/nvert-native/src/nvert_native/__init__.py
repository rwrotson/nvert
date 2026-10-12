from dataclasses import dataclass

from nvert_native._core import (
    LexicalSpan,
    ReaderSummary,
    inspect_file,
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


__all__ = [
    "LexicalSpan",
    "ReaderSummary",
    "ScanPolicy",
    "inspect_file",
    "scan_object_stream",
    "scan_page",
    "scan_page_contents",
    "scan_stream",
]
