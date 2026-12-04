import argparse
import json
import math
import os
import resource
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np
from nvert_native.isolated import NativeWorkerError, _worker_rss_bytes

from nvert_qa.corpus.store import MAX_PDF_BYTES
from nvert_qa.engines import (
    IMAGE_DIMENSIONS,
    EngineIdentity,
    OpenDocument,
    RenderedPage,
    TextChar,
    engine_named,
)

_RGBA_CHANNELS = 4
_POLL_SECONDS = 0.02
_RSS_SAMPLE_SECONDS = 0.2
_PROGRESS = "progress"


@dataclass(frozen=True, slots=True)
class RenderPolicy:
    """Bound render workers and their input; time limits apply to each requested page."""

    timeout_seconds: int = 60
    cpu_seconds: int = 60
    # Pages per worker process: amortizes start-up while bounding held results and temp files.
    batch_pages: int = 8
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


type RenderRequest = tuple[int, int]
type RenderResult = RenderedPage | RenderError


def _save_page(path: Path, rendered: RenderedPage) -> None:
    metadata = {
        "identity": asdict(rendered.identity),
        "text": [asdict(char) for char in rendered.text],
        "vector_bboxes": rendered.vector_bboxes,
        "requested_dpi": rendered.requested_dpi,
        "page_extent_px": rendered.page_extent_px,
    }
    # The parent may kill the worker mid-write; only a complete archive takes the final name.
    partial = path.with_name(f".{path.name}")
    with partial.open("wb") as stream:
        np.savez_compressed(stream, rgba=rendered.rgba, metadata=json.dumps(metadata))
    os.replace(partial, path)


def _render_request(document: OpenDocument, page: int, dpi: int, pixels: int) -> RenderedPage:
    width, height = document.page_size(page)
    effective = fitting_dpi(width, height, dpi, pixels)
    rendered = replace(
        document.render(page, effective),
        page_extent_px=(width * effective / 72, height * effective / 72),
    )
    if effective != dpi:
        rendered = replace(rendered, requested_dpi=dpi)
    rows, columns = rendered.rgba.shape[:2]
    if rows * columns > pixels:
        raise RenderError("PIXEL_LIMIT", "rendered page exceeds pixel limit")
    return rendered


def _worker(source: Path, folder: Path, engine: str, pixels: int) -> None:
    requests = json.loads((folder / "requests.json").read_text())
    document = engine_named(engine).open(source.read_bytes())
    try:
        for index, (page, dpi) in enumerate(requests):
            try:
                _save_page(folder / f"{index}.npz", _render_request(document, page, dpi, pixels))
            except RenderError as error:
                (folder / f"{index}.err").write_text(f"{error.code}\n{error}")
            except Exception as error:  # noqa: BLE001 - an engine failure belongs to one page
                (folder / f"{index}.err").write_text(
                    f"CRASH\nrender worker raised {type(error).__name__}: {error}"
                )
            # The parent measures each page's wall time from the last progress update.
            (folder / f".{_PROGRESS}").write_text(str(index + 1))
            os.replace(folder / f".{_PROGRESS}", folder / _PROGRESS)
    finally:
        document.close()


def _rss_bytes(pid: int) -> int | None:
    try:
        return _worker_rss_bytes(pid)
    except NativeWorkerError:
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


def _progress(folder: Path) -> int:
    try:
        return int((folder / _PROGRESS).read_text())
    except OSError, ValueError:
        return 0


def _check_memory(pid: int, policy: RenderPolicy) -> None:
    rss = _rss_bytes(pid)
    if rss is not None and rss > policy.max_memory_bytes:
        raise RenderError("RESOURCE_LIMIT", "render worker exceeded memory limit")


def _wait(process: subprocess.Popen[bytes], folder: Path, policy: RenderPolicy) -> int:
    """Wait for the worker; raise for the request that stalled or exceeded memory."""
    last_progress = (_progress(folder), time.monotonic())
    next_sample = last_progress[1]
    while True:
        code = _reap(process, policy.max_memory_bytes)
        if code is not None:
            return code
        now = time.monotonic()
        done = _progress(folder)
        if done != last_progress[0]:
            last_progress = (done, now)
        elif now - last_progress[1] > policy.timeout_seconds:
            raise RenderError("TIMEOUT", "render worker timed out")
        if now >= next_sample:
            _check_memory(process.pid, policy)
            next_sample = now + _RSS_SAMPLE_SECONDS
        time.sleep(_POLL_SECONDS)


def _exit_error(code: int, stderr: str) -> RenderError:
    cpu_signal = getattr(signal, "SIGXCPU", None)
    if cpu_signal is not None and code == -cpu_signal:
        return RenderError("TIMEOUT", "render worker exceeded CPU limit")
    # Keep the exit status: a negative code names the signal, such as SIGKILL under memory pressure.
    return RenderError("CRASH", f"render worker exited with {code}: {stderr[-1000:]}")


