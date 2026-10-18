import hashlib
import json
import platform
import shutil
import subprocess
import sys
import tomllib
import zipfile
from dataclasses import asdict
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.metadata import version
from pathlib import Path

from nvert_native import ScanPolicy, _core
from nvert_native.isolated import WorkerPolicy


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _pkg_config(option: str, module: str) -> str:
    executable = shutil.which("pkg-config")
    if executable is None:
        raise RuntimeError("pkg-config is required for native qualification")
    # The executable is resolved and arguments are passed without a shell.
    return subprocess.check_output([executable, option, module], text=True).strip()  # noqa: S603


def _library_record(module: str, library: str) -> dict[str, str]:
    version = _pkg_config("--modversion", module)
    directory = Path(_pkg_config("--variable=libdir", module))
    if sys.platform == "darwin":
        suffix = ".dylib"
    elif sys.platform.startswith("linux"):
        suffix = ".so"
    else:
        raise RuntimeError(f"unsupported library layout: {sys.platform}")
    path = (directory / f"lib{library}{suffix}").resolve(strict=True)
    return {"version": version, "path": str(path), "sha256": _sha256(path)}


def _distribution_records(extension_hash: str) -> list[dict[str, str]]:
    wheels = sorted(Path("dist").glob("nvert_native-*.whl"))
    sdists = sorted(Path("dist").glob("nvert_native-*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise RuntimeError("exactly one native wheel and sdist are required in dist")
    with zipfile.ZipFile(wheels[0]) as wheel:
        modules = [
            name
            for name in wheel.namelist()
            if name.startswith("nvert_native/_core.") and name.endswith(tuple(EXTENSION_SUFFIXES))
        ]
        if (
            len(modules) != 1
            or hashlib.sha256(wheel.read(modules[0])).hexdigest() != extension_hash
        ):
            raise RuntimeError("wheel extension differs from the tested extension")
    archives = wheels + sdists
    return [{"name": path.name, "sha256": _sha256(path)} for path in archives]


def _build_requirements() -> list[str]:
    project = Path(__file__).resolve().parents[1] / "pyproject.toml"
    with project.open("rb") as stream:
        requires = tomllib.load(stream)["build-system"]["requires"]
    if not isinstance(requires, list):
        raise TypeError("build-system requires must be a list")
    return [str(requirement) for requirement in requires]


def main() -> None:
    """Print native build identities and default resource limits as JSON."""
    extension = Path(_core.__file__).resolve(strict=True)
    extension_hash = _sha256(extension)
    record = {
        "schema_version": 2,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "package_version": version("nvert-native"),
        "build_requirements": _build_requirements(),
        "libraries": {
            "libqpdf": _library_record("libqpdf", "qpdf"),
            "lcms2": _library_record("lcms2", "lcms2"),
        },
        "extension": {"path": str(extension), "sha256": extension_hash},
        "distributions": _distribution_records(extension_hash),
        "resource_limits": {
            "scan": asdict(ScanPolicy()),
            "worker": asdict(WorkerPolicy()),
        },
    }
    sys.stdout.write(json.dumps(record, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
