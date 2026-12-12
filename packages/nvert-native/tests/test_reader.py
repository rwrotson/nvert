import base64
import hashlib
import json
import os
import signal
import subprocess
import sys
import zlib
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import call, patch

import pytest
from nvert_native import (
    ScanPolicy,
    _core,
    _worker,
    inspect_file,
    isolated,
    scan_object_stream,
    scan_page,
    scan_page_contents,
    scan_stream,
)
from nvert_native.isolated import (
    NativeWorkerError,
    WorkerPolicy,
    open_isolated_document,
    scan_bytes_isolated,
    scan_page_isolated,
)
from pypdf import PdfReader
from pypdf.generic import IndirectObject, StreamObject

from nvert.services.pdf import (
    inspect_bytes,
    validate_decoded_page_spans,
    validate_page_spans,
)


def _make_pdf(
    path: Path,
    content: bytes = b"",
    *,
    compress: bool = False,
    streams: tuple[bytes, ...] | None = None,
    layout: Literal["single", "repeated", "two_pages"] = "single",
) -> None:
    parts = [b"%PDF-1.4\n"]
    offsets = [0]
    contents = (content,) if streams is None else streams
    if layout == "repeated":
        content_ref = b"[4 0 R 4 0 R]"
    elif streams is None:
        content_ref = b"4 0 R"
    else:
        content_ref = (
            b"["
            + b" ".join(f"{index} 0 R".encode() for index in range(4, 4 + len(contents)))
            + b"]"
        )
    second_page = layout == "two_pages"
    second_page_number = 4 + len(contents)
    page_kids = b"[3 0 R]" if not second_page else f"[3 0 R {second_page_number} 0 R]".encode()
    page_count = 1 if not second_page else 2
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids " + page_kids + f" /Count {page_count} >>".encode(),
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] /Contents " + content_ref + b" >>",
    ]
    for item in contents:
        stream = zlib.compress(item) if compress else item
        filter_entry = b" /Filter /FlateDecode" if compress else b""
        objects.append(
            f"<< /Length {len(stream)}".encode()
            + filter_entry
            + b" >>\nstream\n"
            + stream
            + b"\nendstream"
        )
    if second_page:
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] /Contents 4 0 R >>")
    for number, body in enumerate(objects, start=1):
        offsets.append(sum(map(len, parts)))
        parts.append(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = sum(map(len, parts))
    parts.append(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    parts.extend(f"{offset:010} 00000 n \n".encode() for offset in offsets[1:])
    parts.append(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    path.write_bytes(b"".join(parts))


def test_native_reader_reports_structure_and_versions(tmp_path: Path) -> None:
    source = tmp_path / "one-page.pdf"
    _make_pdf(source)

    summary = inspect_file(str(source))

    assert summary.pdf_version == "1.4"
    assert summary.page_count == 1
    assert summary.approximate_object_count == 4
    assert not summary.encrypted
    assert summary.qpdf_version == "12.4.3"
    assert summary.lcms_version == 2200
    with pytest.raises(AttributeError):
        summary.page_count = 2


def test_native_reader_rejects_invalid_input(tmp_path: Path) -> None:
    source = tmp_path / "invalid.pdf"
    source.write_bytes(b"not a PDF")

    with pytest.raises(RuntimeError):
        inspect_file(str(source))


def test_typed_scan_policy_bounds_page_and_object_scans(tmp_path: Path) -> None:
    source = tmp_path / "bounded.pdf"
    content = b"0 0 m 10 10 l S\n"
    _make_pdf(source, content)
    defaults = ScanPolicy()

    assert defaults.max_decoded_bytes == 4 * 1024 * 1024
    assert defaults.max_tokens == 250_000
    assert defaults.max_streams == 64
    assert b"".join(span.raw for span in scan_page(str(source), 0)) == content
    assert b"".join(span.raw for span in scan_object_stream(str(source), 4, 0)) == content
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: decoded stream bytes"):
        scan_page(str(source), 0, ScanPolicy(max_decoded_bytes=1))
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: content tokens"):
        scan_object_stream(str(source), 4, 0, ScanPolicy(max_tokens=1))
    with pytest.raises(ValueError, match="positive"):
        ScanPolicy(max_streams=0)


def test_isolated_scan_matches_direct_native_spans(tmp_path: Path) -> None:
    source = tmp_path / "isolated.pdf"
    _make_pdf(source, streams=(b"1 0 0 rg\n", b"0 0 10 10 re f\n"))

    direct = scan_page(str(source), 0)
    isolated_spans = scan_page_isolated(source, 0)
    snapshot = source.read_bytes()
    source.unlink()
    byte_spans = scan_bytes_isolated(snapshot, 0)

    assert [
        (span.object_number, span.generation, span.offset, span.length, span.kind, span.raw)
        for span in isolated_spans
    ] == [
        (span.object_number, span.generation, span.offset, span.length, span.kind, span.raw)
        for span in direct
    ]
    assert byte_spans == isolated_spans


def test_isolated_scan_accepts_repeated_content_stream_reference(tmp_path: Path) -> None:
    source = tmp_path / "repeated.pdf"
    content = b"1 0 0 rg\n"
    _make_pdf(source, content, layout="repeated")

    spans = scan_page_isolated(source, 0)

    assert b"".join(span.raw for span in spans) == content * 2
    assert sum(span.offset == 0 for span in spans) == 2


@pytest.mark.parametrize(
    ("layout", "streams"),
    [
        ("single", (b"1 0 0 rg\n",)),
        ("repeated", (b"1 0 0 rg\n",)),
        ("single", (b"1 0 0 rg\n", b"", b"0 0 10 10 re f\n")),
    ],
)
def test_isolated_spans_agree_with_independent_contents_inventory(
    tmp_path: Path,
    layout: Literal["single", "repeated", "two_pages"],
    streams: tuple[bytes, ...],
) -> None:
    source = tmp_path / "contents.pdf"
    _make_pdf(source, streams=streams, layout=layout)
    snapshot = source.read_bytes()
    inventory = inspect_bytes(snapshot)
    independent = PdfReader(BytesIO(snapshot), strict=True)
    decoded = []
    for ref in inventory.page_contents[0].streams:
        stream = IndirectObject(ref.number, ref.generation, independent).get_object()
        assert isinstance(stream, StreamObject)
        decoded.append(stream.get_data())

    with open_isolated_document(snapshot) as document:
        spans = document.scan_page(0)
        validate_page_spans(inventory, 0, document.input_sha256, spans)
        validate_decoded_page_spans(inventory, 0, document.input_sha256, spans, decoded)


def test_isolated_document_reuses_snapshot_and_clears_prior_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "reused.pdf"
    _make_pdf(source, b"1 0 0 rg\n")
    with open_isolated_document(source.read_bytes()) as document:
        first = document.scan_page(0)
        assert b"".join(span.raw for span in first) == b"1 0 0 rg\n"
        assert document.snapshot.exists()
        assert document.result.exists()
        monkeypatch.setattr(isolated, "_command", lambda *_: [sys.executable, "-c", "pass"])
        with pytest.raises(NativeWorkerError) as error:
            document.scan_page(0)
    assert error.value.code == "WORKER_PROTOCOL"
    assert not document.snapshot.exists()


def test_isolated_inspection_matches_direct_native_summary(tmp_path: Path) -> None:
    source = tmp_path / "summary.pdf"
    _make_pdf(source, b"1 0 0 rg\n")
    direct = inspect_file(str(source))

    with open_isolated_document(source.read_bytes()) as document:
        summary = document.inspect()
        spans = document.scan_page(0)

    assert (
        summary.pdf_version,
        summary.page_count,
        summary.approximate_object_count,
        summary.encrypted,
        summary.qpdf_version,
        summary.lcms_version,
    ) == (
        direct.pdf_version,
        direct.page_count,
        direct.approximate_object_count,
        direct.encrypted,
        direct.qpdf_version,
        direct.lcms_version,
    )
    assert b"".join(span.raw for span in spans) == b"1 0 0 rg\n"


def test_isolated_inspection_rejects_invalid_pdf() -> None:
    with (
        open_isolated_document(b"not a PDF") as document,
        pytest.raises(NativeWorkerError) as error,
    ):
        document.inspect()

    assert error.value.code == "MALFORMED_INPUT"


def test_isolated_document_detects_snapshot_change_between_pages(tmp_path: Path) -> None:
    source = tmp_path / "changing-snapshot.pdf"
    _make_pdf(source, b"1 0 0 rg\n")

    with open_isolated_document(source.read_bytes()) as document:
        assert document.scan_page(0)
        document.snapshot.write_bytes(b"changed")
        with pytest.raises(NativeWorkerError) as error:
            document.scan_page(0)

    assert error.value.code == "SOURCE_CHANGED"


def test_isolated_scan_does_not_treat_negative_page_as_inspection(tmp_path: Path) -> None:
    source = tmp_path / "negative-page.pdf"
    _make_pdf(source)

    with (
        open_isolated_document(source.read_bytes()) as document,
        pytest.raises(ValueError, match="nonnegative"),
    ):
        document.scan_page(-1)


def test_isolated_path_scan_uses_snapshot_after_source_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "changing.pdf"
    _make_pdf(source, b"1 0 0 rg\n")
    original_command = isolated._command

    def change_source(
        snapshot: Path, page_index: int, policy: WorkerPolicy, result: Path, digest: str
    ) -> list[str]:
        assert snapshot != source
        assert snapshot.read_bytes() == original
        _make_pdf(source, b"0 1 0 rg\n")
        return original_command(snapshot, page_index, policy, result, digest)

    original = source.read_bytes()
    monkeypatch.setattr(isolated, "_command", change_source)

    spans = scan_page_isolated(source, 0)

    assert b"".join(span.raw for span in spans) == b"1 0 0 rg\n"
    assert source.read_bytes() != original


def test_isolated_scan_bounds_input_snapshot(tmp_path: Path) -> None:
    source = tmp_path / "large.pdf"
    _make_pdf(source, b"1 0 0 rg\n")
    data = source.read_bytes()
    exact_limit = WorkerPolicy(max_input_bytes=len(data))
    low_limit = WorkerPolicy(max_input_bytes=len(data) - 1)

    spans = scan_page_isolated(source, 0, exact_limit)
    assert b"".join(span.raw for span in spans) == b"1 0 0 rg\n"

    with pytest.raises(NativeWorkerError) as byte_error:
        scan_bytes_isolated(data, 0, low_limit)
    with pytest.raises(NativeWorkerError) as path_error:
        scan_page_isolated(source, 0, low_limit)

    assert byte_error.value.code == "RESOURCE_LIMIT"
    assert path_error.value.code == "RESOURCE_LIMIT"


def test_isolated_path_scan_rejects_growth_after_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "growing.pdf"
    _make_pdf(source)
    limits = WorkerPolicy(max_input_bytes=source.stat().st_size)
    original_fstat = os.fstat

    def grow_source(descriptor: int) -> os.stat_result:
        before = original_fstat(descriptor)
        with source.open("ab") as stream:
            stream.write(b"\n")
        return before

    monkeypatch.setattr(os, "fstat", grow_source)

    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(source, 0, limits)

    assert error.value.code == "RESOURCE_LIMIT"


def test_isolated_path_scan_accepts_symlink_to_regular_file(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    _make_pdf(source, b"1 0 0 rg\n")
    alias = tmp_path / "alias.pdf"
    alias.symlink_to(source)

    spans = scan_page_isolated(alias, 0)

    assert b"".join(span.raw for span in spans) == b"1 0 0 rg\n"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named FIFOs require POSIX")
def test_isolated_path_scan_rejects_fifo_without_writer(tmp_path: Path) -> None:
    fifo = tmp_path / "input.pdf"
    os.mkfifo(fifo)
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from nvert_native.isolated import NativeWorkerError, scan_page_isolated\n"
        "try:\n"
        "    scan_page_isolated(Path(sys.argv[1]), 0)\n"
        "except NativeWorkerError as error:\n"
        "    assert error.code == 'INPUT_IO', error.code\n"
        "else:\n"
        "    raise AssertionError('FIFO was accepted')\n"
    )

    subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, "-c", script, str(fifo)], check=True, timeout=5
    )


def test_isolated_path_scan_reports_input_error(tmp_path: Path) -> None:
    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(tmp_path / "missing.pdf", 0)

    assert error.value.code == "INPUT_IO"


def test_isolated_scan_rejects_modified_worker_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "snapshot.pdf"
    _make_pdf(source, b"1 0 0 rg\n")
    original_command = isolated._command

    def modify_snapshot(
        snapshot: Path, page_index: int, policy: WorkerPolicy, result: Path, digest: str
    ) -> list[str]:
        snapshot.write_bytes(b"changed")
        return original_command(snapshot, page_index, policy, result, digest)

    monkeypatch.setattr(isolated, "_command", modify_snapshot)

    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(source, 0)

    assert error.value.code == "SOURCE_CHANGED"


def test_isolated_scan_reports_native_and_result_limits(tmp_path: Path) -> None:
    source = tmp_path / "worker-limits.pdf"
    _make_pdf(source, b"0 0 m 10 10 l S\n")

    with pytest.raises(NativeWorkerError) as native_error:
        scan_page_isolated(source, 0, WorkerPolicy(scan=ScanPolicy(max_decoded_bytes=1)))
    assert native_error.value.code == "RESOURCE_LIMIT"

    with pytest.raises(NativeWorkerError) as result_error:
        scan_page_isolated(source, 0, WorkerPolicy(max_result_bytes=256))
    assert result_error.value.code == "RESULT_LIMIT"


def test_isolated_scan_contains_worker_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "worker-crash.pdf"
    _make_pdf(source)
    crash = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"
    if sys.platform == "win32":
        crash = "import ctypes; ctypes.windll.kernel32.ExitProcess(0xC0000005)"
    monkeypatch.setattr(
        isolated,
        "_command",
        lambda *_: [sys.executable, "-c", crash],
    )

    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(source, 0)

    assert error.value.code == "NATIVE_CRASH"


@pytest.mark.skipif(not hasattr(signal, "SIGXCPU"), reason="CPU signal is unavailable")
def test_isolated_scan_reports_cpu_limit_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "worker-cpu.pdf"
    _make_pdf(source)
    monkeypatch.setattr(
        isolated,
        "_command",
        lambda *_: [
            sys.executable,
            "-c",
            "import os, signal; os.kill(os.getpid(), signal.SIGXCPU)",
        ],
    )

    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(source, 0)

    assert error.value.code == "WORKER_CPU_LIMIT"


@pytest.mark.skipif(not hasattr(signal, "SIGXCPU"), reason="CPU signal is unavailable")
def test_isolated_scan_enforces_kernel_cpu_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "worker-cpu-loop.pdf"
    _make_pdf(source)
    monkeypatch.setattr(
        isolated,
        "_command",
        lambda *_: [
            sys.executable,
            "-c",
            "from nvert_native._worker import _apply_cpu_limit; "
            "_apply_cpu_limit(1); exec('while True: pass')",
        ],
    )

    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(source, 0, WorkerPolicy(timeout_seconds=10))

    assert error.value.code == "WORKER_CPU_LIMIT"


def test_isolated_scan_kills_timed_out_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "worker-timeout.pdf"
    _make_pdf(source)
    monkeypatch.setattr(
        isolated,
        "_command",
        lambda *_: [sys.executable, "-c", "import time; time.sleep(5)"],
    )

    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(source, 0, WorkerPolicy(timeout_seconds=0.05))

    assert error.value.code == "WORKER_TIMEOUT"


def test_isolated_scan_stops_worker_above_rss_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "worker-rss.pdf"
    _make_pdf(source)
    monkeypatch.setattr(
        isolated,
        "_command",
        lambda *_: [
            sys.executable,
            "-c",
            "import time; payload = bytearray(128 * 1024 * 1024); time.sleep(5)",
        ],
    )

    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(
            source, 0, WorkerPolicy(timeout_seconds=3, max_rss_bytes=64 * 1024 * 1024)
        )

    assert error.value.code == "WORKER_RSS_LIMIT"


def test_isolated_scan_rejects_completed_worker_peak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not hasattr(os, "wait4") or sys.platform not in ("darwin", "linux"):
        pytest.skip("per-child peak RSS is unavailable")
    source = tmp_path / "worker-peak.pdf"
    _make_pdf(source)
    monkeypatch.setattr(
        isolated,
        "_command",
        lambda *_: [sys.executable, "-c", "payload = bytearray(128 * 1024 * 1024)"],
    )
    monkeypatch.setattr(isolated, "_worker_rss_bytes", lambda _pid: 0)

    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(source, 0, WorkerPolicy(max_rss_bytes=64 * 1024 * 1024))

    assert error.value.code == "WORKER_RSS_LIMIT"


def test_isolated_scan_rejects_unavailable_rss_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "worker-rss-unavailable.pdf"
    _make_pdf(source)
    monkeypatch.setattr(
        isolated,
        "_command",
        lambda *_: [sys.executable, "-c", "import time; time.sleep(5)"],
    )

    def unavailable(_pid: int) -> int:
        raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "cannot measure worker RSS")

    monkeypatch.setattr(isolated, "_worker_rss_bytes", unavailable)

    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(
            source, 0, WorkerPolicy(timeout_seconds=3, max_rss_bytes=64 * 1024 * 1024)
        )

    assert error.value.code == "WORKER_LIMIT_UNAVAILABLE"


