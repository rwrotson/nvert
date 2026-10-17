import argparse
import hashlib
import html
import json
import os
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from numpy.typing import NDArray
from PIL import Image

from nvert_qa.corpus.store import canonical_json, write_atomic
from nvert_qa.engines import RenderedPage

_FAILURES = {"FAIL", "CRASH", "TIMEOUT", "ENGINE_MISMATCH", "UNSTABLE", "RENDER_UNAVAILABLE"}
_LISTED_FLAGS = ("FONT_SUBSTITUTION", "DPI_REDUCED")


def save_images(
    root: Path,
    key: str,
    original: RenderedPage,
    output: RenderedPage,
    expected: NDArray[np.uint8] | None = None,
) -> dict[str, str]:
    """Save local original, output, expected, and heatmap images for a failure."""
    folder = root / "artifacts" / key
    folder.mkdir(parents=True, exist_ok=True)
    original_image = Image.fromarray(original.rgba)
    output_image = Image.fromarray(output.rgba)
    target = original.rgba if expected is None else expected
    actual = output.rgba[:, :, : target.shape[2]]
    if target.shape == actual.shape:
        delta = np.abs(target.astype(np.int16) - actual.astype(np.int16))
        heat = np.clip(np.max(delta, axis=2) * 4, 0, 255).astype(np.uint8)
    else:
        heat = np.full(original.rgba.shape[:2], 255, dtype=np.uint8)
    names = {
        "original": "original.png",
        "output": "output.png",
        "expected": "expected.png",
        "heatmap": "heatmap.png",
    }
    original_image.save(folder / names["original"])
    output_image.save(folder / names["output"])
    Image.fromarray(target).save(folder / names["expected"])
    Image.fromarray(heat).save(folder / names["heatmap"])
    return {name: str(Path("artifacts") / key / filename) for name, filename in names.items()}


def _failure_key(record: dict[str, object]) -> tuple[object, ...]:
    return tuple(
        record.get(name) for name in ("file_sha256", "page", "check", "tier", "engine", "dpi")
    )


def _iter_jsonl(path: Path) -> Iterator[dict[str, object]]:
    with path.open("rb") as stream:
        for line in stream:
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("run record is not an object")
            yield value


@dataclass
class _ReportTotals:
    counts: Counter[str] = field(default_factory=Counter)
    tier_counts: Counter[str] = field(default_factory=Counter)
    rejections: Counter[str] = field(default_factory=Counter)
    document_counts: Counter[str] = field(default_factory=Counter)
    document_rejections: Counter[str] = field(default_factory=Counter)
    file_counts: Counter[str] = field(default_factory=Counter)
    identities: dict[bytes, object] = field(default_factory=dict)
    listed: dict[str, set[str]] = field(
        default_factory=lambda: {name: set() for name in ("UNSTABLE", *_LISTED_FLAGS)}
    )
    new_failures: int = 0
    lock_sha256: object = None

    def add(self, item: dict[str, object], old_failures: set[tuple[object, ...]]) -> None:
        if self.lock_sha256 is None:
            self.lock_sha256 = item.get("lock_sha256")
        kind, status = item.get("kind"), str(item.get("status"))
        if kind == "page":
            self._add_page(item, status)
        elif kind == "document":
            self.document_counts[f"{item.get('check')}:{status}"] += 1
            if status == "REJECTED":
                self.document_rejections[f"{item.get('check')}:{item.get('code')}"] += 1
        elif kind == "file_end":
            self.file_counts[status] += 1
        if kind != "file_end":
            self._add_outcome(item, status, old_failures)

    def _add_outcome(
        self, item: dict[str, object], status: str, old_failures: set[tuple[object, ...]]
    ) -> None:
        if status == "REJECTED":
            self.rejections[str(item.get("code"))] += 1
        if status in _FAILURES and _failure_key(item) not in old_failures:
            self.new_failures += 1

    def _add_page(self, item: dict[str, object], status: str) -> None:
        self.counts[status] += 1
        self.tier_counts[f"{item.get('tier')}:{status}"] += 1
        identity = item.get("engine_identity")
        if isinstance(identity, dict):
            self.identities[canonical_json(identity)] = identity
        key = f"{item.get('file_sha256')} p{item.get('page')} {item.get('dpi')}dpi"
        if status == "UNSTABLE":
            self.listed["UNSTABLE"].add(key)
        for flag in _LISTED_FLAGS:
            if flag in _flags(item):
                self.listed[flag].add(key)

    def summary(self, run_path: Path) -> dict[str, object]:
        return {
            "schema_version": 1,
            "run": run_path.name,
            "lock_sha256": self.lock_sha256,
            "counts": dict(sorted(self.counts.items())),
            "tier_counts": dict(sorted(self.tier_counts.items())),
            "rejections": dict(sorted(self.rejections.items())),
            "files": dict(sorted(self.file_counts.items())),
            "documents": dict(sorted(self.document_counts.items())),
            "document_rejections": dict(sorted(self.document_rejections.items())),
            "engine_identities": [self.identities[key] for key in sorted(self.identities)],
            "pages": {name: len(keys) for name, keys in self.listed.items()},
            "new_failures": self.new_failures,
        }


