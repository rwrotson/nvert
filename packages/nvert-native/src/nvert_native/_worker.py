import base64
import hashlib
import json
import sys
from pathlib import Path

from nvert_native import ScanPolicy, inspect_file, scan_page


def _apply_cpu_limit(seconds: int) -> None:
    try:
        import resource  # noqa: PLC0415 - optional POSIX module is loaded only in the worker

        resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds + 1))
    except (ImportError, OSError, ValueError) as error:
        raise RuntimeError("WORKER_LIMIT_UNAVAILABLE: cannot enforce CPU limit") from error


def main() -> None:
    """Run one bounded scan from positional arguments."""
    path, page, decoded, tokens, streams, cpu_limit, result_limit, expected_sha256, result_path = (
        sys.argv[1:]
    )
    policy = ScanPolicy(int(decoded), int(tokens), int(streams))
    response: dict[str, object]
    try:
        _apply_cpu_limit(int(cpu_limit))
        with Path(path).open("rb") as stream:
            input_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        if input_sha256 != expected_sha256:
            raise RuntimeError("SOURCE_CHANGED: worker input differs from snapshot")
        if int(page) == -1:
            try:
                summary = inspect_file(path)
            except RuntimeError as error:
                raise RuntimeError("MALFORMED_INPUT: cannot inspect PDF") from error
            response = {
                "status": "summary",
                "input_sha256": input_sha256,
                "summary": {
                    "pdf_version": summary.pdf_version,
                    "page_count": summary.page_count,
                    "approximate_object_count": summary.approximate_object_count,
                    "encrypted": summary.encrypted,
                    "qpdf_version": summary.qpdf_version,
                    "lcms_version": summary.lcms_version,
                },
            }
        else:
            spans = scan_page(path, int(page), policy)
            response = {
                "status": "ok",
                "input_sha256": input_sha256,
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
    except OSError:
        response = {"status": "rejected", "message": "INPUT_IO: cannot read worker input"}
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
