import argparse
import hashlib
import json
import os
import shutil
import site
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Final, cast
from unittest.mock import patch

import pikepdf
from pypdf import PdfReader
from pypdf.generic import ArrayObject

_LOCATION_PROBE = """
import json
from importlib.metadata import version
from pathlib import Path

import nvert
import nvert_native
from nvert_native import _core

print(json.dumps({
    'application_path': str(Path(nvert.__file__).resolve()),
    'native_path': str(Path(nvert_native.__file__).resolve()),
    'extension_path': str(Path(_core.__file__).resolve()),
    'application_version': version('nvert'),
    'native_version': version('nvert-native'),
}))
"""

_ROLLBACK_PROBE: Final[str] = """
import runpy
import sys
from pathlib import Path

probe = runpy.run_path(sys.argv.pop(1))["_run_windows_rollback_probe"]
probe(*map(Path, sys.argv[1:]))
"""
_REPLACE_DENIED: Final[str] = "Windows denied replacement of the final report"
_WINDOWS_REPLACE_ERRORS: Final[frozenset[int]] = frozenset({5, 32})


@dataclass(frozen=True, slots=True)
class QualificationOptions:
    """Choose how the temporary environments obtain Python dependencies."""

    reuse_dependencies: bool
    no_build_isolation: bool


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _archive(pattern: str) -> Path:
    matches = sorted(Path("dist").resolve().glob(pattern))
    if len(matches) != 1:
        raise RuntimeError(f"exactly one archive matching {pattern} is required in dist")
    return matches[0]


def _sample_pdf(path: Path) -> None:
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(612, 792))
        page.obj.Contents = pdf.make_stream(
            b"0.2 g 0 0 612 792 re f 1 g BT /F1 12 Tf 10 10 Td (keep) Tj ET"
        )
        page.obj.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(
                F1=pikepdf.Dictionary(
                    Type=pikepdf.Name.Font,
                    Subtype=pikepdf.Name.Type1,
                    BaseFont=pikepdf.Name.Helvetica,
                )
            )
        )
        page.obj.Annots = pikepdf.Array(
            [
                pdf.make_indirect(
                    pikepdf.Dictionary(
                        Type=pikepdf.Name.Annot,
                        Subtype=pikepdf.Name.Link,
                        Rect=pikepdf.Array([0, 0, 20, 20]),
                        A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.test/"),
                    )
                )
            ]
        )
        pdf.docinfo["/Title"] = "Preserved scenario"
        pdf.save(path)


