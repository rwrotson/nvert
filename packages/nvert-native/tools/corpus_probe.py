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


def _verify_noop(path: Path, digest: str) -> tuple[dict[str, bool], dict[str, str]]:
    from nvert.services.pdf_v2.inspect import (  # noqa: PLC0415 - optional root check
        InspectionError,
    )
    from nvert.services.pdf_v2.publish import (  # noqa: PLC0415 - optional root check
        PublicationError,
        publish_comment_probe,
        publish_content_revision,
    )

    with tempfile.TemporaryDirectory() as directory:
        outcomes: dict[str, bool] = {}
        rejections: dict[str, str] = {}
        for name, publish in (
            ("comment", publish_comment_probe),
            ("content", publish_content_revision),
        ):
            destination = Path(directory) / f"{name}-copy.pdf"
            try:
                result = publish(path, destination, digest, None)
                with destination.open("rb") as stream:
                    copy_digest = hashlib.file_digest(stream, "sha256").hexdigest()
                outcomes[name] = (
                    result.unchanged
                    and result.input_sha256 == digest
                    and result.output_sha256 == digest
                    and copy_digest == digest
                )
            except (InspectionError, PublicationError) as error:
                outcomes[name] = False
                rejections[name] = error.code
    return outcomes, rejections


def _rejection_code(error: NativeWorkerError | RuntimeError | ValueError | OSError) -> str:
    if isinstance(error, NativeWorkerError):
        return error.code
    if isinstance(error, OSError):
        return "INPUT_IO"
    return str(error).split(":", maxsplit=1)[0]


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


def _probe_file(
    path: Path, index: int, isolated: bool, max_pages_per_file: int | None
) -> dict[str, object]:
    mode = "isolated" if isolated else "direct"
    try:
        if isolated:
            policy = WorkerPolicy()
            with path.open("rb") as stream:
                source = stream.read(policy.max_input_bytes + 1)
            if len(source) > policy.max_input_bytes:
                raise NativeWorkerError(
                    "RESOURCE_LIMIT", "input exceeds isolated worker byte limit"
                )
            with open_isolated_document(source, policy) as document:
                page_count = document.inspect().page_count
                digest = document.input_sha256
                selected = min(page_count, max_pages_per_file or page_count)
                max_decoded_bytes, max_tokens, rejections = _measure(selected, document.scan_page)
        else:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            page_count = inspect_file(str(path)).page_count
            selected = min(page_count, max_pages_per_file or page_count)
            max_decoded_bytes, max_tokens, rejections = _measure(
                selected, partial(_direct_scan, path)
            )
    except (NativeWorkerError, RuntimeError, ValueError, OSError) as error:
        return {
            "index": index,
            "mode": mode,
            "sha256": None,
            "pages": None,
            "pages_selected": 0,
            "pages_scanned": 0,
            "max_decoded_bytes": 0,
            "max_tokens": 0,
            "rejections": {},
            "file_rejection": _rejection_code(error),
        }
    return {
        "index": index,
        "mode": mode,
        "sha256": digest,
        "pages": page_count,
        "pages_selected": selected,
        "pages_scanned": selected - sum(rejections.values()),
        "max_decoded_bytes": max_decoded_bytes,
        "max_tokens": max_tokens,
        "rejections": rejections,
        "file_rejection": None,
    }


def main() -> None:
    """Report bounded native scan measurements for local PDF paths."""
    parser = argparse.ArgumentParser(description="Measure local PDF content without exporting it")
    parser.add_argument("--verify-noop", action="store_true")
    parser.add_argument(
        "--isolated", action="store_true", help="scan each page in a bounded worker"
    )
    parser.add_argument("--max-pages-per-file", type=int)
    parser.add_argument("pdf", type=Path, nargs="+")
    arguments = parser.parse_args()
    if arguments.max_pages_per_file is not None and arguments.max_pages_per_file <= 0:
        parser.error("--max-pages-per-file must be positive")
    failed = False
    for index, path in enumerate(arguments.pdf, start=1):
        record = _probe_file(path, index, arguments.isolated, arguments.max_pages_per_file)
        failed |= bool(record["file_rejection"] or record["rejections"])
        if arguments.verify_noop and record["file_rejection"] is None:
            outcomes, rejections = _verify_noop(path, str(record["sha256"]))
            record["noop_checks"] = outcomes
            record["noop_rejections"] = rejections
            record["noop_verified"] = all(outcomes.values())
            failed |= not all(outcomes.values())
        sys.stdout.write(json.dumps(record, sort_keys=True) + "\n")
        sys.stdout.flush()
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
