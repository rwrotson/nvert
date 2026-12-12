# nvert

A CLI that inverts PDF color schemes **without rasterizing** content. Edits happen at the PDF object and operator level, so the output stays vector-accurate, searchable, and resolution-independent.

## Requirements

- Python 3.14+
- uv
- C++20 compiler, CMake, Ninja, pkg-config, libqpdf 12.4.3, and Little CMS 2.20

On macOS, use the same pinned source build as CI. Keep the installation prefix available while
using nvert.

```bash
brew install jpeg-turbo openssl@3 pkgconf cmake ninja
export NVERT_NATIVE_PREFIX="$HOME/.local/share/nvert/native"
CMAKE_PREFIX_PATH="$(brew --prefix jpeg-turbo):$(brew --prefix openssl@3)" \
  bash packages/nvert-native/tools/install_unix_deps.sh
export PKG_CONFIG_PATH="$NVERT_NATIVE_PREFIX/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
```

## Installation

`nvert` is not published to PyPI. Install it from the repository root:

```bash
uv tool install .
```

Release qualification is still in progress.

## Usage

```bash
nvert inspect input.pdf --report inventory.json
nvert inspect locked.pdf --password-file ./pdf-password.txt
nvert inspect locked.pdf --password-prompt
nvert invert input.pdf              # writes input_inverted.pdf next to the input
nvert invert input.pdf -o dark.pdf  # explicit output path
nvert invert input.pdf --images recolor
nvert invert input.pdf --canvas preserve
nvert invert input.pdf --pages 1,3-5
nvert background input.pdf --color '#202020'
nvert replace input.pdf --from '#FF0000' --to '#E32636'
nvert set input.pdf --target text --color '#474A51'
nvert -f json invert input.pdf      # machine-readable result on stdout
nvert invert input.pdf --dry-run --report plan.json
nvert invert input.pdf --report result.json
nvert invert input.pdf --allow-partial --report partial.json
```

| Flag | Short | Default | Effect |
|------|-------|---------|--------|
| `--output` | `-o` | Command-specific suffix | Output path |
| `--images` | — | `skip` | Leave images unchanged or explicitly `recolor` qualified images |
| `--pages` | — | all | Transform one-based page numbers and inclusive ranges |
| `--allow-partial` | — | off | Skip unsupported pages and publish a report with the partial result |
| `--dry-run` | — | off | Plan and check support without writing a PDF |
| `--report` | — | unset | Write a versioned JSON inventory, plan, or result report |
| `--overwrite` | — | off | Replace an existing output after verification |
| `--cmyk-profile` | — | unset | Supply a CMYK ICC profile from a regular file up to 4 MiB |
| `--cmyk-conversion` | — | `profile` | `formula` converts unprofiled DeviceCMYK approximately |
| `--password-file` | — | unset | Read a UTF-8 PDF password from a regular file up to 4096 bytes |
| `--password-prompt` | — | off | Read a PDF password from an interactive terminal |
| `--output-format` | `-f` | `text` | `text` (Rich) or `json` (stdout) |
| `--verbose` | `-V` | off | Sets log level to DEBUG |
| `--version` | `-v` | — | Print version and dependency list, then exit |
| `--authors` | `-A` | — | Print author contacts, then exit |

DeviceCMYK colors need a source profile: the page's `DefaultCMYK`, the document's CMYK output
intent, or `--cmyk-profile`. Without one, the request is rejected with `MISSING_SOURCE_PROFILE`.
`--cmyk-conversion formula` instead converts such colors with the ISO 32000 DeviceCMYK to DeviceRGB
formula. Viewers that convert CMYK through a profile can show different colors, so the result is
marked approximate: `"approximate": true` in JSON output and `approximate_colors` in the report.
It cannot be combined with `--cmyk-profile`, and a document profile still takes precedence.

With `--images skip`, an opaque image that covers a page keeps its colors, and a black canvas
beneath it stays hidden. The report includes only coverage proven from an unclipped image or
axis-aligned image tiles. Such pages are listed in `opaque_image_pages` in JSON output and in the
report's `background` section, together with the added canvases and recolored backgrounds.
Qualified `--images recolor` cases include 16-bit Gray/RGB images, 8-bit Lab images with
`/Decode`, 8-bit profiled CMYK images, and inline Indexed images with reusable palette colors.
Page content and Forms with their own resources can recolor inline images that name a direct
Gray, RGB, or Indexed color space in `/Resources/ColorSpace`. CMYK image formula conversion is marked approximate.
CCITT/JBIG2 inline images with an ASCIIHex, ASCII85, or RunLength wrapper can be preserved
in skip mode. Qualified 1-bit CCITT/JBIG2 Image XObjects can invert, take a neutral set color,
or replace a black or white endpoint through `/Decode` without rewriting their compressed data.

`--pages` accepts comma-separated page numbers and ranges such as `1,3-5`. The planner
checks the entire document for shared resources, then transforms only the requested pages.
If a direct color object is shared with an unselected page, the request is rejected.
Unselected pages remain unchanged.
Shading object edits currently require selecting every page.
Edits that require removing a document-wide XFA form also require selecting every page.

`--allow-partial` requires `--report`. An unsupported requested edit skips its entire page,
including content, canvas, image, and annotation edits. The planner then replans the remaining
pages and verifies the result. Shared objects that would change a skipped page cause rejection
without an output PDF. A published partial result exits with code `4`; the report lists skipped
pages and diagnostic codes. If every requested page is skipped, the published PDF is byte-identical
to the input.