def test_isolated_scan_retries_transient_rss_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not hasattr(os, "wait4") or sys.platform not in ("darwin", "linux"):
        pytest.skip("per-child peak RSS is unavailable")
    real_probe = isolated._worker_rss_bytes
    calls = 0

    def probe(pid: int) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise NativeWorkerError("WORKER_LIMIT_UNAVAILABLE", "transient probe failure")
        return real_probe(pid)

    monkeypatch.setattr(isolated, "_worker_rss_bytes", probe)
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"]) as process:
        # A reaped child can report the memory footprint inherited from pytest.
        assert isolated._wait_worker_with_peak(process, 512 * 1024 * 1024, 3) == 0
    assert calls >= 2


def test_rss_monitor_rejects_missing_process() -> None:
    with pytest.raises(NativeWorkerError) as error:
        isolated._worker_rss_bytes(2**31 - 1)

    assert error.value.code == "WORKER_LIMIT_UNAVAILABLE"


def test_rss_monitor_reads_current_process() -> None:
    assert isolated._worker_rss_bytes(os.getpid()) > 0


def test_windows_rss_monitor_uses_working_set_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(isolated, "_windows_rss_bytes", lambda _pid: 12345)

    assert isolated._worker_rss_bytes(42) == 12345


def test_isolated_scan_rejects_missing_worker_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "worker-protocol.pdf"
    _make_pdf(source)
    monkeypatch.setattr(
        isolated,
        "_command",
        lambda *_: [sys.executable, "-c", "pass"],
    )

    with pytest.raises(NativeWorkerError) as error:
        scan_page_isolated(source, 0)

    assert error.value.code == "WORKER_PROTOCOL"