def _run(
    command: list[str], root: Path, environment: dict[str, str], *, expected_code: int = 0
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(  # noqa: S603 - resolved executables and fixed arguments
        command,
        cwd=root,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != expected_code:
        raise RuntimeError(
            f"archive qualification command returned {result.returncode}, expected "
            f"{expected_code}: {result.stderr[-1000:]}"
        )
    return result


def _verify_publication(source: Path, output: Path, report: Path) -> None:
    original_bytes = source.read_bytes()
    output_bytes = output.read_bytes()
    result = json.loads(report.read_text())
    if (
        not output_bytes.startswith(original_bytes)
        or output_bytes == original_bytes
        or result["status"] != "complete"
        or result["preservation"]["verified"] is not True
        or result["input_sha256"] != _sha256(source)
        or result["output_sha256"] != _sha256(output)
    ):
        raise RuntimeError("installed CLI failed verified incremental publication")
    original, transformed = PdfReader(source), PdfReader(output)
    if (
        len(original.pages) != len(transformed.pages)
        or original.pages[0].mediabox != transformed.pages[0].mediabox
        or original.pages[0].extract_text() != transformed.pages[0].extract_text()
        or original.metadata != transformed.metadata
        or cast(ArrayObject, original.pages[0]["/Annots"])[0].get_object()
        != cast(ArrayObject, transformed.pages[0]["/Annots"])[0].get_object()
    ):
        raise RuntimeError("installed CLI changed protected document properties")


def _partial_pdf(path: Path) -> None:
    with pikepdf.new() as pdf:
        for content in (
            b"0.2 g 0 0 10 10 re f",
            b"0.4 g 0 0 10 10 re f 0 0 0 1 k 1 1 1 1 re f",
        ):
            page = pdf.add_blank_page(page_size=(10, 10))
            page.obj.Contents = pdf.make_stream(content)
        pdf.save(path)


def _site_packages(environment: Path) -> Path:
    if os.name == "nt":
        return environment / "Lib" / "site-packages"
    return (
        environment
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )


def _qualify_inspection(console: Path, root: Path, variables: dict[str, str]) -> Path:
    sample = root / "sample.pdf"
    report = root / "inspection.json"
    _sample_pdf(sample)
    inspection = json.loads(
        _run(
            [str(console), "-f", "json", "inspect", str(sample), "--report", str(report)],
            root,
            variables,
        ).stdout
    )
    if inspection["page_count"] != 1 or inspection["input_sha256"] != _sha256(sample):
        raise RuntimeError("installed CLI failed PDF inspection")
    inspection_report = json.loads(report.read_text())
    if (
        inspection_report["kind"] != "inspection"
        or inspection_report["input_sha256"] != inspection["input_sha256"]
        or inspection_report["inventory"]["page_count"] != inspection["page_count"]
    ):
        raise RuntimeError("installed CLI failed inspection reporting")
    return sample


def _qualify_commands(
    console: Path, root: Path, variables: dict[str, str], sample: Path
) -> list[str]:
    commands = (
        ("invert", ("--canvas", "preserve")),
        ("background", ("--color", "#202020")),
        ("replace", ("--from", "#333333", "--to", "#404040")),
        ("set", ("--target", "paths", "--color", "#202020")),
    )
    for name, arguments in commands:
        output = root / f"{name}.pdf"
        report = root / f"{name}.json"
        response = _run(
            [
                str(console),
                "-f",
                "json",
                name,
                str(sample),
                *arguments,
                "-o",
                str(output),
                "--report",
                str(report),
            ],
            root,
            variables,
        )
        if json.loads(response.stdout)["status"] != "complete":
            raise RuntimeError(f"installed {name} command did not complete")
        _verify_publication(sample, output, report)
    return [name for name, _ in commands]


def _qualify_destination_handling(
    console: Path, root: Path, variables: dict[str, str], sample: Path
) -> None:
    output = root / "collision.pdf"
    report = root / "collision.json"
    command = [
        str(console),
        "-f",
        "json",
        "invert",
        str(sample),
        "--canvas",
        "preserve",
        "-o",
        str(output),
        "--report",
        str(report),
    ]
    previous_pdf = b"previous PDF bytes\r\n\x1a"
    previous_report = b"previous report bytes\r\n\x1a"
    for existing, content, other in (
        (output, previous_pdf, report),
        (report, previous_report, output),
    ):
        existing.write_bytes(content)
        refused = _run(command, root, variables, expected_code=2)
        if (
            json.loads(refused.stderr)["error"]["code"] != "OUTPUT_EXISTS"
            or existing.read_bytes() != content
            or (other == output and other.exists())
        ):
            raise RuntimeError(f"installed CLI failed collision handling at {existing.name}")
        existing.unlink()

    output.write_bytes(previous_pdf)
    report.write_bytes(previous_report)
    response = _run([*command, "--overwrite"], root, variables)
    if json.loads(response.stdout)["status"] != "complete":
        raise RuntimeError("installed CLI failed to overwrite the previous PDF and report")
    _verify_publication(sample, output, report)
    _check_publication_cleanup(root)


def _check_publication_cleanup(root: Path) -> None:
    if any(path.suffix in {".tmp", ".bak"} for path in root.glob(".nvert-*")):
        raise RuntimeError("installed CLI left staging files or overwrite backups")


def _run_windows_rollback_probe(sample: Path, output: Path, report: Path) -> None:
    from nvert.main import (  # noqa: PLC0415 - load the installed CLI in the probe
        main as installed_main,
    )

    replace = os.replace
    report = report.resolve()

    def replace_path(
        source: str | os.PathLike[str],
        destination: str | os.PathLike[str],
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        if Path(destination) != report:
            replace(source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            return

        original = sample.read_bytes()
        published = output.read_bytes()
        if published == original or not published.startswith(original):
            raise RuntimeError("installed CLI did not publish the PDF before report replacement")

        # A Windows file opened this way denies delete sharing. Close it before backup cleanup.
        with report.open("rb"):
            try:
                replace(source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            except PermissionError as error:
                if getattr(error, "winerror", None) not in _WINDOWS_REPLACE_ERRORS:
                    raise RuntimeError("unexpected Windows report replacement error") from error
                sys.stdout.write(_REPLACE_DENIED + "\n")
                raise
        raise RuntimeError("Windows replaced the open report")

    sys.argv = [
        "nvert",
        "-f",
        "json",
        "invert",
        str(sample),
        "--canvas",
        "preserve",
        "-o",
        str(output),
        "--report",
        str(report),
        "--overwrite",
    ]
    with patch("os.replace", replace_path):
        installed_main()


def _qualify_windows_rollback(
    python: Path, root: Path, variables: dict[str, str], sample: Path
) -> str:
    if os.name != "nt":
        return "skipped (requires Windows)"

    report = root / "rollback.json"
    previous_report = b'{"previous": true}\r\n'
    report.write_bytes(previous_report)
    previous_pdf = b"previous PDF bytes\r\n\x1a"
    for existing_pdf in (None, previous_pdf):
        scenario = "new" if existing_pdf is None else "overwritten"
        output = root / f"rollback-{scenario}.pdf"
        if existing_pdf is not None:
            output.write_bytes(existing_pdf)
        response = _run(
            [
                str(python),
                "-I",
                "-c",
                _ROLLBACK_PROBE,
                str(Path(__file__).resolve()),
                str(sample),
                str(output),
                str(report),
            ],
            root,
            variables,
            expected_code=6,
        )
        error = json.loads(response.stderr)["error"]
        if (
            response.stdout.strip() != _REPLACE_DENIED
            or error["code"] != "OUTPUT_IO"
            or not error["message"].startswith("cannot publish report: [WinError ")
        ):
            raise RuntimeError(
                f"installed CLI missed final report replacement failure for {scenario} PDF"
            )
        if (output.read_bytes() if output.exists() else None) != existing_pdf:
            raise RuntimeError(f"installed CLI failed to roll back the {scenario} PDF")
        if report.read_bytes() != previous_report:
            raise RuntimeError("installed CLI changed the previous report during rollback")
        _check_publication_cleanup(root)
    return "passed"


def _qualify_dry_run(console: Path, root: Path, variables: dict[str, str], sample: Path) -> None:
    dry_output = root / "dry.pdf"
    dry_report = root / "dry.json"
    dry = _run(
        [
            str(console),
            "-f",
            "json",
            "invert",
            str(sample),
            "--dry-run",
            "-o",
            str(dry_output),
            "--report",
            str(dry_report),
        ],
        root,
        variables,
    )
    if (
        dry_output.exists()
        or json.loads(dry.stdout)["status"] != "planned"
        or json.loads(dry_report.read_text())["status"] != "planned"
    ):
        raise RuntimeError("installed CLI dry run published output")


def _qualify_partial(console: Path, root: Path, variables: dict[str, str]) -> Path:
    partial = root / "partial.pdf"
    partial_output = root / "partial-output.pdf"
    partial_report = root / "partial.json"
    _partial_pdf(partial)
    response = _run(
        [
            str(console),
            "-f",
            "json",
            "invert",
            str(partial),
            "--allow-partial",
            "-o",
            str(partial_output),
            "--report",
            str(partial_report),
        ],
        root,
        variables,
        expected_code=4,
    )
    partial_result = json.loads(partial_report.read_text())
    if (
        json.loads(response.stdout)["status"] != "partial"
        or partial_result["status"] != "partial"
        or partial_result["pages"]["skipped_pages"] != [2]
        or partial_result["preservation"]["verified"] is not True
        or not partial_output.read_bytes().startswith(partial.read_bytes())
        or partial_result["output_sha256"] != _sha256(partial_output)
    ):
        raise RuntimeError("installed CLI failed verified partial publication")
    with pikepdf.open(partial) as original, pikepdf.open(partial_output) as transformed:
        if (
            original.pages[0].Contents.read_bytes() == transformed.pages[0].Contents.read_bytes()
            or original.pages[1].Contents.read_bytes() != transformed.pages[1].Contents.read_bytes()
        ):
            raise RuntimeError("installed CLI changed the wrong page in partial mode")
    return partial


def _qualify_rejection(console: Path, root: Path, variables: dict[str, str], partial: Path) -> None:
    rejected_output = root / "rejected.pdf"
    rejected_report = root / "rejected.json"
    response = _run(
        [
            str(console),
            "-f",
            "json",
            "invert",
            str(partial),
            "-o",
            str(rejected_output),
            "--report",
            str(rejected_report),
        ],
        root,
        variables,
        expected_code=3,
    )
    rejected = json.loads(rejected_report.read_text())
    if (
        rejected_output.exists()
        or json.loads(response.stderr)["error"]["code"] != "MISSING_SOURCE_PROFILE"
        or rejected["status"] != "rejected"
        or rejected["diagnostics"][0]["code"] != "MISSING_SOURCE_PROFILE"
    ):
        raise RuntimeError("installed CLI failed strict rejection")


def _qualify(
    uv: str, application: Path, native: Path, root: Path, options: QualificationOptions
) -> dict[str, object]:
    root.mkdir()
    environment = root / ("wheel" if application.suffix == ".whl" else "sdist")
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    console = environment / ("Scripts/nvert.exe" if os.name == "nt" else "bin/nvert")
    variables = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("NVERT_") or key == "NVERT_NATIVE_PREFIX"
    }
    variables["NVERT_LOG__DIR"] = str(root / "logs")
    variables["NVERT_LOG__LEVEL"] = "ERROR"
    _run([uv, "venv", "--python", sys.executable, str(environment)], root, variables)
    if options.reuse_dependencies:
        (_site_packages(environment) / "nvert-qualification-dependencies.pth").write_text(
            "\n".join(site.getsitepackages()) + "\n"
        )
    install = [uv, "pip", "install", "--no-cache", "--python", str(python)]
    if options.reuse_dependencies:
        install.append("--no-deps")
    if options.no_build_isolation:
        install.append("--no-build-isolation")
    _run([*install, str(application), str(native)], root, variables)
    locations = json.loads(_run([str(python), "-I", "-c", _LOCATION_PROBE], root, variables).stdout)
    if any(
        not Path(str(locations[key])).is_relative_to(environment.resolve())
        for key in ("application_path", "native_path", "extension_path")
    ):
        raise RuntimeError("application or native package was imported from outside the archives")

    sample = _qualify_inspection(console, root, variables)
    verified_commands = _qualify_commands(console, root, variables, sample)
    _qualify_destination_handling(console, root, variables, sample)
    windows_rollback = _qualify_windows_rollback(python, root, variables, sample)
    _qualify_dry_run(console, root, variables, sample)
    partial = _qualify_partial(console, root, variables)
    _qualify_rejection(console, root, variables, partial)
    return {
        "application_archive": application.name,
        "application_sha256": _sha256(application),
        "native_archive": native.name,
        "native_sha256": _sha256(native),
        "application_version": locations["application_version"],
        "native_version": locations["native_version"],
        "inspect": "passed",
        "verified_commands": verified_commands,
        "collision": "passed",
        "overwrite": "passed",
        "windows_rollback": windows_rollback,
        "dry_run": "passed",
        "partial_publication": "passed",
        "strict_rejection": "passed",
    }


def main() -> None:
    """Qualify installed nvert wheel and sdist with a built native wheel."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--reuse-current-dependencies", action="store_true")
    parser.add_argument("--no-build-isolation", action="store_true")
    arguments = parser.parse_args()
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is required for archive qualification")
    native = _archive("nvert_native-*.whl")
    archives = (_archive("nvert-*.whl"), _archive("nvert-*.tar.gz"))
    options = QualificationOptions(
        reuse_dependencies=arguments.reuse_current_dependencies,
        no_build_isolation=arguments.no_build_isolation,
    )
    with tempfile.TemporaryDirectory(prefix="nvert-application-archives-") as directory:
        root = Path(directory)
        records = [
            _qualify(uv, archive, native, root / str(index), options)
            for index, archive in enumerate(archives)
        ]
    if any(item["application_version"] != version("nvert") for item in records):
        raise RuntimeError("application archive version differs from installed project")
    sys.stdout.write(json.dumps({"schema_version": 1, "archives": records}, indent=2) + "\n")


if __name__ == "__main__":
    main()