Reports include hashes, operation and color policy, profile hashes, changed object references,
verification status, and diagnostic codes. They also record the input and output trailer `/ID`
pairs (the first entry is preserved) and whether each file is effectively linearized; an
incremental update leaves a linearized input nonoptimized and never relinearizes it. Span-local diagnostics include nested invocation paths
with object references and caller offsets. A successful dry run or publication requires
`--overwrite` to replace an existing report. A rejected plan writes its report only to an unused
path. If that write fails, the command returns the first planner blocker and its exit code.
If inspection fails before a plan exists, the rejection report contains a
stable diagnostic code and leaves unverified hashes and page counts as `null`. Report files
contain no document text, image samples, or credentials; early rejection reports also omit parser
error payloads. A writer or verifier failure after planning writes a redacted rejection report
when the report path was unused; an existing report is retained on failed `--overwrite` requests.

The password options are mutually exclusive and never take a password value on the command line.
The file may end with one newline. nvert can inspect qualified encrypted PDFs with credentials;
transforming a PDF that requires a nonempty password currently returns
`UNSUPPORTED_ENCRYPTION` without an output file. Files encrypted with RC4 (40- or 128-bit),
AESV2, or AESV3 that open with an empty user password are transformed, and the appended revision
is encrypted with the document's own key.

Changes to signed PDFs append a revision after the signed bytes. The signatures then cover only
the revision they signed, and a certification (DocMDP) signature becomes invalid in viewers.
For changed signed output, the CLI shows a text warning or sets `"signatures_invalidated": true`
in JSON. Dry runs and byte-identical copies leave the flag false and omit the warning. A requested
report records the signature count, the DocMDP permission, and whether a signature locks form
fields. The transform preserves widget colors in locked fields.

Diagnostics go to stderr. Exit codes: `0` success, `2` invalid invocation or destination,
`3` unsupported or malformed input, `4` verified partial output published with a report,
`5` verification failure, and `6` I/O or worker failure. With `-f json`, errors carry a stable
`code` and `message` on stderr. A PDF directory sync failure or a standalone temporary-name
cleanup failure after linking leaves the verified output visible. The diagnostic reports its path
and unconfirmed durability. JSON uses `published_path` and `durability_unconfirmed` for these
details.

Native PDF workers have a 30-second wall-clock deadline on all platforms and a separate
30-second CPU limit on POSIX. Windows uses the wall-clock deadline. By default, the 512 MiB
resident memory limit also sets the worker's memory budget. macOS enforces that budget with an
accounted malloc zone, Linux caps address space with `RLIMIT_AS` at the budget plus 1 GiB of
headroom, and Windows caps per-process committed memory with a job object. The parent checks
resident memory separately.

Shell completion: `nvert --install-completion` or `nvert --show-completion`.

## How It Works

nvert plans byte-level PDF changes, verifies preservation independently, and appends one incremental
revision. Unsupported requested edits are rejected. See `docs/architecture.md` for details and
`docs/qualification.md` for feature and viewer coverage.

## Configuration

Settings are read from `NVERT_*` environment variables and `.env`; the process environment wins. Sections are nested with `__`:

| Prefix | Controls |
|--------|----------|
| `NVERT_CONSOLE__*` | Rich console (width, colors, markup, quiet mode) |
| `NVERT_LOG__*` | Log levels, console renderer, log directory, file rotation |

```env
NVERT_LOG__LEVEL=DEBUG
NVERT_LOG__FORMAT=json
```

See `.env.example` and the generated configuration page in the documentation.

## Development

```bash
uv sync --all-groups --no-group qa --locked
uv run pre-commit install

uv run poe quick       # lint, import contracts, and type checking during development
uv run poe check       # Python and C++ quality gates, root and native tests, coverage, sanitizers
uv run poe native-test # rebuild nvert-native and run its binding and worker tests
uv run poe fmt
uv run poe test-fast
uv run poe docs
uv run poe audit
uv run --group qa poe release-matrix
uv build --package nvert-native && uv build --package nvert
uv run --no-sync python packages/nvert-native/tools/application_qualification.py
```

Or run the tools directly:

```bash
uv run pytest
uv run pytest tests/path/to/test.py
```

## Docs

```bash
uv run --group docs properdocs serve
uv run --group docs properdocs build
```

Source is in `docs/`. ProperDocs generates the API reference from public docstrings. The release workflow deploys the site to GitHub Pages.

## Project Structure

```
src/
└── nvert/
    ├── main.py              # entry point
    ├── cli/
    │   ├── app.py           # root Typer group and global options
    │   ├── context.py       # AppContext stored in ctx.obj
    │   ├── errors.py        # PdfError diagnostics → stderr message and exit code
    │   ├── callbacks/       # eager option callbacks (--version, --authors)
    │   └── commands/
    │       └── pdf.py       # inspect and color commands
    ├── config/              # Settings with console and log sections
    ├── services/            # use cases; no Typer, Rich, or settings
    │   └── pdf/             # planner, writer, and verifier
    └── utils/               # console, logging, output, metadata helpers
```

## Versioning & Changelog

Commits follow [Conventional Commits](https://www.conventionalcommits.org/), enforced by a `commit-msg` hook.

```bash
uv run cz bump
uv run cz changelog --dry-run
```

## CI/CD

`.github/workflows/ci.yml` runs on every push or pull request to `main` and `dev`. It runs format and
lint checks, import contracts, strict mypy, tests with a 95% combined statement and branch coverage
gate, a lowest-dependency test job, package and docs builds, pip-audit, and trivy.
`.github/workflows/release.yml` deploys the docs to GitHub Pages on `v*` tags.

## Author

Igor Lashkov — igorlashkov23@gmail.com
