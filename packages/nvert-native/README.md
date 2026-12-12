# nvert native reader

This workspace package exposes a bounded Python interface to libqpdf and Little CMS 2.
The `inspect_file(path)` record reports PDF version, page count, an approximate indirect-object
count, encryption status, and native library versions. `scan_stream()` decodes a referenced stream
and returns read-only token records with exact decoded byte offsets and raw bytes, including
whitespace and comments. `scan_page_contents()` scans the ordered `Contents` streams as one
logical sequence while keeping each span's original stream reference and offset. It rejects
non-whitespace tokens that cross stream boundaries. `ScanPolicy` supplies default limits of 4 MiB
decoded content, 250,000 tokens, and 64 content streams per page through `scan_page()` and
`scan_object_stream()`. The lower-level functions accept explicit limits. Inline images are
currently rejected because their data requires a separate PDF-aware scanner.

`interpret_document_pages(path, pages, policy)` interprets each page's graphics state. It returns
the page's lexical spans, every color-setting instruction (`g`, `rg`, `k`, `cs`, `sc`, `scn`, and
their stroking forms) with its operand spans and the instruction that selected the current color
space, every paint use (path fill or stroke, text by rendering mode, image-mask stencil) with the
color instructions that define its fill and stroke colors, and page blockers with stable codes.
Index `-1` means the initial DeviceGray black. The interpreter records device, calibrated,
ICCBased, Indexed, Separation, DeviceN, and tiling-pattern colors. The `nvert` PDF service resolves
their screen colors and converts DeviceCMYK paints through a source profile or, when requested, the
ISO 32000 formula. Blockers cover unsupported color spaces and patterns, shadings, unqualified
inline images, unknown operators
outside `BX`/`EX`, missing resources, and invalid content; at most 64 are recorded per page while
`blocker_count` counts all of them. `InterpretPolicy` adds a 256-entry graphics-state and operand
nesting limit and a 4,096-operand stack limit to `ScanPolicy`. `IsolatedDocument.interpret_pages()`
runs interpretation in workers of at most 32 pages each and validates every returned record.

`nvert_native.isolated.scan_bytes_isolated(source, page_index, policy)` runs a page scan from PDF
bytes in a separate process and returns validated immutable span records. The path variant,
`scan_page_isolated(path, page_index, policy)`, first reads a bounded snapshot; the worker opens
only a private copy, so changes to the original path after that read cannot affect the scan.
`WorkerPolicy` adds a 128 MiB input limit and a 64 MiB serialized-result limit to `ScanPolicy`.
The parent enforces a wall-clock deadline of 30 seconds by default (`timeout_seconds`).
POSIX workers also set `RLIMIT_CPU` with a soft limit of `max_cpu_seconds` (30 seconds by
default) and a hard limit one second higher. If setting it fails, the worker returns
`WORKER_LIMIT_UNAVAILABLE`. Windows uses the parent's wall-clock deadline for timeouts.
The worker checks the snapshot SHA-256 before scanning, and the parent checks the hash returned
with the spans. Worker crashes, CPU or wall-time limits, native rejections, and malformed
responses raise `NativeWorkerError` with a code. The V2 service uses the isolated worker for
scanning and interpretation. The parent also rejects unknown token kinds, empty spans,
noncontiguous per-stream offsets,
and results exceeding the stream-count limit. Repeated references to one content stream remain
valid and restart that stream's offsets at zero.

An explicit `max_memory_bytes` sets the worker's memory budget. Its default of `None` falls
back to `max_rss_bytes` (512 MiB by default). Setting both to `None` disables both memory
checks. The worker applies the budget with a platform-specific mechanism.

- macOS uses an accounted malloc zone for allocations by libqpdf, Little CMS, and large Python
  objects.
- Linux sets `RLIMIT_AS` to the budget plus 1 GiB of address-space headroom for the interpreter,
  shared libraries, and allocator reservations.
- Windows sets a per-process committed memory limit in a job object.

A worker that cannot apply its budget returns `WORKER_LIMIT_UNAVAILABLE`. A caught allocation
failure returns `WORKER_MEMORY_LIMIT`. Independently, the parent uses `max_rss_bytes` to check
live resident memory via `proc_pidinfo` on macOS, `/proc/<pid>/status` on Linux, and the working
set on Windows. On macOS and Linux it also checks peak RSS at worker exit when `wait4` is
available. The parent reports an exceeded RSS limit as `WORKER_RSS_LIMIT`.

The installed-archive qualification requires `WORKER_RSS_LIMIT` from a child that exceeds a
32 MiB RSS limit. It separately records whether an isolated PDF inspection succeeds with a
512 MiB worker memory budget or reports `WORKER_LIMIT_UNAVAILABLE`.

