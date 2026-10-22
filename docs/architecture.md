# Architecture

The command is a thin adapter: it reads arguments, calls a use case, and renders its result. Use cases do not know about Typer, Rich, or configuration.

| Layer | Location | Responsibility | May import |
| --- | --- | --- | --- |
| Services | `nvert/services/` | Use cases, document processors, result types, and `ServiceError` subclasses | Services, pikepdf, and the standard library |
| CLI | `nvert/cli/` | Typer app, options, `AppContext`, error reporting, output | All layers except pikepdf |
| Configuration | `nvert/config/` | `Settings` with defaults in code, loaded from `NVERT_*` and `.env` | Pydantic and the standard library |
| Utilities | `nvert/utils/` | Console, logging, output, stdin, metadata helpers | Configuration and third-party libraries |
| Entry point | `nvert/main.py` | Validate configuration, set up logging, run the app | All layers except pikepdf |

import-linter checks these boundaries with `uv run poe lint-imports`; the contracts are in `pyproject.toml`.

## An invocation through the layers

1. `main()` loads `Settings`. Invalid configuration is printed to stderr and exits with code 2. It then configures logging from `settings.log`.
2. The app has a single command, so Typer runs it as the root command (`nvert INPUT`). The command calls `init_app_context()`, which stores an `AppContext` (settings, console, output format) in `ctx.obj` and applies `--verbose`.
3. The command calls `run_invert()` in `services/invert.py`. It checks the input, picks a processor by file extension from `services/registry.py`, and computes the default output path.
4. The processor writes the inverted document, or the use case raises a `ServiceError` subclass for an expected failure.
5. The command renders the `InvertResult` with `render_output()`: JSON on stdout for `--output-format json`, Rich text otherwise.

## Errors and exit codes

`ServiceErrorCommand` (`cli/errors.py`) catches `ServiceError`, writes the message to stderr, and exits with the error's `exit_code`. With `--output-format json` the message is a JSON object, so stdout stays empty:

```json
{"error": {"type": "UnsupportedFormatError", "message": "unsupported format '.docx'; supported: .pdf"}}
```

| Error | Exit code | Raised when |
| --- | --- | --- |
| `InputNotFoundError` | 1 | The input path is not a file |
| `DocumentError` | 1 | The document cannot be parsed or the output cannot be written |
| `UnsupportedFormatError` | 2 | No processor is registered for the extension |
| `InvalidInputError` | 2 | Base class for invalid input, the same code as Click usage errors |

Unexpected exceptions are not caught and keep their traceback.

## PDF inversion

`PdfProcessor` (`services/pdf/processor.py`) opens the file with pikepdf, which handles parsing, cross-references, encryption, and stream compression. nvert only rewrites color data:

- `pdf/content.py` patches parsed content stream instructions. Device operators (`g`, `rg`, `k` and their stroke variants) are inverted directly. `sc`/`scn` values are inverted only when the color space selected by `cs`/`CS` is Gray, RGB, CMYK, CalGray, CalRGB, or Lab; others are logged and left unchanged. Each stream starts in DeviceGray, as the PDF specification requires. Inline images pass through.
- CMYK is inverted through RGB (`services/color.py`): a per-component complement `(1−c, 1−m, 1−y, 1−k)` turns black into over-saturated color.
- `pdf/images.py` handles image XObjects by mode: `decode` swaps each `/Decode` range pair; `pixels` complements every bit of the decoded samples (valid for 1, 8, and 16 bits per component) and falls back to `decode` for streams qpdf cannot decode, such as JPEG. Image masks are stencils and are left alone.
- Pages get a black rectangle covering the media box before their content, since the white paper is not drawn and would otherwise stay white.
- Form XObjects are patched like page content, and their resources are visited recursively. Indirect XObjects are tracked by object number, so a form shared by several pages is inverted once.

## V2 color transformation

The V2 engine in `services/pdf_v2/` replaces whole-document rewriting with verifiable incremental
edits. It is a service-level API; the CLI still runs the V1 processor above.

1. `inspect_bytes` builds an inventory with independent readers (pyHanko and pypdf) and rejects
   malformed, signed-only, or oversized input.
2. `native.interpret_document` runs the C++ interpreter of `nvert-native` in bounded worker
   processes. It returns each page's lexical spans, color instructions, paint uses, and blockers;
   it is the only module that imports `nvert_native`.
3. `plan_transform` resolves device, calibrated, ICCBased, Indexed, Separation, DeviceN, and
   tiling-pattern colors in their resource contexts. CMYK colors require a source profile from
   DefaultCMYK, an output intent, or the transform policy; tint functions are evaluated for
   Separation and DeviceN. Selected DeviceGray and DeviceRGB shadings use affine rewrites of
   functions or mesh `/Decode` pairs; other shading cases have explicit blockers. The planner
   applies `Invert`, `Replace`, `SetColor`, or `Background` to the paint uses a `PaintSelector`
   chooses and plans byte patches:
   changed numeric operands, explicit setters for implicit colors, or local set and restore pairs.
   Any blocker rejects the whole plan with stable codes. Form XObjects, soft-mask groups, Type 3
   glyphs, and tiling-pattern cells run as invocations of their page; `routing.py` edits a shared
   stream in place when its uses agree and otherwise routes a use to a clone through a
   copy-on-write `/Resources` dictionary.
   `background.py` classifies each page from the interpreter's geometry facts: an explicit
   background is a provable opaque rectangle fill as the first mark, an implicit one is the
   viewer canvas, and a covering mark that cannot be proven is ambiguous. `Invert` adds a black
   canvas stream before the page contents unless `canvas="preserve"`; `Background` recolors a
   proven background or adds a canvas of its color, and rejects an ambiguous page.
   Shading and function edits are planned as object revisions, and shading patterns follow the
   path or text selection of the paint that uses them.
   With `TransformPolicy(images="recolor")`, `images.py` recolors qualified Image XObject samples
   and `inline_images.py` recolors qualified inline image data that `scan.cc` located. The default
   `images="skip"` keeps image bytes. `annotations.py` recolors typed annotation and Widget color
   entries (`/C`, `/IC`, `/MK`, `/DA`), and `appearances.py` recolors simple painted appearance
   streams. One `IndependentContentDecoder` serves every planning stage.
4. `apply_transform` appends one incremental revision, verifies it, and publishes it atomically.
   `verify_transform` checks that only the planned bytes changed and, independently with pypdf,
   that every paint has the color the operation requires while all other instructions are equal.
   `verify_images.py`, `verify_inline.py`, and `verify_annotations.py` check image pixels, inline
   image data, and annotation colors with the verifier's own color model in `verify_common.py`,
   including that every qualified image the operation changes was revised. An import-linter
   contract keeps these modules from importing the planner's image and annotation modules; both
   sides share only syntax in `inline_syntax.py`, `appearance_syntax.py`, and `pixels.py`.
   `verify_background.py` repeats the background classification independently, so a canvas is
   accepted only on pages that need one and only as an isolated MediaBox fill.

## Adding a document format

Implement the `DocumentProcessor` protocol (`services/base.py`) in a new package under `services/`, register it there with `register("ext", MyProcessor)`, and import the package in `services/invert.py` next to `nvert.services.pdf`. Raise `DocumentError` for unreadable documents.