def test_worker_policy_rejects_unbounded_time_or_result() -> None:
    with pytest.raises(ValueError, match="finite and positive"):
        WorkerPolicy(timeout_seconds=float("inf"))
    with pytest.raises(ValueError, match="at least 256"):
        WorkerPolicy(max_result_bytes=1)
    with pytest.raises(ValueError, match="input limit must be positive"):
        WorkerPolicy(max_input_bytes=0)
    with pytest.raises(ValueError, match="CPU limit must be a positive integer"):
        WorkerPolicy(max_cpu_seconds=0)
    with pytest.raises(ValueError, match="CPU limit must be a positive integer"):
        WorkerPolicy(max_cpu_seconds=True)
    with pytest.raises(ValueError, match="memory limit must be a positive integer"):
        WorkerPolicy(max_memory_bytes=0)
    with pytest.raises(ValueError, match="memory limit must be a positive integer"):
        WorkerPolicy(max_memory_bytes=True)
    with pytest.raises(ValueError, match="RSS limit must be a positive integer"):
        WorkerPolicy(max_rss_bytes=0)
    with pytest.raises(ValueError, match="RSS limit must be a positive integer"):
        WorkerPolicy(max_rss_bytes=True)


def test_worker_sets_cpu_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = pytest.importorskip("resource")
    calls: list[tuple[int, tuple[int, int]]] = []
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limits: calls.append((kind, limits)))

    _worker._apply_cpu_limit(7)

    assert calls == [(resource.RLIMIT_CPU, (7, 8))]