`open_isolated_document(source, policy)` keeps one private snapshot for sequential scans of many
pages. Its `inspect()` method obtains structural counts in a bounded worker, and `scan_page()`
starts a fresh worker for each page. The parent validates the typed summary and clears the
previous result before every call. The snapshot is deleted when the context closes.

Build prerequisites are a C++20 compiler, CMake, Ninja, pkg-config, libqpdf 12.4.3,
and Little CMS 2 with `pkg-config` version 2.20. The isolated Python build pins nanobind 2.15.0 and
scikit-build-core 1.1.1.

On Windows, set `NVERT_NATIVE_PREFIX` to the absolute installation prefix containing both
libraries. The extension searches its `bin` directory for DLLs.

The C++ sources follow the Google C++ Style Guide. From the repository root, `uv run poe cpp-check`
checks formatting with clang-format, lints with cpplint and clang-tidy, runs the GoogleTest suite
in `tests/cpp/` with source-based coverage thresholds (lines 98%, branches 95%, functions 100%),
and runs it again under AddressSanitizer and UndefinedBehaviorSanitizer. GoogleTest 1.17.0 is
downloaded by CMake with a pinned SHA-256 only when `NVERT_NATIVE_TESTS` is enabled.

From the repository root, build and test with:

```bash
uv build --package nvert-native
uv build --package nvert
uv run --no-sync python packages/nvert-native/tools/archive_qualification.py
uv run --no-sync python packages/nvert-native/tools/application_qualification.py
uv run --package nvert-native --reinstall-package nvert-native --with pytest pytest -q -n 0 packages/nvert-native/tests
uv run --locked --package nvert-native python packages/nvert-native/tools/qualification.py
```

The qualification command prints the native package version, pinned Python build requirements,
default `ScanPolicy` and `WorkerPolicy` resource limits, and SHA-256 hashes for the installed
extension, the libqpdf and Little CMS shared libraries selected by `pkg-config`, and the sdist and
wheel in `dist/`. It records the installed libraries' license-file hashes and declared SPDX IDs,
verifies that both archives contain the package's MIT license, and records that no ICC profiles are
bundled. Embedded and user-supplied profiles are identified by hash in transformation reports.
It also verifies that the wheel contains the tested extension. CI saves the JSON record and
distribution archives as a run artifact.

The archive qualification command creates separate temporary environments for the wheel and
source archive, installs each archive, and checks direct and isolated inspection of a minimal PDF
outside the source checkout. It records archive hashes, runtime library versions, and worker memory
limit results.
The source archive needs its pinned build requirements available to uv. For an offline local run,
`--no-build-isolation` uses build requirements supplied through the environment.

The application qualification installs the native wheel with each `nvert` archive in a fresh
environment outside the checkout. It verifies that both imported packages came from those
archives, then runs the installed CLI's `inspect`, `invert`, `background`, `replace`, and `set`
commands. It checks verified incremental output and independently reads preserved text, links,
metadata, and page geometry. It also checks dry-run, page-atomic partial publication, and strict
rejection exit codes and reports. CI resolves the application's runtime dependencies in each
environment. For an offline local run, `--reuse-current-dependencies --no-build-isolation` uses
dependencies and build requirements already available to the invoking environment.

To measure an optional local PDF corpus without committing documents or content, run:

```bash
uv run --package nvert-native python packages/nvert-native/tools/corpus_probe.py test_files/*.pdf
uv run --package nvert-native python packages/nvert-native/tools/corpus_probe.py --isolated test_files/*.pdf
```

`--isolated` reads each PDF once, scans every page in a separate worker, and fails if any page is
rejected. Add `--verify-noop` to publish temporary byte-identical copies through both the comment
probe and content-revision no-op APIs. Each JSON record includes `noop_checks`, any
`noop_rejections`, and their combined `noop_verified` result; this optional check requires the
root `nvert` package.
Use `--max-pages-per-file N` for a bounded sample of each document. The record keeps the full
`pages` count and reports `pages_selected`, `pages_scanned`, page `rejections`, and any
`file_rejection` separately. A rejected file does not prevent later inputs from being measured.

The probe prints one JSON record per input with its position, SHA-256, page count, scanned-page
count, maximum decoded page bytes and token count, and rejection-code counts. Maxima exclude
rejected pages.

The parent reads at most `max_result_bytes + 1` bytes from each worker result and rejects an
oversized file before JSON parsing. It checks each span's declared decoded length and base64 size
against the remaining page budget before decoding that span.
