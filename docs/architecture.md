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
2. The root Typer callback stores an `AppContext` (settings, console, output format) in `ctx.obj` and applies `--verbose`.
3. An explicit command calls the V2 inspector, planner, and publisher. V1 services remain available to direct callers but are not a CLI fallback.
   `cli/credentials.py` reads an optional password file or terminal prompt and passes the value
   only through `InspectionPolicy`.
4. The planner returns an edit plan or blockers. The publisher checks the output independently before atomic publication.
   With `--pages`, the planner keeps every page in shared-resource routing and edits only selected
   pages; the verifier checks unselected pages against their original colors. With
   `--allow-partial`, page-local blockers remove entire pages before replanning; global resource
   blockers still reject the request.
5. The command renders a result with `render_output()`: JSON on stdout for `--output-format json`, Rich text otherwise.

## Errors and exit codes

`PdfV2ErrorGroup` (`cli/errors.py`) catches V2 errors and writes a stable diagnostic to stderr. With `--output-format json`, stdout stays empty on error:

```json
{"error": {"code": "MALFORMED_INPUT", "message": "..."}}
```

| Exit code | Meaning |
| --- | --- |
| 0 | Complete transformation or verified no-op |
| 2 | Invalid invocation or destination |
| 3 | Unsupported or malformed input; no output |
| 5 | Verification failure; no output |
| 6 | I/O or worker failure; no output |

Unexpected exceptions are not caught and keep their traceback.

## V2 color transformation

The V2 engine in `services/pdf_v2/` makes verifiable incremental edits. The explicit CLI commands
use this engine. The retained V1 processor is not used by the CLI.

1. `inspect_bytes` builds an inventory with independent readers (pyHanko and pypdf) and rejects
   malformed or oversized input. It records embedded signatures, which a published revision no
   longer covers, and tolerates only byte-checked benign xref quirks (`readers.py`).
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
   path or text selection of the paint that uses them; a direct shading inside a shading pattern
   is revised through its pattern. `blends.py` swaps each non-normal blend mode of inverted
   content for its inversion dual (Multiply and Screen, Darken and Lighten, ColorDodge and
   ColorBurn; the other separable and the non-separable modes are their own duals) in an
   indirect ExtGState or in the `/Resources` of the Form or appearance stream that holds a direct
   one. Other operations keep blend modes; Difference, SoftLight, Exclusion, blend modes in
   subtractive groups, and inversions that keep the canvas or select only some paints are blocked.
   With `TransformPolicy(images="recolor")`, `images.py` recolors qualified Image XObject samples
   and `inline_images.py` recolors qualified inline image data that `scan.cc` located. The default
   `images="skip"` keeps image bytes. `annotations.py` recolors typed annotation and Widget color
   entries (`/C`, `/IC`, `/MK`, `/DA`) and rich text (`/DS`, `/RC`, `/RV`). Under
   `/NeedAppearances true` widgets also obey the rules for viewer-drawn colors; a static XFA form
   is removed when a changed document keeps its AcroForm fields; a widget with an appearance that
   no field tree registers is a static annotation. Actions and scripts are accepted unless a
   script names colors, icons, or rich text, or builds code at run time. The native interpreter runs every annotation appearance
   stream after the page content as an `appearance` invocation with its own resources and default
   state, so the page planner edits appearances like Forms. One `IndependentContentDecoder` serves
   every planning stage.
4. `apply_transform` appends one incremental revision, verifies it, and publishes it atomically.
   `verify_transform` checks that only the planned bytes changed and, independently with pypdf,
   that every paint has the color the operation requires while all other instructions are equal.
   `verify_images.py`, `verify_inline.py`, and `verify_annotations.py` check image pixels, inline
   image data, and annotation colors with the verifier's own color model in `verify_common.py`,
   including that every qualified image the operation changes was revised. An import-linter
   contract keeps these modules from importing the planner's image and annotation modules; both
   sides share only syntax in `inline_syntax.py`, `appearance_syntax.py` (default appearance
   strings), `rich_text_syntax.py` (CSS colors in rich text), `action_syntax.py` (action and
   script checks), `blend_syntax.py` (blend mode duals), and `pixels.py`.
   `verify_background.py` repeats the background classification independently, so a canvas is
   accepted only on pages that need one and only as an isolated MediaBox fill.
5. `report.py` serializes inspection, dry-run, rejection, and verified publication records. The
   publisher returns the verifier's changed-object inventory for the result report. PDF and report
   files are published individually with temporary files; if reporting fails after PDF publication,
   the previous output and report are restored. An inspection error before planning produces a
   rejection report with unverified input facts set to `null` and no parser payload. Span-local
   planner blockers carry invocation frames from validated native page records. A failed planned
   publication writes a redacted rejection report only when it cannot replace a previous report;
   a report-write failure keeps the original transform error and rolls back published files.

## Adding a document format

Implement the `DocumentProcessor` protocol (`services/base.py`) in a new package under `services/`, register it there with `register("ext", MyProcessor)`, and import the package in `services/invert.py` next to `nvert.services.pdf`. Raise `DocumentError` for unreadable documents.