def test_windows_worker_uses_parent_wall_clock_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    _worker._apply_cpu_limit(7)


def test_worker_rejects_unavailable_cpu_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = pytest.importorskip("resource")

    def reject_limit(_kind: int, _limits: tuple[int, int]) -> None:
        raise ValueError("limit unavailable")

    monkeypatch.setattr(resource, "setrlimit", reject_limit)

    with pytest.raises(RuntimeError, match="WORKER_LIMIT_UNAVAILABLE"):
        _worker._apply_cpu_limit(7)


def test_worker_sets_address_space_limit_with_headroom(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = pytest.importorskip("resource")
    calls: list[tuple[int, tuple[int, int]]] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limits: calls.append((kind, limits)))

    _worker._apply_memory_limit(512 * 1024 * 1024)

    total = 512 * 1024 * 1024 + _worker._ADDRESS_SPACE_HEADROOM
    assert calls == [(resource.RLIMIT_AS, (total, total))]


def test_worker_rejects_unavailable_memory_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = pytest.importorskip("resource")

    def reject_limit(_kind: int, _limits: tuple[int, int]) -> None:
        raise ValueError("limit unavailable")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(resource, "setrlimit", reject_limit)

    with pytest.raises(RuntimeError, match="WORKER_LIMIT_UNAVAILABLE: cannot enforce memory"):
        _worker._apply_memory_limit(512 * 1024 * 1024)


