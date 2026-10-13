import base64
import json
import sys
from pathlib import Path

from nvert_native import ScanPolicy, scan_page


def main() -> None:
    """Run one bounded scan from positional arguments."""
    path, page, decoded, tokens, streams, result_limit, result_path = sys.argv[1:]
    policy = ScanPolicy(int(decoded), int(tokens), int(streams))
    try:
        spans = scan_page(path, int(page), policy)
        response = {
            "status": "ok",
            "spans": [
                {
                    "object_number": span.object_number,
                    "generation": span.generation,
                    "offset": span.offset,
                    "length": span.length,
                    "kind": span.kind,
                    "raw": base64.b64encode(span.raw).decode("ascii"),
                }
                for span in spans
            ],
        }
    except (RuntimeError, ValueError) as error:
        response = {"status": "rejected", "message": str(error)}
    encoded = json.dumps(response, separators=(",", ":")).encode("utf-8")
    if len(encoded) > int(result_limit):
        encoded = json.dumps(
            {"status": "rejected", "message": "RESULT_LIMIT: worker result exceeds byte limit"}
        ).encode("utf-8")
    Path(result_path).write_bytes(encoded)


if __name__ == "__main__":
    main()
