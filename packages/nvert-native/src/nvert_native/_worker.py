import base64
import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Final, final

from nvert_native import ScanPolicy, _core, inspect_file, scan_page


def _apply_cpu_limit(seconds: int) -> None:
    if sys.platform == "win32":
        # Windows workers use the parent's wall-clock deadline.
        return
    try:
        import resource  # noqa: PLC0415 - optional POSIX module is loaded only in the worker

        resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds + 1))
    except (ImportError, OSError, ValueError) as error:
        raise RuntimeError("WORKER_LIMIT_UNAVAILABLE: cannot enforce CPU limit") from error


# Address space also holds the interpreter, shared libraries, and allocator reservations that the
# allocation budget does not count, so RLIMIT_AS gets this much room above it.
_ADDRESS_SPACE_HEADROOM: Final[int] = 1024 * 1024 * 1024
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION: Final[int] = 9
_JOB_OBJECT_LIMIT_PROCESS_MEMORY: Final[int] = 0x100


def _apply_memory_limit(limit: int) -> None:
    """Enforce a hard allocation budget with the platform's mechanism."""
    try:
        if sys.platform == "darwin":
            # macOS has no RLIMIT_AS; an accounted malloc zone bounds native and Python allocations.
            if not _core.set_allocation_budget(limit):
                raise OSError("accounted allocator is unavailable")
        elif sys.platform == "win32":
            _apply_job_memory_limit(limit)
        else:
            import resource  # noqa: PLC0415 - optional POSIX module is loaded only in the worker

            total = limit + _ADDRESS_SPACE_HEADROOM
            resource.setrlimit(resource.RLIMIT_AS, (total, total))
    except (AttributeError, ImportError, OSError, ValueError) as error:
        raise RuntimeError("WORKER_LIMIT_UNAVAILABLE: cannot enforce memory limit") from error


def _apply_job_memory_limit(limit: int) -> None:
    """Put this worker in a job object whose committed memory may not exceed the limit."""
    if sys.platform != "win32":
        raise OSError("job objects exist only on Windows")
    import ctypes  # noqa: PLC0415 - Windows-only foreign function access
    from ctypes import wintypes  # noqa: PLC0415 - Windows-only foreign function access

    @final
    class _BasicLimits(ctypes.Structure):
        _fields_ = (
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        )

    @final
    class _IoCounters(ctypes.Structure):
        _fields_ = tuple(
            (name, ctypes.c_ulonglong)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        )

    @final
    class _ExtendedLimits(ctypes.Structure):
        _fields_ = (
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        )

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_job = kernel32.CreateJobObjectW
    create_job.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    create_job.restype = wintypes.HANDLE
    set_information = kernel32.SetInformationJobObject
    set_information.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    set_information.restype = wintypes.BOOL
    current_process = kernel32.GetCurrentProcess
    current_process.argtypes = []
    current_process.restype = wintypes.HANDLE
    assign_process = kernel32.AssignProcessToJobObject
    assign_process.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    assign_process.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    job = create_job(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "cannot create a job object")
    try:
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_PROCESS_MEMORY
        limits.ProcessMemoryLimit = limit
        if not set_information(
            job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            raise OSError(ctypes.get_last_error(), "cannot set job memory limit")
        if not assign_process(job, current_process()):
            raise OSError(ctypes.get_last_error(), "cannot assign worker to job object")
    finally:
        close_handle(job)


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