@pytest.mark.parametrize("available", [True, False])
def test_macos_worker_uses_the_accounted_allocator(
    monkeypatch: pytest.MonkeyPatch, available: bool
) -> None:
    calls: list[int] = []

    def set_budget(budget: int) -> bool:
        calls.append(budget)
        return available

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(_core, "set_allocation_budget", set_budget)

    if available:
        _worker._apply_memory_limit(1024)
    else:
        with pytest.raises(RuntimeError, match="WORKER_LIMIT_UNAVAILABLE"):
            _worker._apply_memory_limit(1024)
    assert calls == [1024]


def test_windows_worker_uses_a_job_object(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_worker, "_apply_job_memory_limit", calls.append)

    _worker._apply_memory_limit(2048)

    assert calls == [2048]


@pytest.mark.skipif(sys.platform == "win32", reason="job objects are exercised on Windows")
def test_job_objects_are_unavailable_elsewhere() -> None:
    with pytest.raises(OSError, match="only on Windows"):
        _worker._apply_job_memory_limit(2048)


@pytest.mark.skipif(
    sys.platform not in ("darwin", "win32"), reason="requires a direct worker memory budget"
)
def test_budget_stops_a_worker_allocation_beyond_it(tmp_path: Path) -> None:
    source = tmp_path / "worker-input.pdf"
    result = tmp_path / "worker-result.json"
    source.write_bytes(b"test input")
    script = (
        "import sys\n"
        "from nvert_native import _worker\n"
        "_worker.run_bounded(sys.argv[1], sys.argv[2], (30, 64 * 1024 * 1024, 4096), sys.argv[3],"
        " lambda digest: {'status': 'ok', 'size': len(bytearray(512 * 1024 * 1024))})\n"
    )
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, "-c", script, str(source), digest, str(result)], check=True, timeout=60
    )

    assert json.loads(result.read_text()) == {
        "status": "rejected",
        "message": "WORKER_MEMORY_LIMIT: worker ran out of memory",
    }


def test_worker_reports_memory_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "worker-input.pdf"
    result = tmp_path / "worker-result.json"
    source.write_bytes(b"test input")
    monkeypatch.setattr(_worker, "_apply_cpu_limit", lambda _seconds: None)

    def fail_scan(_path: str, _page: int, _policy: ScanPolicy) -> None:
        raise MemoryError

    monkeypatch.setattr(_worker, "scan_page", fail_scan)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "worker",
            str(source),
            "0",
            "4096",
            "100",
            "4",
            "30",
            "0",
            "4096",
            hashlib.sha256(source.read_bytes()).hexdigest(),
            str(result),
        ],
    )

    _worker.main()

    assert json.loads(result.read_text()) == {
        "status": "rejected",
        "message": "WORKER_MEMORY_LIMIT: worker ran out of memory",
    }


def test_worker_command_forwards_memory_limit(tmp_path: Path) -> None:
    policy = WorkerPolicy(max_memory_bytes=512 * 1024 * 1024)

    command = isolated._command(tmp_path / "input.pdf", 0, policy, tmp_path / "out.json", "abc")

    assert command[9] == str(policy.max_memory_bytes)
    assert WorkerPolicy().memory_budget == WorkerPolicy().max_rss_bytes
    assert WorkerPolicy(max_rss_bytes=None).memory_budget == 0


def test_worker_applies_requested_memory_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "worker-input.pdf"
    result = tmp_path / "worker-result.json"
    source.write_bytes(b"test input")
    calls: list[int] = []
    monkeypatch.setattr(_worker, "_apply_cpu_limit", lambda _seconds: None)
    monkeypatch.setattr(_worker, "_apply_memory_limit", calls.append)
    monkeypatch.setattr(
        _worker,
        "_scan_response",
        lambda _path, _page, _policy, _digest: {"status": "ok", "spans": []},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "worker",
            str(source),
            "0",
            "4096",
            "100",
            "4",
            "30",
            "536870912",
            "4096",
            hashlib.sha256(source.read_bytes()).hexdigest(),
            str(result),
        ],
    )

    _worker.main()

    assert calls == [512 * 1024 * 1024]
    assert json.loads(result.read_text())["status"] == "ok"


