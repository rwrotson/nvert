import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_PROBE = """
import json
from importlib.metadata import version
from pathlib import Path
import sys

import nvert_native
from nvert_native import _core, inspect_file, scan_page
from nvert_native.isolated import (
    NativeWorkerError,
    WorkerPolicy,
    _run_worker,
    open_isolated_document,
)

document = Path(sys.argv[1])
summary = inspect_file(str(document))
if summary.page_count != 1 or scan_page(str(document), 0):
    raise RuntimeError('installed native package failed the PDF probe')
with open_isolated_document(document.read_bytes()) as worker:
    if worker.inspect().page_count != 1 or worker.scan_page(0):
        raise RuntimeError('installed isolated worker failed the PDF probe')
try:
    _run_worker(
        [
            sys.executable,
            '-I',
            '-c',
            'data = bytearray(128 * 1024 * 1024); import time; time.sleep(1)',
        ],
        WorkerPolicy(timeout_seconds=5, max_rss_bytes=32 * 1024 * 1024),
    )
except NativeWorkerError as error:
    if error.code != 'WORKER_RSS_LIMIT':
        raise RuntimeError('installed worker did not enforce the RSS limit') from error
else:
    raise RuntimeError('installed worker did not enforce the RSS limit')
try:
    with open_isolated_document(
        document.read_bytes(), WorkerPolicy(max_memory_bytes=512 * 1024 * 1024)
    ) as worker:
        worker.inspect()
except NativeWorkerError as error:
    if error.code != 'WORKER_LIMIT_UNAVAILABLE':
        raise RuntimeError('installed worker rejected the hard limit unexpectedly') from error
    hard_memory_limit = 'unavailable'
else:
    hard_memory_limit = 'enforced'
print(json.dumps({
    'package_version': version('nvert-native'),
    'package_path': str(Path(nvert_native.__file__).resolve()),
    'extension_path': str(Path(_core.__file__).resolve()),
    'qpdf_version': summary.qpdf_version,
    'lcms_version': summary.lcms_version,
    'rss_limit': 'enforced',
    'hard_memory_limit': hard_memory_limit,
}))
"""
_LCMS_VERSION = 2200


def _sample_pdf(path: Path) -> None:
    objects = (
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 10 10]/Contents 4 0 R>>",
        b"<</Length 0>>\nstream\n\nendstream",
    )
    content = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(content))
        content.extend(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(content)
    content.extend(b"xref\n0 5\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(
        b"trailer\n<</Size 5/Root 1 0 R>>\nstartxref\n" + str(xref).encode() + b"\n%%EOF\n"
    )
    path.write_bytes(content)


def _check_archive(
    uv: str, archive: Path, root: Path, sample: Path, *, no_build_isolation: bool
) -> dict[str, object]:
    environment = root / ("wheel" if archive.suffix == ".whl" else "sdist")
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    clean_env = dict(os.environ)
    subprocess.run(  # noqa: S603 - uv has a resolved executable and receives fixed arguments
        [uv, "venv", "--python", sys.executable, str(environment)],
        cwd=root,
        env=clean_env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    install = [uv, "pip", "install", "--no-cache", "--python", str(python), "--no-deps"]
    if no_build_isolation:
        install.append("--no-build-isolation")
    subprocess.run(  # noqa: S603 - the archive path is selected from dist, not shell text
        [*install, str(archive)],
        cwd=root,
        env=clean_env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    result = subprocess.run(  # noqa: S603 - the new environment runs a fixed isolated probe
        [str(python), "-I", "-c", _PROBE, str(sample)],
        cwd=root,
        env=clean_env,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"{archive.name} probe exited {result.returncode}:\n{result.stderr}")
    record = json.loads(result.stdout)
    if not isinstance(record, dict) or any(
        not Path(str(record[key])).is_relative_to(environment.resolve())
        for key in ("package_path", "extension_path")
    ):
        raise RuntimeError("native import did not come from the installed archive")
    if record["qpdf_version"] != "12.4.3" or record["lcms_version"] != _LCMS_VERSION:
        raise RuntimeError("installed native package uses unexpected library versions")
    return {
        "archive": archive.name,
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "package_version": record["package_version"],
        "qpdf_version": record["qpdf_version"],
        "lcms_version": record["lcms_version"],
        "rss_limit": record["rss_limit"],
        "hard_memory_limit": record["hard_memory_limit"],
    }


def main() -> None:
    """Qualify wheel and sdist installations without a source checkout on sys.path."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--no-build-isolation", action="store_true")
    arguments = parser.parse_args()
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is required for archive qualification")
    dist = Path("dist").resolve()
    wheels = sorted(dist.glob("nvert_native-*.whl"))
    sdists = sorted(dist.glob("nvert_native-*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise RuntimeError("exactly one native wheel and sdist are required in dist")
    with tempfile.TemporaryDirectory(prefix="nvert-native-archives-") as directory:
        root = Path(directory)
        sample = root / "sample.pdf"
        _sample_pdf(sample)
        records = [
            _check_archive(
                uv, archive, root, sample, no_build_isolation=arguments.no_build_isolation
            )
            for archive in (*wheels, *sdists)
        ]
        if records[0]["package_version"] != records[1]["package_version"]:
            raise RuntimeError("native wheel and sdist versions disagree")
    sys.stdout.write(json.dumps({"schema_version": 1, "archives": records}, indent=2) + "\n")


if __name__ == "__main__":
    main()
