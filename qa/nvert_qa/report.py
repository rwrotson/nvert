import argparse
import hashlib
import html
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np
from PIL import Image

from nvert_qa.corpus.store import canonical_json, write_atomic
from nvert_qa.engines import RenderedPage

_FAILURES = {"FAIL", "CRASH", "TIMEOUT"}


def save_images(
    root: Path, key: str, original: RenderedPage, output: RenderedPage
) -> dict[str, str]:
    """Save local original, output, expected, and heatmap images for a failure."""
    folder = root / "artifacts" / key
    folder.mkdir(parents=True, exist_ok=True)
    original_image = Image.fromarray(original.rgba)
    output_image = Image.fromarray(output.rgba)
    if original.rgba.shape == output.rgba.shape:
        delta = np.abs(original.rgba.astype(np.int16) - output.rgba.astype(np.int16))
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
    original_image.save(folder / names["expected"])
    Image.fromarray(heat).save(folder / names["heatmap"])
    return {name: str(Path("artifacts") / key / filename) for name, filename in names.items()}


def _failure_key(record: dict[str, object]) -> tuple[object, ...]:
    return tuple(
        record.get(name) for name in ("file_sha256", "page", "check", "tier", "engine", "dpi")
    )


def _load_jsonl(path: Path) -> list[dict[str, object]]:
    records = []
    for line in path.read_bytes().splitlines():
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError("run record is not an object")
        records.append(value)
    return records


def build_report(run_path: Path, previous_path: Path | None = None) -> dict[str, object]:
    """Summarize a local run and highlight failures absent from the previous run."""
    records = _load_jsonl(run_path)
    previous = _load_jsonl(previous_path) if previous_path is not None else []
    old_failures = {
        _failure_key(item)
        for item in previous
        if item.get("kind") != "file_end" and item.get("status") in _FAILURES
    }
    counts = Counter(str(item.get("status")) for item in records if item.get("kind") == "page")
    new_failures = [
        item
        for item in records
        if item.get("kind") != "file_end"
        and item.get("status") in _FAILURES
        and _failure_key(item) not in old_failures
    ]
    summary: dict[str, object] = {
        "schema_version": 1,
        "run": run_path.name,
        "counts": dict(sorted(counts.items())),
        "new_failures": len(new_failures),
    }
    write_atomic(run_path.with_suffix(".summary.json"), canonical_json(summary))
    rows = []
    for item in records:
        if item.get("kind") == "file_end":
            continue
        key = _failure_key(item)
        css = "new" if item.get("status") in _FAILURES and key not in old_failures else ""
        detail = ""
        artifacts = item.get("artifacts")
        if isinstance(artifacts, dict):
            links = [
                f'<a href="{html.escape(str(path), quote=True)}">{html.escape(str(name))}</a>'
                for name, path in artifacts.items()
            ]
            detail = " ".join(links)
        cells = [
            str(item.get(name, ""))
            for name in ("file_sha256", "page", "check", "tier", "engine", "dpi", "status", "code")
        ]
        rows.append(
            f'<tr class="{css}">'
            + "".join(f"<td>{html.escape(cell)}</td>" for cell in cells)
            + f"<td>{detail}</td></tr>"
        )
    body = (
        "<!doctype html><meta charset='utf-8'><title>nvert QA</title>"
        "<style>body{font:14px sans-serif}table{border-collapse:collapse}"
        "td,th{border:1px solid #ccc;padding:4px}.new{background:#ffdddd}</style>"
        f"<h1>nvert QA: {html.escape(run_path.name)}</h1>"
        f"<p>New failures: {len(new_failures)}</p>"
        "<table><tr><th>SHA-256</th><th>Page</th><th>Check</th><th>Tier</th>"
        "<th>Engine</th><th>DPI</th><th>Status</th><th>Code</th><th>Images</th></tr>"
        + "".join(rows)
        + "</table>"
    )
    write_atomic(run_path.with_suffix(".html"), body.encode())
    return summary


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