def test_isolated_scan_rejects_corrupt_span_payload(tmp_path: Path) -> None:
    result = tmp_path / "corrupt-result.json"
    result.write_text(
        json.dumps(
            {
                "status": "ok",
                "input_sha256": hashlib.sha256(b"").hexdigest(),
                "spans": [
                    {
                        "object_number": 4,
                        "generation": 0,
                        "offset": 0,
                        "length": 2,
                        "kind": "integer",
                        "raw": base64.b64encode(b"1").decode("ascii"),
                    }
                ],
            }
        )
    )

    with pytest.raises(NativeWorkerError) as error:
        isolated._read_result(result, WorkerPolicy(), hashlib.sha256(b"").hexdigest())

    assert error.value.code == "WORKER_PROTOCOL"


@pytest.mark.parametrize(
    ("first_length", "second", "max_streams", "message"),
    [
        (1, (5, 1), 2, "gap or overlap"),
        (1, (4, 3), 2, "gap or overlap"),
        (2, (4, 1), 2, "gap or overlap"),
        (1, (5, 0), 1, "stream limit"),
        (1, (4, 0), 1, "stream limit"),
    ],
)
def test_isolated_scan_rejects_invalid_span_sequence(
    tmp_path: Path,
    first_length: int,
    second: tuple[int, int],
    max_streams: int,
    message: str,
) -> None:
    result = tmp_path / "invalid-sequence.json"
    result.write_text(
        json.dumps(
            {
                "status": "ok",
                "input_sha256": hashlib.sha256(b"").hexdigest(),
                "spans": [
                    {
                        "object_number": number,
                        "generation": 0,
                        "offset": offset,
                        "length": length,
                        "kind": "word",
                        "raw": base64.b64encode(b"q" * length).decode("ascii"),
                    }
                    for number, offset, length in (
                        (4, 0, first_length),
                        (*second, 1),
                    )
                ],
            }
        )
    )

    with pytest.raises(NativeWorkerError, match=message) as error:
        isolated._read_result(
            result,
            WorkerPolicy(scan=ScanPolicy(max_streams=max_streams)),
            hashlib.sha256(b"").hexdigest(),
        )

    assert error.value.code == "WORKER_PROTOCOL"


@pytest.mark.parametrize(
    ("kind", "raw"),
    [("eof", b"q"), ("inline_image", b"q"), ("invented", b"q"), ([], b"q"), ("word", b"")],
)
def test_isolated_scan_rejects_invalid_span(tmp_path: Path, kind: object, raw: bytes) -> None:
    result = tmp_path / "invalid-span.json"
    result.write_text(
        json.dumps(
            {
                "status": "ok",
                "input_sha256": hashlib.sha256(b"").hexdigest(),
                "spans": [
                    {
                        "object_number": 4,
                        "generation": 0,
                        "offset": 0,
                        "length": len(raw),
                        "kind": kind,
                        "raw": base64.b64encode(raw).decode("ascii"),
                    }
                ],
            }
        )
    )

    with pytest.raises(NativeWorkerError, match="invalid worker span") as error:
        isolated._read_result(result, WorkerPolicy(), hashlib.sha256(b"").hexdigest())

    assert error.value.code == "WORKER_PROTOCOL"


def test_isolated_scan_rejects_wrong_result_input_hash(tmp_path: Path) -> None:
    result = tmp_path / "wrong-hash.json"
    result.write_text(json.dumps({"status": "ok", "input_sha256": "0" * 64, "spans": []}))

    with pytest.raises(NativeWorkerError, match="wrong input hash") as error:
        isolated._read_result(result, WorkerPolicy(), hashlib.sha256(b"").hexdigest())

    assert error.value.code == "WORKER_PROTOCOL"


def test_isolated_inspection_rejects_invalid_summary(tmp_path: Path) -> None:
    result = tmp_path / "invalid-summary.json"
    result.write_text(
        json.dumps(
            {
                "status": "summary",
                "input_sha256": hashlib.sha256(b"").hexdigest(),
                "summary": {
                    "pdf_version": "1.4",
                    "page_count": True,
                    "approximate_object_count": 4,
                    "encrypted": False,
                    "qpdf_version": "12.4.3",
                    "lcms_version": 2200,
                },
            }
        )
    )

    with pytest.raises(NativeWorkerError, match="invalid values") as error:
        isolated._read_summary(result, WorkerPolicy(), hashlib.sha256(b"").hexdigest())

    assert error.value.code == "WORKER_PROTOCOL"


def test_isolated_scan_rejects_oversized_result_file(tmp_path: Path) -> None:
    result = tmp_path / "oversized-result.json"
    result.write_bytes(b" " * 257)

    with pytest.raises(NativeWorkerError) as error:
        isolated._read_result(
            result, WorkerPolicy(max_result_bytes=256), hashlib.sha256(b"").hexdigest()
        )

    assert error.value.code == "RESULT_LIMIT"


def test_worker_response_bounds_each_read(tmp_path: Path) -> None:
    result = tmp_path / "result.json"
    with patch.object(Path, "open") as open_result:
        stream = open_result.return_value.__enter__.return_value
        stream.read.return_value = b"{}"
        stream.read1.side_effect = [b"{}", b""]

        assert isolated._load_payload(result, WorkerPolicy()) == {}

    assert stream.method_calls == [call.read1(1024**2), call.read1(1024**2)]


def test_worker_response_accepts_exact_byte_limit(tmp_path: Path) -> None:
    result = tmp_path / "result.json"
    payload = b" " * (1024**2) + b"{}"
    result.write_bytes(payload)

    assert isolated._load_payload(result, WorkerPolicy(max_result_bytes=len(payload))) == {}

    with pytest.raises(NativeWorkerError) as error:
        isolated._load_payload(result, WorkerPolicy(max_result_bytes=len(payload) - 1))

    assert error.value.code == "RESULT_LIMIT"


