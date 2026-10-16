import argparse
import json
import math
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np

from nvert_qa.corpus.store import MAX_PDF_BYTES
from nvert_qa.engines import (
    IMAGE_DIMENSIONS,
    EngineIdentity,
    RenderedPage,
    TextChar,
    engine_named,
)

_RGBA_CHANNELS = 4
_WORKER_ERROR_EXIT = 3
_ERROR_PREFIX = "RENDER_ERROR:"
_POLL_SECONDS = 0.02
_RSS_SAMPLE_SECONDS = 0.2


@dataclass(frozen=True, slots=True)
class RenderPolicy:
    """Bound one render worker and its input."""

    timeout_seconds: int = 60
    cpu_seconds: int = 60
    max_memory_bytes: int = 4 * 1024**3
    max_pixels: int = 50_000_000
    max_input_bytes: int = MAX_PDF_BYTES


class RenderError(Exception):
    """Report one bounded renderer failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def fitting_dpi(width: float, height: float, dpi: int, max_pixels: int) -> int:
    """Return the largest DPI not above the request whose padded raster fits the limit."""
    if width <= 0 or height <= 0:
        raise RenderError("PAGE_SIZE", "page has no positive size")

    def pixels(value: int) -> int:
        # One extra row and column covers engine rounding of fractional page edges.
        return (math.ceil(width * value / 72) + 1) * (math.ceil(height * value / 72) + 1)

    current = min(dpi, max(1, math.floor(72 * math.sqrt(max_pixels / (width * height)))))
    while current > 0 and pixels(current) > max_pixels:
        current -= 1
    if current <= 0:
        raise RenderError("PIXEL_LIMIT", "page exceeds pixel limit at 1 DPI")
    return current


def _limit_worker(cpu_seconds: int, memory_bytes: int) -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
    if sys.platform.startswith("linux"):
        # RLIMIT_DATA covers heap and private mappings on Linux; macOS does not enforce it, so the
        # parent also checks the worker's peak RSS.
        resource.setrlimit(resource.RLIMIT_DATA, (memory_bytes, memory_bytes))


def _worker(  # noqa: PLR0913 - one worker argument per protocol field
    source: Path, result: Path, engine: str, *, page: int, dpi: int, pixels: int
) -> None:
    data = source.read_bytes()
    adapter = engine_named(engine)
    width, height = adapter.page_size(data, page)
    effective = fitting_dpi(width, height, dpi, pixels)
    rendered = adapter.render(data, page, effective)
    if effective != dpi:
        rendered = replace(rendered, requested_dpi=dpi)
    rows, columns = rendered.rgba.shape[:2]
    if rows * columns > pixels:
        raise RenderError("PIXEL_LIMIT", "rendered page exceeds pixel limit")
    metadata = {
        "identity": asdict(rendered.identity),
        "text": [asdict(char) for char in rendered.text],
        "vector_bboxes": rendered.vector_bboxes,
        "requested_dpi": rendered.requested_dpi,
    }
    np.savez_compressed(result, rgba=rendered.rgba, metadata=json.dumps(metadata))


def _rss_bytes(pid: int) -> int | None:
    executable = shutil.which("ps")
    if executable is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603 - resolved executable and fixed arguments
            [executable, "-o", "rss=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=1,
            check=True,
        )
        return int(completed.stdout.strip()) * 1024
    except OSError, ValueError, subprocess.SubprocessError:
        return None


def _reap(process: subprocess.Popen[bytes], memory_bytes: int) -> int | None:
    pid, status, usage = os.wait4(process.pid, os.WNOHANG)
    if pid == 0:
        return None
    code = os.waitstatus_to_exitcode(status)
    process.returncode = code
    # Linux reports KiB; macOS reports bytes.
    peak = usage.ru_maxrss * (1024 if sys.platform.startswith("linux") else 1)
    if peak > memory_bytes:
        raise RenderError("RESOURCE_LIMIT", "render worker exceeded memory limit")
    return code


def _wait(process: subprocess.Popen[bytes], policy: RenderPolicy) -> int:
    start = time.monotonic()
    next_sample = start
    try:
        while True:
            code = _reap(process, policy.max_memory_bytes)
            if code is not None:
                return code
            now = time.monotonic()
            if now - start > policy.timeout_seconds:
                raise RenderError("TIMEOUT", "render worker timed out")
            if now >= next_sample:
                rss = _rss_bytes(process.pid)
                if rss is not None and rss > policy.max_memory_bytes:
                    raise RenderError("RESOURCE_LIMIT", "render worker exceeded memory limit")
                next_sample = now + _RSS_SAMPLE_SECONDS
            time.sleep(_POLL_SECONDS)
    except RenderError:
        if process.returncode is None:
            process.kill()
            process.wait()
        raise


def _exit_error(code: int, stderr: str) -> RenderError:
    cpu_signal = getattr(signal, "SIGXCPU", None)
    if cpu_signal is not None and code == -cpu_signal:
        return RenderError("TIMEOUT", "render worker exceeded CPU limit")
    if code == _WORKER_ERROR_EXIT:
        for line in reversed(stderr.splitlines()):
            if line.startswith(_ERROR_PREFIX):
                return RenderError(line.removeprefix(_ERROR_PREFIX), "render worker refused page")
    # Keep the exit status: a negative code names the signal, such as SIGKILL under memory pressure.
    return RenderError("CRASH", f"render worker exited with {code}: {stderr[-1000:]}")


def _load_result(result: Path, policy: RenderPolicy) -> RenderedPage:
    try:
        with np.load(result, allow_pickle=False) as payload:
            rgba = payload["rgba"]
            metadata = json.loads(str(payload["metadata"]))
        if (
            rgba.ndim != IMAGE_DIMENSIONS
            or rgba.shape[2] != _RGBA_CHANNELS
            or rgba.shape[0] * rgba.shape[1] > policy.max_pixels
        ):
            raise ValueError("invalid RGBA shape")
        requested = metadata["requested_dpi"]
        return RenderedPage(
            rgba,
            EngineIdentity(**metadata["identity"]),
            tuple(TextChar(char["value"], tuple(char["box"])) for char in metadata["text"]),
            tuple((kind, tuple(box)) for kind, box in metadata["vector_bboxes"]),
            None if requested is None else int(requested),
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RenderError("WORKER_PROTOCOL", "invalid render worker result") from error


def render_isolated(
    pdf_bytes: bytes,
    engine: str,
    page: int,
    dpi: int,
    *,
    policy: RenderPolicy | None = None,
) -> RenderedPage:
    """Render in a disposable worker bounded by input, pixels, CPU, memory, and time."""
    policy = policy or RenderPolicy()
    if len(pdf_bytes) > policy.max_input_bytes:
        raise RenderError("RESOURCE_LIMIT", "PDF exceeds QA input limit")
    if page < 0 or dpi <= 0:
        raise ValueError("page or DPI is invalid")
    with tempfile.TemporaryDirectory(prefix="nvert-render-") as directory:
        folder = Path(directory)
        source = folder / "source.pdf"
        result = folder / "result.npz"
        errors = folder / "stderr.txt"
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
            str(policy.cpu_seconds),
            str(policy.max_memory_bytes),
        ]
        # A file avoids a blocked worker on a full stderr pipe while the parent polls wait4.
        with errors.open("wb") as stderr:
            process = subprocess.Popen(  # noqa: S603 - fixed interpreter and module
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                env=environment,
            )
            code = _wait(process, policy)
        if code:
            raise _exit_error(code, errors.read_text(errors="replace"))
        if not result.exists():
            raise RenderError("WORKER_PROTOCOL", "render worker produced no result")
        return _load_result(result, policy)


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
    parser.add_argument("cpu_seconds", type=int)
    parser.add_argument("memory_bytes", type=int)
    args = parser.parse_args()
    _limit_worker(args.cpu_seconds, args.memory_bytes)
    try:
        _worker(
            args.source, args.result, args.engine, page=args.page, dpi=args.dpi, pixels=args.pixels
        )
    except RenderError as error:
        print(f"{_ERROR_PREFIX}{error.code}", file=sys.stderr)  # noqa: T201 - worker protocol
        raise SystemExit(_WORKER_ERROR_EXIT) from error


if __name__ == "__main__":
    main()
