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

import pikepdf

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
        page = pdf.add_blank_page(page_size=(10, 10))
        page.obj.Contents = pdf.make_stream(b"0.25 g 0 0 10 10 re f")
        pdf.save(path)


def _run(
    command: list[str], root: Path, environment: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 - resolved executables and fixed arguments
            command,
            cwd=root,
            env=environment,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            f"archive qualification command failed: {error.stderr[-1000:]}"
        ) from error


def _site_packages(environment: Path) -> Path:
    if os.name == "nt":
        return environment / "Lib" / "site-packages"
    return (
        environment
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )


def _qualify(
    uv: str, application: Path, native: Path, root: Path, options: QualificationOptions
) -> dict[str, object]:
    root.mkdir()
    environment = root / ("wheel" if application.suffix == ".whl" else "sdist")
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    console = environment / ("Scripts/nvert.exe" if os.name == "nt" else "bin/nvert")
    variables = {key: value for key, value in os.environ.items() if not key.startswith("NVERT_")}
    variables["NVERT_LOG__DIR"] = str(root / "logs")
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

    sample = root / "sample.pdf"
    output = root / "inverted.pdf"
    report = root / "result.json"
    _sample_pdf(sample)
    inspection = json.loads(
        _run([str(console), "-f", "json", "inspect", str(sample)], root, variables).stdout
    )
    if inspection["page_count"] != 1 or inspection["input_sha256"] != _sha256(sample):
        raise RuntimeError("installed CLI failed PDF inspection")
    _run(
        [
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
        ],
        root,
        variables,
    )
    result = json.loads(report.read_text())
    if (
        not output.read_bytes().startswith(sample.read_bytes())
        or result["status"] != "complete"
        or result["preservation"]["verified"] is not True
        or result["output_sha256"] != _sha256(output)
    ):
        raise RuntimeError("installed CLI failed verified inversion")
    return {
        "application_archive": application.name,
        "application_sha256": _sha256(application),
        "native_archive": native.name,
        "native_sha256": _sha256(native),
        "application_version": locations["application_version"],
        "native_version": locations["native_version"],
        "inspect": "passed",
        "verified_inversion": "passed",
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