def test_isolated_scan_bounds_result_read_when_stat_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = tmp_path / "grown-result.json"
    result.write_bytes(
        b" " * 300
        + json.dumps(
            {"status": "ok", "input_sha256": hashlib.sha256(b"").hexdigest(), "spans": []}
        ).encode()
    )
    original_stat = Path.stat

    def stale_stat(path: Path) -> object:
        return SimpleNamespace(st_size=1) if path == result else original_stat(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stale_stat)
        with pytest.raises(NativeWorkerError) as error:
            isolated._read_result(
                result, WorkerPolicy(max_result_bytes=256), hashlib.sha256(b"").hexdigest()
            )

    assert error.value.code == "RESULT_LIMIT"


def test_isolated_scan_checks_remaining_bytes_before_base64_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = tmp_path / "excess-spans.json"
    result.write_text(
        json.dumps(
            {
                "status": "ok",
                "input_sha256": hashlib.sha256(b"").hexdigest(),
                "spans": [
                    {
                        "object_number": 4,
                        "generation": 0,
                        "offset": index,
                        "length": 1,
                        "kind": "word",
                        "raw": base64.b64encode(b"q").decode("ascii"),
                    }
                    for index in range(2)
                ],
            }
        )
    )
    original_decode = base64.b64decode
    calls = 0

    def counted_decode(
        s: str | bytes, altchars: bytes | None = None, validate: bool = False
    ) -> bytes:
        nonlocal calls
        calls += 1
        return original_decode(s, altchars=altchars, validate=validate)

    monkeypatch.setattr(base64, "b64decode", counted_decode)
    with pytest.raises(NativeWorkerError, match="decoded-byte limit") as error:
        isolated._read_result(
            result,
            WorkerPolicy(scan=ScanPolicy(max_decoded_bytes=1)),
            hashlib.sha256(b"").hexdigest(),
        )

    assert error.value.code == "WORKER_PROTOCOL"
    assert calls == 1


