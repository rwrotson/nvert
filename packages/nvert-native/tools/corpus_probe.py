import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path

from nvert_native import inspect_file, scan_page

from nvert.services.pdf_v2.publish import publish_comment_probe


def _verify_noop(path: Path, digest: str) -> bool:
    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / "copy.pdf"
        result = publish_comment_probe(path, destination, digest, None)
        with destination.open("rb") as stream:
            copy_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return (
        result.unchanged
        and result.input_sha256 == digest
        and result.output_sha256 == digest
        and copy_digest == digest
    )


def main() -> None:
    """Report bounded native scan measurements for local PDF paths."""
    parser = argparse.ArgumentParser(description="Measure local PDF content without exporting it")
    parser.add_argument("--verify-noop", action="store_true")
    parser.add_argument("pdf", type=Path, nargs="+")
    arguments = parser.parse_args()
    paths = arguments.pdf
    failed = False
    for index, path in enumerate(paths, start=1):
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        summary = inspect_file(str(path))
        max_decoded_bytes = 0
        max_tokens = 0
        rejections: dict[str, int] = {}
        for page_index in range(summary.page_count):
            try:
                spans = scan_page(str(path), page_index)
            except (RuntimeError, ValueError) as error:
                code = str(error).split(":", maxsplit=1)[0]
                rejections[code] = rejections.get(code, 0) + 1
                continue
            max_decoded_bytes = max(max_decoded_bytes, sum(span.length for span in spans))
            max_tokens = max(max_tokens, len(spans))
        record = {
            "index": index,
            "sha256": digest,
            "pages": summary.page_count,
            "max_decoded_bytes": max_decoded_bytes,
            "max_tokens": max_tokens,
            "rejections": rejections,
        }
        if arguments.verify_noop:
            verified = _verify_noop(path, digest)
            record["noop_verified"] = verified
            failed |= not verified
        sys.stdout.write(json.dumps(record, sort_keys=True) + "\n")
        sys.stdout.flush()
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
