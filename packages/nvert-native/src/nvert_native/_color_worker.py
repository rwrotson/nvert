import base64
import binascii
import json
import sys
from pathlib import Path
from typing import Final

from nvert_native import convert_space_colors
from nvert_native._worker import run_bounded

# Profile failures that reject one request rather than the whole batch.
_REQUEST_PREFIXES: Final[tuple[str, ...]] = ("UNSUPPORTED_COLOR_SPACE:", "RESOURCE_LIMIT:")


def _convert(request: object) -> dict[str, object]:
    if not isinstance(request, dict):
        raise ValueError("INVALID_REQUEST: color request is not an object")
    try:
        profile = base64.b64decode(request["profile"], validate=True)
        values = convert_space_colors(
            request["kind"],
            profile,
            request["channels"],
            request["parameters"],
            request["to_screen"],
            request["values"],
        )
    except (KeyError, TypeError, ValueError, binascii.Error) as error:
        raise ValueError(f"INVALID_REQUEST: {error}") from error
    except RuntimeError as error:
        if str(error).startswith(_REQUEST_PREFIXES):
            return {"rejection": str(error)}
        raise
    return {"values": values}


def _color_response(path: str, input_sha256: str) -> dict[str, object]:
    try:
        payload = json.loads(Path(path).read_bytes())
    except ValueError as error:
        raise ValueError("INVALID_REQUEST: color payload is not JSON") from error
    requests = payload.get("requests") if isinstance(payload, dict) else None
    if not isinstance(requests, list):
        raise ValueError("INVALID_REQUEST: color payload has no requests")
    return {
        "status": "converted",
        "input_sha256": input_sha256,
        "results": [_convert(request) for request in requests],
    }


def main() -> None:
    """Convert a batch of ICC colors from a payload file."""
    path, cpu_limit, memory_limit, result_limit, expected_sha256, result_path = sys.argv[1:]
    run_bounded(
        path,
        expected_sha256,
        (int(cpu_limit), int(memory_limit), int(result_limit)),
        result_path,
        lambda digest: _color_response(path, digest),
    )


if __name__ == "__main__":
    main()