def _load_result(result: Path, policy: RenderPolicy) -> RenderedPage:
    try:
        # np.load leaks its own handle when the archive is truncated.
        with result.open("rb") as stream, np.load(stream, allow_pickle=False) as payload:
            rgba = payload["rgba"]
            metadata = json.loads(str(payload["metadata"]))
        if (
            rgba.ndim != IMAGE_DIMENSIONS
            or rgba.shape[2] != _RGBA_CHANNELS
            or rgba.shape[0] * rgba.shape[1] > policy.max_pixels
        ):
            raise ValueError("invalid RGBA shape")
        requested = metadata["requested_dpi"]
        extent = metadata["page_extent_px"]
        return RenderedPage(
            rgba,
            EngineIdentity(**metadata["identity"]),
            tuple(TextChar(char["value"], tuple(char["box"])) for char in metadata["text"]),
            tuple((kind, tuple(box)) for kind, box in metadata["vector_bboxes"]),
            None if requested is None else int(requested),
            None if extent is None else (float(extent[0]), float(extent[1])),
        )
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
        raise RenderError("WORKER_PROTOCOL", "invalid render worker result") from error


def _read_result(folder: Path, index: int, policy: RenderPolicy) -> RenderResult | None:
    error = folder / f"{index}.err"
    if error.exists():
        code, _, message = error.read_text(errors="replace").partition("\n")
        return RenderError(code, message)
    result = folder / f"{index}.npz"
    return _load_result(result, policy) if result.exists() else None


def _run_worker(
    source: Path, engine: str, requests: Sequence[RenderRequest], policy: RenderPolicy
) -> list[RenderResult]:
    """Return results through the first missing request or raise for a final worker failure."""
    with tempfile.TemporaryDirectory(prefix="nvert-render-") as directory:
        folder = Path(directory)
        (folder / "requests.json").write_text(json.dumps(list(requests)))
        errors = folder / "stderr.txt"
        environment = os.environ.copy()
        environment.update(TMPDIR=directory, TEMP=directory, TMP=directory)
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
            str(folder),
            engine,
            str(policy.max_pixels),
            str(policy.cpu_seconds * len(requests)),
            str(policy.max_memory_bytes),
        ]
        failure: RenderError | None = None
        code = None
        # A file avoids a blocked worker on a full stderr pipe while the parent polls wait4.
        with errors.open("wb") as stderr:
            process = subprocess.Popen(  # noqa: S603 - fixed interpreter and module
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                env=environment,
                start_new_session=True,
            )
            try:
                code = _wait(process, folder, policy)
            except RenderError as error:
                failure = error
            finally:
                if code != 0:
                    # Helpers can outlive the worker, even after wait4 has reaped it.
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    if process.returncode is None:
                        process.wait()
        if code:
            failure = _exit_error(code, errors.read_text(errors="replace"))
        results: list[RenderResult] = []
        for index in range(len(requests)):
            result = _read_result(folder, index, policy)
            if result is None:
                results.append(
                    failure or RenderError("WORKER_PROTOCOL", "render worker produced no result")
                )
                return results
            results.append(result)
        if failure is not None:
            raise failure
        return results


def render_batch(
    source: Path,
    engine: str,
    requests: Sequence[RenderRequest],
    *,
    policy: RenderPolicy | None = None,
) -> list[RenderResult]:
    """Render `(page, dpi)` requests in bounded workers, raising if final worker checks fail."""
    policy = policy or RenderPolicy()
    if source.stat().st_size > policy.max_input_bytes:
        raise RenderError("RESOURCE_LIMIT", "PDF exceeds QA input limit")
    if any(page < 0 or dpi <= 0 for page, dpi in requests):
        raise ValueError("page or DPI is invalid")
    results: list[RenderResult] = []
    while len(results) < len(requests):
        # A worker that fails on one request is replaced, starting after that request.
        results.extend(_run_worker(source, engine, requests[len(results) :], policy))
    return results


def render_isolated(
    pdf_bytes: bytes,
    engine: str,
    page: int,
    dpi: int,
    *,
    policy: RenderPolicy | None = None,
) -> RenderedPage:
    """Render one page in a disposable worker bounded by input, pixels, CPU, memory, and time."""
    policy = policy or RenderPolicy()
    if len(pdf_bytes) > policy.max_input_bytes:
        raise RenderError("RESOURCE_LIMIT", "PDF exceeds QA input limit")
    with tempfile.TemporaryDirectory(prefix="nvert-source-") as directory:
        source = Path(directory) / "source.pdf"
        source.write_bytes(pdf_bytes)
        (result,) = render_batch(source, engine, [(page, dpi)], policy=policy)
    if isinstance(result, RenderError):
        raise result
    return result


def main() -> None:
    """Run the internal render worker."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true", required=True)
    parser.add_argument("source", type=Path)
    parser.add_argument("folder", type=Path)
    parser.add_argument("engine")
    parser.add_argument("pixels", type=int)
    parser.add_argument("cpu_seconds", type=int)
    parser.add_argument("memory_bytes", type=int)
    args = parser.parse_args()
    _limit_worker(args.cpu_seconds, args.memory_bytes)
    _worker(args.source, args.folder, args.engine, args.pixels)


if __name__ == "__main__":
    main()
