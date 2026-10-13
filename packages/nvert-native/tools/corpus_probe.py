import argparse
import hashlib
import json
import sys
import tempfile
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path

from nvert_native import LexicalSpan, inspect_file, scan_page
from nvert_native.isolated import (
    IsolatedSpan,
    NativeWorkerError,
    WorkerPolicy,
    open_isolated_document,
)


def _verify_noop(path: Path, digest: str) -> dict[str, bool]:
    from nvert.services.pdf_v2.publish import (  # noqa: PLC0415 - optional root check
        publish_comment_probe,
        publish_content_revision,
    )

    with tempfile.TemporaryDirectory() as directory:
        outcomes: dict[str, bool] = {}
        for name, publish in (
            ("comment", publish_comment_probe),
            ("content", publish_content_revision),
        ):
            destination = Path(directory) / f"{name}-copy.pdf"
            result = publish(path, destination, digest, None)
            with destination.open("rb") as stream:
                copy_digest = hashlib.file_digest(stream, "sha256").hexdigest()
            outcomes[name] = (
                result.unchanged
                and result.input_sha256 == digest
                and result.output_sha256 == digest
                and copy_digest == digest
            )
    return outcomes


def _measure(
    page_count: int, scan: Callable[[int], Sequence[LexicalSpan | IsolatedSpan]]
) -> tuple[int, int, dict[str, int]]:
    max_decoded_bytes = 0
    max_tokens = 0
    rejections: dict[str, int] = {}
    for page_index in range(page_count):
        try:
            spans = scan(page_index)
        except (NativeWorkerError, RuntimeError, ValueError) as error:
            code = (
                error.code
                if isinstance(error, NativeWorkerError)
                else str(error).split(":", maxsplit=1)[0]
            )
            rejections[code] = rejections.get(code, 0) + 1
            continue
        max_decoded_bytes = max(max_decoded_bytes, sum(span.length for span in spans))
        max_tokens = max(max_tokens, len(spans))
    return max_decoded_bytes, max_tokens, rejections


def _direct_scan(path: Path, page_index: int) -> list[LexicalSpan]:
    return scan_page(str(path), page_index)


def main() -> None:
    """Report bounded native scan measurements for local PDF paths."""
    parser = argparse.ArgumentParser(description="Measure local PDF content without exporting it")
    parser.add_argument("--verify-noop", action="store_true")
    parser.add_argument(
        "--isolated", action="store_true", help="scan each page in a bounded worker"
    )
    parser.add_argument("pdf", type=Path, nargs="+")
    arguments = parser.parse_args()
    paths = arguments.pdf
    failed = False
    for index, path in enumerate(paths, start=1):
        if arguments.isolated:
            policy = WorkerPolicy()
            with path.open("rb") as stream:
                source = stream.read(policy.max_input_bytes + 1)
            if len(source) > policy.max_input_bytes:
                parser.error("input exceeds isolated worker byte limit")
            with open_isolated_document(source, policy) as document:
                page_count = document.inspect().page_count
                digest = document.input_sha256
                max_decoded_bytes, max_tokens, rejections = _measure(page_count, document.scan_page)
        else:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            page_count = inspect_file(str(path)).page_count
            max_decoded_bytes, max_tokens, rejections = _measure(
                page_count, partial(_direct_scan, path)
            )
        record: dict[str, object] = {
            "index": index,
            "mode": "isolated" if arguments.isolated else "direct",
            "sha256": digest,
            "pages": page_count,
            "pages_scanned": page_count - sum(rejections.values()),
            "max_decoded_bytes": max_decoded_bytes,
            "max_tokens": max_tokens,
            "rejections": rejections,
        }
        failed |= bool(rejections)
        if arguments.verify_noop:
            outcomes = _verify_noop(path, digest)
            record["noop_checks"] = outcomes
            record["noop_verified"] = all(outcomes.values())
            failed |= not all(outcomes.values())
        sys.stdout.write(json.dumps(record, sort_keys=True) + "\n")
        sys.stdout.flush()
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
