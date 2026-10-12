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
currently rejected because their data requires a separate PDF-aware scanner. Color transformation
is not implemented in this package yet.

Build prerequisites are a C++20 compiler, CMake, Ninja, pkg-config, libqpdf 12.4.2 or newer,
and Little CMS 2.19 or newer. The isolated Python build pins nanobind 2.15.0 and
scikit-build-core 1.1.1.

From the repository root, build and test with:

```bash
uv build --package nvert-native
uv run --package nvert-native --reinstall-package nvert-native --with pytest pytest -q -n 0 packages/nvert-native/tests
```
