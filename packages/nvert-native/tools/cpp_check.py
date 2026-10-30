import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]
BUILD = PACKAGE / "build"
SOURCES = ("src/nvert_native", "tests/cpp")
# Engine sources measured by the GoogleTest suite; core.cc is covered by the Python tests.
COVERED = (
    "src/nvert_native/color.cc",
    "src/nvert_native/interpret.cc",
    "src/nvert_native/memory.cc",
    "src/nvert_native/scan.cc",
)
# Minimum source-based coverage percentages for the engine sources.
THRESHOLDS = {"lines": 98.0, "branches": 95.0, "functions": 100.0}


class CheckError(Exception):
    """Report a failed C++ check."""


def _run(command: Sequence[str | Path], *, env: dict[str, str] | None = None) -> None:
    printable = " ".join(str(part) for part in command)
    sys.stdout.write(f"$ {printable}\n")
    sys.stdout.flush()
    arguments = [str(part) for part in command]
    # Commands are fixed tool invocations without a shell.
    result = subprocess.run(arguments, cwd=PACKAGE, env=env, check=False)  # noqa: S603
    if result.returncode != 0:
        raise CheckError(f"command failed with exit code {result.returncode}: {printable}")


def _output(command: Sequence[str]) -> str:
    # Commands are fixed tool invocations without a shell.
    return subprocess.check_output(command, cwd=PACKAGE, text=True).strip()  # noqa: S603


def _tool(name: str) -> str:
    """Resolve an LLVM tool, using the Xcode toolchain on macOS."""
    if sys.platform == "darwin":
        return _output(["xcrun", "--find", name])
    path = shutil.which(name)
    if path is None:
        raise CheckError(f"{name} is required")
    return path


def _sources(*suffixes: str) -> list[Path]:
    return sorted(
        path.relative_to(PACKAGE)
        for directory in SOURCES
        for path in (PACKAGE / directory).iterdir()
        if path.suffix in suffixes
    )


def _configure(name: str, *options: str, python: bool = False) -> Path:
    build = BUILD / name
    module = ["-DNVERT_NATIVE_PYTHON=OFF"]
    if python:
        nanobind_dir = _output([sys.executable, "-m", "nanobind", "--cmake_dir"])
        module = [
            "-DNVERT_NATIVE_PYTHON=ON",
            f"-DPython_EXECUTABLE={sys.executable}",
            f"-Dnanobind_DIR={nanobind_dir}",
        ]
    _run(
        [
            "cmake",
            "-S",
            ".",
            "-B",
            build,
            "-G",
            "Ninja",
            "-DCMAKE_BUILD_TYPE=Debug",
            "-DNVERT_NATIVE_TESTS=ON",
            "-DNVERT_NATIVE_WERROR=ON",
            *module,
            *options,
        ]
    )
    _run(["cmake", "--build", build])
    return build


def _clang_tidy_extra_args() -> list[str]:
    if sys.platform != "darwin":
        return []
    sdk = _output(["xcrun", "--show-sdk-path"])
    return [f"--extra-arg=-isysroot{sdk}", f"--extra-arg=-isystem{sdk}/usr/include/c++/v1"]


def fmt() -> None:
    """Rewrite C++ sources with clang-format."""
    _run(["clang-format", "-i", *_sources(".cc", ".h")])


def fmt_check() -> None:
    """Check C++ formatting without rewriting files."""
    _run(["clang-format", "--dry-run", "--Werror", *_sources(".cc", ".h")])


def lint() -> None:
    """Run cpplint and clang-tidy with warnings as errors."""
    _run(["cpplint", "--quiet", "--recursive", *SOURCES])
    build = _configure("cpp-lint", python=True)
    _run(
        [
            "clang-tidy",
            "--quiet",
            "-p",
            build,
            *_clang_tidy_extra_args(),
            *_sources(".cc"),
        ]
    )


def test() -> None:
    """Build and run the GoogleTest suite with warnings as errors."""
    build = _configure("cpp-test")
    _run(["ctest", "--test-dir", build, "--output-on-failure"])