@pytest.mark.parametrize(
    ("content", "exit_code", "rejections"),
    [
        (b"1 0 0 rg\n", 0, {}),
        (b"BI /W 1 /H 1 ID \x00 EI\n", 1, {"UNSUPPORTED_INLINE_IMAGE": 1}),
    ],
)
def test_corpus_probe_isolated_mode_reports_page_outcome(
    tmp_path: Path, content: bytes, exit_code: int, rejections: dict[str, int]
) -> None:
    source = tmp_path / "corpus.pdf"
    _make_pdf(source, content)
    script = Path(__file__).parents[1] / "tools" / "corpus_probe.py"

    process = subprocess.run(  # noqa: S603 - fixed local script argv, no shell
        [sys.executable, str(script), "--isolated", str(source)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert process.returncode == exit_code
    record = json.loads(process.stdout)
    assert record["mode"] == "isolated"
    assert record["pages"] == 1
    assert record["pages_selected"] == 1
    assert record["pages_scanned"] == 1 - sum(rejections.values())
    assert record["rejections"] == rejections
    assert record["file_rejection"] is None


def test_corpus_probe_verifies_both_noop_publication_paths(tmp_path: Path) -> None:
    source = tmp_path / "corpus.pdf"
    _make_pdf(source, b"1 0 0 rg\n")
    script = Path(__file__).parents[1] / "tools" / "corpus_probe.py"

    process = subprocess.run(  # noqa: S603 - fixed local script argv, no shell
        [sys.executable, str(script), "--isolated", "--verify-noop", str(source)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert process.returncode == 0, process.stderr
    record = json.loads(process.stdout)
    assert record["pages_scanned"] == 1
    assert record["noop_checks"] == {"comment": True, "content": True}
    assert record["noop_verified"]


def test_corpus_probe_bounds_pages_and_continues_after_file_rejection(tmp_path: Path) -> None:
    rejected = tmp_path / "rejected.pdf"
    accepted = tmp_path / "two-pages.pdf"
    rejected.write_bytes(b"not a PDF")
    _make_pdf(accepted, b"1 0 0 rg\n", layout="two_pages")
    script = Path(__file__).parents[1] / "tools" / "corpus_probe.py"

    process = subprocess.run(  # noqa: S603 - fixed local script argv, no shell
        [
            sys.executable,
            str(script),
            "--isolated",
            "--max-pages-per-file",
            "1",
            str(rejected),
            str(accepted),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert process.returncode == 1
    invalid, valid = (json.loads(line) for line in process.stdout.splitlines())
    assert invalid["file_rejection"] == "MALFORMED_INPUT"
    assert invalid["pages_selected"] == 0
    assert valid["file_rejection"] is None
    assert valid["pages"] == 2
    assert valid["pages_selected"] == 1
    assert valid["pages_scanned"] == 1


def test_corpus_probe_reports_noop_rejections_and_continues(tmp_path: Path) -> None:
    plain = tmp_path / "plain.pdf"
    malformed = tmp_path / "malformed.pdf"
    _make_pdf(plain, b"1 0 0 rg\n")
    # A garbage header version stays malformed; a too-small trailer /Size is now accepted.
    malformed.write_bytes(b"%PDF-x" + plain.read_bytes()[len(b"%PDF-x") :])
    script = Path(__file__).parents[1] / "tools" / "corpus_probe.py"

    process = subprocess.run(  # noqa: S603 - fixed local script argv, no shell
        [sys.executable, str(script), "--isolated", "--verify-noop", str(malformed), str(plain)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert process.returncode == 1
    rejected, accepted = (json.loads(line) for line in process.stdout.splitlines())
    assert rejected["noop_rejections"] == {
        "comment": "MALFORMED_INPUT",
        "content": "MALFORMED_INPUT",
    }
    assert not rejected["noop_verified"]
    assert accepted["noop_verified"]


def test_native_scan_preserves_every_decoded_byte(tmp_path: Path) -> None:
    source = tmp_path / "lexical.pdf"
    content = b"% comment\r\n/Col#6fr 1.000 -0.0 (hello\\) world) Tj\n"
    _make_pdf(source, content)

    spans = scan_stream(str(source), 4, 0, 1024, 100)

    assert b"".join(span.raw for span in spans) == content
    assert all(span.object_number == 4 and span.generation == 0 for span in spans)
    assert all(span.length == len(span.raw) for span in spans)
    assert [(span.offset, span.length) for span in spans] == [
        (sum(len(item.raw) for item in spans[:index]), span.length)
        for index, span in enumerate(spans)
    ]
    assert any(span.kind == "comment" and span.raw == b"% comment" for span in spans)
    assert any(span.kind == "real" and span.raw == b"1.000" for span in spans)
    with pytest.raises(AttributeError):
        spans[0].offset = 10


def test_native_scan_rejects_limits(tmp_path: Path) -> None:
    source = tmp_path / "limits.pdf"
    _make_pdf(source, b"0 0 m 10 10 l S\n")

    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: decoded stream bytes"):
        scan_stream(str(source), 4, 0, 1, 100)
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: content tokens"):
        scan_stream(str(source), 4, 0, 1024, 1)


def test_native_scan_limits_decoded_compressed_content(tmp_path: Path) -> None:
    source = tmp_path / "compressed.pdf"
    content = b"0 0 m 10 10 l S\n" * 100
    _make_pdf(source, content, compress=True)

    assert b"".join(span.raw for span in scan_stream(str(source), 4, 0, 4096, 3000)) == content
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: decoded stream bytes"):
        scan_stream(str(source), 4, 0, len(content) - 1, 3000)


def test_native_scan_rejects_non_stream_reference(tmp_path: Path) -> None:
    source = tmp_path / "reference.pdf"
    _make_pdf(source)

    with pytest.raises(ValueError, match="referenced object is not a stream"):
        scan_stream(str(source), 3, 0, 1024, 100)


def test_native_scan_preserves_fixed_length_inline_images(tmp_path: Path) -> None:
    source = tmp_path / "inline.pdf"
    content = b"BI /W 4 /H 1 /CS /G /BPC 8 ID EI x EI 0.5 g\n"
    _make_pdf(source, content)

    spans = scan_stream(str(source), 4, 0, 1024, 100)

    assert b"".join(span.raw for span in spans) == content
    assert [span.raw for span in spans if span.kind == "inline_image"] == [b"EI x"]


def test_page_contents_preserve_stream_ownership(tmp_path: Path) -> None:
    source = tmp_path / "array.pdf"
    streams = (b"1 0 0 rg\n", b"", b" 0 0 10 10 re f\n")
    _make_pdf(source, streams=streams)

    spans = scan_page_contents(str(source), 0, 1024, 100, 3)

    assert b"".join(span.raw for span in spans) == b"".join(streams)
    assert {span.object_number for span in spans} == {4, 6}
    assert all(span.generation == 0 for span in spans)
    assert b"".join(span.raw for span in spans if span.object_number == 4) == streams[0]
    assert b"".join(span.raw for span in spans if span.object_number == 6) == streams[2]
    assert all(
        span.offset
        == sum(len(item.raw) for item in spans[:index] if item.object_number == span.object_number)
        for index, span in enumerate(spans)
    )


def test_page_contents_treat_stream_boundaries_as_whitespace(tmp_path: Path) -> None:
    source = tmp_path / "split-token.pdf"
    _make_pdf(source, streams=(b"1", b".000 0 0 rg\n"))

    spans = scan_page_contents(str(source), 0, 1024, 100, 2)

    assert [span.raw for span in spans if span.kind != "space"] == [
        b"1",
        b".000",
        b"0",
        b"0",
        b"rg",
    ]


def test_page_contents_enforce_aggregate_limits(tmp_path: Path) -> None:
    source = tmp_path / "limits-array.pdf"
    _make_pdf(source, streams=(b"0 0 m\n", b"10 10 l S\n"), compress=True)

    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: page content streams"):
        scan_page_contents(str(source), 0, 1024, 100, 1)
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: decoded stream bytes"):
        scan_page_contents(str(source), 0, 10, 100, 2)
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: content tokens"):
        scan_page_contents(str(source), 0, 1024, 1, 2)


def test_page_contents_handle_empty_array_and_invalid_page(tmp_path: Path) -> None:
    source = tmp_path / "empty-array.pdf"
    _make_pdf(source, streams=())

    assert scan_page_contents(str(source), 0, 1024, 100, 1) == []
    with pytest.raises(ValueError, match="page index is outside"):
        scan_page_contents(str(source), 1, 1024, 100, 1)