def _write_html(
    run_path: Path,
    listed: dict[str, set[str]],
    new_failures: int,
    old_failures: set[tuple[object, ...]],
) -> None:
    target = run_path.with_suffix(".html")
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=target.parent, delete=False
    ) as output:
        temporary = Path(output.name)
        try:
            output.write(
                "<!doctype html><meta charset='utf-8'><title>nvert QA</title>"
                "<style>body{font:14px sans-serif}table{border-collapse:collapse}"
                "td,th{border:1px solid #ccc;padding:4px}.new{background:#ffdddd}</style>"
                f"<h1>nvert QA: {html.escape(run_path.name)}</h1>"
                f"<p>New failures: {new_failures}</p>"
            )
            for name, keys in listed.items():
                output.write(_page_section(name, sorted(keys)))
            output.write(
                "<table><tr><th>SHA-256</th><th>Page</th><th>Check</th><th>Tier</th>"
                "<th>Engine</th><th>DPI</th><th>Status</th><th>Code</th><th>Images</th></tr>"
            )
            for item in _iter_jsonl(run_path):
                if item.get("kind") != "file_end":
                    output.write(_html_row(item, old_failures))
            output.write("</table>")
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def build_report(run_path: Path, previous_path: Path | None = None) -> dict[str, object]:
    """Summarize a local run and highlight failures absent from the previous run."""
    old_failures = (
        {
            _failure_key(item)
            for item in _iter_jsonl(previous_path)
            if item.get("kind") != "file_end" and item.get("status") in _FAILURES
        }
        if previous_path is not None
        else set()
    )
    totals = _ReportTotals()
    for item in _iter_jsonl(run_path):
        totals.add(item, old_failures)
    summary = totals.summary(run_path)
    write_atomic(run_path.with_suffix(".summary.json"), canonical_json(summary))
    _write_html(run_path, totals.listed, totals.new_failures, old_failures)
    return summary


def _flags(item: dict[str, object]) -> tuple[str, ...]:
    flags = item.get("flags")
    return tuple(str(flag) for flag in flags) if isinstance(flags, list | tuple) else ()


def _html_row(item: dict[str, object], old_failures: set[tuple[object, ...]]) -> str:
    key = _failure_key(item)
    css = "new" if item.get("status") in _FAILURES and key not in old_failures else ""
    detail = ""
    artifacts = item.get("artifacts")
    if isinstance(artifacts, dict):
        detail = " ".join(
            f'<a href="{html.escape(str(path), quote=True)}">{html.escape(str(name))}</a>'
            for name, path in artifacts.items()
        )
    cells = [
        str(item.get(name, ""))
        for name in ("file_sha256", "page", "check", "tier", "engine", "dpi", "status", "code")
    ]
    return (
        f'<tr class="{css}">'
        + "".join(f"<td>{html.escape(cell)}</td>" for cell in cells)
        + f"<td>{detail}</td></tr>"
    )


def _page_section(name: str, keys: list[str]) -> str:
    entries = "".join(f"<li>{html.escape(key)}</li>" for key in keys) or "<li>none</li>"
    return f"<h2>{html.escape(name)} ({len(keys)})</h2><ul>{entries}</ul>"


def artifact_key(*parts: object) -> str:
    """Make a safe local artifact directory name from one page check."""
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:24]


def main() -> None:
    """Build local HTML and JSON summaries for a corpus run."""
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    try:
        summary = build_report(args.run, args.previous)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"REPORT_INVALID: {error}", file=sys.stderr)  # noqa: T201 - local CLI diagnostic
        raise SystemExit(1) from error
    print(json.dumps(summary, sort_keys=True))  # noqa: T201 - local CLI summary


if __name__ == "__main__":
    main()
