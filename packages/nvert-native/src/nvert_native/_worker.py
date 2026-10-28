import base64
import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path

from nvert_native import ScanPolicy, inspect_file, scan_page


def _apply_cpu_limit(seconds: int) -> None:
    if sys.platform == "win32":
        # Windows workers use the parent's wall-clock deadline.
        return
    try:
        import resource  # noqa: PLC0415 - optional POSIX module is loaded only in the worker

        resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds + 1))
    except (ImportError, OSError, ValueError) as error:
        raise RuntimeError("WORKER_LIMIT_UNAVAILABLE: cannot enforce CPU limit") from error


def _apply_memory_limit(limit: int) -> None:
    try:
        import resource  # noqa: PLC0415 - optional POSIX module is loaded only in the worker

        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (AttributeError, ImportError, OSError, ValueError) as error:
        raise RuntimeError("WORKER_LIMIT_UNAVAILABLE: cannot enforce memory limit") from error


def _scan_response(
    path: str, page: int, policy: ScanPolicy, input_sha256: str
) -> dict[str, object]:
    if page == -1:
        try:
            summary = inspect_file(path)
        except RuntimeError as error:
            raise RuntimeError("MALFORMED_INPUT: cannot inspect PDF") from error
        return {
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
    spans = scan_page(path, page, policy)
    return {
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


def run_bounded(
    path: str,
    expected_sha256: str,
    limits: tuple[int, int, int],
    result_path: str,
    compute: Callable[[str], dict[str, object]],
) -> None:
    """Apply worker limits, verify the snapshot hash, and write a bounded JSON result."""
    cpu_limit, memory_limit, result_limit = limits
    response: dict[str, object]
    try:
        _apply_cpu_limit(cpu_limit)
        if memory_limit:
            _apply_memory_limit(memory_limit)
        with Path(path).open("rb") as stream:
            input_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        if input_sha256 != expected_sha256:
            raise RuntimeError("SOURCE_CHANGED: worker input differs from snapshot")
        response = compute(input_sha256)
    except MemoryError:
        response = {
            "status": "rejected",
            "message": "WORKER_MEMORY_LIMIT: worker ran out of memory",
        }
    except OSError:
        response = {"status": "rejected", "message": "INPUT_IO: cannot read worker input"}
    except (RuntimeError, ValueError) as error:
        response = {"status": "rejected", "message": str(error)}
    encoded = json.dumps(response, separators=(",", ":")).encode("utf-8")
    if len(encoded) > result_limit:
        encoded = json.dumps(
            {"status": "rejected", "message": "RESULT_LIMIT: worker result exceeds byte limit"}
        ).encode("utf-8")
    Path(result_path).write_bytes(encoded)


def main() -> None:
    """Run one bounded scan from positional arguments."""
    (
        path,
        page,
        decoded,
        tokens,
        streams,
        cpu_limit,
        memory_limit,
        result_limit,
        expected_sha256,
        result_path,
    ) = sys.argv[1:]
    policy = ScanPolicy(int(decoded), int(tokens), int(streams))
    run_bounded(
        path,
        expected_sha256,
        (int(cpu_limit), int(memory_limit), int(result_limit)),
        result_path,
        lambda digest: _scan_response(path, int(page), policy, digest),
    )


if __name__ == "__main__":
    main()