def _coverage_summary(build: Path) -> dict[str, float]:
    exported = json.loads(
        _output(
            [
                _tool("llvm-cov"),
                "export",
                "--summary-only",
                str(build / "nvert_native_tests"),
                f"--instr-profile={build / 'tests.profdata'}",
                *COVERED,
            ]
        )
    )
    totals = exported["data"][0]["totals"]
    return {metric: float(totals[metric]["percent"]) for metric in THRESHOLDS}


def coverage() -> None:
    """Measure engine source-based coverage and enforce the thresholds."""
    build = _configure("cpp-coverage", "-DNVERT_NATIVE_COVERAGE=ON")
    raw = build / "tests.profraw"
    raw.unlink(missing_ok=True)
    _run([build / "nvert_native_tests"], env={**os.environ, "LLVM_PROFILE_FILE": str(raw)})
    _run([_tool("llvm-profdata"), "merge", "-sparse", raw, "-o", build / "tests.profdata"])
    _run(
        [
            _tool("llvm-cov"),
            "report",
            build / "nvert_native_tests",
            f"--instr-profile={build / 'tests.profdata'}",
            *COVERED,
        ]
    )
    summary = _coverage_summary(build)
    failures = [
        f"{metric} {summary[metric]:.2f}% < {minimum:.2f}%"
        for metric, minimum in THRESHOLDS.items()
        if summary[metric] < minimum
    ]
    if failures:
        raise CheckError("C++ coverage below threshold: " + ", ".join(failures))


def sanitize() -> None:
    """Run the GoogleTest suite under AddressSanitizer and UndefinedBehaviorSanitizer."""
    build = _configure("cpp-sanitize", "-DNVERT_NATIVE_SANITIZERS=address,undefined")
    _run(["ctest", "--test-dir", build, "--output-on-failure"])


def _supports_libfuzzer() -> bool:
    """Report whether the C++ compiler links -fsanitize=fuzzer targets."""
    probe = BUILD / "libfuzzer-probe"
    probe.mkdir(parents=True, exist_ok=True)
    source = probe / "probe.cc"
    source.write_text(
        "#include <cstddef>\n#include <cstdint>\n"
        'extern "C" int LLVMFuzzerTestOneInput(const uint8_t*, size_t) { return 0; }\n'
    )
    compiler = os.environ.get("CXX", "c++")
    # The compiler comes from the developer's environment; arguments are fixed.
    result = subprocess.run(  # noqa: S603
        [compiler, "-fsanitize=fuzzer", str(source), "-o", str(probe / "probe")],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def fuzz(arguments: argparse.Namespace) -> None:
    """Fuzz the content scanner under ASan and UBSan, with libFuzzer when available."""
    libfuzzer = _supports_libfuzzer()
    build = _configure(
        "cpp-fuzz",
        "-DNVERT_NATIVE_SANITIZERS=address,undefined",
        f"-DNVERT_NATIVE_LIBFUZZER={'ON' if libfuzzer else 'OFF'}",
    )
    if libfuzzer:
        corpus = build / "corpus"
        corpus.mkdir(exist_ok=True)
        _run(
            [
                build / "nvert_native_scan_libfuzzer",
                f"-max_total_time={arguments.seconds}",
                f"-seed={arguments.seed}",
                corpus,
            ]
        )
        return
    sys.stdout.write("libFuzzer is unavailable; running the mutation driver\n")
    _run([build / "nvert_native_scan_fuzz", str(arguments.iterations), str(arguments.seed)])


COMMANDS = {
    "fmt": fmt,
    "fmt-check": fmt_check,
    "lint": lint,
    "test": test,
    "coverage": coverage,
    "sanitize": sanitize,
}


def main() -> None:
    """Run one C++ check by name."""
    parser = argparse.ArgumentParser(description="Run nvert-native C++ checks.")
    parser.add_argument("command", choices=sorted([*COMMANDS, "fuzz"]))
    parser.add_argument("--seconds", type=int, default=60, help="libFuzzer time budget")
    parser.add_argument("--iterations", type=int, default=1_000_000, help="driver inputs")
    parser.add_argument("--seed", type=int, default=0, help="fuzzing random seed")
    arguments = parser.parse_args()
    try:
        if arguments.command == "fuzz":
            fuzz(arguments)
        else:
            COMMANDS[arguments.command]()
    except CheckError as error:
        sys.stderr.write(f"{error}\n")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
