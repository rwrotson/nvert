import argparse
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from nvert_qa.engines import EngineIdentity, RenderedPage, TextChar, engine_named

_RGB_DIMENSIONS = 3
_RGBA_CHANNELS = 4


@dataclass(frozen=True, slots=True)
class RenderPolicy:
    """Bound one render worker and its input."""

    timeout_seconds: int = 60
    max_pixels: int = 50_000_000
    max_input_bytes: int = 128 * 1024 * 1024


class RenderError(Exception):
    """Report one bounded renderer failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _worker(  # noqa: PLR0913 - one worker argument per protocol field
    source: Path, result: Path, engine: str, *, page: int, dpi: int, pixels: int
) -> None:
    data = source.read_bytes()
    adapter = engine_named(engine)
    rendered = adapter.render(data, page, dpi)
    height, width = rendered.rgba.shape[:2]
    if width * height > pixels:
        raise RenderError("PIXEL_LIMIT", "rendered page exceeds pixel limit")
    metadata = {
        "identity": asdict(rendered.identity),
        "text": [asdict(char) for char in rendered.text],
        "vector_bboxes": rendered.vector_bboxes,
    }
    np.savez_compressed(result, rgba=rendered.rgba, metadata=json.dumps(metadata))


def render_isolated(
    pdf_bytes: bytes,
    engine: str,
    page: int,
    dpi: int,
    *,
    policy: RenderPolicy | None = None,
) -> RenderedPage:
    """Render in a disposable worker and bound input, pixels, and elapsed time."""
    policy = policy or RenderPolicy()
    if len(pdf_bytes) > policy.max_input_bytes:
        raise RenderError("RESOURCE_LIMIT", "PDF exceeds QA input limit")
    if page < 0 or dpi <= 0:
        raise ValueError("page, DPI, or pixel limit is invalid")
    with tempfile.TemporaryDirectory(prefix="nvert-render-") as directory:
        folder = Path(directory)
        source = folder / "source.pdf"
        result = folder / "result.npz"
        source.write_bytes(pdf_bytes)
        environment = os.environ.copy()
        qa_root = str(Path(__file__).resolve().parents[1])
        environment["PYTHONPATH"] = os.pathsep.join(
            part for part in (qa_root, environment.get("PYTHONPATH", "")) if part
        )
        command = [
            sys.executable,
            "-m",
            "nvert_qa.render",
            "--worker",
            str(source),
            str(result),
            engine,
            str(page),
            str(dpi),
            str(policy.max_pixels),
        ]
        try:
            completed = subprocess.run(  # noqa: S603 - fixed interpreter and module
                command,
                capture_output=True,
                text=True,
                timeout=policy.timeout_seconds,
                check=False,
                env=environment,
            )
        except subprocess.TimeoutExpired as error:
            raise RenderError("TIMEOUT", "render worker timed out") from error
        if completed.returncode:
            raise RenderError("CRASH", completed.stderr[-1000:] or "render worker failed")
        if not result.exists():
            raise RenderError("WORKER_PROTOCOL", "render worker produced no result")
        try:
            with np.load(result, allow_pickle=False) as payload:
                rgba = payload["rgba"]
                metadata = json.loads(str(payload["metadata"]))
            if (
                rgba.ndim != _RGB_DIMENSIONS
                or rgba.shape[2] != _RGBA_CHANNELS
                or rgba.shape[0] * rgba.shape[1] > policy.max_pixels
            ):
                raise ValueError("invalid RGBA shape")
            return RenderedPage(
                rgba,
                EngineIdentity(**metadata["identity"]),
                tuple(TextChar(char["value"], tuple(char["box"])) for char in metadata["text"]),
                tuple((kind, tuple(box)) for kind, box in metadata["vector_bboxes"]),
            )
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise RenderError("WORKER_PROTOCOL", "invalid render worker result") from error


def main() -> None:
    """Run the internal render worker."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true", required=True)
    parser.add_argument("source", type=Path)
    parser.add_argument("result", type=Path)
    parser.add_argument("engine")
    parser.add_argument("page", type=int)
    parser.add_argument("dpi", type=int)
    parser.add_argument("pixels", type=int)
    args = parser.parse_args()
    _worker(args.source, args.result, args.engine, page=args.page, dpi=args.dpi, pixels=args.pixels)


if __name__ == "__main__":
    main()
