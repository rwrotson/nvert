import argparse
import hashlib
import json
import sys
from pathlib import Path

from nvert_native import inspect_file, scan_page


def main() -> None:
    """Report bounded native scan measurements for local PDF paths."""
    parser = argparse.ArgumentParser(description="Measure local PDF content without exporting it")
    parser.add_argument("pdf", type=Path, nargs="+")
    paths = parser.parse_args().pdf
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
        record = json.dumps(
            {
                "index": index,
                "sha256": digest,
                "pages": summary.page_count,
                "max_decoded_bytes": max_decoded_bytes,
                "max_tokens": max_tokens,
                "rejections": rejections,
            },
            sort_keys=True,
        )
        sys.stdout.write(record + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
