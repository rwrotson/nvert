# PDF V2: precise color editing with verifiable preservation

## 1. Status and handoff

This is the implementation specification for a new PDF engine. It is intended to be sufficient for
an engineer or coding agent starting without the planning conversation.

- Status: Stages 1, 1b, 1c, 2, 3, 4, 5, and 6 complete; Stage 5 retains the documented
  CalGray renderer exception; Stage 7 is in progress.
- Research and repository handoff date: 2026-10-10.
- The existing V1 implementation is not an architectural foundation or a correctness oracle.
- Preserve the repository's CLI, configuration, logging, typing, testing, and dependency conventions
  where they do not conflict with this design. Read `AGENTS.md` before every implementation stage.
- Implement one stage at a time. Update the progress table and evidence in this document, run the
  applicable checks, and pause at the stage boundary. Do not create commits on the user's behalf.
- The first implementation stage is Stage 1 in Section 12, not the color transformer.

The product must edit PDF objects and content instructions directly. It must preserve text,
fonts, geometry, pagination, and document behavior, subject only to the explicit exceptions below.
There must be no silent rasterization, flattening, blend-mode inversion, or reconstruction from a
renderer display list.

### 1.1 Accepted user decisions

These decisions were explicitly agreed during planning. They do not need to be asked again.

| Topic | Decision |
| --- | --- |
| Local color state | Color-setting and color-restoring operators may be inserted when changing existing operands alone cannot isolate the requested paint. |
| Missing background | A page-background fill may be added when the apparent white background is the viewer canvas. This is an explicit exception to the prohibition on adding painted elements. |
| Images | Preserve image pixel content by default. Offer an explicit option to recolor images. |
| Color meaning | User hex colors and inversion use screen sRGB, with source color profiles respected. An unknown required profile or a nonreproducible transformation is a blocker. |
| Resource sharing | Minimal resource clones and new ICC resources are allowed when necessary to isolate uses and represent the intended color. |
| Unsupported content | Reject the complete requested operation by default. An explicit partial-processing option may produce a partial result with a report. |
| Inversion and canvas | Inversion makes an implicit white canvas black by default. Provide an option to preserve the canvas. |
| PDF version | Automatically raise the effective PDF version by the minimum needed for introduced features and the mechanism used to declare that version. |
| External corpus | Build a large local corpus from engine test suites (PDF.js, PDFium, qpdf, Poppler), Common Crawl PDF, GovDocs1, arXiv, veraPDF, and the PDF/UA Reference Suite. Corpus files, its lock file, renders, reports, and minimized pages are never committed or pushed. |
| Heavy checks | Render comparison and corpus runs, including the synthetic render suite and harness self-tests, run only locally, never in CI/CD. |
| Render engines | PDFium (pypdfium2) and MuPDF (PyMuPDF) in a local-only `qa` dependency group that CI does not install. Renderers are never runtime or wheel dependencies. |
| Render oracle | Layered: exact identity, geometry/coverage/text identity, per-pixel color prediction only on independently classified simple pages, and cross-engine drift (Section 9.7). Failures produce a local report and an automatic one-page minimization; synthetic fixtures are written by hand. |
| CalGray qualification | Preserve profile-aware, screen-sRGB color semantics and independent contract verification. Treat the known PDFium/MuPDF T2 mismatch as a documented renderer exception, not a reason to change CalGray operands to match those viewers. |

### 1.2 Preservation contract

The invariant is unchanged document semantics outside the authorized color edits and explicit
exceptions. It cannot mean an identical object graph in every case: resource clones, an optional
background stream, and incremental-update bookkeeping necessarily add objects.

Protect all of the following:

- Page count, order, boxes, rotation, inherited geometry, and `UserUnit`.
- Path construction, coordinates, transforms, clipping, stroke geometry, and paint order.
- Text string bytes, character codes, glyph selection, positioning, spacing, text matrices,
  rendering modes, font references, metrics, encodings, and `ToUnicode` mappings.
- Font-program bytes. The only exception is a required color edit inside a Type 3 `CharProc`,
  where glyph geometry, metrics, and non-color instructions remain unchanged.
- Alpha, soft-mask content, blend modes, transparency-group properties, overprint settings,
  transfer behavior, and other non-color graphics-state parameters.
- Images and masks unless the selected image policy authorizes color sample changes; even then,
  dimensions, placement, coverage, and alpha remain unchanged.
- Annotations, links, actions, outlines, destinations, forms, optional-content configuration,
  tagging, accessibility structure, attachments, metadata, and unknown unrelated objects.
- Existing object identities and sharing unless an approved isolation clone is required.

Unchanged decoded content spans must retain their original lexical bytes, including comments and
number spellings. Untouched objects must retain their effective values; original file bytes must
remain an exact prefix of an incrementally updated output. A true no-op returns a byte-identical
file without appending a revision.

Allowed changes are enumerated in a manifest: color operands and color-space resources; local
color instructions; necessary resource references and isolation clones; authorized background
content; explicitly requested image color data; stream lengths and encoding bookkeeping; xref and
trailer revision data; a required catalog version declaration. This is a narrow allowlist, not
permission to rewrite surrounding document structures.

### 1.3 Limits of the promise

Standards-conforming output and unchanged document geometry are testable. Identical pixels in
every past, present, and future viewer are not: viewers differ in color management, antialiasing,
font substitution, optional-feature support, and handling of malformed inputs. Publish a tested
viewer matrix and feature coverage instead of an unqualified universal-viewer guarantee.

Inverting source paint colors is not necessarily the same as complementing rendered pixels when
the document uses transparency, blending, overprint, or interacting paints. Preserve these
mechanisms. Never change them to make a screenshot look inverted.

Signed documents are inspect-only in the initial V2. An incremental update preserves the signed
byte range but does not make the existing signature approve the changed document. Do not claim
signature preservation for transformed output.

## 2. Specification research and technical consequences

### 2.1 Normative baseline

Use both PDF 1.7 and PDF 2.0, including published errata, as implementation references:

1. [ISO 32000-1:2008, public Adobe copy](https://opensource.adobe.com/dc-acrobat-sdk-docs/standards/pdfstandards/pdf/PDF32000_2008.pdf).
2. [PDF Association sponsored standards](https://pdfa.org/sponsored-standards/), including
   ISO 32000-2:2020 and the errata collection.
3. [PDF 2.0 clause 7 errata: syntax](https://pdf-issues.pdfa.org/32000-2-2020/clause07.html).
4. [PDF 2.0 clause 8 errata: graphics](https://pdf-issues.pdfa.org/32000-2-2020/clause08.html).
5. [PDF 2.0 clause 9 errata: text](https://pdf-issues.pdfa.org/32000-2-2020/clause09.html).
6. [PDF 2.0 clause 11 errata: transparency](https://pdf-issues.pdfa.org/32000-2-2020/clause11.html).
7. [PDF 2.0 clause 12 errata: interactive features](https://pdf-issues.pdfa.org/32000-2-2020/clause12.html).
8. [PDF 2.0 Annex F errata: linearization](https://pdf-issues.pdfa.org/32000-2-2020/clauseAnnexF.html).

Research inspected the public PDF 1.7 text and relevant PDF 2.0 errata. The complete licensed
PDF 2.0 text was not downloaded during the experiments. Obtain it through the sponsored-standards
process before claiming complete PDF 2.0 conformance; do not treat errata as a replacement for it.
Do not commit licensed or personally stamped specification copies to the repository.

| Specification area | Implementation consequence |
| --- | --- |
| 7.5.6, incremental updates | Append revised objects and xref information; retain original object generations and connect revisions through `Prev`. |
| Content streams and page `Contents` | An array is interpreted as ordered concatenated content. State continues across members; stream boundaries must remain intact. Valid boundaries are between lexical tokens. |
| 8.4, graphics state | Color belongs to graphics state. Initial stroking and nonstroking colors are black in `DeviceGray`, including when no color operator appears. |
| 8.6, color spaces | Resolve device, calibrated, ICC, indexed, separation, DeviceN, and pattern spaces in context. `cs` and `CS` reset the corresponding current color to the space's initial value. |
| 8.7, patterns and shadings | Shading colors come from functions or mesh data. `sh` does not use the current fill color. |
| 8.8, images | Samples, `Decode`, color spaces, filters, image masks, and soft masks have different roles. Bytes that represent coverage are not visible color samples. |
| Form XObjects | Interpret each invocation using the applicable inherited state, form matrix, bounds, resources, and transparency-group rules. Object identity alone is not an execution context. |
| 9, text and Type 3 fonts | Preserve text advancement and glyph selection. Type 3 glyph programs need their own paint analysis. |
| PDF 2.0 text errata | Do not bracket individual text-show operations with `q`/`Q`: saved/restored text matrices can undo advancement. Use color state restoration instead. |
| 11, transparency | Recoloring a luminosity mask changes coverage, not merely color. Protect mask execution contexts. |
| 12, annotations and forms | Appearance streams and typed color entries are separate color-bearing surfaces. Dynamic regeneration can invalidate an edit. |

The current path is not part of saved graphics state. Treat path and clipping semantics explicitly;
do not assume a generic graphics-state stack models all interpreter state.

### 2.2 Why a low-level interpreter is necessary

A PDF normally has no editable list of elements with independent RGB attributes. One color-setting
operator can affect both text and paths, including paints in later content streams or reused
objects. The same Form can execute under different inherited colors. A black glyph may be painted
without any color-setting instruction at all.

A correct edit therefore requires all three of:

1. A lexical representation that preserves untouched bytes.
2. A semantic interpreter that identifies paint uses and effective color state.
3. A planner that changes or inserts only the instructions and resources necessary for selected uses.

Regex replacement, operator-list rewriting without state, and global deduplication by object number
alone cannot satisfy this contract.

## 3. Libraries and selected architecture

### 3.1 Evaluation

| Library | Useful capabilities | Decision and constraints |
| --- | --- | --- |
| libqpdf, C++ | Object graph access, encryption/filter handling, tokenizer raw values and offsets, content filtering | Use for native reading and tokenization. Build the preservation model above it. Its normal writer is not the preservation writer. |
| pikepdf | Python access to qpdf, convenient synthetic PDF construction, token filters | Use for fixtures and independent checks. Normal save rewrites the file; page-level filtering can coalesce a `Contents` array. |
| pyHanko | Python incremental writer, revision handling, encryption support | Use a narrow, pinned writer adapter. Default metadata/version behavior must be overridden and tested. |
| pypdf | Independent Python reader and incremental facilities | Use as a secondary parser where useful. Do not select its writer as the encrypted-input baseline. |
| PoDoFo | C++ editing and incremental `SaveUpdate` | Evaluated, not selected. Writer source needs additional policy controls for metadata, garbage collection, and encryption dictionary handling. |
| MuPDF / PyMuPDF | Detailed PDF interpretation and rendering | Independent render oracle. Do not reconstruct output from its display representation. Review AGPL/commercial licensing before distribution. |
| PDFium / pypdfium2 | Widely deployed rendering engine and page APIs | Independent render oracle. Page editing APIs are not a lexical preservation contract. |
| Ghostscript | Independent rendering | Optional rendering oracle only. `pdfwrite` creates a new document representation. |
| Little CMS 2 | ICC transformations in C | Use the core color engine. Do not substitute ad hoc CMYK formulas. |
| nanobind | C++ bindings, CMake packaging, Python 3.14 support | Use for a narrow typed bridge to the native engine. |

Sources and specific APIs:

- [qpdf design and limitations](https://qpdf.readthedocs.io/en/stable/design.html),
  [QPDFTokenizer 12.4.2](https://raw.githubusercontent.com/qpdf/qpdf/v12.4.2/include/qpdf/QPDFTokenizer.hh),
  [QPDFObjectHandle interfaces](https://raw.githubusercontent.com/qpdf/qpdf/main/include/qpdf/QPDFObjectHandle.hh),
  [qpdf development TODO](https://raw.githubusercontent.com/qpdf/qpdf/main/TODO.md).
- [pikepdf token filters](https://pikepdf.readthedocs.io/en/latest/api/filters.html) and
  [save API](https://pikepdf.readthedocs.io/en/stable/api/main.html).
- [pyHanko 0.37.0 incremental writer](https://raw.githubusercontent.com/MatthiasValvekens/pyHanko/v0.37.0/pkgs/pyhanko/src/pyhanko/pdf_utils/incremental_writer.py)
  and [base writer](https://raw.githubusercontent.com/MatthiasValvekens/pyHanko/v0.37.0/pkgs/pyhanko/src/pyhanko/pdf_utils/writer.py).
- [pypdf writer API](https://pypdf.readthedocs.io/en/stable/modules/PdfWriter.html) and
  [writer implementation](https://pypdf.readthedocs.io/en/latest/_modules/pypdf/_writer.html).
- [PoDoFo 1.1.2 release](https://github.com/podofo/podofo/releases/tag/1.1.2),
  [PdfMemDocument](https://raw.githubusercontent.com/podofo/podofo/1.1.2/src/podofo/main/PdfMemDocument.cpp),
  [PdfWriter](https://raw.githubusercontent.com/podofo/podofo/1.1.2/src/podofo/private/PdfWriter.cpp).
- [MuPDF PDFProcessor](https://mupdf.readthedocs.io/en/1.27.1/reference/javascript/types/PDFProcessor.html),
  [PDFium editing API](https://pdfium.googlesource.com/pdfium/+/refs/heads/main/public/fpdf_edit.h),
  [pypdfium2 API](https://pypdfium2.readthedocs.io/en/stable/python_api.html).
- [Ghostscript document reconstruction](https://ghostscript.com/blog/optimizing-pdfs.html).
- [Little CMS core](https://littlecms.com/color-engine/),
  [Little CMS plugin licensing](https://littlecms.com/plugin/),
  [ICC sRGB profiles](https://registry.color.org/rgb-registry/srgbprofiles).
- [nanobind packaging](https://nanobind.readthedocs.io/en/latest/packaging.html) and
  [release history](https://nanobind.readthedocs.io/en/latest/changelog.html).

License review baseline: qpdf is Apache-2.0; pyHanko is MIT; Little CMS core is MIT, with separate
terms for plugins; PoDoFo offers LGPL/MPL licensing; MuPDF has AGPL/commercial terms. Validate exact
bundled versions, profiles, codecs, and renderer licenses before publishing wheels or CI images.
See [qpdf licensing](https://qpdf.readthedocs.io/en/stable/license.html),
[pyHanko repository](https://github.com/MatthiasValvekens/pyHanko), and
[MuPDF licensing](https://mupdf.readthedocs.io/en/1.28.5/license.html).

### 3.2 Concrete component choices

- Native engine: C++20, libqpdf, and Little CMS 2 core.
- Native code style: all C++ follows the
  [Google C++ Style Guide](https://google.github.io/styleguide/cppguide.html): `.h`/`.cc` files,
  `#define` header guards, the `nvert_native` namespace, and Google naming. Format with
  `clang-format` using `packages/nvert-native/.clang-format` (`BasedOnStyle: Google`). The one
  deliberate exception is C++ exceptions: libqpdf throws, and the bindings report failures to
  Python as exceptions whose messages start with a stable rejection code.
- Python bridge: nanobind; expose immutable typed records and bounded operations, not arbitrary
  mutable qpdf handles.
- Packaging: a separate native package in the uv workspace, built using scikit-build-core and
  CMake. Retain the main application's `uv_build` backend.
- Incremental output: a version-pinned pyHanko adapter behind a writer interface.
- Python services: orchestration, operation policy, reports, atomic publication, and CLI integration.
- Verification: native preservation checks plus independent Python parsing and independent renderers
  in the test suite. A second qpdf wrapper is not an independent parser implementation.

The research baseline was pikepdf 10.16.0 with libqpdf 12.4.2, pyHanko 0.37.0, and pypdf 6.20.0.
Pin pyHanko 0.37.0 initially because the adapter relies on private implementation details. These
versions describe tested research, not an assertion that future releases behave identically.
Record exact versions and hashes of all native libraries, profiles, and renderers in qualification
artifacts. New writer versions must pass the complete writer suite before updating the pin.

The writer is a qualification risk. pyHanko is principally a signing toolkit, and its project
maturity statements must not be converted into a blanket reliability claim for this use case.
If the selected adapter cannot satisfy a mandatory preservation fixture, stop that release and
address the adapter or replace it with a separately reviewed writer. Never fall back to a full save.

## 4. Corpus and completed experiments

### 4.1 Local corpus

The actual directory is `test_files/`. These PDFs are local and ignored by Git. Do not commit or
upload the books. Use short fixture IDs in reports and a local hash manifest.

| ID | Filename | Bytes | Version | Pages | qpdf object count | Relevant content |
| --- | --- | ---: | --- | ---: | ---: | --- |
| APIs | `Junker A., Lazzaretti F. - Crafting Great APIs with Domain-Driven Design - 2025.pdf` | 32576843 | 1.7 | 335 | 30860 | 118 image XObjects; 8716 empty Form appearance streams; 8717 Link annotations; Type 1 fonts; RGB, Indexed, ICC gray, Separation Black. |
| Mastering | `Junker Annegret - Mastering Domain-Driven Design - 2025.pdf` | 49048509 | 1.6 | 391 | 17476 | 189 images; CMYK operators; Indexed and ICC; 30 soft masks; tagging; two ExtGStates with overprint enabled; an indirect null object. |
| Test | `test.pdf` | 2152511 | 1.4 | 176 | 450 | Three images; Gray text; composite fonts; chained Flate/DCT filters; 29 Links. |
| Test2 | `test2.pdf` | 309454 | 1.4 | 4 | 396 | Eight images; 19 Forms; 308 Links; ICC and soft masks; `Contents` arrays; text is inside Forms, not root page streams. |
| DDD | `Хононов В. - Изучаем DDD - предметно-ориентированное проектирование - 2024.pdf` | 20162470 | 1.6 | 320 | 7704 | 1066 images, including 1043 DCT and 21 CCITT stencils; 319 Forms with text; optional content; tagging; empty AcroForm fields; xref stream. |

Total: 1226 pages. All five were unencrypted and non-linearized, and none had a document
`OutputIntents` entry. Their diversity is useful, but they are not a complete PDF conformance corpus.

SHA-256 identifiers, rechecked when this document was saved:

```text
APIs       d68b8148ac988835bd0044c7f6af3802bcfa324dbe9b0c2de179d180d0770266
Mastering  dfbc1e6b306a8adfa423de1cfb995ddc1bbef1ffd9250584fa2a9407b58336c0
Test       a8d69dc5e3590606925840530d3accb7e125821d73c205d7d07b658f13e174e8
Test2      cf6d7d946792a8903f77411a5fd3bfea1925f9cfb13d590df064dab4db95d628
DDD        f56add849ecfb3e5a3c4be3ef05e5dae21ae55cd1d2c55a5d5f1910adcd82469
```

### 4.2 Experiment A: lexical filtering versus page rewriting

A synthetic page had `Contents [a b]` with comments, whitespace, and noncanonical numeric spellings.
An identity token filter preserved the decoded lexical bytes. Reading filtered page content yielded
the concatenation without modifying the array. Attaching a page content filter and saving through
pikepdf coalesced the array and did not retain the original file as a byte prefix.

Conclusion: raw token facilities are useful; a high-level page filter/save is not the output path.
Ordinary parse/unparse may preserve rendering while still losing comments and lexical identity.

### 4.3 Experiment B: incremental writer policy

Default pyHanko behavior updates metadata and uses a writer output version of 1.7. The experiment
used an isolated subclass to suppress metadata updates, avoid an unconditional version upgrade,
and correct allocation bookkeeping when replacing an existing object without allocating a new one.

Research-only sketch; these private hooks are not a production implementation:

```python
class PreservationProbeWriter(IncrementalPdfFileWriter):
    output_version = (1, 0)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._lastobj_id = int(self.prev.trailer["/Size"]) - 1

    def _update_meta(self):
        pass
```

The replacement stream was registered under its original generation and object number, with the
original non-encoding dictionary entries preserved and a new compressed stream payload. Without
the allocation correction, a synthetic replacement-only case produced an incorrect `/Size`
warning from qpdf. Production allocation must additionally validate sparse IDs, free entries,
malformed `/Size`, and dangling references; copying this sketch alone is insufficient.

The following synthetic combinations passed the experiment with no qpdf syntax warnings:

| File organization | Encryption | Effective input version |
| --- | --- | --- |
| Classic xref | None | 1.3 |
| Object streams / xref stream | None | 1.5 |
| Classic xref | AES-256, R6 | 1.7 |
| Object streams / xref stream | AES-256, R6 | 1.7 |

The original byte prefix, replacement stream identity, and encryption dictionary reference were
preserved. No-op output was byte-identical. This is evidence for feasibility, not coverage of all
encryption revisions or writer edge cases.

### 4.4 Experiment C: all five real documents

Strict pyHanko opening and a no-op path preserved all five files byte-for-byte. A second probe
prepended the harmless comment `% nvert preservation probe` to one page content stream in memory.
It then compared the effective object graph through pikepdf: serialized values for non-stream
objects, and stream dictionaries plus hashes of raw stream data for streams.

| Corpus ID | Changed stream `(object, generation)` | Other added objects | qpdf syntax warnings |
| --- | --- | --- | --- |
| APIs | `(6, 0)` | None | None |
| Mastering | `(19814, 0)` | None | None |
| Test | `(196, 0)` | None | None |
| Test2 | `(385, 0)` | None | None |
| DDD | `(10071, 0)` | New xref stream `(10270, 0)` | None |

Every original file remained an exact output prefix. Apart from the intended stream and xref
bookkeeping, the compared objects were unchanged. Mastering's indirect null remained present;
`pdf.objects` can expose this as Python `None`, so an audit must not assume every entry has `objgen`.

All edits were temporary in-memory probes. No production implementation or reusable experiment
suite was committed. Recreate these probes as Stage 1 regression tests. No rendering or actual
recoloring was tested in these experiments, and the object comparison is not a complete semantic
preservation proof. High-precision numbers and dictionary serialization still need dedicated tests.

## 5. Processing architecture and interfaces

### 5.1 Pipeline

```text
input bytes + operation + policy
    -> preflight and feature inventory
    -> lexical stream index + resource/use graph
    -> graphics-state interpretation and paint-use records
    -> source color resolution and target selection
    -> immutable patch plan + preservation manifest
    -> append-only writer into temporary output
    -> independent structural verification
    -> atomic publication + machine-readable report
```

Plan the whole request before writing. A rejected strict operation publishes no transformed file.
Keep the immutable input snapshot open throughout planning and application. Verify its hash before
applying a persisted plan; never apply offsets against a changed input.

### 5.2 Service boundary

Expose these use cases from the services layer:

- `inspect_document(source, policy) -> DocumentInventory`
- `plan_transform(source, operation, policy) -> TransformPlan`
- `apply_transform(source, plan, destination) -> TransformResult`
- `verify_transform(source, candidate, plan) -> VerificationReport`

Use frozen typed records. A versioned JSON report is public; internal patch serialization is not a
stable external API in the first release.

| Record | Required information |
| --- | --- |
| `ObjectRef` | Object number and generation; distinguish indirect null, missing reference, free entry, and direct value. |
| `SourceSpan` | Owning stream reference, decoded byte offset and length, token role, original-byte hash. |
| `PaintUse` | Page, invocation path, paint kind, source span, effective state, resource scope, visible/mask role, selected status. |
| `ColorValue` | Source color-space identity, components, rendering intent, profile provenance, resolved sRGB value or blocker. |
| `Patch` | Typed replacement/insertion/clone/reference update with preconditions and the invariant permitting it. |
| `TransformPlan` | Schema version, input hash, operation, policy, tool/profile versions, patches, affected pages, blockers, manifest. |
| `VerificationReport` | Checked invariants, pass/fail details, changed object inventory, unsupported features, coverage, output hash. |
| `TransformResult` | `complete`, `unchanged`, `partial`, or `rejected`; output/report locations and counts. |

CLI modules do not import native or PDF library APIs. Keep services independent of Typer, Rich,
settings, and structlog. Extend import-linter contracts to cover the new native package and writer
adapter. Use stdlib logging in services, and explicit settings-to-policy conversion at the boundary.

### 5.3 Preflight and parsing

Inventory the effective revision chain, object generations, page tree, inherited resources,
encryption, signatures, version declarations, conformance claims, and all reachable color-bearing
features. Preserve unknown unrelated objects without interpreting or reserializing them.

Do not silently repair malformed files. qpdf can perform some repairs even when recovery is
disabled, so `attemptRecovery=false` is not a sufficient strictness guarantee. Capture diagnostics,
compare independent parser findings, and reject ambiguous structural interpretations. A qpdf
syntax check is useful but is not a complete conformance validator.

Track exact decoded token spans. Parse inline images with PDF-aware tokenization and filter/length
knowledge; do not search for an arbitrary `EI` byte sequence. Reject ambiguous inline-image endings.
Handle escaped names, literal and hexadecimal strings, comments, arrays, nested dictionaries,
indirect values, object streams, chained filters, and crypt filters through tested parser layers.

Maintain stream ownership while interpreting a `Contents` array as one logical sequence. Preserve
the array, its order, and its individual stream references. Do not normalize all operators through
a parse/unparse round trip. Apply disjoint patches against original spans, with original-byte
preconditions, so earlier patches cannot shift later offsets.

Unknown execution operators outside supported compatibility rules, unresolved rendering-affecting
resources, invalid graphics stacks, recursion cycles, and parser disagreements are blockers.
Do not equate an unknown metadata dictionary key with an unsupported paint feature.

### 5.4 Interpreter

Track source state and planned output state separately. Model:

- `q`/`Q`, `cm`, stroke and fill color spaces and components, and their initial/reset values.
- Resource inheritance, default color spaces, rendering intent, and ExtGState effects.
- Path construction, current path, painting, clipping, and deferred text clipping.
- `BT`/`ET`, all text-state operators, text matrices and advancement, and `Tr` modes 0 through 7.
- Form invocations, matrices, bounds, local resources, and transparency-group initialization.
- Colored and uncolored tiling patterns, shading patterns, and direct shading operations.
- Type 3 glyph execution and metrics operators, annotation appearances, and nested resources.
- Mask/group execution roles, optional-content membership, and marked content.

Interpret all potentially visible optional-content branches without changing the selected layer
configuration. Do not drop hidden content or consider it nonexistent. Preserve marked-content IDs
and structure references.

When all dependent paint uses need the same change, edit an existing color operand or resource.
When only some uses are selected, insert the minimal legal color-setting/restoring instructions at
operator boundaries. Restore the effective original color state before any unselected dependent
paint. Never introduce geometry or substitute text instructions to achieve local coloring.

### 5.5 Resource use graph and cloning

Represent a resource use as an invocation with resource scope, effective inherited state, role,
and operation selection. Cache analysis and transformations by this context, not only `objgen`.

If a resource serves selected and unselected uses, or visible paint and a protected mask, clone
only the necessary resource and ancestors needed to route the selected invocation. Allocate
collision-free resource names deterministically. Preserve original objects for other invocations.
Use copy-on-write for inherited/shared resource dictionaries; do not mutate a page-tree resource
dictionary merely because one descendant needs a new color space.

Detect cycles and enforce traversal limits. Tagged Form cloning is supported only when structure
associations remain valid without an unauthorized tagging change; otherwise reject that edit.
Do not silently duplicate `StructParent` identities or detach marked content from its structure.

## 6. Color operations

### 6.1 Common color policy

Interpret user `#RRGGBB` values as encoded sRGB. Resolve source colors using their declared color
space, embedded profiles, applicable default spaces and output intent, and source rendering intent.
Use Little CMS for supported profile conversions; fix and report conversion flags, profile hashes,
and engine version. Do not enable black-point compensation unless an explicitly supported policy
requires it; the baseline is disabled. If no rendering intent is specified, use the applicable PDF
default, not an unrecorded library default.

For unprofiled `DeviceRGB`, use the documented screen assumption of sRGB; for unprofiled
`DeviceGray`, use the corresponding neutral screen gray assumption. Record these assumptions in
the report. They are a chosen screen policy, not a claim that device colors inherently define sRGB.
Unprofiled CMYK requires an applicable source profile or an explicit `--cmyk-profile`; never use
the V1 CMYK/RGB arithmetic as a fallback. Conflicting or invalid profiles are blockers. The one
exception is opt-in: `--cmyk-conversion formula` converts DeviceCMYK that has no source profile
with the ISO 32000 DeviceCMYK to DeviceRGB formula and writes inverses with full gray removal. It
is never a default, never overrides a document or supplied profile, and marks the plan, CLI
result, and report as approximate, because profile-based viewers show those colors differently.

Use a bundled, licensed, hashed sRGB ICC profile when new color resources are necessary. Add it
only to the affected resource scope. Never globally change `DefaultRGB` or `DefaultCMYK` to force
the appearance of unrelated content. Preserve existing output intents.

| Operation | Defined behavior |
| --- | --- |
| Replace | Resolve source paint to sRGB, quantize channels using `floor(255 * clamp(c) + 0.5)`, and match the requested 8-bit triplet. Default tolerance is zero; an explicit integer tolerance is a per-channel 8-bit bound. Replace every selected matching paint. |
| Invert | Compute `1 - c` for each encoded sRGB channel. This is encoded sRGB complement, not linear-light or perceptual inversion. |
| Set text color | Assign the requested sRGB color to visible text paint, preserving text content and coverage. |
| Background | Change a proven explicit background or add an authorized missing canvas fill according to Section 6.3. |

Use adequate internal precision; quantization for matching must not implicitly quantize every output
color. A constant target may use an isolated ICCBased color resource. Prefer a simpler exact
representation when the source space and its semantics already support it.

`Separation` and `DeviceN` require their tint functions and alternate spaces to be understood.
Preserve special `None` behavior. Do not assume that changing an alternate space controls a real
spot plate in every renderer or printer. Replacements that cannot preserve non-color coverage,
overprint behavior, and the requested screen meaning must be reported as unsupported. Screen
policy is not a promise of identical print separations.

### 6.2 Text

Cover `Tj`, `TJ`, `'`, and `"`, including text inside Forms, appearances, patterns, and Type 3 glyphs.
Keep string bytes, array contents, positioning operands, and text-state instructions unchanged.
Do not decode/re-encode text or rebuild fonts merely to select text paints.

Change fill, stroke, or both according to `Tr`. Invisible and clipping-only text retains its
nonpainting behavior. Changing color must not change text clipping. Glyph outlines converted to
ordinary paths are paths, not text; do not guess their origin or run OCR.

For colored Type 3 glyphs, recolor their visible internal paints while preserving glyph coverage
and `d0`/`d1` metrics semantics. For uncolored glyphs, change the applicable inherited paint color.
Mask uses remain protected. Pattern-painted text must preserve pattern coverage and holes; a
solid-color replacement that fills previously empty pattern regions violates preservation.
Reject unsupported glyph/pattern combinations instead of silently substituting solid paint.

### 6.3 Background and canvas

Distinguish four cases: explicit page-wide background paint, implicit viewer canvas, an opaque
image that looks like a background, and ordinary white foreground objects.

An automatic explicit-background candidate must be provably an opaque solid fill covering the
page's relevant box under the actual CTM and clipping, behind existing content, with compatible
compositing. A non-normal blend mode is not compatible compositing: the fill blends with the
viewer canvas, so an inverted dual mode needs the inverted canvas beneath it. Bounding-box coincidence alone is insufficient. Start with a conservative provable
subset. Report ambiguity and do not recolor arbitrary large white objects.

When no explicit background exists, add a dedicated first content stream containing a scoped
background rectangle. Use default page coordinates, account for nonzero box origins and `UserUnit`,
and preserve page rotation and boxes. Fill the MediaBox behind existing content; CropBox still
controls normal display. Mark new background content as an artifact where appropriate. Use
balanced graphics-state isolation around this new background stream; the prohibition on `q`/`Q`
around text-show operations does not prohibit a separate background prelude.

The background operation replaces any proven explicit background with the requested color, or
supplies that color for an implicit white canvas.
Ambiguous classification is a blocker rather than a reason to add an ineffective fill.

Inversion also supplies black for implicit white canvas by default. `--canvas preserve` disables
only this implicit-canvas addition; explicit backgrounds remain normal selected paints. An opaque
white scan still stays white when images are skipped. Report that limitation; do not claim that a
hidden black rectangle recolored the image.

### 6.4 Patterns, functions, and shadings

Support functions of types 0, 2, 3, and 4 and shadings of types 1 through 7 only through explicitly
qualified transformations. Preserve domains, geometry, topology, coordinates, mesh flags, and
non-color bits. A type 4 function requires a parsed calculator program and a verified output
transformation; replacing numeric literals is invalid.

An affine color transform can commute with interpolation in compatible circumstances. This
permits exact RGB-complement transformations of qualifying endpoints, samples, or mesh colors.
Test range clipping, decode arrays, function ranges, and color-space semantics before selecting
that strategy. Do not assert that every RGB-looking ICC function has this property.

Nonlinear profile conversion, especially CMYK-to-sRGB, generally cannot be made exact by converting
gradient endpoints or mesh vertices. A selective replacement of one gradient color also cannot be
implemented by globally changing a stop. If an exact representable transformation is unavailable,
reject or skip the page in partial mode. No sampled approximation or new dense mesh is permitted
under the exact preservation contract.

### 6.5 Images

Default `--images skip` preserves color image data. Stencil image bits always represent coverage;
their effective paint color may still change through graphics state. Distinguish this from image
pixel recoloring in reports.

With `--images recolor`, decode an existing image through its actual filters, bit depth, color
space, and `Decode` mapping. Transform its color samples, then encode losslessly. This is editing
an existing image, not rasterizing a page. Preserve width, height, interpolation setting, placement,
image-mask behavior, and alpha/coverage. Do not introduce a new lossy JPEG generation.

Qualify Flate, LZW, RunLength, ASCII filter chains, DCT, JPX, and CCITT where their semantics are
supported by audited dependencies. JBIG2 pixel recoloring is initially unsupported pending a
qualified decoder. A skipped JBIG2 image is allowed when no requested edit needs its samples.

Handle Indexed palettes without changing index geometry or transparency semantics. Color-key
masks, explicit masks, `SMask`, `Matte`, and JPX embedded alpha require dedicated tests. If a color
replacement merges transparent and opaque sample values such that the existing color-key mask
cannot represent the original coverage, reject that transformation rather than changing coverage.
Do not recolor luminosity-mask samples or alpha channels. Unqualified premultiplication/Matte cases
are blockers for pixel recoloring.

### 6.6 Annotations, forms, and dynamic content

Visit all applicable normal, rollover, and down appearance streams, including named appearance
states. Handle typed color entries such as annotation `/C`, `/IC`, and appropriate `/MK` entries
according to their object schema, not by matching dictionary key names globally.

Parse default-appearance strings as their own restricted PDF instruction context. Do not flatten
annotations or regenerate existing appearances. Preserve field values and interactivity. Dynamic
XFA, JavaScript-driven colors, rich-text appearance regeneration, and inconsistent appearance/default
appearance behavior are unsupported when they prevent a stable requested result. Inspect and
report them; do not silently delete dynamic behavior.

When a viewer generates the appearance itself, recolor its source entries only where render checks
show that viewers paint those colors directly. Derived shades, such as bevels, and default colors
that no entry controls make the result differ from the requested operation and are blockers.

## 7. Incremental writer and publication

### 7.1 Writer rules

Implement a small adapter with explicit object replacement, new-object allocation, and trailer
policy. Keep all private pyHanko access inside it. Qualify these rules before color features:

1. Copy original bytes exactly and append the update; never perform garbage collection, object
   renumbering, page-tree rebuilding, stream coalescing, or unrelated object normalization.
2. Replace existing objects under their original object number and generation. Preserve unknown
   dictionary entries and exact non-color scalar values, including high-precision numbers.
3. Preserve unmodified streams in the original revision. Re-encode only modified stream payloads
   and update their encoding metadata consistently. Reject unsupported writer serialization rather
   than rounding unrelated values.
4. Suppress automatic `Info`, XMP, producer, and modification-time edits. Preserve `/ID[0]`; allow a
   standards-appropriate new revision identifier in `/ID[1]` and report it. Preserve encryption keys
   and the original encryption dictionary reference.
5. Correctly calculate `/Size`, xref entries, and `/Prev`; handle classic xref, xref streams, hybrid
   references, object streams, multiple prior updates, sparse IDs, free entries, and nonzero
   generations. New allocations must not accidentally resolve a previously dangling reference.
6. Preserve trailer entries unless a specific revision rule requires changing them. Do not emit an
   unconditional PDF 1.7 upgrade. With an immutable header, use a valid catalog `/Version` upgrade;
   its own PDF 1.4 requirement sets a floor when that mechanism is needed. Respect extension levels.
7. Authenticate encrypted input using provided credentials and retain its encryption scheme and
   crypt-filter semantics. Unsupported encryption variants are explicit blockers. Never emit
   unencrypted output as a fallback, and never log passwords or decrypted content.
8. Signed input remains inspect-only. Linearized input may become nonoptimized after an incremental
   edit; report loss of effective linearization. Do not relinearize through a full rewrite.
9. A no-op bypasses the writer and retains exact input bytes.

The use of a normalizing serializer for a changed dictionary is acceptable only when every
protected value is preserved exactly in meaning. Numeric rounding is not an acceptable formatting
change. Test this independently of stream token preservation.

### 7.2 Atomicity, partial output, and reports

Use a temporary output on the destination filesystem. Verify it before atomic publication. Refuse
an output path that resolves to the input, including aliases/hardlinks; do not overwrite an existing
output without an explicit overwrite option. A verified output can remain visible after a
directory sync failure or a standalone temporary-name cleanup failure after linking. Report its
path and unconfirmed durability. Attempt to clean up temporary data on failure and cancellation.

Partial mode is page-atomic: if a required transformation on a selected page is unsupported, skip
that whole page, including its new canvas fill and appearance changes. Isolate shared resources
so skipped/unselected pages retain their original effective objects and rendering. If a document-wide
dependency cannot be isolated, reject the request even with partial mode. Images excluded by
policy are not unsupported edits and do not by themselves make a result partial.

Suggested stable process outcomes:

| Exit code | Meaning |
| --- | --- |
| 0 | Complete transformation or verified no-op. |
| 2 | Invalid invocation or policy. |
| 3 | Input or required feature unsupported; no output. |
| 4 | Explicit partial output published with report. |
| 5 | Verification failure; no output. |
| 6 | I/O or execution failure. A verified output can already be visible. |

Write a versioned JSON report with input/output hashes, requested operation, assumptions, effective
versions, profile hashes, dependencies, changed objects and reasons, preserved-invariant results,
selected/changed/skipped page counts, and stable diagnostic codes. Distinguish complete support from
excluded images and protected mask uses. Include object references and invocation paths for
diagnostics. Do not include document text, image content, or credentials by default.

Initial diagnostic families include `MISSING_SOURCE_PROFILE`, `AMBIGUOUS_BACKGROUND`,
`UNSUPPORTED_COLOR_FUNCTION`, `UNSUPPORTED_IMAGE_TRANSFORM`, `UNSUPPORTED_DYNAMIC_APPEARANCE`,
`UNSAFE_RESOURCE_ISOLATION`, `UNSAFE_TAGGED_CLONE`, `SIGNED_INPUT`, `MALFORMED_INPUT`,
`RESOURCE_LIMIT`, and `PRESERVATION_CHECK_FAILED`. Diagnostics must explain which selected paint cannot be transformed.

Stage 1 implements the input, writer, and publication codes in
`nvert.services.pdf.errors.RejectionCode`. Add new diagnostic families to that enumeration.

## 8. CLI and compatibility

Introduce explicit commands at final CLI integration:

```text
nvert inspect input.pdf --report inventory.json
nvert background input.pdf --color '#F2F2F2' -o output.pdf
nvert invert input.pdf -o output.pdf
nvert invert input.pdf --canvas preserve --images recolor -o output.pdf
nvert replace input.pdf --from '#FF0000' --to '#E32636' -o output.pdf
nvert set input.pdf --target text --color '#474A51' -o output.pdf
```

Shared transformation options: `--pages`, `--dry-run`, `--report`, `--allow-partial`,
`--cmyk-profile`, `--images skip|recolor`, and explicit destination/overwrite handling. Inversion
adds `--canvas invert|preserve`; replacement adds `--tolerance` with default zero. Page selection is
one-based inclusive ranges, validated before work. Dry-run runs full planning and reports blockers
without writing a transformed PDF. Obtain passwords interactively or from a designated credential
source; avoid passwords in command-line arguments and reports.

During engine development retain the existing CLI and tests. Do not route failures through V1.
At Stage 7, make the explicit-command CLI the V2 interface and document migration from
`nvert INPUT` and the old image modes. Do not claim that `skip|decode|pixels` has identical semantics
to the new image policy. Move global CLI options to the root callback and adapt error handling to
a command group following repository conventions.

Update README, configuration examples, architecture docs, and settings descriptions with the actual
interface when implemented. Do not edit generated documentation pages by hand.

## 9. Verification strategy

### 9.1 Mandatory runtime checks

Verification must derive allowed differences from the operation contract as well as the manifest.
Blindly accepting every mutation declared by the planner would allow a faulty planner to certify
its own mistake.

- Reopen output with independent parser implementations; capture all diagnostics.
- Verify the exact original-byte prefix, revision chain, object generations, and effective version.
- Compare page geometry, tree order, resource resolution, and protected dictionary values.
- Compare decoded non-color content spans and instructions; validate that inserted instructions
  are only permitted color instructions or the separately authorized background program.
- Compare text bytes, positioning, font resources, font-program hashes, metrics, and mappings.
- Compare image dimensions, protected sample data, stencil/alpha/mask data, and transparency state.
- Verify that clones have only approved differences and that unselected invocations still resolve
  to the original semantics. Check marked-content and structure associations.
- Compare metadata, annotations, navigation, optional-content configuration, attachments, and
  unknown unrelated objects. Explicitly model indirect nulls and missing/free references.
- Account for every changed or added object. An unexplained difference fails publication.

Render comparison supplements these checks in testing; it cannot prove preservation of metadata,
text extraction, fonts, links, or hidden content. Runtime verification need not launch every viewer.

### 9.2 Synthetic fixture matrix

Use small handcrafted PDFs with independently specified expected results. Fixture construction
must not share the transformer's color or state logic. Keep adversarial lexical fixtures as literal
bytes where a normal serializer would erase the condition being tested.

| Area | Required cases |
| --- | --- |
| Syntax | Comments; escaped names; varied number spellings; literal/hex strings; CR/LF variants; inline image data containing `EI`; chained filters; indirect nulls; sparse and dangling references. |
| Stream boundaries | Color state set in one `Contents` member and used in the next; empty streams; shared stream references; operand/operator sequences crossing valid token boundaries. |
| Initial and nested state | No color operators; `cs`/`CS` resets; nested `q`/`Q`; inherited page resources; Form matrices and local resources; shared Forms called with different colors. |
| Selectivity | One color setter controls text and paths; selected/unselected pages share resources; the same resource is used visibly and as a mask. |
| Text | All show operators; every `Tr`; fill/stroke text; text clipping; composite/subset fonts; Type 3 colored/uncolored glyphs; ligatures; vertical writing; text entirely inside Forms. |
| Color spaces | Gray/RGB/CMYK; calibrated spaces; Lab; ICC; default spaces; Indexed; Separation including `All` and `None`; DeviceN; invalid/missing profiles; overprint. |
| Patterns and gradients | Colored/uncolored tiling; functions 0/2/3/4; shadings 1–7; meshes with packed geometry/color bits; exact affine cases; required rejection of nonlinear approximations. |
| Transparency | Constant alpha; soft masks; luminosity versus alpha masks; isolated/nonisolated groups; knockout; nonnormal blend modes; transfer functions; shared visible/mask objects. |
| Images | Bit depths and `Decode`; palette images; DCT/JPX/CCITT/chained filters; masks; color-key collisions; `Matte`; embedded alpha; inline images; unsupported JBIG2 recoloring. |
| Background | Implicit canvas; explicit white/nonwhite fill; rotated page; nonzero origins; differing CropBox/MediaBox; `UserUnit`; ambiguous white objects; opaque white scan. |
| Interactive content | All appearance states; default appearance; annotation colors; empty/nonempty AcroForm; dynamic-content rejection; links; optional layers; tagging-sensitive clones. |
| File organization | PDF 1.x and 2.0; header/catalog versions; classic/xref-stream/hybrid files; object streams; multiple updates; nonzero generations; encryption; linearized inputs; signed-input rejection. |
| Serialization | Exact fractions/high-precision reals; negative zero; binary strings; unknown trailer/dictionary keys; `/ID`; replacement-only `/Size`; unchanged metadata. |
| Failure handling | Broken stacks; cycles; invalid xref; parser disagreement; oversized decompression; timeout/cancellation; output collisions; source changed after plan; disk/write failure. |

### 9.3 Renderer and viewer matrix

Automate PDFium, MuPDF, PDF.js, Poppler, and macOS PDFKit for supported release fixtures. Use pinned versions and
record build options, fonts, ICC profiles, operating system, page box, DPI, and background policy.
Use Preview on macOS and Adobe Acrobat/Reader for manual release qualification; include representative
mobile viewers in the manual release checklist. Chrome and Edge are not independent engines simply
because they are different applications.

Render at 72, 144, and 300 DPI where relevant. Compare original and output within the same engine:

- No-op cases require exact image identity under fixed rendering conditions.
- Transformation cases compare against independently constructed expected-color fixtures and
  unchanged geometry/coverage assertions, not a global screenshot inversion.
- Cross-engine comparisons use documented tolerances for antialiasing and color conversion, with
  difference images and bounding boxes retained for diagnosis.
- Never use a high SSIM score as proof that text, geometry, or colors are correct.
- Check text extraction and glyph positioning separately; raster similarity alone misses changes.

Sources: [MuPDF rendering tool](https://mupdf.readthedocs.io/en/latest/tools/mutool-draw.html),
[pypdfium2 API](https://pypdfium2.readthedocs.io/en/stable/python_api.html),
[PDF.js test corpus](https://github.com/mozilla/pdf.js/tree/master/test/pdfs),
[Poppler `pdftocairo` manual](https://manpages.debian.org/unstable/poppler-utils/pdftocairo.1.en.html),
[PDF.js Node rendering example](https://github.com/mozilla/pdf.js/blob/master/examples/node/pdf2png/pdf2png.mjs),
and [PDFKit page drawing API](https://developer.apple.com/documentation/pdfkit/pdfpage/draw%28with%3Ato%3A%29).

Section 9.7 specifies the concrete harness for PDFium and MuPDF. Poppler, PDF.js, and PDFKit use the same
isolated render interface for release fixtures and opt-in corpus runs. Corpus T3 checks every
selected engine pair. All renderer runs are local (Section 9.6).

### 9.4 Standards and conformance

Use the [Arlington PDF model](https://github.com/pdf-association/arlington-pdf-model) as a source of
schema-level constraints, not as a complete rendering validator. Use
[veraPDF validation](https://docs.verapdf.org/validation/) and its
[test corpus](https://github.com/veraPDF/veraPDF-corpus) for claimed PDF/A and PDF/UA profiles.
veraPDF does not validate every ordinary PDF feature or prove visual equivalence.

If an edit would violate an existing conformance claim, reject it until a preserving strategy is
supported. Do not strip the claim, remove tagging, or overwrite an output intent to get a validator
pass. Profile-specific constraints can override the general permission to add an ICC resource or
raise a PDF version.

### 9.5 Properties, fuzzing, and negative verification tests

Property tests cover byte-identical no-op, no-match replacement, idempotent fixed-color assignment,
resource isolation, protected-mask identity, page selection, deterministic planning, and repeated
incremental edits. Double inversion is a valid property only for an exactly reversible supported
color path; quantization, profile conversion, and adding a missing canvas prevent a universal
byte-level involution claim.

Fuzz the native tokenizer adapter, state interpreter, function parser, and resource traversal with
libFuzzer and ASan/UBSan. Bound recursion, decoded bytes, object count, execution steps, pixel count,
and wall time. Run risky native processing in a worker process so cancellation or a native crash
cannot publish an unverified output. Resource-limit defaults must be established against the corpus
in Stage 1, exposed as a typed policy, and included in diagnostic reports.

Current coverage: Hypothesis property tests check LZW round trips and lengths, and that the Python
inline image lexer and LZW decoder fail only with parser errors on arbitrary input. A differential
test compares native inline image spans with the Python lexer over generated images. The native
content scanner has a fuzz target (`tests/cpp/scan_fuzz.cc`) that checks span bounds and coded
rejections; `poe cpp-fuzz` runs it with libFuzzer when the compiler provides it and otherwise with a
deterministic mutation driver, both under ASan and UBSan. ctest runs a short driver campaign, so
`cpp-sanitize` exercises it on every check. The interpreter, function parser, and resource
traversal do not have fuzz targets yet.

Test the verifier by deliberately altering one protected property at a time: coordinate, glyph
string, font bytes, text advance, mask sample, alpha, annotation action, metadata value, or an
unselected resource reference. Each mutation must be rejected. These tests are more useful than
tests that merely reproduce the planner's own allowlist implementation.

### 9.6 Corpus and CI configuration

Commit small redistributable fixtures and their provenance. Keep the five local books untracked;
commit only a manifest and opt-in local runner. Structural checks cover all 1226 local pages.
Regular local runs render a fixed representative subset chosen by feature inventory; release
qualification renders all pages when the local corpus is available. Do not require copyrighted
books on public CI or upload screenshots/text from them as public artifacts.

External corpus files, its lock file, render outputs, reports, and minimized pages are never
committed or pushed. Render and corpus checks are heavy and run only on a developer machine; CI
runs structural checks only.

| Lane | Work |
| --- | --- |
| Every change (CI) | Existing Python checks; native unit tests; writer regression suite; small synthetic structural preservation suite. No renderers. |
| Native changes (CI) | ASan/UBSan jobs, compiler warnings, native coverage, binding lifetime/error tests. |
| Local render qualification | Synthetic render suite and harness self-tests (Section 9.7); smoke external corpus (Section 9.8); five-engine rendering on macOS; bounded fuzzing; repeated-update and resource-limit tests. Run before each stage boundary that changes output. |
| Release | Full supported-feature matrix; macOS/Linux/Windows wheels; Python 3.14; lowest supported dependencies; PDFKit and Acrobat/manual viewer checks. Before tagging, run local render qualification on the full external corpus and the local books; record only counts and engine identities in this document. |

Keep the existing 95% combined Python statement and branch coverage gate. Track C++ coverage
separately. Do not reduce existing checks or import boundaries to accommodate the new engine.
Expensive renderer/fuzz suites need dedicated jobs with explicit time limits, separate from the
ordinary 30-second unit-test limit.

For code stages run `uv run poe check`. For documentation and public docstring changes also run
`uv run --group docs properdocs build --strict`. Validate dependency changes using
`uv sync --locked --all-groups`, plus the lowest-dependency and wheel qualification lanes at the
appropriate stage. Add dependencies through uv; do not install packages manually into `.venv`.

Debug artifacts are opt-in: operator traces, resource-use graphs, patch manifests, profile details,
and render differences. Treat decoded content dumps as document data and keep them local by default.

### 9.7 Render-diff harness

Render comparison is secondary to Section 9.1, but it must be deterministic, self-tested, and
independent of the planner under test.

**Layout.** An unpublished package `qa/nvert_qa/` contains `engines.py`, `render.py`, `oracle.py`,
`classify.py`, `report.py`, `minimize.py`, and `corpus/`; its tests live in `tests/qa/`. Changes to
`pyproject.toml` keep CI unaffected:

- A `qa` dependency group (`uv add --group qa`): `pypdfium2`, `pymupdf`, `numpy`, `pillow`. The CI
  sync step and the `agents/docs/development.md` install command use `uv sync --locked --all-groups --no-group qa`.
- The main mypy `files` and pytest run exclude `qa/` and `tests/qa/` (`--ignore=tests/qa`), because
  they cannot import without the `qa` group. Ruff still lints `qa/` in `poe lint`.
- Local poe tasks: `qa-typecheck` (strict mypy over `qa` and `tests/qa`), `qa-test` (pytest over
  `tests/qa` with its own longer timeout), and `qa-check` (both checks). Run the smoke corpus
  separately with `corpus-run` after fetching and selecting its lock.
- An import-linter forbidden contract prevents `nvert` from importing `pypdfium2`, `fitz`, `pymupdf`,
  `numpy`, and `nvert_qa`. `nvert_qa` calls only public `nvert.services` use cases.

**Engine adapter.** An `EngineAdapter` protocol opens a document once (`open(pdf_bytes)`); the open
document reports `page_count` and `page_size(page)`, and `render(page, dpi)` returns the RGBA array,
text characters, vector boxes, and engine identity:

- `PdfiumEngine`: pypdfium2 with `may_draw_forms=True`, transparent background
  `fill_color=(0, 0, 0, 0)`, and no LCD text.
- `MupdfEngine`: `get_pixmap(alpha=True, colorspace=csRGB, annots=True)`, text from
  `get_text("rawdict")`, vector operations from `page.get_bboxlog()`. Antialiasing and ICC
  (`fitz.TOOLS.set_aa_level`, `set_icc`) are set explicitly. ICC is off: MuPDF's color management
  maps DeviceGray through a gray profile whose curve differs from sRGB, which contradicts the
  screen policy of Section 6.1 and makes inversion non-affine in that engine alone. Viewer color
  management is qualified by the Stage 7 viewer matrix, not by the oracle.
- `PopplerEngine`: `pdftocairo -png -transp -cropbox -antialias gray` for small release fixtures.
  Its executable version and hash are recorded. Text extraction and external-corpus T3 integration
  are not yet qualified.
- `PdfjsEngine`: the pinned Node `pdfjs-dist` display layer renders a transparent PNG through
  `@napi-rs/canvas`. Its bundle, canvas binary, Node binary, lock file, and render script hashes
  are recorded for release fixtures. Browser UI behavior and external-corpus T3 integration remain
  unqualified.

**Reliability rules.**

1. *Fixed, recorded configuration.* `EngineIdentity` records the engine version, the SHA-256 of the
   native library, DPI, antialiasing, ICC, annotation/form flags, and a hash of the system font
   list. Renders with different identities are never compared; the result is `ENGINE_MISMATCH`.
2. *Isolation.* Renders run in separate worker processes, one per file, engine, output, and chunk
   of at most eight pages, with a per-page wall timeout, CPU and memory limits, and a 50-megapixel
   limit. A worker that dies or stalls fails only the current page and is replaced from the next
   one. Exceeding the pixel limit lowers DPI and is recorded. An engine failure on the original
   page yields `RENDER_UNAVAILABLE`; a failure only on the output yields `FAIL`. The no-op output is
   checked for byte identity with the source instead of being rendered.
3. *Stability control.* The original page is rendered twice, in separate worker processes. If the
   renders differ, the page is
   `UNSTABLE` and is excluded from T0 and T2 with a report entry. Pages with nonembedded fonts are
   marked `FONT_SUBSTITUTION` and compared only within one identity.
4. *Absolute metrics only.* Use failing pixel counts, maximum channel delta, and connected
   components with bounding boxes. SSIM and PSNR are never pass criteria. Tolerances live in the
   versioned `qa/tolerances.toml` with a rationale per value; changing one requires updating this
   section.
5. *Resolution.* The synthetic suite and the smoke corpus render at 72 and 144 DPI; the full corpus
   at 144 DPI; selected pages with fine detail at 300 DPI.

**Oracle tiers.** All comparisons except T3 are within one engine.

| Tier | Applies to | Invariant |
| --- | --- | --- |
| T0 identity | No-op, comment probe, unselected pages | RGBA buffers are byte-identical. |
| T1 geometry | Every transformation | (a) The alpha channel of a transparent-background render is byte-identical: coverage does not depend on paint color and masks are protected. The only exception is an authorized background fill, where alpha must be 255 across the page box. (b) `get_bboxlog` yields the same operation types and boxes (±0.01 pt) apart from authorized background insertions. (c) Text characters, order, and boxes (±0.01 pt) match in both engines. |
| T2 color | Simple pages per the independent classifier | For an affine map `f` such as inversion `255 − x`: `output == f(original composited over white)`. This holds on antialiased edges and over the canvas because `255 − (a·c + (1 − a)·255) = a·(255 − c)`, which equals inverted content over a black background. Until Stage 4 adds a canvas, inversion
runs T2 without one: each paint's premultiplied color `P` becomes `255·a − P`, so the expectation
over the white viewer canvas is `255 − a·c` for straight color `c`. Interiors of image boxes not overlapped by vector content must be unchanged while images are preserved. For non-affine replacement, exclude a 2-pixel band around edges. Corpus runs also exclude that band for inversion: both engines round every composited layer to 8 bits, so fully covered pixels where several antialiased edges overlap drift by up to 8 levels (measured on the smoke corpus) in a direction the inversion reverses. Within 2 pixels of an edge that appears only in the output, deviations up to 4 levels are also excluded: MuPDF blends the shared edge of abutting same-color fills toward the backdrop, so the seam is invisible over white and shows once the backdrop is inverted; larger deviations still fail. The synthetic self-tests keep the full-pixel comparison. Tolerance: ±2 levels per channel. |
| T3 engine drift | Every transformation | Per-pixel `abs(pdfium(output) − mupdf(output))` must not exceed `abs(pdfium(original) − mupdf(original))` by more than the tolerance. Alpha disagreement must not grow at any pixel, because coverage does not depend on paint color. Color is compared only where the engines agreed on the original pixel, all four renders are opaque, and no render has a color edge within the 2-pixel band: where the engines already disagreed (for example, an element only one engine draws), a color change rescales that disagreement without either engine reading the output differently, and engines antialias and composite edges with different rounding. This catches output that one engine interprets differently without an expected image. If the engines already render the original at different pixel dimensions (for example `/UserUnit` or a degenerate `/CropBox`), T3 is `SKIPPED`; an output whose dimensions differ from its own engine's original fails. |

**Independent simple-page classifier.** `classify.py` uses pikepdf and never the planner or the
transformer. A page is simple when its resources, recursively through Forms and Patterns, contain
none of the following:

- ExtGState entries with `BM` other than `Normal`, `SMask`, `CA`/`ca` below 1, `OP`/`op`, or `TR`.
- Shadings or patterns.
- Color spaces other than DeviceGray and DeviceRGB, or ICC equivalents when the engine CMS is off.
- Type 3 fonts, optional content, or annotations whose appearance exceeds their rectangle.

The map `f` is implemented in `oracle.py` without importing `nvert.services`, consistent with
Section 9.2. Pages with ICC, CMYK, or other complex spaces run T2 in `observe` mode, which reports
but does not fail. Stage 5 contract qualification does not promote them to simple pages; the
CalGray renderer exception remains visible in the synthetic QA suite.

**Harness self-tests.** `tests/qa/` runs locally through `poe qa-test`, not in CI:

- Handcrafted mutants must each fail their assigned tier: a glyph shifted by 0.5 pt, a color off by
  1/255 on a simple page, a removed path, a changed image sample, a changed alpha, a missing
  background, and a moved annotation.
- Comparing each synthetic original with itself must produce zero failures.
- Handcrafted inverted fixtures with independently known pixels must pass T2.

**Reports.** `report.py` writes one JSONL record per page with the file hash, page, tier, status,
metrics, and failure boxes, plus a local HTML report with original, output, expected image, and a
difference heatmap. Reports are written outside the working tree or to the ignored `qa-reports/`
and are never uploaded.

**Minimization.** `minimize.py` extracts the failing page into a separate PDF with pikepdf. This
rewrite is acceptable only for reproduction. It confirms the failure persists, then runs time-boxed
delta debugging over top-level operators and `q`/`Q` blocks of the content stream while the failure
reproduces. The output is the minimal page, its V2 feature inventory, and the failing tier, all kept
local. A developer then writes an equivalent synthetic fixture under `tests/`.

### 9.8 External corpus

**Files.**

- `qa/corpus/sources.toml` (committed): source definitions with URL, kind, pinned commit, license,
  and policy. This is tool configuration, not corpus content.
- `lock.json` (selected entries: ID, source, URL or archive member, SHA-256, size, license, tier,
  feature vector), downloaded PDFs, staging, renders, reports, and minimized pages live only under
  `--corpus-dir`, by default `~/.cache/nvert-corpus`, outside the working tree.
- `.gitignore` also ignores `qa-reports/` and `.corpus/` in case the cache is placed in the
  repository.
- The five books in `test_files/` are the `local` source, identified by the hashes in Section 4.1.

Deterministic selection (seed plus pinned sources) makes the lock reproducible without committing
it. `corpus-run` records the lock-file hash so local runs can be compared.

**Sources.**

| Source | Acquisition | License and policy |
| --- | --- | --- |
| `pdfjs` | `mozilla/pdf.js` at a pinned commit, `test/pdfs/*.pdf`; `*.link` files are downloaded from their URLs and unreachable ones marked `unavailable`. | Apache-2.0 repository; linked files have unknown licenses. |
| `pdfium` | `pdfium` `testing/resources/*.pdf`; `.in` templates are skipped. | BSD. |
| `qpdf` | `qpdf/qpdf` `qpdf/qtest/qpdf/*.pdf`. | Apache-2.0. |
| `poppler` | `poppler/test` (freedesktop GitLab). | Mixed. |
| `verapdf` | `veraPDF/veraPDF-corpus` at a pinned commit. The PDF/UA Reference Suite has no scriptable download (pdfa.org refuses automated requests), so it is downloaded by hand and added with `--source local --local-dir`. | CC BY 4.0 or per source. |
| `commoncrawl` | Digital Corpora `CC-MAIN-2021-31-PDF-UNTRUNCATED` (7933 zip archives of about 1000 PDFs, 1–3 GB each): seeded archives and seeded PDF members are read through HTTP range requests, so neither a whole archive nor a staging directory is stored. | Third-party rights. |
| `govdocs1` | Digital Corpora GovDocs1 (1000 zip archives of 1000 mixed files): seeded archives and seeded `.pdf` members through range requests. | Mostly public domain. |
| `arxiv` | Seeded identifiers across months from `export.arxiv.org` (version `v1`), at least 3 seconds between requests. arXiv may regenerate a PDF, so the pool hash, not the URL, identifies the file. | arXiv license. |

All sources are local-only regardless of license.

**Downloader safety.** HTTPS only; per-file and per-run size limits (`--max-gib` lowers the run
limit); SHA-256 verified after download and on every use; zip members are read into memory with a
bound of their declared size, never extracted to archive paths, and must start with `%PDF-`; each
range request carries the archive ETag (`If-Match`), so a changed archive stops the read; nothing
downloaded is executed; files are parsed only through the isolated worker (`nvert_native.isolated`,
`WorkerPolicy`). Files above the 256 MiB `InspectionPolicy` input limit go into a small `expected-reject` bucket.

**Feature-based selection.** `corpus/select.py` builds a feature vector per candidate from the V2
inspection and native scan plus a light pikepdf extractor:

- PDF version and Producer family (pdfTeX, Word, InDesign, Skia/Chrome, LibreOffice, Quartz,
  Ghostscript, scanners, and others).
- Xref kind, object streams, incremental updates, linearization, encryption, signatures, tagging,
  and PDF/A or PDF/UA claims.
- Optional content, AcroForm and XFA, and annotation types.
- Font types, including Type 3 and nonembedded fonts.
- Color spaces (ICC, CMYK, Separation, DeviceN, Lab, Indexed), shading and pattern types, and
  transparency (SMask, BM, CA).
- Image filters (DCT, JPX, JBIG2, CCITT) and inline images.
- Page-count and size buckets, and whether qpdf reported repairs.

Selection is greedy set cover with a quota `k` per feature value (smoke `k = 3`, full `k = 30`),
then stratified random fill by Producer family. Selection is deterministic for a seed and the
candidate-pool hashes; reselecting from the same pool produces an identical lock. Updating the lock
is always an explicit command.

| Tier | Target |
| --- | --- |
| Smoke | About 300 files, about 2 GB; regular local runs. |
| Full | About 5,000–10,000 files, about 30–50 GB; release qualification. |

**Commands** (local poe tasks): `corpus-fetch --tier smoke|full`, `corpus-select --seed N`,
`corpus-run --tier … --checks structure,render [--images skip|recolor]`, `corpus-report`, and
`corpus-minimize <id> <page>`. A `recolor` run has its own run identity; `skip` runs keep the
identity they had before the option existed, so they resume and compare as before.

The runner parallelizes by file in processes (`--jobs`, default 6; largest files are submitted
first), is resumable, and stores JSONL results keyed by file hash, git revision, and
`EngineIdentity`. Statuses are `PASS`; `REJECTED(code)`, an acceptable
outcome for unsupported features whose per-feature counts are a product metric; and
`FAIL(tier)`, `CRASH`, `TIMEOUT`, or `UNSTABLE`. The report highlights failures new since the
previous local run.

## 10. Initial capability and rejection policy

The architecture must recognize more features than the first release can transform. Inspection
coverage and transformation coverage are separate report fields.

Ship a capability only after its positive and negative fixtures, writer checks, and relevant viewer
tests pass. Unsupported required features receive stable diagnostics, not best-effort output.
In particular, initially reject:

- Signed-document transformation.
- Unresolved required CMYK/ICC interpretation.
- Nonlinear gradient/function transformations without an exact supported representation.
- Resource clones that would invalidate tagging or alter unselected/mask uses.
- Unqualified alpha/Matte/color-key image transformations and JBIG2 pixel recoloring.
- Dynamic appearances whose future regeneration would defeat the requested operation.
- Malformed or ambiguous input that would require repair.
- Encryption/version/conformance combinations not covered by the qualified writer.

An unrelated unsupported object that is copied untouched does not automatically block a request.
The planner must establish that it cannot affect the selected paint or any protected dependency.
Conservative rejection is preferable to an unproven assumption, and the report must identify the
dependency that caused it.

## 11. Remaining engineering risks and qualification gates

These are implementation gates, not unanswered product preferences:

1. **Writer fidelity:** qualify exact non-color numeric values, hybrid xref, sparse IDs, encryption
   revisions, and metadata suppression. The in-memory probes did not exhaust these cases.
2. **Parser strictness:** identify repairs and parser disagreement rather than trusting qpdf's
   recovery flag. Test malformed inputs against independent readers.
3. **Context-sensitive reuse:** prove that cloning and cache keys distinguish inherited state,
   selected pages, mask roles, and tagging constraints.
4. **Color exactness:** separate representable solid/affine edits from nonlinear transformations
   that cannot meet the contract. Do not expand coverage through unreported approximation.
5. **Background classification:** support a conservative provable subset and explicit canvas
   addition; do not infer semantics solely from color or bounding boxes.
6. **Native distribution:** qualify Python 3.14 bindings and wheels on target platforms, dependency
   licenses, profile redistribution, and native failure isolation.
7. **PDF 2.0:** acquire the complete normative text and test applicable errata before advertising
   broad PDF 2.0 coverage.
8. **Viewer compatibility:** record tested engines and limitations. The current research contains
   no rendering validation and must not be presented as completed cross-viewer qualification.
9. **Renderer determinism:** engine versions, antialiasing, color management, and system font
   substitution change pixels. Compare only within a recorded `EngineIdentity` and report unstable
   pages instead of widening tolerances.
10. **Corpus provenance:** external files carry third-party rights and may be malformed or hostile.
    Keep them local, hash-verified, parsed only in isolated workers, and out of Git and CI.
11. **Clones in encrypted documents:** copied raw string values stay encrypted with the source
    object's key, so a clone or resource copy under a new object number would carry undecryptable
    strings. Stage 3 rejects such plans with `UNSAFE_RESOURCE_ISOLATION`. A future extension
    decrypts each copied string with the source object's key, re-encrypts it under the new number
    (AESV2/AESV3), and lets the verifier compare the plaintexts independently; an encrypted shared
    Form is its qualifying fixture.

## 12. Implementation stages and acceptance criteria

Each stage produces a reviewable change, tests, and an update to this document. Stop at its boundary
and provide an English Conventional Commit suggestion. Do not proceed to the next stage until the
user resumes. Do not claim the full engine is complete when only a stage has passed.

| Stage | Status | Deliverable |
| --- | --- | --- |
| 0 | Complete | Research, accepted contract, and this handoff document. |
| 1 | Complete | Reader inventory, preservation verifier foundation, qualified incremental writer. |
| 1b | Complete | Local external corpus tooling and render-diff harness. |
| 1c | Complete | Qualified compatibility expansion for rejected local PDFs. |
| 2 | Complete | Native lexical/state engine and basic solid-color transformations. |
| 3 | Complete | Text selection, invocation contexts, and safe shared-resource isolation. |
| 4 | Complete | Explicit-background recognition and authorized canvas handling. |
| 5 | Complete; CalGray renderer exception documented | Contract-qualified complex color spaces, patterns, functions, and gradients. |
| 6 | Complete | Optional image recoloring and supported annotation/form color surfaces. |
| 7 | In progress | V2 CLI, migration documentation, packaging, and release qualification. |

### Stage 1: preservation infrastructure before recoloring

Progress (2026-10-10): Added the first V2 service records and a strict inventory reader using
pyHanko 0.37.0 and pypdf 6.20.0 as independent structural readers. The reader records input hash,
versions, revision count, page references, encryption and signature presence; it rejects malformed
headers, parser disagreement, oversized inputs, and encrypted inputs without credentials. Five
synthetic inventory tests pass, and inspection succeeded on all five local PDFs (1226 pages).
`uv sync --locked --all-groups`, `uv run poe check` (180 tests, 98.01% coverage), and
`uv run --group docs properdocs build --strict` passed. The native reader, full feature inventory,
production writer, general verifier, and remaining acceptance fixtures are not implemented;
Stage 1 is not complete.

Further progress (2026-10-10): Added an isolated pyHanko incremental writer probe for a harmless
page-content comment and a structural verifier for that probe. The probe preserves the exact input
prefix, original object generation, page `Contents` references, metadata, and effective version in
synthetic tests. It succeeded on all five local PDFs, including the xref-stream sample; independent
pypdf and pikepdf checks found only the selected stream and required revision bookkeeping changed.
The verifier rejects an undeclared stream edit and a changed original prefix. This is a narrow
diagnostic path, not the production patch planner, publication service, or fully qualified writer.
The follow-up `uv run poe check` passed with 188 tests and 95.17% branch coverage; the synthetic
verifier tests also reject a protected catalog change. The full local corpus probe and verifier
passed for one first-page content stream in each document.

Further progress (2026-10-10): Added an atomic publication path for the diagnostic probe and a
byte-identical no-op copy. It verifies the candidate before writing a temporary file on the
destination filesystem, rechecks the input hash and output collision, and publishes with an atomic
link or explicit replacement. Synthetic tests cover aliases and hardlinks to the input, existing
outputs, source changes, verification failure, output creation during verification, and temporary
file cleanup after a write failure. This path remains diagnostic; general patch publication and
source-snapshot race qualification remain open Stage 1 work.

Further progress (2026-10-10): Created the separate `nvert-native` uv workspace member with
scikit-build-core 1.1.1, nanobind 2.15.0, C++20, libqpdf, and Little CMS 2. The narrow
read-only binding reports structural counts and native library versions. Its wheel and source
distribution built locally with libqpdf 12.4.2, Little CMS 2.19.1, CMake 4.4.4, and Ninja
1.13.2; two standalone native binding tests passed. The reader opened all five local PDFs.
The native package is not yet a dependency of the main application, and platform CI, native
failure isolation, lexical spans, exact native dependency hashes, and release wheel qualification
remain open.
Import-linter boundaries now keep native and independent PDF libraries out of CLI, configuration,
and utility modules. The root Python suite remains separate from the native test lane.

Further progress (2026-10-10): Added a native decoded-content scanner that returns immutable
lexical spans with owning object reference, exact byte offset, length, token kind, and raw bytes.
It retains whitespace, comments, and original token spelling. Decoded-byte and token limits are
enforced, including for Flate-compressed streams. Seven native tests cover byte reconstruction,
limits, invalid references, and explicit inline-image rejection. The native wheel and source
distribution build, `uv run poe check` passes with 200 tests and 95.38% branch coverage, and the
strict docs build passes. The scanner is a foundation for
the span model, not yet a complete PDF content interpreter: inline images, cross-stream lexical
boundaries, original-byte hashes, worker isolation, and production patch application remain open.

Further progress (2026-10-10): Added typed decoded-content patches with a whole-stream hash and
per-span SHA-256 preconditions. The patch applier uses original offsets, preserves all unselected
bytes, and rejects overlapping, out-of-range, and wrong-stream edits. The diagnostic incremental
writer now uses it for its comment insertion. Nine new patch tests pass; `uv run poe check` passes
with 209 tests and 95.58% branch coverage. This is still a diagnostic writer path; native span
conversion, general transform planning, and independent verification of arbitrary patches remain
open.

Further progress (2026-10-10): The incremental writer accepts a verified set of patches for one
page-content stream. The independent pikepdf-based candidate check reconstructs expected content
from original spans and rejects undeclared content changes while checking the original prefix,
page count, stream dictionary, and unrelated objects. The fixed comment probe remains available
through the same writer core. Tests cover multiple out-of-order patches, stale spans, invalid
plans, and unexpected extra content. `uv run poe check` passes with 214 tests and 95.66% branch
coverage. This is a single-stream diagnostic path, not the final operation-aware
verifier or a multi-object transformation writer.

Further progress (2026-10-10): Added a typed single-stream revision request and connected the
verified patch writer to atomic publication. The common publication path checks the planned input
hash, verifies the candidate before creating the destination, rechecks source and output paths,
and supports a byte-identical no-op. Tests cover published content, no-op copies, verification
failure, and source modification during verification. `uv run poe check` passes with 218 tests and
95.73% branch coverage. The path remains diagnostic; immutable source-snapshot qualification,
multi-stream plans, and operation-aware verification remain open.

Further progress (2026-10-10): Publication now keeps the source file descriptor open while using
an immutable in-memory byte snapshot for writing and verification. Before publication it rechecks
the descriptor and path identity, size, modification/change times, and content hash. Tests reject
source replacement with identical bytes, path removal, in-place content changes, and timestamp
changes during verification. `uv run poe check` passes with 221 tests and 95.63% branch coverage.
There remains a narrow interprocess race after the final source check; a stronger publication
protocol is required before claiming full source-snapshot race qualification.

Further progress (2026-10-10): The native scanner can read an ordered page `Contents` array as
one lexical sequence while returning spans with each source stream's object reference and local
decoded-byte offset. Empty members are retained as boundaries, whitespace tokens may be split
across streams, and a non-whitespace token crossing a boundary is rejected. Aggregate decoded-byte,
token, and stream-count limits apply. Eleven native tests cover arrays, compressed streams, empty
content, ownership, boundary rejection, and limits. Root checks and native package build remain
separate; inline-image parsing and full content interpretation remain open.

Further progress (2026-10-10): Added a committed synthetic classic-xref fixture with sparse used
IDs, free entries, an indirect null, a content stream at generation 2, and an existing incremental
revision. The writer and verifier preserve the content reference, `/Size`, original prefix, and
revision chain through two additional updates. The verifier now compares live xref references and
serializes scalar objects through pypdf, so mutation tests reject replacement of the indirect null
or reuse of a free entry instead of crashing on a primitive pikepdf value. `uv run poe check` passes
with 225 tests and 95.88% branch coverage. Hybrid xref, malformed `/Size`, and complete changed-
object accounting remain open.

Further progress (2026-10-10): Added a synthetic PDF 1.5 fixture with compressed objects and an
xref stream. The incremental probe keeps the original byte prefix, content-stream reference, and
compressed objects while adding exactly one required xref stream in a second revision; the
independent verifier accepts only that bookkeeping object. A separate fixture confirms that a
29-digit decimal in a protected stream dictionary retains its exact spelling in the replacement
object. `uv run poe check` passes with 227 tests and 96.21% branch coverage. Hybrid xref and
broader numeric serialization qualification remain open.

Further progress (2026-10-10): A test now generates a genuinely signed PDF with a temporary
self-signed certificate. Inventory detects its signature, and publication rejects both a patch
probe and a no-op copy with `SIGNED_INPUT` before creating output. A damaged `startxref` is
classified as `MALFORMED_INPUT` by inventory and publication; the direct writer reports a
`WriterError` instead of leaking a parser exception. Cryptography is an explicit dev dependency
for the signing fixture. `uv run poe check` passes with 229 tests and 96.43% branch coverage.
Malformed `/Size`, hybrid xref, and broader signed-file qualification remain open.

Further progress (2026-10-10): Regression tests now corrupt `/Size` in either the original or
latest revision of classic-xref and xref-stream PDFs. Strict inventory reports `MALFORMED_INPUT`,
the direct writer reports a malformed-input `WriterError`, and even no-op publication leaves no
output. `uv run poe check` passes with 233 tests and 96.43% branch coverage. Hybrid xref and
dangling-reference qualification remain open.

Further progress (2026-10-10): Added a synthetic hybrid-reference PDF whose classic xref table
points to an xref stream containing compressed objects. Inventory now includes pyHanko's separate
hybrid-reference flag when reporting xref-stream presence. Strict pyHanko, pypdf, and pikepdf
readers accept the fixture; byte-identical no-op publication and a verified incremental content
probe preserve its object references and original byte prefix. `uv run poe check` passes with
234 tests and 96.43% branch coverage. Dangling-reference and complete changed-object
qualification remain open.

Further progress (2026-10-10): The inventory now traverses indirect references reachable from the
effective trailer, including page content and resource dictionaries. It rejects references absent
from the live xref or marked free, and a typed 100,000-object limit bounds the traversal while
allowing shared objects and cycles. Tests corrupt `/Contents` and `/Resources` references and
confirm that even no-op publication leaves no output; a low object limit has its own rejection
test. `uv run poe check` passes with 237 tests and 96.40% branch coverage. Full feature inventory
and complete changed-object accounting remain open.

Further progress (2026-10-10): The diagnostic verifier now permits a newly allocated xref-stream
object only when it is the target of the candidate's final `startxref`. It also checks that the
new revision's `/Prev` points directly to the source's final xref section. Mutation tests reject
an extra object disguised as `/Type /XRef` and an extra content-identical revision. The full
`uv run poe check` gate passes with 239 tests and 96.05% branch coverage. General operation-aware
changed-object accounting remains open.

Further progress (2026-10-10): Strict inventory now validates PDF header and catalog `/Version`
syntax instead of accepting pyHanko's permissive pattern matching. A PDF 1.4 header with a 2.0
catalog override and a PDF 2.0 header without an override both retain their effective version
after a verified incremental probe. Malformed version spellings produce `MALFORMED_INPUT`.
`uv run poe check` passes with 243 tests and 96.10% branch coverage. This does not establish
general PDF 2.0 conformance.

Further progress (2026-10-10): The diagnostic writer and independent verifier now accept a batch
of typed page-content revisions and replace multiple existing streams in one incremental update.
They reject duplicate stream requests, stale decoded hashes, and an undeclared change to either
stream; the verifier reports all edited object references in stable order. The single-stream API
uses the same path. `uv run poe check` passes with 244 tests and 95.78% branch coverage. Atomic
publication of multi-stream batches and operation-aware verification remain open.

Further progress (2026-10-10): Atomic publication now accepts a typed batch of content-stream
revisions, verifies the complete candidate before creating output, and reuses the existing source
snapshot and destination checks. The single-stream publication API delegates to this path. A test
publishes two stream edits in one revision and confirms that a stale second-stream hash leaves no
output or temporary file. `uv run poe check` passes with 245 tests and 95.80% branch coverage.
Operation-aware verification and a stronger final source-snapshot race protocol remain open.

Further progress (2026-10-10): Content patches whose final decoded stream bytes equal the
original are omitted from the incremental update. A fully unchanged patch batch returns the exact
source bytes without a new revision; a mixed batch updates only changed streams, and the verifier
reports only their references. Atomic publication accepts the verified identity patch as a
byte-identical copy. `uv run poe check` passes with 246 tests and 95.86% branch coverage.

Further progress (2026-10-10): The verifier now compares protected trailer entries across
revisions, including unknown keys, and checks that `/ID[0]` is preserved while allowing `/ID[1]`
to change or a new ID pair on an ID-less input. It also checks `/Size` against the highest
permitted xref-stream bookkeeping object. Mutation tests cover classic and xref-stream trailers.
`uv run poe check` passes with 250 tests and 95.69% branch coverage.

Further progress (2026-10-12): Atomic publication now rechecks the open source snapshot and
destination after the temporary output has been flushed and synced, immediately before linking or
replacing the destination. Tests change the source and create a destination alias during temporary
output writing; both operations reject publication and remove the temporary file. `uv run poe check`
passes with 252 tests and 95.70% branch coverage. An external mutation between the final check and
the filesystem publication call remains a race to qualify before Stage 1 completion.
Operation-aware semantic no-op detection beyond decoded-byte equality remains open.

Further progress (2026-10-12): A serialization probe found that pyHanko rewrites a protected
negative-zero value in a replaced stream dictionary as positive zero, and the effective-value
verifier had accepted it. The writer now rejects this unsupported dictionary serialization before
output; content bytes with negative zero remain eligible for editing. Tests also cover nested
high-precision decimals and binary strings that the writer preserves. The initial lexical gate was
conservative and could reject negative-zero text inside a dictionary string or comment.
`uv run poe check` passes with 257 tests and 95.60% branch coverage.

Further progress (2026-10-12): The negative-zero gate now walks the raw stream dictionary's PDF
tokens, skipping literal and hex strings, names, and comments, and stops at the matching dictionary
close. Tests confirm that these protected text values pass while numeric negative zero, including
one after a string containing `stream`, still fails before writing. `uv run poe check` passes with
263 tests and 95.86% branch coverage.

Further progress (2026-10-12): End-to-end rejection tests now confirm that an encrypted PDF is
reported as `UNSUPPORTED_ENCRYPTION` by inventory, rejected by the direct writer, and never
published, including a requested no-op copy. Byte-identical no-op publication is also covered for
sparse classic-xref and xref-stream PDFs, alongside the existing hybrid-reference and ordinary
classic fixtures. `uv run poe check` passes with 266 tests and 95.99% branch coverage.

Further progress (2026-10-12): A synthetic preservation fixture now combines Info and XMP metadata,
a link annotation with a URI action, an unknown catalog entry, text content, and page rotation.
The diagnostic content revision changes only the selected stream; the independent verifier accepts
it, and the protected values remain unchanged after reopening the candidate. `uv run poe check`
passes with 267 tests and 95.99% branch coverage.

Further progress (2026-10-12): The native package now exposes a typed `ScanPolicy` with provisional
defaults of 4 MiB decoded content, 250,000 tokens, and 64 content streams per page. Bounded page
and object-stream wrappers use it; lower-level calls retain explicit limits. Across the five ignored
local PDFs (1226 pages), the largest decoded page content was 47,083 bytes and the largest page
had 8 content streams; no document content was retained. The token limit still needs corpus-wide
measurement and adversarial qualification. The native sdist and wheel rebuilt on Python 3.14.5
with scikit-build-core 1.1.1, nanobind 2.15.0, CMake 4.4.4, libqpdf 12.4.2, and Little CMS 2.19;
12 native tests pass. The root `uv run poe check` passes with 267 tests and 95.99% branch coverage.
Platform CI and exact native dependency hashes remain open.

Further progress (2026-10-12): Added an opt-in local corpus probe that reports only input hashes,
page counts, maximum decoded page bytes and token counts, and rejection-code counts. All five
ignored local PDFs matched the recorded hashes and all 1226 pages passed the default native scan;
the largest page had 16,947 tokens. The 250,000-token default is above this observed maximum, but
adversarial and broader-corpus qualification remain open. No book contents or filenames are stored
in the report.

Further progress (2026-10-12): Same-revision mutation tests now replace the allowed content
stream while also changing either the Info title or a link annotation's URI action. Both candidates
have exactly one new revision and are rejected by the independent verifier as protected-object
changes. `uv run poe check` passes with 269 tests and 95.99% branch coverage. Other protected
surfaces still need targeted mutation fixtures.

Further progress (2026-10-12): Same-revision mutation tests now alter a path coordinate, a text
string, or a text-position advance inside the permitted content stream while adding the expected
diagnostic comment. The independent verifier rejects all three as unexpected stream content.
`uv run poe check` passes with 272 tests and 95.99% branch coverage.

Further progress (2026-10-12): A same-revision mutation test now swaps an unselected page font
reference to a distinct but value-identical font object while making the permitted content edit.
The fixture confirms the candidate's reference changed, and the verifier rejects the page-object
mutation. `uv run poe check` passes with 273 tests and 95.99% branch coverage.

Further progress (2026-10-12): Same-revision mutation fixtures now change a soft-mask image
sample or the referenced graphics state's nonstroking alpha while adding the permitted content
comment. The verifier rejects the mask as changed stream bytes and the alpha as a changed
protected object. `uv run poe check` passes with 275 tests and 96.12% branch coverage.

Further progress (2026-10-12): A same-revision mutation fixture now changes the bytes of an
embedded font program while keeping its stream dictionary identical and adding the permitted
content comment. The verifier rejects the changed font stream bytes. This completes the listed
single-property verifier mutation cases in Section 9.5; broader operation-aware verification is
still open. `uv run poe check` passes with 276 tests and 96.12% branch coverage.

Further progress (2026-10-12): Publication now inventories the immutable input byte snapshot
already held for writing and verification, instead of reopening the source path for structural
inspection. A path replacement during inventory is rejected after the snapshot inspection; byte
and path inventory agree on unchanged input. `uv run poe check` passes with 278 tests and 96.09%
branch coverage. The separate race between the last source check and filesystem publication still
requires qualification.

Further progress (2026-10-12): Publication now enforces the inspection byte limit before loading
the source and bounds the initial read to that limit plus one byte. Repeated snapshot checks read
at most the original size plus one byte and compare file and path identity around the read. An
oversized sparse input is rejected with `RESOURCE_LIMIT` before any output is created. The full
`uv run poe check` passes with 279 tests and 95.64% branch coverage.

Further progress (2026-10-12): A deterministic publication test grows the source immediately
after its initial `fstat`, past the byte limit but before the bounded read. Publication returns
`RESOURCE_LIMIT` without a temporary or final output. `uv run poe check` passes with 280 tests
and 95.76% branch coverage.

Further progress (2026-10-12): The main CI workflow now has a separate macOS native job that
installs libqpdf, Little CMS 2, pkg-config, CMake, and Ninja, builds the native sdist and wheel,
and runs the standalone native tests from the locked workspace environment. The same build and
test commands pass locally with 12 native tests. Platform-wide wheel, sanitizer, and native
coverage qualification remain open.

Further progress (2026-10-12): The native lane now records a JSON qualification artifact with
the package and Python versions, platform, and resolved paths and SHA-256 hashes of the installed
extension, libqpdf, and Little CMS 2 shared libraries. The record is generated from the
`pkg-config` library paths, printed in the CI log, and uploaded as a pinned-action artifact. A
local run records libqpdf 12.4.2 and Little CMS 2.19; profiles and renderers are not yet used.
Homebrew formula revisions are still not pinned for release builds.

Further progress (2026-10-13): The native CMake build now requires the exact `pkg-config`
versions libqpdf 12.4.2 and Little CMS 2.19. The qualification record includes SHA-256 hashes
for both the built sdist and wheel and requires the wheel extension to match the tested binary;
CI uploads those archives with the record. Homebrew formula revisions, build-tool binaries,
profiles, renderers, and cross-platform wheel qualification remain open.

Further progress (2026-10-13): The opt-in corpus runner can verify byte-identical no-op
publication through the diagnostic preservation path. All five ignored local PDFs passed: the
published file hashes matched the input hashes, and no PDF content or filenames entered the
report. This covers no-op publication on the available corpus; it does not qualify recoloring or
the final source-publication race.

Further progress (2026-10-13): The independent verifier now compares the objects physically
written after the source prefix with the declared content streams and, for xref-stream output, its
single bookkeeping object. Same-revision fixtures for classic and xref-stream PDFs rewrite an
unchanged page object alongside the allowed content edit; both are rejected even though the
page's parsed value is identical. Full accounting of free-entry changes and unreferenced bytes in
the appended revision remains open.

Further progress (2026-10-13): The verifier now rejects any object freed in the candidate's
latest xref section. A mutation fixture adds a redundant free entry for an already-free sparse ID
in the same content-edit revision; both strict readers accept the PDF, but verification rejects it.
The root `uv run poe check` passes with 283 tests and 95.56% branch coverage. Xref entry zero
bookkeeping and unreferenced bytes in the appended revision still need qualification.

Further progress (2026-10-13): The verifier now parses every object recorded at a new xref
offset, checks its object header and terminator, and rejects non-whitespace gaps before the final
classic xref table or after a final xref-stream object. Mutation fixtures insert an unreferenced
object in each location; strict PDF readers accept both, while verification rejects them. The
root `uv run poe check` passes with 285 tests and 95.20% branch coverage. In-memory comment
revisions on all five ignored local PDFs also pass the new verifier. Classic trailer text and
xref-entry-zero bookkeeping still need byte-level qualification.

Further progress (2026-10-13): The verifier now checks the object-zero free entry in the latest
classic xref table and the decoded object-zero entry in a new xref stream. Mutation fixtures
change its free-list link without changing any live object; strict readers accept both variants,
but verification rejects them. The full `uv run poe check` passes with 287 tests and 95.15% branch
coverage. In-memory comment revisions on all five ignored local PDFs pass the new check. Classic
trailer text and the source-publication race remain open.

Further progress (2026-10-13): The verifier now requires the appended classic xref table to use
the pinned writer's entry syntax, parses its trailer dictionary, and permits only whitespace
before the final `startxref`. Mutation fixtures insert comments before and after the trailer
dictionary; strict readers accept both, while verification rejects them. The full
`uv run poe check` passes with 289 tests and 95.09% branch coverage. In-memory comment revisions
on all five ignored local PDFs pass. This qualifies the current writer's classic trailer layout;
the source-publication race and broader PDF feature inventory remain open.

Further progress (2026-10-13): Publication now reads back the flushed temporary output and
compares its SHA-256 with the verified in-memory candidate before linking or replacing the
destination. Tests corrupt the temporary file after `fsync` for both new-output and overwrite
paths; publication reports `PRESERVATION_CHECK_FAILED`, removes the temporary file, and leaves an
existing destination unchanged. The full `uv run poe check` passes with 291 tests and 95.11%
branch coverage. Byte-identical no-op publication still passes for all five ignored local PDFs.
External mutation after the final source or temporary-file check remains a separate race.

Further progress (2026-10-13): The inventory now records sorted reachable object references with
their generations and independently cross-checks the presence of catalog entries for output
intents, optional content, structure, AcroForm, and XMP metadata. The typed inventory schema is
version 2. These flags report structural presence, not conformance validation or full paint-feature
coverage. Synthetic fixtures cover all five entries and parser disagreement. `uv run poe check`
passes with 294 tests and 95.16% branch coverage; the strict docs build passes. All five ignored
local PDFs pass the expanded inventory, including the optional-content/AcroForm/tagged sample.
Broader feature traversal remains open.

Further progress (2026-10-13): The inventory now resolves each page's effective `/Resources`
through the original indirect page-tree chain, retaining the owning node, direct or indirect
dictionary identity, and all category names. It rejects invalid resource types, direct parent
links, and parent cycles. The typed inventory schema is version 3. Synthetic tests cover inherited,
overridden, and absent resources; all five ignored local PDFs pass the expanded inspection.
`uv run poe check` passes with 299 tests and 95.18% branch coverage. Nested resource uses and
color-bearing feature traversal remain open.

Further progress (2026-10-13): The inventory now records each page's original `/Contents` form
(absent, single stream, or array), the indirect array identity when present, and ordered stream
references with generations. It rejects non-stream members and invalid content values before
planning. The typed inventory schema is version 4. Synthetic tests cover direct and indirect
arrays, repeated references, absent content, and malformed members. All five ignored local PDFs
pass, including samples with 15 and four pages using `Contents` arrays. `uv run poe check` passes
with 305 tests and 95.20% branch coverage. Cross-stream interpretation remains Stage 2 work.

Further progress (2026-10-13): Path-based inspection now reads a byte-bounded immutable snapshot
before invoking either parser. The recorded size and SHA-256 describe that snapshot, and growth
past the configured byte limit after the initial stat check is rejected. Synthetic tests cover
growth and replacement between stat and read. `uv run poe check` passes with 307 tests and 95.15%
branch coverage; all five ignored local PDFs pass the revised path. This narrows the inspection
race; publication's final source-check-to-link race remains open.

Further progress (2026-10-13): The inventory now preserves each page's ordered annotation
references and indirect array identity, plus annotation subtype, appearance-dictionary entry
names, and the presence of color-related entries (`/C`, `/IC`, `/DA`, `/MK`). Invalid array,
annotation, subtype, and appearance shapes are rejected, with annotation counts bounded by the
reachable-object limit. The typed inventory schema is version 5. All five ignored local PDFs
pass, including the sample with 8717 annotations and 8716 appearance dictionaries. The full
`uv run poe check` passes with 314 tests and 95.12% branch coverage. Appearance-stream traversal
and dynamic-content qualification remain open.

Further progress (2026-10-13): The inventory now resolves normal, rollover, and down annotation
appearances to exact stream references, including every named state, and records the selected
`/AS` state. It also records named bindings in page resource categories for color spaces,
graphics states, fonts, patterns, properties, shadings, and XObjects, retaining indirect target
identities and inherited scope. Unknown resource categories remain visible without being treated
as unsupported paint features. Malformed appearance/resource shapes and excessive binding counts
are rejected. The typed inventory schema is version 7. `uv run poe check` passes with 322 tests and
95.15% branch coverage. All five ignored local PDFs pass, including 8716 appearance streams in
the annotation-heavy sample. Nested Form/Pattern resource traversal and native failure isolation
remain open.

Further progress (2026-10-13): The native package now provides a diagnostic isolated page-scan
API. It runs qpdf tokenization in a child process, enforces the existing decoded-byte/token/stream
limits plus a 30-second wall-time and 64 MiB result limit, validates the returned spans, and
reports native rejection, crash, timeout, or protocol failure with distinct codes. Eight worker
tests cover normal output, limits, an abrupt child kill, timeout cleanup, missing or corrupted
output, and policy validation; all 20 native tests pass after rebuilding the package. Production
planning is not yet wired to this worker, and the path-based diagnostic call still needs a caller-owned
immutable input snapshot. Worker memory/CPU limits, sanitizer qualification, and cross-platform
builds remain open. The isolated scanner also passed a first-page probe on each of the five
ignored local PDFs; this is not a full-corpus worker qualification.

Further progress (2026-10-13): The diagnostic worker now accepts immutable PDF bytes directly.
Its path entry point reads a bounded snapshot before starting the child, and the child opens only
the private copy. A regression test changes the original path before worker launch and verifies
that the scan still returns spans from the snapshot. The 128 MiB input limit applies to both entry
points. Production wiring, worker memory/CPU limits, sanitizer qualification, and cross-platform
builds remain open.

Further progress (2026-10-13): The typed inventory schema is version 8. It records the resource
dictionary presence, indirect identity, categories, and named bindings of every reachable Form
XObject and tiling pattern stream. Shared streams appear once; nested stream resources count
against the resource-binding limit. Synthetic tests cover a Form containing another Form and a
tiling pattern, a shared Form, absent and malformed stream resources, and the aggregate limit.
Inventory succeeds on all five ignored local PDFs, including 8716 reachable Form streams in the
annotation-heavy sample. This inventories stream-owned dictionaries but does not yet resolve
resource inheritance or invocation contexts for each use.

Further progress (2026-10-13): The isolated native page scanner now applies a 30-second POSIX
CPU limit inside the worker in addition to the existing parent wall-time limit. It rejects a
platform that cannot apply the CPU limit and reports a CPU-limit signal separately from a native
crash. The worker checks the private input snapshot against the parent SHA-256 before scanning;
the parent verifies the hash in every successful response. Tests cover modified snapshots,
forged response hashes, CPU-limit setup, and signal reporting. Memory limits, sanitizer
qualification, full-corpus worker scans, and production integration remain open.

Further progress (2026-10-13): The native corpus runner has an opt-in `--isolated` mode. It reads
each input into one bounded private snapshot and starts a fresh worker per page, clearing the
previous result between scans. Its JSON record includes scan mode, scanned-page count, and
rejection counts; any rejected page makes the run fail. All five ignored local PDFs passed the
isolated mode: 1226 of 1226 pages scanned without rejection. Their SHA-256 hashes, maximum
decoded-page sizes, and maximum token counts match the direct native scan. The runner still uses
native structural inspection in the parent process; production integration and worker memory
limits remain open.

Further progress (2026-10-13): The native structural summary now runs in an isolated worker as
well. The parent validates the typed summary and source hash before accepting its PDF version,
page count, object count, encryption flag, and native library versions. Malformed input receives
`MALFORMED_INPUT`; malformed worker summaries are rejected as protocol failures. The local corpus
runner uses this summary in `--isolated` mode, so its native parsing and tokenization both stay in
bounded child processes. Production integration and memory limits remain open.

Further progress (2026-10-13): The isolated scan parent now validates the lexical-span sequence
as well as individual fields. It rejects unknown token kinds, empty spans, noncontiguous offsets
within a content stream, and excess stream occurrences; a repeated reference to the same stream
correctly restarts offsets at zero. Synthetic worker-result tests cover gaps, overlaps, invalid
starts, token kinds, empty spans, and stream limits. All five ignored local PDFs pass this stricter
worker check: 1226 of 1226 pages scanned without rejection. Production integration and worker
memory limits remain open.

Further progress (2026-10-13): `WorkerPolicy` now accepts an optional hard address-space limit.
The child applies `RLIMIT_AS` before native parsing and reports an explicit rejection if the
platform cannot enforce it; caught allocation failures receive a distinct code. Tests cover
policy validation, argument forwarding, application, failure, and rejection. The tested macOS
host rejects finite `RLIMIT_AS`, `RLIMIT_DATA`, and `RLIMIT_RSS` values, so the default remains
unlimited on this platform. With the unchanged default, all five local PDFs still pass the new
worker argument protocol: 1226 of 1226 pages scanned without rejection. A qualified
cross-platform memory cap and production integration remain open.

Further progress (2026-10-13): The local corpus runner now verifies byte-identical no-op
publication through both the comment-probe and content-revision APIs, reporting their outcomes
separately. Its synthetic runner test exercises both paths. All five ignored local PDFs passed
the expanded check, and the direct native scan accepted all 1226 pages without rejection. The
isolated scan with the original comment-probe no-op check also accepted all 1226 pages.

Further progress (2026-10-13): The corpus runner now supports a per-file page cap and records
document-level rejections without aborting later inputs. Against 99 user-authorized PDFs from a
separate local Books directory, one exceeds the 128 MiB input limit. Of the other 98, isolated
structure inspection and first-page scanning accept 94; four first pages exceed the 250,000-token
default. Temporary higher limits measured 286,899 and 661,143 tokens in two cases, while the
other two exceed 750,000. Both V2 no-op publication paths produce byte-identical copies for 85
files; strict inventory rejects two as `UNSUPPORTED_ENCRYPTION` and 11 as `MALFORMED_INPUT`.
No document names or content are retained. The default token limit remains 250,000 pending
broader evidence for a safe increase.

Further progress (2026-10-13): The V2 service now checks isolated native lexical spans against
the independent page-contents inventory and input snapshot hash before using them. It rejects
unknown or out-of-order stream references and noncontiguous offsets, while preserving repeated
references and allowing empty streams to produce no spans. Synthetic integration tests cover these
cases. All five ignored local PDFs passed the cross-reader check on 1226 of 1226 pages. This check
establishes ownership and observed order; it does not yet prove that a native scan emitted every
token from every nonempty stream. Production integration and worker memory qualification remain open.

Further progress (2026-10-13): A second cross-reader check now compares every native lexical
span with independently decoded bytes for each ordered content-stream occurrence. It rejects
missing streams, truncated output, extra spans, and changed bytes, including when a stream
reference repeats. Synthetic tests exercise these mismatches, and all five ignored local PDFs
passed the complete byte comparison on 1226 of 1226 pages. The independent decoding used for
this qualification is not yet a bounded production path; native worker memory qualification and
production integration remain open.

Further progress (2026-10-13): The independent pypdf content decoder now checks the inventory
snapshot hash and applies a 128 MiB input limit, a 64-stream page limit, a 4 MiB aggregate decoded
page limit, and pypdf limits for Flate output and decoding work. It preserves empty and repeated
stream occurrences. Synthetic tests cover these limits and parser disagreement. All five ignored
local PDFs passed a complete native-versus-independent byte comparison with this decoder on 1226
of 1226 pages. Among 99 user-authorized PDFs in the separate Books directory, first-page checks
accepted 82; 11 were rejected as `MALFORMED_INPUT`, four as `RESOURCE_LIMIT`, and two as
`UNSUPPORTED_ENCRYPTION`. The decoder's aggregate check runs after each stream decode and is not
a hard process-memory cap. A qualified process-memory boundary remains required before production
use.

Further progress (2026-10-13): The isolated native parent now samples child RSS while waiting and
kills a scan that exceeds the typed 512 MiB default. If RSS cannot be measured, it rejects the scan
instead of continuing without the requested monitor. Separate tests exercise over-limit termination,
measurement failure, and policy validation. All five ignored local PDFs pass with the default on
1226 of 1226 pages; first-page scans accept 94 of 99 Books PDFs, with one input-size and four token
limit rejections and no RSS rejection. Disposable-process probes on this macOS host rejected finite
`RLIMIT_AS`, `RLIMIT_DATA`, and `RLIMIT_RSS` values even at 64 GiB. RSS sampling is a soft guard:
a short memory spike can occur between samples. The optional kernel `RLIMIT_AS` path still rejects
when unavailable; a hard cross-platform memory boundary is not yet qualified.

Further progress (2026-10-13): Publication now creates, links, replaces, and removes its temporary
output relative to an open destination-directory descriptor. It compares that directory's identity
with the originally selected path before the atomic publication operation. Synthetic races that
replace a symlinked destination directory during inventory or temporary-file writing now reject
with `OUTPUT_CHANGED` and leave no temporary or published output in either directory. This prevents
a path switch during preparation from redirecting the final write. A directory or source change
after the final identity check remains a separate interprocess race. Both byte-identical no-op
publication APIs pass on all five ignored local PDFs and on 85 of 99 user-authorized Books PDFs.
The other Books inputs produce one `RESOURCE_LIMIT`, two `UNSUPPORTED_ENCRYPTION`, and 11
`MALFORMED_INPUT` rejections. Temporary outputs were removed after each check.

Further progress (2026-10-13): The preservation writer now decodes target content through the
independent decoder's 128 MiB input, 4 MiB decoded-stream, and bounded-work limits before it
constructs a revision. A highly compressible stream exceeding the decoded limit is rejected by
both the direct writer and publication path without an output file. The verifier now converts a
secondary reader's page-tree parse failure into `VerificationError`; a synthetic appended revision
with a dangling page child exercises that rejection. An in-memory first-content-stream comment
probe across 99 user-authorized Books PDFs passed writing and independent verification for 81.
Inspection rejected 11 as `MALFORMED_INPUT`, one as `RESOURCE_LIMIT`, and two as
`UNSUPPORTED_ENCRYPTION`; verification rejected four writer candidates (one unreadable page tree,
one missing final `startxref`, and two changed-object comparisons). No Books PDF or candidate was
saved by this check. These four writer/verifier disagreements remain open for Stage 1 qualification.

Further progress (2026-10-13): The writer now rejects non-whitespace after the final `%%EOF`,
object numbers beyond the declared `/Size` in the source xref, and a latest xref-stream object
whose number reaches `/Size`. The last case would otherwise cause the incremental writer to reuse
the source xref-stream number and hide earlier entries. The verifier compares unchanged objects
using source xref membership, because qpdf can expose temporary in-memory objects that are not
part of the file; pypdf now compares the serialized values of unchanged dictionaries and arrays
as well as scalars. It does not recursively expand indirect references when comparing a single
unchanged object. Synthetic tests cover the malformed xref sizes, trailing data, and indirect
scalar objects. A repeated in-memory probe over all 99 Books PDFs passed writing and verification
for 83; inspection rejected 11 as `MALFORMED_INPUT`, one as `RESOURCE_LIMIT`, and two as
`UNSUPPORTED_ENCRYPTION`. The writer explicitly rejected two more malformed sources (trailing
data and an xref-stream number outside `/Size`). No candidate reached verifier rejection, and no
Books input or candidate was saved by this check. Full-corpus writer qualification and a hard
cross-platform memory boundary remain open.
The independent decoder now reports a missing indirect content object as `MALFORMED_INPUT`.
During malformed-filter probing, pypdf was observed to recover a corrupted Flate stream as empty
bytes without an exception. Strict compressed-stream validation is therefore still required before
this decoder can qualify as a fail-closed production path.

Further progress (2026-10-13): The independent content decoder now validates Flate input with
bounded zlib decompression before using pypdf's decoded result. It rejects damaged, incomplete,
or trailing compressed data and compares the two decoded byte strings when no predictor is
configured. Unfiltered, single Flate, and ASCII85-then-Flate content streams are qualified by
this path; other filter chains receive `UNSUPPORTED_FILTER`. A zero-length Flate stream decodes
to empty, matching the local fixture generator and reader behavior. Synthetic tests cover damaged
Flate that pypdf silently recovers, trailing compressed data, ASCII85-then-Flate, unsupported
filters, and publication without output on malformed content. All five ignored local PDFs passed
strict decoding on all 1226 pages. Of 99 user-authorized Books PDFs, first-page checks accepted
84; inspection rejected 11 as `MALFORMED_INPUT`, one as `RESOURCE_LIMIT`, and two as
`UNSUPPORTED_ENCRYPTION`, while the strict decoder rejected one additional malformed Flate stream.
This validates the qualified filter forms, not arbitrary filter chains or a hard process-memory
boundary.

Further progress (2026-10-13): The independent decoder now validates `/DecodeParms` for qualified
Flate streams and compares the final bytes after 8-bit TIFF or PNG prediction with pypdf. It rejects
incomplete predictor rows, invalid PNG filter bytes, unsupported bit depths and parameter forms.
The preservation writer accepts these qualified streams and replaces their filter parameters with
plain Flate encoding. Synthetic decoder and writer tests cover the supported predictors and
rejection paths. All 1226 pages in the five ignored local PDFs passed decoding; first-page checks
on 99 user-authorized Books PDFs accepted 84 and rejected the same 15 as before (12 malformed,
one resource limit, two encrypted). Other filter chains, predictor bit depths, and a hard
process-memory boundary remain open.

Further progress (2026-10-13): The independent content decoder now qualifies bounded ASCIIHex,
ASCII85, and RunLength streams alone or before Flate. ASCIIHex and RunLength require complete end
markers and reject malformed runs, stray bytes, and excess expansion before pypdf comparison. The
writer can patch these qualified streams. The patch verifier now reads original stream bytes through
the independent decoder, since pikepdf did not decode a valid RunLength fixture. Synthetic tests
cover both accepted encodings and malformed input. All 1226 pages in the five ignored local PDFs
passed decoding; first-page checks on 99 user-authorized Books PDFs again accepted 84 and rejected
the same 15 (12 malformed, one resource limit, two encrypted). LZW and other filter chains, broader
writer qualification, and a hard process-memory boundary remain open.

Further progress (2026-10-13): ASCII85 content streams now decode one tuple at a time with the
intermediate byte limit enforced before each append. The decoder rejects missing end markers,
invalid digits, split zero runs, incomplete tuples, and numeric overflow. Synthetic binary payloads
and malformed encodings exercise the bounded path. The full quality suite passes with 422 tests and
95.15% branch coverage. All 1226 pages in the five ignored local PDFs still pass; first-page checks
on 99 user-authorized Books PDFs again accept 84 and reject the same 15. This removes the
whole-output ASCII85 allocation, but a hard process-memory boundary and the source-publication race
remain open.

Further progress (2026-10-14): The isolated native parent now reads at most one byte beyond its
64 MiB worker-result limit instead of trusting a separate file-size check, and it checks each
span's declared size and encoded base64 length before allocating decoded bytes. Regression tests
cover a stale file-size observation and an aggregate span limit reached after a prior span. The
native suite passes with 64 tests; the root quality suite passes with 422 tests and 95.15% branch
coverage. Isolated scans accepted all 1226 pages in the five ignored local PDFs. First-page scans
on 99 user-authorized Books PDFs accepted 94, with one input-size and four token-limit rejections.
The parent result path is bounded, while a hard cross-platform worker memory cap remains open.

Further progress (2026-10-14): The independent content decoder now qualifies LZW with the
default early-change setting and no predictor, including ASCIIHex, ASCII85, or RunLength outer
filters. It validates clear/end codes, dictionary references, trailing padding, and output limits
before comparing with pypdf. The incremental writer and verifier accept qualified LZW content
streams; synthetic tests cover malformed input, code-width growth, filter chains, and a content
patch. The root quality suite passes with 440 tests and 95.18% branch coverage. All 1226 pages
in five ignored local PDFs pass independent decoding; first-page checks on 99 Books PDFs accept
84 and reject 15 (12 malformed, one resource limit, two encrypted). Nondefault LZW parameters,
other unqualified filter chains, and a hard process-memory boundary remain open.

Further progress (2026-10-14): The strict LZW decoder now reuses immutable literal entries
instead of rebuilding 256 dictionary entries for every clear code, and rejects streams with more
than 1024 clears before invoking pypdf's secondary decoder. Boundary and reset tests cover the
limit and dictionary invalidation; a publication test confirms that an excessive-reset stream
leaves no output or temporary file. The root quality suite passes with 444 tests and 95.21%
branch coverage. Independent decoding still accepts all 1226 pages in five ignored local PDFs;
first-page checks on 99 Books PDFs accept 84 and reject the same 15 (12 malformed, one resource
limit, two encrypted). The hard process-memory boundary remains open.

Further progress (2026-10-14): The preservation verifier now decodes every edited candidate
content stream with its strict independent reader before comparing qpdf's decoded bytes. It
rejects unsupported filters and malformed compressed data even when qpdf recovers the expected
content. A synthetic incremental revision with trailing Flate bytes demonstrates that qpdf accepts
the decoded paint instructions while the verifier rejects the candidate. The candidate's pypdf
reader is reused across edited streams. The root quality suite passes with 446 tests and 95.09%
branch coverage. In-memory comment revisions verified on all five ignored local PDFs and 82 of
99 Books PDFs when selecting the first available content stream; inspection rejected 11 malformed,
one oversized, and two encrypted inputs, while the writer rejected three more. No candidate
reached a verifier rejection. A separate first-page diagnostic pass was stopped during slow pypdf
comparison of unchanged objects; full-corpus runtime qualification remains open.

Further progress (2026-10-14): The independent verifier now compares the original and candidate
xref bindings for unchanged objects instead of re-parsing and serializing every one with pypdf.
The exact source prefix and matching direct offsets or object-stream locations establish that the
original object bytes remain selected; qpdf still compares their effective values. An unexpected
new revision is parsed with pypdf only when needed to distinguish a changed object from an
identical but unauthorized rewrite. Synthetic classic and xref-stream mutation tests retain their
diagnostics, and a new test rejects a reference redirected to a different old source offset.
The root quality suite passes with 447 tests and 95.06% branch coverage. In-memory comment
revisions verify on all five ignored local PDFs and 82 of 99 Books PDFs; the other 17 are rejected
before verification (11 malformed, one resource limit, two encrypted, and three writer refusals).
The timed first-page corpus pass completed without a verifier rejection. Full-corpus runtime and
hard process-memory qualification remain open.

Further progress (2026-10-14): The content patch planner and independent verifier now calculate
the final decoded-stream length before assembling replacement bytes. A shared 4 MiB qualification
limit matches the default content decoder. Oversized patch output and a diagnostic comment on an
already full stream are rejected before a revision or temporary output is written. Synthetic tests
cover the exact boundary, an oversized patch, verifier refusal, and publication cleanup. The root
quality suite passes with 450 tests and 95.10% branch coverage. In-memory comment revisions still
verify on all five ignored local PDFs and 82 of 99 Books PDFs; the other 17 retain their prior
inspection or writer rejection categories. Aggregate per-page output limits and a hard process-
memory boundary remain open.

Further progress (2026-10-14): The native qualification artifact now records the pinned Python
build requirements and the effective `ScanPolicy` and `WorkerPolicy` defaults alongside library,
extension, wheel, and sdist hashes. Stage 1 inspection defaults are 128 MiB input, 2,000 pages,
and 100,000 reachable objects; the independent content decoder and final patched stream each
allow 4 MiB. Native scan defaults are 4 MiB decoded bytes, 250,000 tokens, and 64 streams per
page. The worker additionally allows 128 MiB input, 30 seconds wall and CPU time, 64 MiB result,
and 512 MiB sampled RSS; its hard address-space limit is unset by default. These are current
qualification limits, not evidence of a hard process-memory boundary.

Further progress (2026-10-14): The Stage 1 writer now checks the aggregate decoded output of
every page touched by a content revision or diagnostic comment before serializing a new revision.
The independent verifier decodes the candidate's touched pages under the same 4 MiB page limit.
A two-stream synthetic page accepts an exact-boundary update and rejects a one-byte increase;
publication leaves no output on rejection. The root quality suite passes with 451 tests and
95.03% branch coverage. In-memory comment revisions still verify on all five ignored local PDFs
and 82 of 99 user-authorized Books PDFs; the other 17 reject before candidate verification.
A hard process-memory boundary remains open.

Further progress (2026-10-14): The incremental writer now caps its serialized PDF output at
the default 128 MiB inspection limit while writing, before allocating the final candidate bytes
or publishing a temporary file. A boundary test rejects an oversized comment revision without
output and accepts the exact candidate size. The root quality suite passes with 452 tests and
95.05% branch coverage. This caps one writer buffer; it does not establish a hard process-memory
limit, which remains open on the tested macOS host.

Further progress (2026-10-14): On macOS and Linux, isolated native scans now check each completed
worker's per-process peak RSS from `wait4` in addition to sampling live RSS. A short-lived child
allocation above the configured limit is rejected even when live samples miss it. This remains a
post-exit check and does not impose a hard memory limit before the allocation occurs. The native
suite passes with 65 tests; the root quality suite passes with 452 tests and 95.05% branch
coverage.

Stage 1 acceptance review (2026-10-14): The synthetic tests cover no-op byte identity, intended
content-only changes, protected objects and revision bookkeeping, classic/xref-stream/hybrid
organizations, rejection paths, and independent verifier mutations. The native wheel and sdist
build, qualification artifact, native tests, root quality gates, and strict documentation build
pass. A final isolated scan accepted all 1226 pages of the five ignored local PDFs, and both
publication no-op paths preserved all five files byte-for-byte. In-memory comment revisions
verified on all five and on 82 of 99 user-authorized Books PDFs; the remaining 17 have explicit
inspection or writer rejections. Stage 1 is complete for its qualified preservation subset.
Hard process-memory enforcement remains a production integration gate; external render
qualification begins in Stage 1b and is not claimed here.

Stage 1 review follow-up (2026-10-16): A code review of the preservation services found and fixed
these issues.

- The qpdf verification layer compared indirect objects with `unparse()`, which returns only the
  reference, and skipped indirect numbers, booleans, and nulls. Only the pypdf xref layer detected
  such changes. The qpdf layer now compares resolved values and exact scalar spellings, and each
  `VerificationError` names the check that rejected the candidate.
- Mutated inputs leaked pypdf, pyHanko, and qpdf exceptions without a rejection code. All V2
  errors now derive from `PdfV2Error` with a stable `RejectionCode`; parser failures map to
  `MALFORMED_INPUT`, and parser limits map to `RESOURCE_LIMIT`. A seeded mutation test (three
  seeds of 3,000 mutations each, against inspection, the writer, and the verifier) reports no
  uncoded exception.
- Publication now syncs the output directory after linking or replacing the output, and the
  output mode follows the process umask instead of `0600`.
- `InspectionPolicy` now holds every V2 limit: input bytes, pages, reachable objects, decoded
  page content, decoder work factor, page content streams, LZW clear codes, and revision output
  bytes. Inspection, decoding, patching, writing, verification, and publication accept it;
  publication takes it through `PublicationOptions`.
- The writer parsed the source three times per edited stream. It now parses once per revision:
  a 200-stream batch fell from 602 pypdf parses (1.96 s) to two (0.04 s). The verifier now
  locates the final `startxref` once per document instead of scanning the candidate about ten
  times.

`uv run poe check` passes with 552 tests and 99.73% branch coverage, including 99.9% for
`nvert.services.pdf_v2`. `uv run --group qa poe qa-check` passes with 51 tests. The two
uncovered lines guard against parser disagreement. The preservation contract and Stage 1
acceptance results are unchanged.

Stage 1 review follow-up (2026-10-30): A second review of the preservation services found and
fixed these issues.

- The writer replaced a planned empty stream payload (`ObjectRevision.decoded == b""`) with the
  original bytes because it tested the payload for truth instead of `None`.
- The verifier opened a new strict pypdf reader of the source for every edited stream and clone;
  it now opens one per verification through `decode.open_decoding_reader`. An unchanged transform
  plan no longer inspects identical source and candidate bytes twice.
- A dangling symlink at the destination, or a destination created after the final check, was
  reported as `OUTPUT_IO`; both now report `OUTPUT_EXISTS`.
- pypdf dictionary reads in the writer and verifier now use `resolved_get`, so an indirect object
  stream `/First` is no longer rejected as malformed.
- Rules 4 and 8 of Section 7.1 are now reported: the inventory (schema 14) records the final
  trailer `/ID` pair and effective linearization, and the transform report (schema 9) lists both
  for input and output.
- `poe check` now runs the standalone `nvert-native` tests through `poe native-test`, as CI does.

Build the native package skeleton and service types, input inventory, lexical span model, independent
object comparison, and pinned incremental writer adapter. Convert Section 4 experiments into
committed synthetic regression tests. Add local corpus inventory support without bundling the books.

Acceptance:

- No-op is byte-identical for all synthetic organizations and available local samples.
- A harmless comment change affects only the intended stream and required revision bookkeeping.
- Metadata, text, geometry, unrelated objects, and stream-array structure remain unchanged.
- Tests cover `/Size`, generations, nulls, sparse IDs, high-precision numbers, prior revisions,
  classic/xref-stream/hybrid organization, encrypted cases, and source/output path safety.
- Unqualified encryption, malformed input, and resource limits produce explicit inspectable
  rejection without output; signed input is reported and published after its signed revision.
- Independent verifier mutation tests catch unauthorized changes.
- Native build, type boundaries, and existing quality gates pass. Record concrete native dependency
  pins and resource-limit defaults before marking the stage complete.

Suggested handoff: `feat(pdf): add V2 preservation infrastructure and incremental writer`.

### Stage 1b: external corpus and render-diff harness

Progress (2026-10-15): Added the local-only `qa` dependency group, PDFium/MuPDF adapters,
worker-process rendering, independent T0–T3 comparisons, a conservative pikepdf page classifier,
and five synthetic QA tests. Native renderer imports occur only inside the worker after an observed
MuPDF import crash during pytest collection. `uv run poe check` passes (452 tests, 95.05% branch
coverage), and `uv run --group qa poe qa-check` passes (five QA tests). Corpus acquisition,
selection, reports, minimization, broader harness mutants, hard worker memory/CPU limits, and the
smoke-corpus qualification remain open. Stage 1b is not complete.

Further progress (2026-10-15): Added a hash-addressed local PDF store, pinned Git source
definitions for PDF.js, PDFium, qpdf, Poppler, and veraPDF, bounded HTTPS link and Git blob reads,
isolated candidate feature extraction, deterministic feature-quota and Producer-stratified
selection, and local `corpus-fetch`/`corpus-select` tasks. A one-file local test and one-file pinned
qpdf fetch produced verified candidates; selecting the same pool twice yielded byte-identical
locks. The QA suite passes with eight tests. Common Crawl, GovDocs1, arXiv, PDF/UA Reference Suite,
corpus execution/reports, renderer qualification, and minimization remained open at this point.

Further progress (2026-10-15): Added `corpus-run` with per-file process execution, resumable
JSONL output tied to the selected lock, code, renderer libraries, and fonts. It checks inventory,
no-op and comment-probe publication, render stability (T0), and original/output identity and
geometry (T0/T1) in PDFium and MuPDF. `corpus-report` writes local HTML and JSON summaries with
failure images and highlights failures absent from a previous run. A synthetic one-page smoke
run passes at 72 and 144 DPI in both engines. External smoke qualification, T2/T3 corpus checks,
worker resource limits, and minimization remain open.

Further progress (2026-10-15): Render workers now run under a CPU rlimit, a wall-clock timeout,
and a memory limit checked from sampled and post-exit peak RSS (Linux also sets `RLIMIT_DATA`).
A page above the pixel limit renders at the largest fitting DPI and is flagged `DPI_REDUCED`.
Oracle tolerances live in the versioned `qa/tolerances.toml`, each with a rationale. The QA suite
passes with 18 tests.

Further progress (2026-10-15): `corpus-run` now renders each original twice and each output once
in both engines, then records T0 and T1 per engine and T3 drift per output; T3 is `SKIPPED` with
the missing engine when either original is unavailable or unstable. Page records carry the
classifier result (`SIMPLE` or `class:<reason>`). T2 accepts a preserved-region mask for skipped
images and ignores antialiased edges for non-affine maps. Reports list `UNSTABLE`,
`FONT_SUBSTITUTION`, and `DPI_REDUCED` pages and count outcomes by tier, rejection code, and engine
identity. The QA suite passes with 23 tests.

Further progress (2026-10-15): A synthetic render suite compares nine pages (fill, stroke,
antialiased curve, text, image, Form XObject, annotation, `/Rotate`, nonzero `MediaBox`) with
themselves in both engines at 72 and 144 DPI and finds no T0, T1, or T3 difference. Rendered
mutants fail their assigned tiers: a 1/255 fill change (T0), a 0.5 pt glyph shift (T1 text), a
removed path (T1 coverage; MuPDF also vector boxes), `ca 0.5` (T1 coverage), a moved annotation
(T1 coverage), a missing inverted background (T2), and a changed image sample (T0 and T2 inside
the preserved image region). Handcrafted inverted pages with antialiased edges and with a
preserved image pass T2 in both engines. Developing these tests showed that MuPDF returns
premultiplied alpha; its adapter now converts to straight alpha so T2 compositing and T3 baselines
compare the same encoding. T2 composites the output over the white viewer canvas. The QA suite
passes with 36 tests.

Further progress (2026-10-15): Added `corpus-minimize`. It extracts the failing page into a
one-page PDF (a rewrite used only for reproduction), confirms that the failure persists, and
applies delta debugging to top-level `q…Q`/`BT…ET` blocks and single operators under a deadline.
The predicate repeats the corpus check through the same publication helpers as `corpus-run`.
Results stay under the corpus directory as `minimized/<sha>-p<page>/page.pdf` with a report of
the tier, unit counts, and features from the corpus extractor and the V2 inventory; an
unreproduced failure is reported as `NOT_REPRODUCED`. A seeded synthetic failure on page 2 of a
three-page PDF reduces to one page and one unit, and a rendered T0 failure reduces to its single
`q…Q` block. The QA suite passes with 42 tests.

Further progress (2026-10-16): Added the `commoncrawl`, `govdocs1`, and `arxiv` sources. Archive
sources read seeded zip members through ETag-checked HTTP range requests; a large member is one
request, which cut a three-member Common Crawl probe from 98 to 12 seconds. arXiv identifiers are
seeded across months and fetched as `v1` with a three-second delay. `corpus-fetch --max-gib`
caps a run below the tier limit. The PDF/UA Reference Suite is not scriptable from pdfa.org and
remains a manual `local` source. Offline tests cover member filtering, size and budget limits,
non-PDF members, changed-archive detection, seeded archive and identifier sampling, and the byte
cap. Git sources now fetch the selected blobs in batches of 250 object IDs; the previous lazy
partial-clone fetch per `git show` took about a minute per PDF.js file, while the batched qpdf
smoke source (485 files) completes in about two minutes, dominated by isolated inspection. The QA
suite passes with 47 tests.

Further progress (2026-10-16): Local imports now enforce the total byte cap before copying a
candidate and refuse a smaller cap than the existing pool. Candidate selection records more
structural, resource, content, and metadata features, including object streams, XFA, font
embedding, transparency, image filters, and PDF/A or PDF/UA claims. Native, pikepdf, and strict V2
inspection contribute independently, so one rejection does not erase features found by another.
The external smoke qualification and remaining harness review findings are still open.

Harness review (2026-10-16): `corpus-fetch` now saves the pool and fetch report after local import
and after each source; an interrupted full-tier fetch had previously left about 6,000 stored PDFs
with no pool. `corpus-run` renders the stability check for originals that V2 inspection or no-op
publication rejects, counting pages with pikepdf, so every selected original is compared with
itself. A worker that dies breaks every unfinished future in its process pool; those files are now
rerun one at a time, and only a file that breaks a pool alone is recorded as `CRASH`. Before, all
of them received a final `CRASH` record and were skipped on resume. `ENGINE_MISMATCH` now fails
the file and counts as a report failure. The QA suite passes with 55 tests.

External smoke qualification (2026-10-16): `corpus-fetch --tier smoke --seed 0` built a pool of
1,893 hash-verified candidates (383 MB) from all pinned sources, arXiv, and the five local books.
Isolated feature extraction rejected 145 fetched files (87 `MALFORMED_INPUT`, 53 `CRASH`, two
timeouts, two unavailable links, one non-PDF), so files that crash the native inspector are not in
the pool; this selection bias is recorded here rather than hidden. Selecting twice produced the
same 300-entry lock. `corpus-run --checks structure,render --max-pages-per-file 20` on the final
code, with four workers and no concurrent load, took 37 minutes and recorded 17,584 passing page
checks (T0 9,078, T1 5,672, T3 2,834) and no `FAIL`, `CRASH`, or `UNSTABLE` record. Every
inventory-passing file (237) has passing no-op and comment-probe T0 and T1 records in both engines
at 72 and 144 DPI; 214 files pass completely and 86 end with explicit rejections. Fourteen original
renders are `RENDER_UNAVAILABLE`: MuPDF and PDFium deterministically refuse deliberately broken
engine test files (exit status 1). The report lists 194 `FONT_SUBSTITUTION` pages. An earlier run of
the same lock under heavy concurrent load produced nine output-render crashes and 302 unavailable
originals that did not reproduce in isolation; render crash records now keep the worker exit
status. That run also exposed a classifier crash on a string-valued font resource, now classified
as `invalid_resources`. No corpus file, run, or report entered the working tree. Stage 1b meets
its acceptance criteria and is complete.

Batch rendering (2026-10-16): each render previously started a Python process, re-imported the
engine, copied the whole source PDF to a temporary file, and rehashed the system font list and
native library, about 0.5 s per render against about 0.1 s in-process; a page needed 16 renders.
Workers now open a document once and render a chunk of up to eight pages at every requested DPI;
the identity hashes are cached per process, page classification opens the document once, and the
no-op output is compared byte for byte instead of rendered (12 renders per page). A failing page
records its error and the batch resumes on a fresh worker from the next page. On the five local
books, all 1,226 pages at 72 and 144 DPI took 11 minutes with five workers (17,164 passing
checks); the first 20 pages took 63 s instead of 175 s.

Implement Sections 9.7 and 9.8: `qa/nvert_qa` (engine adapters, oracle tiers T0–T3, simple-page
classifier, reports, minimizer), corpus tooling with `qa/corpus/sources.toml`, local `qa-*` and
`corpus-*` poe tasks, and the synthetic render suite with harness self-tests in `tests/qa/`.
Everything runs locally. CI and workflows change only to exclude the `qa` group from sync.

Acceptance:

- `corpus-fetch` and `corpus-select` are reproducible: the same seed and pool produce the same
  lock, and every file hash is verified.
- Comparing each smoke-tier original with itself in both engines at 72 and 144 DPI produces zero
  failures. `UNSTABLE` and `FONT_SUBSTITUTION` pages are listed in the report.
- No-op and comment-probe (`publish_comment_probe`) output passes T0 and T1(c) for every smoke file
  that passes inventory.
- Every self-test mutant fails its assigned tier, and handcrafted inverted fixtures pass T2.
- The minimizer reduces a seeded synthetic failure to one page with a feature inventory.
- import-linter forbids renderers in `nvert`. `uv run poe check` passes without the `qa` group, as in
  CI, with at least 95% `nvert` branch coverage. `uv run --group qa poe qa-check` passes locally,
  and `uv run --group docs properdocs build --strict` passes.
- `git status` is clean after a full run: no corpus files or reports appear in the working tree.

Suggested handoff: `feat(qa): add external PDF corpus tooling and render-diff harness`.

### Stage 1c: qualified PDF compatibility expansion

Use the Stage 1b corpus and render harness to increase the preservation path's accepted input
set before adding color transformations. The 2026-10-14 Books baseline is 82 verified comment
revisions among 99 PDFs: 11 strict-inventory rejections, three writer refusals, one 128 MiB input
limit, and two encrypted inputs. Group failures by cause rather than treating each file as a
separate feature. Investigate repeated object-ID mismatches first, then writer refusals involving
the final `startxref`, xref-stream size, and Flate termination. Reduce each candidate failure to a
synthetic regression fixture; keep the Books files, paths, contents, and passwords out of Git and
CI. Record only aggregate outcomes and failure families in this document.

Progress (2026-10-16): The same unchanged Books selection now verifies all 99 comment
revisions (baseline 82; 81 before a verifier regression was fixed). The families and their
qualified handling:

- Undefined references (10 files, all from macOS Quartz or one outline). Quartz writes in-use
  classic xref entries at offset 0 for objects it never defines and references them from
  `/StructTreeRoot` (`/IDTree`, `/ParentTree`); another file's `/Outlines` points to an absent
  object. Inspection walks rendering-relevant objects strictly first, then `/Info`, `/Outlines`,
  and `/StructTreeRoot`, where a reference to an undefined object is the null object
  (ISO 32000-2, 7.3.10) and is recorded in `DocumentInventory.null_refs`. The same reference
  reached from any rendering path still rejects. A verifier mutation that defines the null object
  in the new revision is rejected because the unchanged structure root then resolves differently.
- Verifier regression (1 file). The 2026-10-16 qpdf-layer comparison expanded child references
  and saw qpdf's in-memory objects for pushed-down inherited page attributes, whose numbers
  follow the file's last object and shift when the candidate adds an xref stream. References to
  objects outside each file's xref are now compared by value; a reference to a genuinely new
  candidate object still differs.
- Bytes after the final `%%EOF` (1 file, an appended download error page). Inspection, writer, and
  verifier share `layout.body_end`: at most `max_trailing_bytes` (1,024) inert bytes without PDF
  structural keywords are accepted and recorded as `trailing_bytes`; the new revision starts after
  an end-of-line.
- Quartz append-mode xref stream numbered `/Size` (1 file). New objects are numbered after it; an
  xref-stream number above `/Size` still rejects.
- Flate data followed by its end-of-line inside `/Length` (1 file, Acrobat Distiller). Exactly
  `\n`, `\r`, or `\r\n` after the zlib end is accepted; any other trailing data still rejects.
- Encryption (2 files: AES-128 V4/R4 and AES-256 V5/R6, empty user password, restrictive
  permissions). By user decision, an input that opens with `InspectionPolicy.password` (default
  empty) is edited like an unencrypted one, regardless of permission flags. Only the standard
  handler with `StdCF` AESV2/AESV3 and encrypted metadata was qualified at this point; RC4, other
  handlers, and wrong passwords rejected as `UNSUPPORTED_ENCRYPTION`. The later structure-level
  qualification below expands this set. pyHanko encrypts the new revision with the
  document key, the `/Encrypt` reference and `/ID[0]` are protected, and the password is excluded
  from the policy's `repr`.
- Input size (1 file, 154 MiB). Inspection and output defaults are now 256 MiB, defined once in
  `InspectionPolicy` and used by the QA corpus and renderer. Measured: the 154 MiB book takes
  5.6 s with 709 MiB peak RSS; a synthetic 248 MiB file of four uncompressed images takes 4.7 s
  with 1.27 GB peak RSS (about 5x input) and 422 bytes of output growth. pypdf separately rejects
  a single stream declared above its own length limit as `RESOURCE_LIMIT`.

- Self-declared xref-stream generation (1 file, PDFTron PDFNet 9). The xref stream is written as
  `N 1 obj` and lists itself under generation 1 without a preceding free entry; strict pyHanko
  rejects that orphaned generation in a consistency check that runs after every xref section was
  parsed strictly. `readers.strict_pyhanko_reader` reopens such a file without that check only when
  every higher-generation entry, read by strict pypdf, is an `/XRef` stream at a `startxref` offset
  and the error names one of them; it then restores `strict` so object reads stay strict. Later
  qualification also accepts ordinary higher-generation objects with consistent references.
  Inspection rejects the file as `PARSER_DISAGREEMENT` if any such object number is referenced and
  records the entries as `self_declared_xref_generations`. The residual is that pyHanko's free-list
  and size-monotonicity checks are skipped for these files; strict pypdf, qpdf, and the verifier's
  revision checks still apply. In the smoke pool, 9 files raise the same pyHanko error: two pdf.js
  fixtures have exactly this shape and now pass structure and render checks (48 page checks); the
  other seven carry the orphaned generation on ordinary objects and remain `MALFORMED_INPUT`.

Each family has synthetic fixtures. All 18 newly accepted Books files pass no-op and comment
publication with T0, T1, and T3 at 72 and 144 DPI on their first 20 pages in both engines (4,512
page checks, no failure or unstable page).

Full-book render run (2026-10-16, batch workers): every page of the 99 unique Books PDFs (11,486
pages) at 72 and 144 DPI in both engines, six workers, 74 minutes. All 160,804 page checks pass:
91,888 T0 (original stability and comment output), 45,944 T1, and 22,972 T3; no crash, timeout,
or unstable page. The report lists 3,768 `FONT_SUBSTITUTION` pages and two `DPI_REDUCED` pages
rendered at 33 DPI under the pixel limit.

Full-tier render run (2026-10-16): 5,000 locked files, every page at 144 DPI in both engines, six
workers, 298 minutes; 374,067 page checks pass. The run found no nvert output defect; it found
three harness defects and one inspection defect, all fixed with regression tests:

- T3 failed on 32 pages where PDFium and MuPDF already size the original differently (`/UserUnit`,
  a degenerate `/CropBox`, or one-pixel rounding of fractional boxes); T0 had passed in each
  engine. Such pages are now `SKIPPED` for T3, and an output whose size differs from its own
  engine's original still fails.
- Four password-protected originals crashed the run worker: pikepdf's `PasswordError` does not
  derive from `PdfError`. They are now recorded as unreadable pages.
- One arXiv paper with 10,043 form XObjects crashed the page classifier with `RecursionError`.
  The resource walk is now iterative and does not rescan inherited or shared resources.
- One xref stream with descending `/Index` subsections raised `AssertionError` from pyHanko
  through inspection. pyHanko checks several input invariants with `assert`; an `AssertionError`
  whose innermost frame is in pyHanko now rejects as `MALFORMED_INPUT` (nvert itself bans
  `assert` in `src`). Under `python -O` those pyHanko checks disappear, leaving strict pypdf,
  qpdf, and the verifier.

Forty-three original renders are `RENDER_UNAVAILABLE` (engine refusals or timeouts, almost all in
engine test suites). Document outcomes: 4,368 files publish a verified comment revision, 43 verify
only the no-op because no page has a content stream, and 589 reject (including the file above).
The 2,591 real-world files (govdocs1, Common Crawl, arXiv) account for 211 rejections, a
91.9% acceptance rate; the 2,409 engine and validator test-suite files account for the remaining
378, mostly deliberately damaged syntax. Real-world rejection families, by count:

| Files | Code | Family |
|---:|---|---|
| 58 | `UNSUPPORTED_ENCRYPTION` | Unqualified method (54), non-empty user password (2), unencrypted metadata (2) |
| 35 | `MALFORMED_INPUT` | LZW content data after the end-of-data code |
| 46 | `MALFORMED_INPUT` | pyHanko strict xref checks: orphaned generation (23), free entry with a next generation after the first revision (10), illegal generation (8), xref size mismatch (5) |
| 13 | `SIGNED_INPUT` | Signed input is inspect-only by design |
| 13 | `MALFORMED_INPUT` | Missing `%%EOF` or unsafe bytes after it (12), missing final `startxref` (1) |
| 11 | `MALFORMED_INPUT` | Direct (non-indirect) annotation dictionaries |
| 6 | `MALFORMED_INPUT` | Dangling object reference on a rendering path |
| 6 | `RESOURCE_LIMIT` | Page content above the decoder byte or stream limit |
| 3 | `PRESERVATION_CHECK_FAILED` | Verifier cannot serialize dictionary names that are not UTF-8 (fixed after the run) |
| 20 | various | Other syntax damage, at most 5 files per family |

Stage 1c acceptance review (2026-10-16): `corpus-report` summaries now count file outcomes
(`files`), document checks (`documents`, as `check:status`), and rejections by check and code
(`document_rejections`), alongside the existing render tier counts. Rejection codes count only
check records, not file-end records. Re-running `corpus-select --tier smoke --seed 0` on the Books
pool reproduces the lock byte for byte (SHA-256 `4cbb5fc9…`, the run's `lock_sha256`), and every
object is hash-verified on read. The rebuilt Books summary reports 99 of 99 files passing
inventory, no-op, and comment publication, no rejection, and 160,804 passing page checks with no
`FAIL`, `CRASH`, or unstable page. The rebuilt 5,000-file summary separates 503 structure,
85 comment, and 47 page-count rejections. Its 32 T3 failures and six worker crashes are the harness
and inspection defects listed above, fixed after that run; the 298-minute run was not repeated.
`uv run poe check` passes with 603 tests and 99.75% branch coverage, the native suite with
65 tests, `uv run --group qa poe qa-check` with 63 tests, and the strict documentation build.
Stage 1c is complete. The hard process-memory production gate remains open, and the real-world
rejection families above remain explicit rejections.

Non-UTF-8 names (2026-10-16): pikepdf returns name bytes as `str` decoded with UTF-8 and
`surrogateescape`, so the verifier's canonical form failed on keys such as `/P#20Zero#92`. The
verifier now restores each key's bytes and serializes it as escaped PDF name syntax, and compares
the edited stream dictionary without rebuilding it through qpdf. The six affected corpus files
(three real-world) pass inventory, no-op, comment publication, and T0, T1, and T3 render checks.
The run's other 14 `PRESERVATION_CHECK_FAILED` files, all from test suites, are unchanged: 13 gain
a `/DocChecksum` entry in the appended trailer, and one candidate has no readable page tree. pypdf
still rewrites a non-UTF-8 name in the edited stream's own dictionary as UTF-8; the verifier
rejects that candidate as `edited stream dictionary changed`.

Inherited trailer entries (2026-10-16): pyHanko and pypdf inherit trailer keys that an earlier
revision declares and the last trailer omits; qpdf reads only the last trailer. The writer copied
pyHanko's merged view into the appended trailer, so qpdf gained keys such as `/DocChecksum`. The
appended trailer now repeats only the last trailer's own keys plus revision bookkeeping, which keeps
every reader's view unchanged. Twelve of the 13 test-suite files above pass inventory, no-op,
comment publication, and T0, T1, and T3 render checks. The remaining file carries `/Type` and
`/DecodeParms` in a classic trailer, which pyHanko does not repeat, and stays rejected. An
`/Encrypt` entry present only in an earlier trailer makes qpdf and the other readers disagree on
encryption; inspection rejects it as `PARSER_DISAGREEMENT`. No corpus file has that form.

Only admit an input form when the original bytes remain a prefix of the incremental output, the
independent verifier proves the intended revision and protected-object equality, and Stage 1b T0
and T1(c) render checks pass. If an independent reader must repair an input to understand it,
record the repair and qualify its exact effect on the preservation contract; do not silently
normalize, rewrite, or accept conflicting object graphs. Retain explicit rejection for unresolved
parser disagreement, unsafe filter data, and signed documents. Measure memory, runtime, and output
growth before raising the 128 MiB input limit. Password-protected input and preserving encryption
are a separate feature decision, not a target of this stage.

Acceptance:

- The local Books baseline is reproducible from a hash-verified selection; reports show counts by
  inventory, writer, verifier, and render outcome without committing third-party files or paths.
- At least one previously rejected failure family gains a synthetic regression fixture and passes
  no-op and comment-revision structural verification plus T0 and T1(c) render checks. The same
  unchanged Books selection verifies more than 82 of 99 files, with no regression among the
  original 82. If a family cannot satisfy these checks, it remains explicitly rejected.
- Every newly accepted form has independent parser and verifier mutation tests for the condition
  that caused its previous rejection. Unsupported or malformed variants still reject with a
  specific code and leave no published output.
- Any revised byte or process limit has measured worst-case memory, runtime, and output growth on
  synthetic adversarial inputs. The hard process-memory production gate remains open until an
  enforceable boundary is qualified on each supported platform.
- `uv run poe check`, native tests, `uv run --group qa poe qa-check`, and the strict documentation
  build pass. Local compatibility and render reports contain no `FAIL` or `CRASH` for newly
  accepted files; a rejection remains an explicit reported outcome.

Suggested handoff: `feat(pdf): expand qualified PDF input compatibility`.

### Stage 2: lexical interpretation and solid paints

Implement state tracking, raw-span patching, initial/default colors, RGB/Gray solid paints,
profile-backed solid color resolution, replacement, and inversion. Support local color restoration
without reserializing whole content streams. Recognize unsupported dependent features explicitly.

Acceptance:

- Mixed path/text uses and colors crossing `Contents` boundaries are handled correctly.
- Non-color tokens remain byte-identical and state after selected paint remains correct.
- Exact matching, quantization boundaries, no-match, and unsupported-profile cases are tested.
- Two independent renderers agree with handcrafted expected-color fixtures within documented
  rendering tolerances, and structural checks show unchanged geometry and text.
- Local render qualification on the smoke corpus has no `FAIL` or `CRASH`: every page either
  passes T0, T1, and T3 (plus T2 on simple pages) or is explicitly `REJECTED`.
- Each later stage adds self-test mutants for its features and moves the corresponding T2 class out
  of `observe` mode once qualified.

Accepted Stage 2 decisions (2026-10-16): the state interpreter is C++ in `nvert-native`, which
becomes a runtime dependency of `nvert`; CI jobs that build it run on `macos-15` with Homebrew
libqpdf and Little CMS. Stage 2 transforms DeviceRGB and DeviceGray paints, including named
color-space resources that resolve to them, under the recorded screen-sRGB assumption. ICCBased,
CMYK, calibrated, Lab, Indexed, Separation, DeviceN, Pattern, and `Default*` remapping are explicit
rejections until Stage 5. Inversion and 8-bit replacement are service-level operations; the CLI
remains unchanged until Stage 7.

Progress (2026-10-16): The native package now separates `scan.cc` (decoding and lexical spans)
from `interpret.cc` (graphics-state interpretation) and the `core.cc` bindings. The interpreter
reports each color instruction with its operand spans and the instruction that selected the
current color space, each paint use (path fill or stroke, text by rendering mode, image-mask
stencil) with the color instructions that define its fill and stroke colors, the path-object start
needed for legal insertion before a path, and page blockers with stable codes. Color state follows
`q`/`Q`, `cs`/`CS` resets, the initial DeviceGray black, and `Contents` arrays as one sequence.
`nvert_native.isolated` runs interpretation in workers of at most 32 pages and validates every
record, including span ownership, operator spellings, op and paint index references, fill and
stroke targets, and blocker counts. Review found and fixed two scanner defects: qpdf passes the
raw bytes of a stream whose filter it cannot decode (for example `/DCTDecode`) through as decoded
content, and a bad token raised a qpdf exception without a rejection code. All C++ follows the
Google C++ Style Guide and is checked by clang-format, cpplint, and clang-tidy with warnings as
errors. A GoogleTest suite of 46 tests reaches 98.4% line, 96.0% branch, and 100% function
source-based coverage of the engine and passes under ASan and UBSan; 119 Python binding and worker
tests cover the bindings and the worker protocol. Planning, color resolution, the contract
verifier, publication, and render qualification are not implemented yet.

Further progress (2026-10-16): `plan_transform` and `plan_bytes` build an immutable
`TransformPlan` for `Invert` and `Replace` (8-bit match with per-channel tolerance). Exact
`Decimal` arithmetic resolves DeviceGray and DeviceRGB colors, quantizes with
`floor(255 * clamp(c) + 0.5)`, and writes complements without rounding. When every use of a color
instruction is selected, the planner rewrites only the changed numeric operand tokens; it inserts
an explicit setter for the initial black and after a `cs`/`CS` reset. A replacement that changes a
gray setter to RGB replaces that one instruction and is rejected as `UNSUPPORTED_COLOR_CHANGE`
when later components rely on its color space. When a `PaintSelector` selects only some uses of a
color, the planner inserts a setter before the path object or text-show instruction and restores
the original lexical color instruction after it, without `q`/`Q`. A content stream whose
occurrences need different edits, or that is also a Form or annotation appearance, is rejected as
`UNSAFE_RESOURCE_ISOLATION`; signed input, password-protected input, and annotation appearances
with painting content are rejected before planning. `nvert.services.pdf_v2.native` is the only
module that imports `nvert_native`, enforced by import-linter.

The native scanner now tokenizes each `Contents` stream separately, because PDFium, MuPDF, and
Poppler treat a stream boundary as whitespace; the Stage 1 scanner rejected valid content such as
`0.2 g` followed by a stream starting with `0`. On the local books, inversion planning accepts
APIs (335 pages, 29,747 paint uses, 394 stream revisions, 15 s) and rejects Mastering
(`MISSING_SOURCE_PROFILE`, CMYK), Test (`UNSUPPORTED_COLOR_SPACE`), and Test2 and DDD
(`UNSUPPORTED_FORM_CONTEXT`). `uv run poe check` passes with 974 tests and 99.79% branch
coverage, including 100% for the new planner, color, operation, and native-adapter modules. The
contract verifier, publication, and render qualification are not implemented yet.

Further progress (2026-10-16): `apply_transform` writes a plan's revision, verifies it, and
publishes it atomically; a rejected plan publishes nothing and an unchanged plan publishes a
byte-identical copy. `verify_transform` adds an operation-contract layer to the existing byte-level
check. It parses the original and candidate pages with pypdf, independently of the native
interpreter and qpdf, models fill and stroke color through `q`/`Q`, `cs`, `sc`, `Tr`, and image
masks, and requires identical non-color instructions plus, at every paint use, the color the
operation and selector demand: the complement for inversion, the target for matching
replacements, and the original color otherwise. Reals are compared within 1e-6 because pypdf
parses them as floats; exact bytes are already enforced by the patch check. Eighteen mutation
tests build self-consistent faulty plans (wrong color or target, changed coordinate or glyph
string, extra operator or paint, inserted `q`, dropped restore, edited unselected paint, CMYK or
unknown color spaces); each passes the byte-level check alone and is rejected by the contract
layer. Inverting the local APIs book plans, writes, verifies, and publishes in 38 s; the output
keeps the input as an exact prefix, and `qpdf --check` reports only the input's existing unsorted
name-tree warning. Replacing its black with red is rejected as `UNSUPPORTED_COLOR_CHANGE` because
gray components in a named gray space would need a color-space change; this remains a Stage 2
limitation.

Render qualification (2026-10-16): `corpus-run` adds an `invert` check that plans, publishes, and
renders the inverted output with T1, T2, and T3; a rejected plan is a `REJECTED(code)` document
record and an unchanged plan publishes nothing to render. Because Stage 4 adds the canvas, T2
predicts inversion without one (`255 − a·c` over the white viewer canvas). The first smoke run
exposed four oracle problems and one planner gap, none of them an nvert output defect:

- MuPDF ran with ICC on, which maps DeviceGray through a gray profile instead of the screen policy
  of Section 6.1; the oracle now renders MuPDF with ICC off.
- T3 compared straight RGB under near-zero alpha and treated pixels the engines already disagreed
  on (for example an element only MuPDF draws) as new disagreement. T3 now requires agreement only
  where the engines agreed on the original, on opaque pixels away from color edges of any render,
  and keeps alpha growth at every pixel.
- Both engines round each composited layer to 8 bits; fully covered pixels where several
  antialiased edges overlap drift by up to 8 levels. Corpus T2 excludes the documented 2-pixel
  edge band; the synthetic suite keeps full-pixel comparison.
- Non-normal blend modes made the engines diverge after recoloring. The native interpreter now
  rejects `gs` with a `/BM` other than `Normal` or `Compatible` as `UNSUPPORTED_BLEND_MODE` until
  Stage 5 qualifies transparency.

Re-evaluating all 95 failing pages under the revised oracle passed every page before the rules
were adopted. The final smoke run (300 locked files, first 20 pages, 72 and 144 DPI, both engines,
eight workers) has no `FAIL`, `CRASH`, `TIMEOUT`, or `UNSTABLE` result: 20,950 of 20,994 page
checks pass, 34 originals are `RENDER_UNAVAILABLE` in an engine, and 10 T3 checks are `SKIPPED`
for engine-specific page sizes. Inversion published 76 files and left 20 unchanged; on their pages
T1 passes 1,372 checks, T2 1,372 (1,081 enforced on simple pages, 291 observed), and T3 686. The
other 144 files are explicit rejections: `UNSUPPORTED_ANNOTATION_APPEARANCE` 44,
`UNSUPPORTED_FORM_CONTEXT` 29, `UNSUPPORTED_COLOR_SPACE` 21, `UNSUPPORTED_INLINE_IMAGE` 11,
`RESOURCE_LIMIT` 9, `UNSUPPORTED_BLEND_MODE` 6, `UNSUPPORTED_PATTERN` 5, `MISSING_SOURCE_PROFILE`
4, `UNSUPPORTED_FILTER` 4, `MALFORMED_INPUT` 4, `UNSUPPORTED_TYPE3_FONT` 4, and
`UNSUPPORTED_SHADING` 3. The synthetic render suite renders planned inversions of mixed path and
text pages, color state crossing `Contents` boundaries, and `cs` resets in both engines against
the independent expectation, matches a handcrafted expected-color page byte for byte in pixels,
and rejects mutants off by three levels (or one with zero tolerance).

Stage 2 acceptance review (2026-10-16): mixed path and text uses and colors that cross `Contents`
boundaries are planned, verified, and rendered correctly; non-color tokens stay byte-identical and
the contract verifier proves the color state at every paint; exact matching, quantization
boundaries, no-match, and unsupported-profile cases are tested; PDFium and MuPDF agree with
handcrafted expected-color fixtures, and T1 shows unchanged geometry and text; the smoke corpus has
no `FAIL` or `CRASH`. `uv run poe check`, the C++ checks (48 GoogleTest tests, 98.4% line and
96.1% branch coverage, ASan and UBSan), 119 native Python tests, `uv run --group qa poe qa-check`
(75 tests), and the strict documentation build pass. Stage 2 is complete. Replacement that needs a
color-space change for components in a named gray space, Forms, Type 3 text, annotation
appearances, inline images, and non-normal blend modes remain explicit rejections for later stages.

Post-acceptance review (2026-10-16): the contract verifier now checks every page, including
byte-identical plans, and derives affected pages from the revised streams instead of trusting plan
metadata. The native interpreter tracks `/Font` selected through `ExtGState`, so Type 3 text
selected that way is rejected. Replacement matching uses exact decimal operands at quantization
boundaries in both planning and independent verification; inversion retains the full decimal
precision of source operands. Regression tests cover omitted edits, forged affected-page metadata,
graphics-state font restoration, and long decimal operands.

Review (2026-10-30): planning now compares the bytes of every native span, in page `Contents` and
in invoked streams, with the independent decoder. Before this, a disagreement surfaced only at write
time, as `SOURCE_CHANGED`; it is now rejected during planning as `PARSER_DISAGREEMENT`. Only a prefix
has to match, because the scanner stops at an unsupported inline image. The page planner looks up
color-space dependents in a precomputed set, so the lookup is no longer a scan of every color op on
each changed source. The contract verifier reports a changed number of paint uses directly, instead
of as a parse failure. The native interpreter no longer contains the unreachable DeviceCMYK profile
blocker.

Suggested handoff: `feat(pdf): transform solid paint colors with preserved content spans`.

### Stage 3: text and resource contexts

Implement text selection, text rendering modes, nested Forms, invocation-sensitive caching,
copy-on-write resource isolation, protected-mask roles, and qualified Type 3 cases.

Acceptance:

- Every text-show operator retains exact operands and advancement.
- `Test2` is correctly inventoried as containing text through Forms.
- A shared Form can be recolored for one use without changing another page or a mask invocation.
- Clipping-only text and Type 3 metrics remain unchanged.
- Unsafe tagging/resource clones are rejected with a minimal explanatory fixture.

Suggested handoff: `feat(pdf): isolate text recoloring across shared resource contexts`.

Accepted Stage 3 decisions (2026-10-16): Type 3 support covers uncolored (`d1`) glyphs, painted
with the showing text's colors, and colored (`d0`) glyphs, whose own color instructions in the
`CharProc` may change under the Section 1.2 font-program exception while `d0`/`d1` metrics stay
unchanged. A `SetColor` operation assigns a target sRGB color to selected paints. An isolation
clone is routed by rebinding the existing resource name in a copy-on-write resource dictionary;
`Do` operands and other content bytes never change, and a scope that needs two variants under one
name is rejected. The work proceeds in three parts: native invocations, edits inside Forms and
glyphs, and copy-on-write clones.

Progress (2026-10-16), native invocations: the interpreter executes Form XObjects and Type 3
glyph descriptions as invocations of one page. Each `PageInterpretation` lists its invocations
(the page `Contents`, a Form, or a glyph) with the parent, the invoking `Do` or text-show span,
the resource name, the stream identity, the contiguous span range, and the depth; every color op
and paint names its invocation. A Form runs with the caller's graphics state inside an implicit
`q`/`Q`, uses the caller's resources when it has none, and records its own spans once per
invocation, so a paint inside a Form can name a color op of an ancestor. Recursion is
`INVALID_CONTENT`; Form depth (12), invocations per page (4,096), and the page-wide decoded byte
and token budgets are `RESOURCE_LIMIT`; a transparency group whose `/CS` is not DeviceRGB or
DeviceGray is `UNSUPPORTED_COLOR_SPACE`. Soft-mask groups selected by `gs` are recorded as
protected `mask_forms` and never interpreted as visible paint. Type 3 text maps each code through
`/Differences` to its `CharProc`, which runs once per page with the showing text's colors marked as
inherited (`-2`): a `d1` glyph with color operators or non-mask images, a `d0` glyph whose
components rely on the text color space, text or Forms inside a glyph, `Tr` other than 0, and
codes without a `/Differences` name are `UNSUPPORTED_TYPE3_FONT`. Glyph paints with their own
colors belong to the glyph invocation; the channels that use the text colors become one
`type3_text` paint at the text-show operator. `nvert_native.isolated` validates invocation order,
parents, caller operators, span ownership, and that every color source is visible from the paint's
invocation (a glyph sees only itself). The services adapter checks the page spans and every
invoked stream against the independent inventory; until edits inside invocations are planned,
the planner rejects a page with Form or glyph invocations as `UNSUPPORTED_FORM_CONTEXT` or
`UNSUPPORTED_TYPE3_FONT` at the invoking operator and reports `text_paints_in_forms`. Test2 now
reaches planning with 6,664 text paints inside its 14 Forms and DDD with 6,081 inside 319 Forms;
both are rejected only for the Form context. APIs plans unchanged (29,747 paints). The GoogleTest
suite has 62 tests with 98.8% line, 96.0% branch, and 100% function coverage and passes under ASan
and UBSan; 159 native Python tests, `uv run poe check` (1,025 tests, 99.67% branch coverage), and
`uv run --group qa poe qa-check` (75 tests) pass.

Progress (2026-10-16), edits inside Forms and glyphs: soft-mask groups now run as protected
`soft_mask` invocations instead of a separate mask list. They and everything they invoke record
spans but no color ops, paints, or blockers, so a stream reached both visibly and through a mask
receives an empty and a non-empty patch variant and is rejected; this replaces the planned inventory
of stream referrers. The planner numbers occurrences per invocation, selects glyph paints as text,
leaves glyph channels that use the text colors to the `type3_text` paint, and edits Form and
`CharProc` streams in place when every occurrence needs the same patches. A local restore that
would name a color-space resource of another invocation is `UNSAFE_RESOURCE_ISOLATION`. Tiling
patterns and annotation appearances stay unedited. `SetColor` assigns a target sRGB color. The
inventory (schema 10) lists Type 3 glyph streams, and the writer accepts page, Form, and glyph
streams. The writer now copies every kept stream dictionary entry byte for byte: pyHanko
re-serialized `/BBox [0.0 -8.0 …]` as `[0 -8 …]`, which the byte-level verifier rejected on DDD.
The contract verifier models Forms, soft masks, and Type 3 glyphs independently with pypdf: it
compares non-color instructions of every executed stream, including `d0`/`d1` operands, expects the
operation's color at every paint, requires soft-mask content to stay byte-identical, and derives
affected pages from every executed stream. Review found that pypdf's `BooleanObject(False)` is
truthy, so the Stage 2 verifier treated an explicit `/ImageMask false` image as a stencil and would
reject such valid inversions; it now compares the value. Mutation tests forge a coordinate change
inside a Form, changed `d0` metrics, a wrong glyph color, a dropped restore inside a Form, and an
edited soft mask; each passes the byte-level check and is rejected by the contract layer.

Inversion now plans, writes, verifies, and publishes Test2 (6,719 paints, 14 Form revisions, 2 s)
and DDD (21,167 paints, 563 stream revisions, 26 s); APIs is unchanged (394 revisions, 44 s). Each
output keeps its input as an exact prefix and passes `qpdf --check` apart from the APIs input's
existing name-tree warning. A PDFium render of the outputs over a black backdrop shows inverted
Form text and borders with unchanged geometry and preserved photographs. `uv run poe check`
(1,069 tests, 99.65% branch coverage; 64 GoogleTest tests at 98.8% line, 96.2% branch, and 100%
function coverage under ASan and UBSan), 159 native Python tests, and `uv run --group qa poe
qa-check` (75 tests) pass. Copy-on-write clones and the corpus smoke run remain.

Progress (2026-10-17), copy-on-write isolation: `routing.py` replaces the blanket
`UNSAFE_RESOURCE_ISOLATION` for streams whose occurrences need different patches. Each occurrence
gets a key built bottom-up: its stream, its patches, and the keys of the Forms its own resources
bind (a Form without `/Resources` binds in its nearest ancestor's scope). The original object stays
unchanged when any occurrence needs it unchanged, is a soft mask or inside one, or is an annotation
appearance or pattern stream; otherwise the first variant in document order whose children keep
their originals is edited in place. Every other variant becomes a `StreamClone` (raw dictionary
entries, patched content, and a `/Resources` override when its children are rebound). A page or
cloned Form whose children are cloned gets a `ResourceCopy` of its effective resources with only
the rebound `/XObject` names changed, written as a direct category dictionary; a page points to its
copy through a `ResourceUpdate`, so page-tree nodes, `Do` operands, and other content bytes never
change, and pages that shared one resource dictionary share one copy. New objects are numbered
from the inventory's `next_object_number` (schema 11) in document order, and the writer refuses
any other number. Rejections: a scope that needs two variants under one name (including a soft mask
without resources that shares the page's name), a page content stream or Type 3 glyph description
that needs different edits, a clone of a Form with `/StructParent(s)` or an `/MCID` in a document
with a structure tree (`UNSAFE_TAGGED_CLONE`), and any clone or copy in an encrypted document
(Section 11, item 11). The writer reads raw dictionaries directly or from object streams.

The byte-level verifier checks, independently of the writer, that updated pages differ only by a
`/Resources` reference to their planned copy, that clones match their source dictionaries and
expected content under both decoders, that copies match the owner's effective resources except for
the rebound names, that a shared copy serves only pages with equal resources, and that the revision
adds exactly the planned objects and grows `/Size` accordingly. The contract verifier follows the
candidate's resources into clones and counts rebound pages as affected. Mutation tests forge a
changed clone `/BBox`, a clone without its resource override, different clone content, an extra new
object, an edited Pages dictionary, changed or missing copy categories, an extra or missing
rebinding, a stream in place of a copy, a changed page entry, and a binding swapped onto the wrong
page; each is rejected by the byte or contract layer.

APIs (29,747 paints, 394 revisions, 48 s), Test2 (6,719 paints, 14 revisions, 2 s), and DDD (21,167
paints, 563 revisions, 30 s) plan exactly as before with no clones, and their outputs keep the
input as a prefix and pass `qpdf --check` (APIs keeps its existing name-tree warning). `uv run poe
check` (1,103 tests, 98.95% branch coverage; 64 GoogleTest tests at 98.8% line and 96.2% branch
coverage under ASan and UBSan), 159 native Python tests, and the strict docs build pass.

Stage 3 completion (2026-10-17): the local smoke corpus (300 files) ran with `structure,render`
in 1 h 57 min. Compared with the previous smoke run, `UNSUPPORTED_FORM_CONTEXT` fell from 29 to 0 and
`UNSUPPORTED_TYPE3_FONT` from 4 to 1, inversion publishes 112 documents instead of 96, and the run
has no `CRASH`. It reported four T2 `FAIL`s, all on one Common Crawl file whose pages were previously
rejected for their Forms: 5 to 11 pixels per page, at most 3 levels, MuPDF only, in one pixel column.
A synthetic page with two abutting cells of gray 0.941 on a white fill reproduces it at 72 and 144
dpi in MuPDF and not in PDFium: MuPDF blends the shared edge toward the backdrop, which is invisible
over white and shows once the backdrop is inverted. nvert's output is exact there. T2 now also
excludes deviations up to 4 levels within 2 pixels of edges that appear only in the output
(`t2_output_edge_channel`); a wrong color that creates its own edge still fails. With that rule all
13 pages of the file pass in both engines. The `type3` classifier reason stays a T2 observe reason:
the one Type 3 file with observed deviations draws RGB images inside colored glyphs, which nvert
preserves by policy. The classifier now also walks Type 3 font resources and glyph descriptions,
so such images make a page `image_observe`.
Render self-tests now include an inherited Form color and a colored glyph off by 3 levels, both of
which fail T2 in both engines, and the planned inversion of each passes T0 to T3.
`uv run --group qa poe qa-check` (81 tests) passes.

Post-review correction (2026-10-17): the Type 3 glyph cache now distinguishes the calling
invocation and font, and the soft-mask cache distinguishes the calling invocation. A shared
`CharProc` used with different font or inherited image resources had omitted a stencil paint. A
shared soft-mask group without `/Resources`, called from Forms with different resources, had
omitted one protected use and allowed its content to change. The independent verifier now follows those
contexts and ignores unsupported color operators inside byte-preserved masks; it also preserves
explicitly empty resource dictionaries. Synthetic regressions cover both omissions and a CMYK
soft mask. `uv run poe check` (1,107 tests, 98.95% branch coverage; 64 GoogleTest tests at 98.85%
line, 96.08% branch, and 100% function coverage under ASan and UBSan), 159 standalone native
Python tests, and `uv run --group qa poe qa-check` (82 tests) pass.

Stage 3 review correction: a soft-mask group that refers to a Form already executing on the
invocation stack is rejected as `INVALID_CONTENT`. Repeated non-recursive uses of one group remain
valid. The native interpreter and independent contract verifier both reject the cycle instead of
omitting its protected content.

Follow-up: structural recursion inside protected soft-mask content also produces `INVALID_CONTENT`
at planning time. Ordinary paint blockers in masks remain suppressed; direct and nested mask cycles
and recursive Form calls in masks have regression fixtures.

Tagged-clone review correction: a clone in a tagged document is also `UNSAFE_TAGGED_CLONE` when
its content names a property list through `/Properties` (`/Span /P0 BDC` or `DP`) with a tag other
than `/OC`, because such a list can hold an `/MCID`. The byte-level verifier now applies the same
rule independently with qpdf's parser, so a clone with `/StructParent(s)` or a marked-content ID
fails verification even if planning allowed it.

Shared-Form scaling review: a 40-page document whose pages all invoke one 115 KB Form was rejected
as `RESOURCE_LIMIT` because its 32-page interpretation chunk exceeded the 512 MiB worker RSS limit,
although each page fits. `interpret_pages` now splits a chunk that exceeds the RSS, memory, or
result limit and retries the halves; a single page that exceeds one is still rejected, and
timeouts are not retried. Routing keeps span ranges instead of a decoded copy of every invoked
stream per page and hashes only streams it revises or clones. The contract verifier parses each
invoked stream once per document (a cache of the 64 most recent streams) instead of once per
invocation; verification of that document fell from 39 s to 14 s.

Post-review reliability work (2026-10-17): corpus run identity now includes the native extension,
native sources, renderer code, and oracle tolerances. A SQLite resume index avoids rereading a
large JSONL run, and report generation streams its records. `UNSTABLE`, `RENDER_UNAVAILABLE`, and
`TIMEOUT` now fail a corpus file; `corpus-run` exits unsuccessfully when any file fails. Native and
local render workers sample RSS without `ps`; the native monitor retries brief startup races and
still rejects sustained measurement failures. The macOS hard allocation limit remains unavailable
on the tested host, so RSS monitoring is a soft guard. `uv run poe check` (1,107 Python tests and
64 C++ tests), 161 standalone native Python tests, `uv run --group qa poe qa-check` (89 tests),
and strict docs build pass. A four-file local smoke run produced 86 passing page checks, three
passing files, and one expected unsupported-color-space rejection, with no new failures.

### Stage 4: background operations

Follow-up: text shows are now bounded across an axis perpendicular to their advance when the
font box and text transform are known. An unknown or page-sized extent blocks `background`;
stroked text remains unproven. Path strokes use bounds expanded by their width and miter limit,
including values from ExtGState. The contract verifier calculates these facts independently.
For Type 3 text, both interpreters also require every executed glyph paint to fit its declared
`FontBBox`; out-of-box or unbounded glyph painting leaves background coverage unknown.
Empty text shows and glyphs with no paint do not affect background classification. The two
classifiers also detect when the union of bounded fills, shadings, and opaque images may cover
the page, including tiled scans.
Opaque-image reporting requires the actual image quadrilateral to cover the page, or a union of
axis-aligned image tiles, with no clip, optional content, transparency group, or non-normal blend.

Implement conservative explicit-background proof, canvas prelude generation, inversion canvas
defaults, and `--canvas preserve` at the service-policy level.

Acceptance:

- Page boxes, rotation, nonzero origins, and `UserUnit` fixtures pass.
- White foreground objects are not misclassified as page backgrounds.
- Opaque scans with skipped images are reported accurately.
- The only new painted element is the approved background fill; no geometry changes occur in
  original content. Partial pages do not receive a background without their other required edits.

Suggested handoff: `feat(pdf): add verified background and canvas color handling`.

Accepted Stage 4 decisions (2026-10-17): the background operation recolors any proven explicit
background, white or not, which supersedes the Section 6.3 sentence about proven nonwhite
backgrounds. A canvas stream has no strings, so it is also written in encrypted documents, where
pyHanko encrypts it with the document key. The explicit-background proof covers the first visible
mark of the page `Contents` or of a Form they invoke, through the Form `/Matrix` and `/BBox` clip.
Partial output remains a Stage 7 feature; canvas records are per page so that it can drop them.

Progress (2026-10-17), geometry facts: the inventory (schema 12) records each page's effective
MediaBox, CropBox clipped to it, `/Rotate`, `/UserUnit`, and page group, read with pyHanko for
exact decimals and with pypdf independently; disagreement is `PARSER_DISAGREEMENT` and an invalid
MediaBox, rotation, or unit leaves the page without geometry. The native interpreter tracks the CTM
through `cm`, `q`/`Q`, and Form `/Matrix`, a pending clip from `W`/`W*` and clipping text modes,
constant fill alpha and soft masks from `gs`, optional content from `/OC` marked content and Form
`/OC`, and transparency-group Forms. Each path and stencil paint carries default user space bounds,
each non-stencil image a placement with bounds and opacity, and each page a background candidate:
the first visible mark outside soft masks with its CTM, single `re` operands, Form `/BBox` clips,
and flags. Glyph descriptions have unknown geometry because the text matrix is not modeled.
`nvert_native.isolated` checks that the candidate is the first paint or image, that bounds are
finite and normalized, and that placements match the skipped-image count. The GoogleTest suite has
84 tests (97.6% branch coverage of `interpret.cc`), and 201 native Python tests pass.

Progress (2026-10-17), background and canvas operations: `background.py` classifies each page
from those facts against its visible box (CropBox within MediaBox). A page is `explicit` when its
first visible mark is a fill-only single rectangle that is not clipped, translucent, optional, or
inside a transparency group, and whose parallelogram under the CTM, like every enclosing Form
`/BBox`, contains the visible box within 1e-3 units; rotated and translated matrices qualify. A
later fill or stencil whose bounds may cover the box, an opaque image that may cover it, or a mark
with unknown bounds outside glyphs makes the page `ambiguous`; otherwise it is `implicit`, and
white foreground objects never become backgrounds. `Invert(canvas="invert")`, the default, adds
a black canvas to every page without a proven explicit background; `canvas="preserve"` adds none.
`Background(color)` recolors only the proven background paint through the existing operand,
local set and restore, and Form routing edits, adds a canvas of its color to implicit pages, and
rejects ambiguous pages, including scans, as `AMBIGUOUS_BACKGROUND`. A canvas is also rejected on
a page without valid boxes, under a knockout page group, or in a page group space that cannot show
its color. Opaque image coverage is counted in `opaque_image_pages`; the black canvas under a
preserved scan stays hidden and is not reported as recoloring it.

A canvas is a new uncompressed stream, `q`, `/Artifact BMC` in tagged documents, `r g b rg`, the
MediaBox as `x y w h re` with exact decimals, `f`, `EMC`, `Q`, numbered after the isolation
objects. The page dictionary is replaced once with `/Contents [canvas, original streams]` (or the
canvas alone) and any planned `/Resources` copy; `/Rotate`, `UserUnit`, and the boxes need no
change because the fill is in default user space. pyHanko encrypts canvases in AESV2 and AESV3
documents. The byte-level verifier requires each updated page to differ only by those entries,
the canvas to have only `/Length` and the planned bytes under both decoders, and the revision to
add exactly the planned objects. The contract verifier classifies every page again with its own
pypdf geometry model, requires canvases exactly where the operation needs one, checks each
canvas program against the inventory MediaBox and the operation's color, models the candidate
without the canvas, and for `Background` expects the target color only at the proven paint.
Mutation tests reject a missing or extra canvas, a wrong color, a shifted rectangle, a missing
`q`/`Q`, an extra instruction or wrong tag, a canvas run last, a changed `/Rotate`, a compressed
or different canvas stream, and recoloring a white foreground fill instead of, or with, the
background. Review of the native change found that qpdf throws on integers beyond 64 bits; the
interpreter now reads geometry operands as reals, so such a `cm` cannot reject a document.

Inversion publishes Test2 (4 canvases, 2 s), DDD (320 canvases, 26 s), and APIs (335 canvases,
43 s); each book's cover is an opaque image. Outputs keep the input as a prefix and pass `qpdf
--check` apart from the APIs name-tree warning. `uv run poe check` (1,232 tests, 99.00% branch
coverage; 85 GoogleTest tests, 97.6% branch coverage of `interpret.cc`, under ASan and UBSan) and
201 native Python tests pass. Render qualification with the canvas remains.

Stage 4 completion (2026-10-17): the corpus run and minimizer find canvas pages in the output
itself, as pages whose first content stream is new, and check them with T1 coverage and the T2
black-canvas expectation; other pages keep the canvas-free expectation. Renders now record the
exact page extent in device pixels, and T1, T2, and T3 ignore the last row or column when the page
covers it only partly: on A4 pages (595.28 by 841.89 pt) MuPDF antialiases the canvas edge in those
pixels, which the first smoke run reported as 1,415 failing page checks on 29 files. A new
tolerance, `t1_canvas_alpha` (1 level), covers MuPDF's 8-bit compositing of an isolated
transparency group over the opaque canvas, which leaves alpha 254 only where the original's own
coverage was 254; PDFium returns 255. The synthetic render suite adds canvas pages with `/Rotate`,
a nonzero origin, a CropBox, `UserUnit` (the engines size such pages differently, so T3 is
`SKIPPED`), fractional A4 edges, proven white and gray backgrounds, a white foreground fill, an
opaque white scan that stays white over the hidden canvas, and the `Background` color; mutants with
a canvas three levels off and a canvas missing a strip fail T2 and T1. `uv run --group qa poe
qa-check` (108 tests) passes.

The final smoke run (300 files, `structure,render`) has no `FAIL`, `CRASH`, `TIMEOUT`, or
`UNSTABLE` page check and no new failure compared with Stage 3. Inversion pages pass T1 2,448,
T2 2,448, and T3 1,224 checks. Inversion publishes 109 files; 20 that Stage 3 left unchanged now
receive a canvas and pass rendering. Three files are newly rejected: one has no MediaBox anywhere
in its page tree, one has a page group in an unsupported color space (`AMBIGUOUS_BACKGROUND`
for both), and one has trailing LZW data in a stream that the canvas revision now has to rewrite
(`MALFORMED_INPUT`). Seven files fail only because MuPDF cannot render their originals
(`RENDER_UNAVAILABLE`), which Stage 3 made a file failure.

Stage 4 review (2026-10-30): both background models had two gaps. A first fill under a non-normal
blend mode was proven explicit, so inversion swapped Multiply for Screen over the viewer's white
canvas and the page stayed white; the native candidate and the verifier's model now count a
selected non-normal `/BM` (any array entry) as transparent, which leaves such a page ambiguous
with a black canvas under inversion. A direct `sh` fills its whole clip, but neither model counted
it as a covering mark, so `Background` could recolor a fill or add a canvas that a full-page
shading hides. The native interpreter now tracks clip bounds in default user space (path clips
with known bounds and Form `/BBox` clips, intersected; an unbounded clipping path keeps the earlier
bounds) and reports them on each direct `ShadingUse`; the worker protocol rejects bounds on
pattern shadings. A direct shading outside soft masks, glyphs, and annotations whose bounds are
unknown or cover the visible box makes the page ambiguous in both models. The corpus runner reads
canvas pages once per file instead of once per render chunk. The opaque-image limitation was counted but never shown, and was
counted under `--images recolor` too; the CLI result and the report (schema 10, `background`
section with canvases, recolored backgrounds, and pages) now list the pages whose preserved opaque
images hide the canvas, only when images are skipped.

### Stage 5: complex colors and exact gradients

Add qualified calibrated/ICC/Indexed/spot handling, tiling patterns, supported function rewrites,
and exact affine shading transformations. Preserve a clear capability table for rejected cases.

Acceptance:

- Every supported function/shading family has independent expected-result and preservation tests.
- Mesh geometry and packed non-color bits are unchanged.
- Nonlinear endpoint conversion and nonrepresentable selective gradient replacement are rejected.
- Overprint, special separation names, transparency, and profile provenance are tested and reported.

Suggested handoff: `feat(pdf): support qualified complex color and shading transforms`.

Stage 5 is delivered in parts, each with its own handoff: 5a color spaces (ICCBased first, then
Indexed, Separation and DeviceN, CalGray, CalRGB, and Lab), 5b DeviceCMYK with a source profile,
5c tiling patterns, 5d functions and shadings, and 5e qualification and the capability table. In
the smoke corpus, every file rejected only for a color space used ICCBased, and every profile was
matrix/TRC: sRGB IEC61966-2.1, Apple Generic RGB, Generic Gray Gamma 2.2, and Dot Gain 20%.

Accepted Stage 5a decisions (2026-10-18): an ICCBased color is converted to its equivalent screen
color, encoded sRGB for three components or gray with the sRGB tone curve for one, so that the
operations keep their DeviceRGB and DeviceGray meaning. A changed color is written back into the
same profile by editing operands only, which keeps the color space and needs no new resource. A
target that the profile cannot represent uses the existing device setters, where an instruction
can change family, and is otherwise `UNSUPPORTED_COLOR_CHANGE`, like a named DeviceGray space.
Local set and restore pairs use DeviceRGB or DeviceGray setters, which are screen sRGB under the
accepted policy, so the bundled sRGB profile is deferred until a feature needs a new ICC resource.

Progress (2026-10-18), ICCBased colors: the native interpreter resolves `[/ICCBased stream]` with
`/N` 1 or 3 and an absent or default `/Range`, and records the profile stream on each `cs` and
`sc` record; other component counts and ranges stay `UNSUPPORTED_COLOR_SPACE`. It tracks `ri` and
the ExtGState `/RI`, and rejects an ICC paint, or a glyph paint in the showing text's color, under
`AbsoluteColorimetric`. `nvert_native.isolated` checks that only ICCBased `cs`, `sc`, and `scn`
records carry a profile and that each `sc` record has the family and profile of its `cs`. The new
`color.cc` converts colors with Little CMS 2.19: it accepts only input, display, output, or color
space class profiles with the expected channel count, matrix/TRC tags, and no LUT tags, so every
non-absolute intent gives the same result; it uses the relative colorimetric intent without
black-point compensation, caching, or optimization, clamps profile colors to [0, 1], and runs in a
bounded worker (`convert_colors_isolated`) that takes the decoded profile bytes, not the PDF.

`profiles.py` decodes each profile with the independent pypdf decoder, checks `/N`, converts every
explicit component value and the initial black of each profile in one worker call, records profile
hashes, and adds the conversion to the plan assumptions; `TransformPlan.profiles` lists the
profiles of selected paints and the plan schema is 4. For each changed color it converts the
screen target back, rounds the result to six places, and converts it forward again; Little CMS
clips colors outside the profile's gamut, so only this round trip decides whether a target is
representable. It must reproduce the target within 0.001, a quarter of an 8-bit step, so 8-bit
targets still quantize exactly; saved profiles store colorants as s15Fixed16 numbers and differ
from the built-in sRGB by up to about 1.5e-4. A rejected profile blocks only selected paints that
use it, with its stable code. The contract verifier models ICCBased spaces from pypdf objects,
converts the original's colors with the original's profile data and the candidate's colors with
the candidate's, and compares screen colors within the same bound; mutation tests reject a wrong
encoding and a component edit that breaks the target.

Progress (2026-10-18), remaining 5a spaces: the native interpreter now also resolves `CalGray`,
`CalRGB`, and `Lab` with a dictionary, `Indexed` with `hival` in [0, 255] and a string or stream
lookup over a device or CIE-based base, `Separation` with a name, and `DeviceN` with at most 32
names, each over a device or CIE-based alternate and a function dictionary or stream; a DeviceCMYK
base or alternate keeps `MISSING_SOURCE_PROFILE`. `DefaultGray` and `DefaultRGB` no longer block;
`DefaultCMYK` still does until 5b. `color.cc` converts CalGray through a gray profile with its
gamma, CalRGB through a version 4 matrix/TRC profile whose colorants are the matrix columns
adapted from the white point to D50 with Bradford, and Lab through D50 XYZ after the same
adaptation, with a* and b* clamped to the Range; invalid white points (Y must be 1), gammas,
matrices, and ranges are `UNSUPPORTED_COLOR_SPACE`.

The services layer builds every color space independently with pypdf (`spaces.py`) and checks it
against the native family and ICC profile, otherwise `PARSER_DISAGREEMENT`. `resolve.py` finds the
resources of each invocation (a Form's own or its parent's, and the Type 3 font that owns a glyph),
resolves each color op, and converts all base colors in one worker call. Nonzero CIE black points,
DeviceN that mixes `None` with colorants, and tint transforms with the wrong dimensions are
rejected. `functions.py` evaluates functions of types 0 (Order 1, every BitsPerSample, multilinear
in up to four inputs), 2, 3, and 4, the last with a strict parser and bounded stack for the
PostScript calculator; 5d reuses it. Calculator integers use exact arithmetic within the signed
32-bit range and reject out-of-range literals or results. Indexed colors change by selecting an
existing entry whose screen color is the target; a fractional index is accepted below one half,
where truncating and rounding viewers agree. Separation and DeviceN colors are shown through their tint transform; they
change only by a device setter after a reset or in a local set and restore pair, never when an
ExtGState of the scope can enable overprint, and a space that names only `None` paints nothing and
is never edited. Under `DefaultGray` or `DefaultRGB`, device colors convert through the default
space, operand edits and inserted setters are encoded in it, a restore is rejected when it would
select another default space, and a canvas is written only when its color encodes to the same
operands. CIE-based conversions and colorant spaces add their assumptions to the plan.

On the 24 smoke-corpus files rejected only with `UNSUPPORTED_COLOR_SPACE` in Stage 4, inversion
now publishes and verifies 19. The other five are a non-normal blend mode, DeviceCMYK with CalGray
and an inline image (5b), a page group color space, and two colors whose complement lies outside
their space (an Apple RGB profile and an Indexed table without the complement) in instructions
that cannot change family. `uv run poe check` passes (1,407 tests, 98.53% branch coverage; 114
GoogleTest tests, 99.27% line and 96.59% branch coverage of the engine sources, under ASan and
UBSan), as do 252 native Python tests.

Accepted Stage 5b decisions (2026-10-18): DeviceCMYK, as an operator, a `cs` operand, or an
Indexed base or colorant alternate, converts through the first available of DefaultCMYK in the
scope (directly used device colors only), the single CMYK destination profile of the output
intents, and a profile supplied in `TransformPolicy.cmyk_profile` (Stage 7 exposes it as
`--cmyk-profile`); without one, selected CMYK paints stay `MISSING_SOURCE_PROFILE`. RGB and gray
output intents are not applied to DeviceRGB and DeviceGray, which keep the screen policy. CMYK
profiles may be LUT-based, so CMYK colors require the relative colorimetric intent.

Progress (2026-10-18), CMYK with a source profile: the native interpreter no longer blocks
DeviceCMYK or `DefaultCMYK` and accepts `ICCBased` with `/N 4`; it records each paint's rendering
intent (unknown names are RelativeColorimetric) and whether `/OP` or `/op`, with `/OP` also setting
fill overprint when `/op` is absent, enables overprint for its fill and stroke. The interpreter's
earlier absolute-intent blocker moved to the planner, which now rejects AbsoluteColorimetric for
every converted color and any intent other than RelativeColorimetric for CMYK colors; a glyph that
sets an intent while painting in the showing text's color stays a native blocker. `color.cc`
converts CMYK profiles, including LUT-based ones, through `TYPE_CMYK_DBL` in percent to three
screen components. A failed inverse conversion, such as a profile without a BToA table, now leaves
targets unencoded instead of rejecting the profile. A colorant or CMYK color that a selected paint
shows with overprint enabled for its channel is never edited (`UNSUPPORTED_COLOR_CHANGE`): under
overprint mode 1, inverting `0 0 0 1 k` to `0 0 0 0 k` would paint nothing. Targets of converted
colors keep six decimal places, so a device setter does not carry floating-point noise. The plan
carries the supplied profile so that verification converts the same colors, and lists the output
intent or DefaultCMYK profile among its profiles.

The tests build a LUT-based v2 CMYK profile in Python whose screen color is R = (1 - C)(1 - K);
its coarse tables make exact white unreachable, which also exercises the device setter fallback.
With the macOS Generic CMYK profile supplied, the five smoke-corpus files rejected only with
`MISSING_SOURCE_PROFILE` now resolve their CMYK colors and stop at inline images (Stage 6),
overprint, shadings, or a blend mode; the local Mastering book stops at overprinted black text on
390 pages, which Stage 7's page-atomic partial mode can skip. `uv run poe check` passes (1,424
tests, 98.51% branch coverage; 116 GoogleTest tests, 99.16% line and 96.76% branch coverage), as
do 251 native Python tests.

Progress (2026-10-18), tiling patterns (5c): the native interpreter resolves `/Pattern` and
`[/Pattern]` for colored patterns and `[/Pattern base]` for uncolored ones over a device or
CIE-based base. `scn` and `SCN` take the base components and the name of a tiling pattern
(PatternType 1) whose PaintType matches the space; a shading pattern stays `UNSUPPORTED_SHADING`
until 5d, and a paint with the initial "no pattern" color is `INVALID_CONTENT`. When a paint first
uses a pattern in an invocation, the interpreter runs the cell in the pattern's resources as a
`pattern` invocation, with unknown geometry because the pattern matrix is not modeled; an
uncolored cell defines coverage only and runs protected as `uncolored_pattern`. Patterns inside
Type 3 glyphs and recursive cells stop, and a pattern fill is never a background candidate.
`nvert_native.isolated` accepts the two kinds only from painting operators and treats uncolored
cells as protected.

Uncolored pattern colors change their base components in place, like any color of the base
space; a target the base cannot show is `UNSUPPORTED_COLOR_CHANGE`, and a local set and restore
pair is rejected because a solid setter would replace the pattern. Colored pattern colors are not
edited themselves; the cell's own paints are, selected by their own kinds like Form content.
A cell starts with its own initial black, so the planner sets it with a local pair inside the
cell. Routing treats pattern streams like Type 3 glyphs: names in `/Pattern` are never rebound, so
uses that need different edits of one shared cell are `UNSAFE_RESOURCE_ISOLATION`. The writer
accepts revisions of inventoried pattern streams, and the contract verifier runs pattern cells at
the same points and with the same dedupe as the interpreter. All five smoke-corpus files that
Stage 4 rejected with `UNSUPPORTED_PATTERN` use shading patterns and now stop at
`UNSUPPORTED_SHADING`. `uv run poe check` passes (1,432 tests, 98.36% branch coverage; 120
GoogleTest tests, 99.20% line and 96.22% branch coverage), as do 254 native Python tests. The
5a–5c smoke run (`structure,render`, 300 files, at most 20 pages per file) publishes 127 files,
18 more than the Stage 4 baseline. The other 166 are rejected, and the same seven files fail
because MuPDF cannot render their originals (`RENDER_UNAVAILABLE`); there are no new failures.
Inversion pages pass 2,176 T1, 2,176 T2, and 1,088 T3 checks, with no inversion `FAIL`, `CRASH`,
`TIMEOUT`, or `UNSTABLE`. Synthetic colored and uncolored tiling patterns pass both local renderers
at 72 and 144 DPI.

Stage 5 capability and qualification status:

| Feature | Implemented and tested | Limitation or blocker |
| --- | --- | --- |
| CalGray, CalRGB, Lab, ICCBased, Indexed | Operand-level inversion and independent contract verification | CalGray T2 rendering is not qualified in PDFium or MuPDF; no blanket viewer qualification is claimed for calibrated colors |
| Separation and DeviceN | Tint transforms, `/None` and `/All` handling, overprint rejection | Selected colors that cannot be represented remain `UNSUPPORTED_COLOR_CHANGE` |
| DeviceCMYK and DefaultCMYK | Explicit source profile, output intent, or DefaultCMYK; profile provenance in the plan | A selected CMYK color without a source profile remains `MISSING_SOURCE_PROFILE` |
| Colored and uncolored tiling patterns | Cell and base-color inversion, contract verification, synthetic rendering | Selected shading patterns use the Stage 5d shading path |
| Functions and shadings | Function types 0, 2, 3, and 4 and shading types 1–7 have affine DeviceGray/DeviceRGB rewrites, incremental object revisions, and independent contract checks; direct shading dictionaries with direct, indirect, or arrays of indirect type-2 functions in page and Form resources use isolated resource copies, while selected annotation appearances revise their own resources | Direct shadings with indirect stream or stitching functions, shared selected and unselected indirect shadings, remapped defaults, other color spaces, non-affine replacement, and unqualified rendering states are rejected |

The CalGray render check deliberately records a T2 failure for `/Gamma 1` and `/Gamma 2.2`:
both local renderers display the raw gray component, while the service converts through the
declared profile and screen sRGB. The inversion and independent contract checks pass. CalGray
remains supported under that contract, but its PDFium/MuPDF pixel rendering is not qualified.

Stage 5d (2026-10-18): the native interpreter records executed `sh` and shading-pattern
uses with the shading object, invocation, and rendering state. The planner rewrites affine
DeviceGray and DeviceRGB outputs of sampled, exponential, stitching, and calculator functions.
Mesh shading colors without a function are changed through the color pairs of `/Decode`; packed
vertex data, coordinates, domain, and geometry are preserved. The writer appends dictionary and
stream object revisions; the verifier checks the original object graph, exact revisions,
each function node's affine rewrite, unaltered geometry and packed data, and the requested color
map. A selected shading that is also used in an unselected context is rejected as
`UNSAFE_RESOURCE_ISOLATION`, as is a shading or function referenced outside the selected resource
graph. In particular, calibrated and ICC-based
shading spaces are not interpreted as device colors.

Stage 5e qualification covers synthetic axial and lattice-mesh gradients and a shading pattern at
72 and 144 DPI in PDFium and MuPDF. The 120 local QA tests pass. Of four smoke-corpus files
previously rejected only for shadings, two now publish; the others require an indirect shading
resource or a non-device color-space transform. One accepted file with 53 pages passes 212 T1,
212 T2, and 106 T3 inversion checks; the other passes T1, T2, and cross-renderer drift at both
DPIs. The full smoke rerun on 2026-10-19 (300 locked files, first 20 pages, both renderers at
72 and 144 DPI; run `44f13965472a9dd9c07ab0b9861071fe1c98af36a42a8b031b8b73880e55a9a9`)
publishes 129 files, rejects 164, and has the same seven MuPDF original-render failures as the
previous full run. All inversion page checks pass: 2,260 T1, 2,260 T2, and 1,130 T3. The
comparison report records zero new failures. Stage 5 closes with the accepted CalGray renderer
exception (2026-10-25): the synthetic T2 oracle exposes the mismatch while the operator-level
plan and independent contract verify. The corpus results do not establish calibrated-color pixel
qualification and must be reported separately from this limitation. No renderer-specific operand
rewrite or relaxation of the T2 oracle is authorized by this exception. Closure checks pass:
`poe check` (2,350 Python tests at 95.06% coverage and 166 native CTest cases), `qa-check`
(256 local QA tests), and the strict documentation build.

### Stage 6: optional images and interactive surfaces

Implement lossless pixel recoloring for qualified formats, palette handling, protected alpha/masks,
and supported annotation appearance/default-appearance color edits.

The qualification rules below record the initial Stage 6 subset. Later expansion notes in this
section and the Stage 7 progress notes supersede its listed blockers where they describe added
support, including CIE images, annotation appearances, rich text, static XFA, and
`/NeedAppearances`.

#### Image policy

The service-level `images=skip|recolor` policy selects image handling. `skip` preserves every image
byte. `recolor` edits the qualified subset below and turns every other image use on a selected page
into an explicit `UNSUPPORTED_IMAGE_TRANSFORM` blocker. A Background operation never revises image
pixels. Shared uses of one image receive one stream revision.

#### Image XObjects

- Formats: 8-bit DeviceGray and DeviceRGB, packed (1, 2, or 4-bit) DeviceGray, and 1, 2, 4, or
  8-bit Indexed images over a DeviceGray or DeviceRGB palette stored as a direct string or an
  indirect stream of exact length.
- Filters: none, or FlateDecode, LZWDecode, RunLengthDecode, ASCII85Decode, or ASCIIHexDecode; a
  single ASCII or RunLength filter may precede Flate or LZW. Flate and LZW may use PNG predictors
  10–15, and 8-bit images also TIFF predictor 2, when Columns, Colors, and BitsPerComponent match
  the image. Predictor 1 also accepts explicit matching Columns, Colors, and BitsPerComponent.
  Packed rows that the two decoders reconstruct differently are blocked. Output streams
  drop the source DecodeParms before Flate recompression. Unfiltered images cannot carry
  DecodeParms; other predictors and LZW EarlyChange other than 1 are blockers. A sole DCT filter
  is qualified for 8-bit DeviceGray JPEG with no parameters, an empty parameter dictionary, or
  `/ColorTransform 0`. One ASCII85, ASCIIHex, or RunLength filter may precede DCT with aligned
  parameters; decoded
  samples are written through Flate without JPEG recompression. An 8-bit DeviceRGB JPEG with absent
  or null parameters, an empty parameter dictionary, or `/ColorTransform 0|1` qualifies for
  `Invert` by complementing its `/Decode` pairs, or for `SetColor` by assigning constant target
  `/Decode` pairs. Its encoded stream bytes remain unchanged. An attached soft mask qualifies only
  when it has identity Decode and every alpha sample is opaque at 1, 2, 4, 8, or 16 bits.
  A direct numeric color-key `/Mask` or qualified explicit ImageMask stream may stay unchanged
  because the JPEG samples remain unchanged.
  A single ASCII85, ASCIIHex, or RunLength filter may wrap the RGB JPEG when its outer parameters
  are absent, null, or empty and its DCT parameters are qualified.
- `/Decode`: identity or reversed per-channel pairs for DeviceGray and DeviceRGB; Indexed images
  accept only their default identity mapping. Other mappings are blockers.
- Packed DeviceGray targets must be exactly representable at the original bit depth. Packed rows
  keep their original padding bits.
- Indexed images remap used indices to target colors that already exist in the palette. The
  palette stays unchanged; missing targets, indices beyond the palette, and target indices that do
  not fit the bit depth are blockers.
- Alpha: an indirect, same-size, 1, 2, 4, 8, or 16-bit DeviceGray `/SMask` keeps its reference and
  decoded samples; identity or reversed `/Decode` on the mask is accepted. A color-key `/Mask`
  array is qualified when every pixel keeps its masked or visible state. For 8-bit DeviceGray
  and DeviceRGB `Invert`, its ranges may be complemented with the samples to preserve that state.
  Packed DeviceGray uses the maximum code at its bit depth for the same range transform. Packed
  bounds use the original sample depth before `/Decode` and exclude row padding. An indirect, same-size, 1-bit
  `/ImageMask true` `/Mask` stream is qualified when its coverage samples remain unchanged. A
  soft-mask `/Matte` qualifies only with identity-Decode alpha samples that are all opaque at
  1, 2, 4, 8, or 16 bits per component;
  the matte has no effect at full opacity under the pre-blending rule in
  [PDF 32000-1, 11.6.5.2](https://developer.adobe.com/document-services/docs/assets/35e4369068f86065372c18787171a17e/PDF_ISO_32000-1.pdf).
- Stencil masks (`/ImageMask true`) keep their samples, because the content fill color that paints
  them is already recolored. An explicit `/ImageMask false` image is an ordinary sampled image.
- Placement: images bound directly in page resources and drawn from page content are recolored.
  An image in a Form is also qualified when its binding resolves from that Form, an ancestor Form,
  or the page, and every Form resource owner is invoked in an unprotected page context and is not
  an annotation appearance. Repeated, nested, separate, resource-inheriting, and mixed page/Form
  uses share the same image revision when every resource owner is safe. Image mask roles and
  protected invocations remain blockers. Output
  intents and `/DefaultGray` or `/DefaultRGB` spaces may remap device colors and also block.
- Blockers: other color DCT operations, JPX, CCITT, and JBIG2 data; other image-stream masks, conflicting masks,
  color-key collisions, nonopaque `/Matte`, and `/SMaskInData`; `/Alternates` and `/OPI` proxy versions;
  other color spaces and bit depths.

#### Inline images

- Qualified headers contain `/W`, `/H`, `/BPC`, `/CS`, and `/F`, with optional `/IM false`, `/D`,
  and `/DP` in the cases below (or their long names, never both spellings of one key). Color spaces are
  DeviceGray and DeviceRGB; DeviceGray may use 1, 2, 4, or 8 bits and DeviceRGB 8 bits.
- Filters: ASCIIHex, ASCII85, and RunLength with explicit end markers; Flate data whose zlib stream
  reaches its end; default-early-change LZW with a valid end code and padding. A one-name filter
  array equals that name. Chains of up to eight stages may contain ASCII or RunLength stages, with
  Flate or LZW only as the final stage. A sole Flate or LZW filter may recolor with direct
  `/DecodeParms` for identity, 8-bit TIFF predictor 2, or PNG predictors 10–15 when the
  dimensions and sample depth match the image; Predictor 1 may also state those matching dimensions,
  and LZW requires `/EarlyChange 1`. When ASCII or
  RunLength stages precede Flate or LZW, an aligned `/DecodeParms` array may contain `null` for
  each outer stage and the same qualified dictionary or `null` for the final stage. A direct
  `/DecodeParms null` also preserves the default predictor.
- Scope: direct page content and ordinary Form XObjects in both policies. Repeated Form uses share
  one stream edit; protected and non-Form invocations are blockers.
- Limits: 4 MiB of decoded samples per image; 4 MiB of re-encoded data per filter stage; inline LZW
  length scanning stops after 8 MiB of encoded data and 1,024 clear codes (the lower of the policy
  limit and the native scanner's fixed limit, shared through `INLINE_MAX_CLEAR_CODES`).
- Unchanged samples keep their original encoded bytes. Recolored data that would contain a delimited
  `EI` word not present in the source is blocked, because viewers that locate `EI` by searching the
  data would end the image there.
- With `images=skip`, a stencil inline image with `/IM true` (or `/ImageMask true`), no `/CS` or
  `/BPC`, and a qualified fixed-length or lossless filter keeps its data unchanged. Recolor mode
  also keeps coverage unchanged and recolors the current fill color through its paint use. A
  pattern-colored inline stencil remains blocked.
- With `images=skip`, `/D` (or `/Decode`) may contain a direct numeric array with two entries per
  channel. The original header and samples stay unchanged. Recolor mode accepts identity or
  reversed per-channel pairs for DeviceGray and DeviceRGB and applies the color operation in the
  decoded color space. Other numeric pairs remain skip-only.
- With `images=skip`, `/DP` (or `/DecodeParms`) may contain a direct dictionary of integer
  `/Predictor`, `/Columns`, `/Colors`, `/BitsPerComponent`, and `/EarlyChange` values when a
  qualified filter is present. The encoded data stays unchanged; recolor mode rejects
  unqualified mappings.
- With `images=skip`, 8-bit DeviceCMYK inline images use the same fixed-length or lossless-filter
  framing and keep their encoded data unchanged. Recolor mode rejects them.
- With `images=skip`, Indexed inline images with a direct DeviceGray, DeviceRGB, or DeviceCMYK
  lookup string of exact length keep their encoded data unchanged. Recolor mode rejects them.
- With `images=skip`, an 8-bit DeviceGray, DeviceRGB, or DeviceCMYK DCT inline image keeps its
  encoded data unchanged. The JPEG may be the sole `/DCT` or `/DCTDecode` filter or the final
  filter after qualified ASCII or RunLength stages. Direct `/DP << /ColorTransform 0|1 >>` is
  accepted for a sole DCT filter. A wrapped DCT accepts an aligned `/DP` array with `null` entries
  for outer filters and a final `<< /ColorTransform 0|1 >>` dictionary or `null`. A sole DCT also
  accepts direct `/DP null` or an empty dictionary; the final entry of an aligned wrapped-DCT
  `/DP` array may also be empty. A sole DCT scan follows
  JPEG segments and entropy markers to the first end-of-image marker, up to 8 MiB. Wrapped JPEG
  data is checked after outer decoding; recolor mode rejects the image.
- The native scanner rejects every other inline header in both policies.

#### Annotations and forms

- Link annotations without `/AP` recolor a direct DeviceGray or DeviceRGB `/C`; Square and Circle
  annotations without `/AP` also recolor `/IC`. A non-gray target may replace a DeviceGray entry
  with a DeviceRGB array. Empty arrays stay transparent. The path selector controls these colors.
- FreeText annotations without `/AP`, `/RC`, or `/DS` recolor a direct `/DA` with exactly one `Tf`
  font selection and one DeviceGray `g` or DeviceRGB `rg` fill, in either order. The text selector
  controls this edit; the verifier preserves the font and instruction order.
- Text-field Widgets without `/AP` recolor direct `/MK` `/BC` and `/BG` arrays (path selector) and
  a direct `/DA` with the same restricted grammar (text selector); both edits share one revision.
  A Widget without its own `/DA` inherits the nearest ancestor `/DA` or the AcroForm `/DA`; the
  planner writes a direct override on the Widget and leaves the shared value unchanged. Fields whose
  value or style comes from rich text (the RichText flag, `/RV`, or `/DS` on the field or an
  ancestor) block `/DA` recoloring.
- Field trees: each `/Parent` and `/Kids` link and the root `/Fields` registration is checked.
  Cycles and ancestor chains longer than 32 fields, counting the Widget, block the edit.
- Checkbox and radio Widgets without `/AP` recolor `/MK` only in the `/Off` state; the root `/V`,
  Widget `/AS`, and optional `/DV` must be direct, consistent names, and they stay unchanged.
- Viewer-drawn widgets whose colors do not follow `/MK` block `/MK` recoloring. Synthetic render
  checks show that MuPDF draws every pushbutton without `/AP` with a bevel derived from `/BG`, and
  PDFium does the same for beveled (`/B`) and inset (`/I`) border styles; lightened or darkened
  shades do not invert with their base color. Checked checkboxes and radios show a mark in the
  viewer's default color, because qualified buttons have no `/DA`.
- Appearance streams: nonpainting streams of balanced `q` and `Q`, whitespace, and comments stay
  unchanged while page content is edited. Static Link, Square, and Circle annotations without color
  entries and with unshared direct `/N`, `/R`, and `/D` Form streams recolor up to sixteen
  independent canonical DeviceGray or DeviceRGB path paints per stream (rectangles, lines, cubic
  curves, closed paths, even-odd fills, and closing strokes), optionally wrapped in `q` and `Q`.
  Named state maps with the same states and a selected `/AS` recolor each stream and keep the
  state. Direct `/C` and `/IC` entries change in the same revision. A direct Button Widget with no
  field parent, stored value, appearance characteristics, or default appearance may also recolor
  direct `/N`, `/R`, and `/D` Form streams of the same path grammar, including complete named
  state maps when `/V` and `/AS` select the same state.
- Blockers: dynamic actions; other Widgets with `/AP`; indirect or CMYK `/MK` colors; XFA and
  `NeedAppearances`; other `/DA` programs; appearance programs with text, graphics-state operators,
  resources, or shared streams. Stage 6 never flattens these cases.

#### Verification

`verify_transform` checks every surface without planner code: an import-linter contract forbids
the verifier modules (`verify_transform`, `verify_images`, `verify_inline`, `verify_annotations`,
`verify_common`) from importing `images`, `inline_images`, `annotations`, or `appearances`. Shared
syntax lives in `inline_syntax` (the Python inline image lexer), `appearance_syntax` (appearance and
`/DA` grammar and qualification), and `pixels` (packed sample layout and color-key states). The
verifier computes expected colors with its own exact model and checks that:

- every revised image has the expected decoded samples, unchanged masks, and color-key states, and
  every unrevised qualified page image needs no change under the operation;
- every inline image in an executed or revised stream decodes to the expected samples, keeps its
  encoding when unchanged, and gains no `EI` word;
- annotation colors, `/DA` overrides, and appearance paints match the operation within the plan's
  six-place component encoding, and appearance geometry and paint operators are unchanged.

Acceptance:

- Default image skipping preserves original image data.
- Recolored images preserve dimensions, placement, and exact coverage/alpha.
- Shared image/mask roles, color-key collisions, and unqualified premultiplication are tested.
- Annotation behavior, links, fields, and appearance-state selection remain intact.
- Dynamic cases and unsupported codecs are explicit blockers, with no flattening fallback.

Completion (2026-10-21): the qualified Stage 6 service paths and local acceptance checks are complete.
The Python and native C++ suites, strict documentation build, and local QA suite pass. Synthetic
image, packed inline image, and annotation recolors pass PDFium and MuPDF checks at 72 and 144 DPI.
The external smoke corpus reflects the default image-skipping path. The unqualified Stage 6 cases
above remain explicit blockers.

Review follow-up (2026-10-22): the verifier became independent of planner code and checks complete
image recoloring; inline limits are shared; `/Alternates`, `/OPI`, rich-text fields, new `EI`
words, and viewer-drawn widget colors are blockers; a content operand that is an indirect
reference is a parser rejection instead of an uncaught error. Property tests (Hypothesis) cover LZW
and the inline lexer, a differential test compares native and Python inline spans, and
`poe cpp-fuzz` fuzzes the native scanner under ASan and UBSan (a short run is part of ctest). The
synthetic render suite adds soft-mask, color-key, reversed-Decode, Indexed, filtered inline, and
viewer-drawn Widget cases; `qa-check` passes 150 tests. The smoke corpus with `--images recolor`
(run `e41e1cdf616f42b2ad78015cf2ecb71e69cbe0b51eeb426dd701a78736657233`) has no failing render
tier: 82 files publish, and the nine failing files are original-render crashes (seven also failed
in the skip run). 47 files that publish under `skip` are rejected under `recolor` with
`UNSUPPORTED_IMAGE_TRANSFORM`. The most frequent reasons per file are unqualified filter chains
(27 files), color spaces or bit depths (15), images inside Forms (12), and soft-mask formats (7).

Expansion check (2026-10-23): a sole grayscale DCT Image XObject, packed soft masks, explicit
1-bit image-stream masks, 16-bit soft masks, images in singly invoked Forms with their own resources, inline Flate/LZW
predictors (including aligned arrays on wrapped filters), and aligned DCT DecodeParms arrays in
skip mode are qualified. `poe check` passes
2,207 Python tests at 95.01% coverage and 160 native tests; `qa-check` passes 164 tests, and the
strict documentation build passes. The smoke corpus with `--images recolor` publishes 82 of 300
files, rejects 211 with explicit blockers, and records seven failures caused by crashes while
rendering the original PDF. No published file has a failing render tier. The run is
`2a50139770c89fd617f7fe9d19583b84f15a9052c2455de2b0e2caa12a1eb14d`.

Further expansion (2026-10-23): aligned `/DecodeParms` arrays on inline ASCII/RunLength-to-Flate
or LZW chains now recolor with qualified predictors. Unchanged 16-bit DeviceGray soft masks are
also qualified. `poe check` passes 2,213 Python tests at 95.00% coverage and 162 native CTest
cases; native branch coverage is 95.05%. `qa-check` passes 168 tests, including PDFium and MuPDF
checks for both additions at 72 and 144 DPI. A repeat smoke corpus run with `images=recolor`
and at most three pages per file (`e6df8a8d0a5ead3eca0e8aa75cca48d4fba7c18cff40bd98ddb581f0a54c4717`)
has the same file statuses as the earlier uncapped run: 82 pass, 211 explicit rejections, and
seven original-render crashes. No published file fails a render tier.

The follow-up smoke run with `images=recolor`, three pages per file, and the expanded JPEG,
Form, inline, and Widget support (`da6e44a9480f85ae667e75af5af4a201aad929a623669dca181a8281b0f1b1b8`)
publishes 90 files, rejects 203, and has the same seven original MuPDF render failures. All
published inversion checks pass: 2,264 T1, 580 T2, and 1,128 T3. The run exits unsuccessfully
because the seven original-render failures count as file failures; no published inversion tier
fails. Comparison with the preceding run reports zero new failures.

Expansion in progress (2026-10-24): RGB DCT XObjects, including `/ColorTransform 0`, now invert or take a constant color through
`/Decode` while preserving JPEG bytes. Repeated and nested Form invocations, inherited resources,
and images shared by page and separate Form owners qualify when all owners are safe. Inline stencils use
the current fill color, and inline
lossless or DCT images accept explicit null decoder parameters where the filter semantics permit
them, and DCT skip mode accepts empty decoder dictionaries. Synthetic PDFium and MuPDF checks cover the new image, Form, and inline cases. The remaining
scope is tracked below.

Opaque `/Matte` masks now qualify at every supported soft-mask depth, including packed rows with
nonzero padding bits. The verifier checks decoded opacity independently and confirms unchanged
mask samples. Empty JPEG parameter dictionaries now qualify for grayscale and RGB Image XObjects.
RGB JPEG Decode edits also preserve fully opaque soft masks at 1, 2, 4, 8, or 16 bits,
with or without `/Matte`.
Direct RGB JPEG color-key `/Mask` ranges also remain unchanged with the encoded samples.
Qualified explicit ImageMask streams on RGB JPEG likewise remain unchanged.
ASCII85, ASCIIHex, and RunLength wrappers on RGB JPEG also qualify through `/Decode` edits,
without rewriting the encoded stream.
The same wrappers on DeviceGray JPEG qualify through sample decoding and Flate output.
Partially transparent JPEG soft masks remain blockers after a synthetic case showed PDFium/MuPDF
render drift. Color-key ranges on 8-bit Gray/RGB images may now move with `Invert` when the
transparent pixels remain the same. Packed Gray uses the same rule at 1, 2, or 4 bits per
component, preserving row padding.
`poe check` passes 2,350 Python tests at 95.06% coverage and all 166 native sanitizer tests;
`qa-check` passes 254 tests, including PDFium and MuPDF rendering at 72 and 144 DPI. The strict
documentation build passes. The follow-up smoke corpus run with `images=recolor` and three pages
per file (`0db186f17008610751debcc2d23cdd347f61536a99dc0bd0de39f9b81ed4eedd`) publishes
92 files, rejects 201, and records seven original-render failures. It has 2,280 T1, 596 T2,
and 1,136 T3 passes, with zero new failures against the preceding run.

Remaining Stage 6 expansion work, ordered by smoke-corpus impact where measured. The qualified
Stage 6 acceptance above is complete; one of the seven tracked extensions is complete, and the
other six retain narrower open cases after subsequent expansions:

- [ ] Qualify remaining color DCT operations, JPX, CCITT, and JBIG2 image data where pixel
  recoloring can preserve the required color and coverage semantics (unqualified filter chains
  block 27 smoke files). A Pillow-decoded DeviceRGB JPEG trial differed from MuPDF's rendering by
  up to 13 component levels; `Invert` instead complements `/Decode` without decoding or rewriting
  JPEG samples. ASCII85, ASCIIHex, and RunLength wrappers around qualified RGB JPEGs also preserve
  the encoded bytes; DeviceGray wrappers decode to Flate. `/ColorTransform 0` qualifies only for edits through `/Decode`, which preserve the
  JPEG samples; other color DCT operations remain blocked until their decoder semantics match the
  rendered source. One-bit DeviceGray CCITT and JBIG2 images now invert through `/Decode` alone,
  with their encoded data, filter, and parameters byte-identical; other operations, masks, and JPX
  (whose `/Decode` viewers ignore) remain blocked. Neutral `set` and endpoint `replace`
  operations on qualified 1-bit CCITT/JBIG2 images also edit only `/Decode`; targets that
  require DeviceRGB remain blocked.
- [x] Qualify ICCBased, CalRGB, and other image color spaces through the Stage 5 profile path (15).
  Eight-bit ICCBased (one or three components), CalGray, and CalRGB images are rewritten as 16-bit
  DeviceGray or DeviceRGB screen colors, because 8-bit CIE samples cannot meet the 0.001 screen
  tolerance; the verifier converts each distinct source color independently. Qualified Lab images
  also use their `/Decode` ranges, and 8-bit DeviceCMYK images use the document output intent, an
  explicit source profile, or the opt-in approximate formula. Sixteen-bit DeviceGray and DeviceRGB
  samples retain their precision. Color keys and images with more than 65,536 distinct colors
  remain blocked in the CIE conversion path.
- [ ] Recolor Image XObjects in shared or nested Form XObjects, with resource isolation (12).
  Repeated and nested invocations, inherited resources, and multiple safe Form owners now qualify.
  Images in annotation appearances qualify when every annotation that shows the appearance is
  selected; protection now follows the image's own invocation, so a soft mask elsewhere on the page
  no longer blocks it, while images that define a mask stay unchanged.
- [ ] Qualify more soft-mask formats, other image-stream masks, `/Matte`, and embedded alpha with explicit
  checks that coverage and premultiplied colors remain correct (7). Fully opaque soft masks
  with `/Matte` now qualify at 1, 2, 4, 8, or 16 bits per component; nonopaque matte still blocks
  recoloring. RGB JPEG Decode edits also qualify with fully opaque soft masks at supported depths,
  direct color-key arrays, or qualified explicit ImageMask streams. Direct Gray/RGB color-key ranges
  may move with an inverted image when coverage is preserved, including
  packed Gray at 1, 2, or 4 bits per component.
- [ ] Qualify remaining `/DP` predictor forms in `images=recolor`;
  qualify additional DCT DecodeParms forms in `images=skip`. Explicit matching dimensions with
  identity Predictor 1 now qualify for Image XObjects and inline images. Empty DCT parameter
  dictionaries now qualify for grayscale and RGB JPEG XObjects in `images=recolor`.
  LZW `/EarlyChange 0` remains blocked: a long encoded stream decodes differently in pypdf and
  the independent LZW decoder, so it fails the decoder-agreement requirement.
  Indirect integer values in qualified Image XObject predictor dictionaries are resolved by the
  planner and verifier.
- [ ] Recolor `/Alternates` versions with the base image and viewer-drawn button colors through
  generated appearance streams. Rich-text colors now qualify under the later Stage 7 rules.
- [ ] Extend annotation appearance handling beyond the appearances now interpreted by the native
  engine, including remaining shared-resource and Widget cases and indirect or CMYK `/MK` colors.

Suggested handoff: `feat(pdf): recolor supported images and appearance streams safely`.

Further qualified image cases (2026-11-02): direct DeviceGray and DeviceRGB Indexed inline
palettes remap indices only when their target colors already exist in the palette. Inline
CCITT and JBIG2 data can be preserved by `images=skip` when an outer ASCIIHex, ASCII85, or
RunLength filter gives the image data an unambiguous end. A standalone CCITT or JBIG2 inline
filter remains unsupported, as does pixel recoloring of either codec. Indexed XObjects over CIE
or CMYK bases and wider shading transformations remain open.

Further named inline qualification (2026-11-04): page content streams can recolor filtered
inline images whose `/CS` names a direct DeviceGray, DeviceRGB, or direct Indexed resource in
the page's effective `/Resources/ColorSpace` dictionary. Ordinary Form streams qualify when
they own the named color space in their `/Resources/ColorSpace` dictionary. The independent
verifier resolves the resource from the original PDF before checking samples. Forms without
their own named color resource and other space families remain blocked in recolor mode.

### Stage 7: CLI and release qualification

Progress (2026-10-25): The explicit `inspect`, `background`, `invert`, `replace`, and `set` CLI
commands now use V2 without a V1 fallback. Global output/logging options moved to the root group;
the commands expose strict whole-document planning, dry-run, overwrite, image policy, canvas policy,
CMYK profile input, and stable V2 error codes. The old implicit V1 command was removed from the
CLI, and user documentation describes the migration. The first CLI test expansion passed 2,348
tests with 95.09% Python branch coverage; Ruff, MyPy, import contracts, and the strict docs build
passed. Versioned JSON reports now cover inspection, dry-run, planner rejection, and verified
publication. They include the verifier's changed-object references, hashes, policy, dependencies,
profile hashes, page counts, and diagnostic codes. Existing output and report files are restored
when report publication fails. The report expansion passed 2,367 tests at 95.04% branch coverage;
the full `poe check` and strict documentation build passed.
CLI credential sources now read bounded UTF-8 password files or prompt on an interactive terminal;
password values never enter arguments, reports, or diagnostics. Qualified encrypted inputs can be
inspected, while a nonempty password still blocks native transformation explicitly. This increment
passed 2,376 tests at 95.01% branch coverage. Strict `--pages` selection now accepts one-based
inclusive ranges, routes shared content with unselected pages retained, checks direct object
sharing, verifies unselected paint uses, and records selected page counts. Shading object edits are
conservatively rejected when page selection excludes any page. Page-atomic partial output with
`--allow-partial --report` now skips pages with local blockers, replans the remaining pages,
and publishes a verified PDF and report with exit code 4. An unisolatable shared dependency still
rejects the request. Parser and early worker failures now publish redacted reports before a plan
exists, with unverified hashes and page counts marked `null`. Span-local planner diagnostics now
include validated nested invocation paths; document-level and object-level diagnostics have no
invocation path. CI now installs the macOS wheel and source archive in separate temporary
environments outside the checkout and probes the installed native extension. The installed-package
probe also confirms RSS rejection and records that a hard `RLIMIT_AS` cap is unavailable on the
tested macOS host; the 512 MiB default remains a monitored soft RSS limit. Other platform wheels,
full corpus qualification, and the release viewer matrix remain open.
The native qualification artifact now includes license-file hashes for the installed qpdf and
Little CMS libraries, verifies the package license in both archives, and records that there are no
bundled ICC profiles. End-to-end CLI fixtures for invert, background, replace, and set now check
incremental publication, report hashes, and independently parsed text, links, and metadata.
Report schema 5 also records redacted writer and verifier failures after planning, including the
verification check name. If `--overwrite` targets an existing report, a failed transform retains
the previous report. A failed report write leaves the original failure code intact.
The macOS native CI lane is configured to build both distribution packages and install each
application archive with the native wheel in a fresh environment outside the checkout. Its artifact
records archive hashes, installed-CLI inspection, and verified inversion. The local offline run
passed for both application archives using the current environment's dependencies; the CI dependency
resolution and Linux and Windows native wheels remain unqualified.
The installed-archive qualification now executes all four V2 color commands against a PDF with
text, a link, and metadata. An independent pypdf read checks those protected properties, page
geometry, verified reports, and incremental output. It also exercises dry-run, page-atomic partial
publication, and strict rejection with their documented exit codes. Both archive types passed the
local offline run; CI resolution remains pending.
The executable release viewer matrix (2026-10-27) uses the installed CLI and independently
drawn solid, mixed-feature, annotation, rotated-page, and constant-alpha expected PDFs. Its first
five-fixture run passed 270 viewer cases:
invert, background, replace, and set for solid, mixed, and rotated fixtures, plus invert, replace,
and set for a visible Square annotation and an alpha-overlap fixture, at 72, 144, and 300 DPI in
PDFium 156.0.8076.0, MuPDF 1.28.2,
Poppler 26.10.0, PDF.js 6.4.299, and PDFKit 1451.5.3 on macOS 26.5.1, with T1 geometry and
exact expected pixels. The solid and rotated cases also pass T2; mixed-image inversion
marks T2 skipped because viewer color conversion makes direct sample inversion an unsuitable oracle.
Annotation inversion uses independent expected pixels, and its typed `/C` color is checked
separately. Background rejects this painting annotation appearance under the current policy.
The rotated fixture checks preservation of a nonzero MediaBox, a smaller CropBox, and page rotation.
The alpha fixture checks preservation of `/ca 0.5` and coverage while overlapping paints change color;
its inversion uses independent expected pixels.
The mixed fixture checks text, a Form XObject, RGB image recoloring, and a URI link, with independent text, link,
page box, and title preservation checks. The ignored local JSON artifact records renderer settings,
binary and font hashes, package versions, and per-case results. `docs/qualification.md` publishes
the tested feature and viewer subset. The earlier full-page external corpus result uses PDFium and
MuPDF. The corpus runner accepts Poppler, PDF.js, and PDFKit through `--engines`, hashes their
renderer binaries and local inputs into its run identity, and applies T3 to every selected pair.
A local synthetic end-to-end corpus run passed with four engines, including 24 pairwise T3 records;
a five-engine fixture passed all ten pairwise T3 checks. A full external five-engine run, browser
and manual viewers, and broader complex-feature release fixtures remain open. The local `release-matrix` task
passes 270/270 cases. An opt-in export packages the synthetic PDFs, CLI reports, automated results,
checksums, and an unfilled checklist for Preview, Acrobat Reader, and mobile viewers. Manual viewer
results remain pending. The five-fixture `qa-check` passed 270 tests and `poe check` passed 2,433 Python tests
at 95.05% coverage and 166 native sanitizer cases; the strict documentation build also passed.
An isolated lowest-direct dependency installation initially failed 60 inline-image tests with a
cached editable `nvert-native` extension. Rebuilding that workspace package made the inline-image
suite pass 576/576 and the full lowest-dependency suite pass 2,433/2,433. The CI `lowest` job now
rebuilds the local extension before pytest.
A local five-engine external smoke run checked the first page of all 300 locked PDFs at 72 and
144 DPI with `images=skip`: 129 PASS, 160 REJECTED, and 11 FAIL files. The aggregate run had no
T1, T2, or T3 FAIL records. It recorded 3,580 T1 and 7,140 T3 passes, 20 T3 skips for original
dimension disagreement, 935 strict T2 passes, and 355 observation-mode T2 passes with measured
deviations. Ten FAIL files could not render in at least one engine before transformation. An
eleventh malformed file first crashed QA content classification; its targeted rerun after the
guard recorded unavailable original renders. PDFKit's fractional page edge and skipped inline
images now receive the appropriate T1/T3 mask and T2 classification. This selected-page result
does not qualify the remaining pages or complete the full external five-engine lane.
After the final malformed-predictor guard, 34 focused QA tests and strict QA type checking passed;
the full `qa-check` result above predates that narrow guard.
Further release-matrix progress (2026-10-28): A two-page fixture now invokes one shared Form
XObject from both pages. The independent expected PDFs cover all four color commands, and the
matrix checks every page's geometry, pixels, protected structure, and shared resource reference.
The expanded matrix passed 390/390 cases at 72, 144, and 300 DPI across PDFium, MuPDF, Poppler,
PDF.js, and PDFKit. The local two-engine run passed 104/104 cases. This qualifies shared-Form
rendering for the synthetic fixture; external full-corpus pages and manual viewers remain open.
The full local `qa-check` passed 272 tests with strict QA type checking.
Further viewer qualification (2026-10-28): Colored tiling-pattern and axial-shading inversion now
have independently drawn release fixtures. Their source and expected cell and function colors are
checked separately, and the installed CLI output matches exact expected pixels in PDFium, MuPDF,
Poppler, PDF.js, and PDFKit at 72, 144, and 300 DPI. The eight-fixture matrix passed 420/420 cases;
the default two-engine run passed 112/112. This covers those simple synthetic programs only;
complex patterns, mesh shadings, full external-corpus pages, and manual viewers remain open.
Linux native CI qualification is now configured on Ubuntu 24.04. The job builds qpdf 12.4.2 and
Little CMS 2.19.1 from checksum-verified source archives, builds both package distributions,
installs the native wheel and source archive and both application archives outside the checkout,
checks native worker resource behavior, runs native Python tests, and records library, license,
extension, and archive hashes. The libraries are external runtime dependencies of the Linux
wheel. This job is not yet observed passing in CI; Windows wheels and hard worker memory limits
remain open.
Windows worker preparation (2026-10-28): The isolated native worker now uses the parent wall-clock
deadline where POSIX CPU limits are unavailable, and reads current working-set bytes through the
Win32 process-memory API for its soft RSS guard. The Windows path still needs a native wheel and
on-platform qualification; sampled RSS cannot prove a hard memory boundary or catch every short
spike.
Windows native CI qualification is now configured on Windows Server 2022. It builds qpdf 12.4.2
and Little CMS 2.19.1 from checksum-verified sources, uses vcpkg for qpdf's static dependencies,
and builds the native extension against the installed CMake package targets. The job installs
both application and native release archives outside the checkout, checks the worker resource
behavior, and records hashes for the external DLLs, licenses, extension, and archives. This job
is not yet observed passing in CI. The DLLs remain external runtime dependencies of the Windows
wheel; the sampled RSS guard is not a hard memory limit.
Further viewer qualification (2026-10-28): The release matrix now includes lattice-mesh shading
and an RGB image with a nonopaque soft mask. The mesh reference independently specifies inverted
color decoding while preserving packed vertices and coordinates; the image reference inverts
samples while preserving all four alpha values. The installed CLI outputs passed 450/450 geometry
and expected-pixel cases across PDFium, MuPDF, Poppler, PDF.js, and PDFKit at 72, 144, and 300 DPI.
The focused two-engine run passed 8/8 new cases, and the full local `qa-check` passed 276 tests
with strict QA type checking. Full external-corpus and manual viewer qualification remain open.
Further viewer qualification (2026-10-28): The release matrix now has fourteen fixtures. New
independently drawn references cover a radial shading with preserved coordinates, extension, and
domain; an uncolored tiling pattern whose `scn` components change while the cell program stays
byte-identical; an ICCBased white paint inverted to black together with an Indexed paint that
selects the inverted entry of an unchanged palette; and a Type 3 font whose colored glyph operator
and uncolored-glyph text color change while matrix, bounding box, widths, encoding, and the other
glyph bytes are preserved. The ICC fixture's colorant columns sum exactly to D50 in s15Fixed16, so
its profile white is PCS white; an earlier draft with rounded sRGB colorants produced a correct but
non-endpoint inverse that color-managed viewers rendered one level away from the reference. The
installed CLI passed 510/510 cases across PDFium, MuPDF, Poppler, PDF.js, and PDFKit at 72, 144, and
300 DPI, and the default two-engine run passed 136/136. External full-corpus pages and manual
viewers remain open.
Full external corpus qualification (2026-10-29): The first page of each of the 5,000 locked
full-tier PDFs ran at 144 DPI on PDFium, MuPDF, Poppler, PDF.js, and PDFKit. The harness first
gained two renderer fixes: PDFKit pages now honor box origins and quarter-turn rotations, and PDF.js
loads the WebAssembly decoders for CCITT, JBIG2, and JPX images. The run exposed a verifier false
positive: qpdf's in-memory copies of inherited page attributes are renumbered between revisions, so
those page entries now compare by value. It also exposed a harness crash: render workers killed
mid-write left truncated result archives, and results are now published atomically. After a rerun
of the 222 files whose result changed, the run recorded 3,032 PASS, 1,892 REJECTED, and 76 FAIL
files, with no worker crash. Sixty-one FAIL files have unavailable original renders. The other 15
hold 7 T1, 6 T2, and 45 T3 FAIL records, each reduced to a renderer behavior: CIE color conversion
drift beyond the two-level tolerance on dark inverses, unclipped oversized CropBoxes in three
engines, PDFium soft-mask coverage, a Poppler Cairo knockout bug, a damaged JBIG2 stencil that
only MuPDF draws, and one scan edge column. `docs/qualification.md` records the counts. Manual
viewers and observed Linux and Windows CI runs remain open.
CMYK and protocol follow-ups (2026-10-29): An ICCBased space with a nondefault Range now reaches
the planner as `UNSUPPORTED_COLOR_SPACE` instead of failing the native worker protocol. DeviceCMYK
without a source profile stays rejected by default, and the CLI error now names `--cmyk-profile`
and the new opt-in `--cmyk-conversion formula`. The formula publishes 62 of the 171 corpus files
that lacked a profile; only MuPDF renders all of them exactly, so the plan, CLI result, and report
mark such output approximate.
Local color edits (2026-10-29): A color that a component operator cannot write in its own space
now gets a device setter before each paint and a restore of the original space after it, instead
of `UNSUPPORTED_COLOR_CHANGE`. Restores never name a color-space resource from another invocation,
and verification rejects any edited color-space name that does not resolve. Of 141 corpus files
with that blocker, 120 now publish with all T1 and T2 comparisons passing.
Annotation appearances (2026-10-29): The native interpreter runs each annotation appearance stream
as an `appearance` invocation after the page content, so the page planner, routing, and verifier
treat it like a Form and the annotation's `/C`, `/IC`, `/MK`, and `/DA` follow it. The old
canonical-path parser is gone. Of 321 corpus files first rejected with
`UNSUPPORTED_ANNOTATION_APPEARANCE`, 188 now publish with all T1 and T2 comparisons passing.
Rejection follow-ups (2026-10-29): The native interpreter records blend modes instead of blocking
them, and inversion swaps Multiply and Screen, Darken and Lighten, and ColorDodge and ColorBurn in
an indirect ExtGState or in the `/Resources` of the stream that holds a direct one; the verifier
checks each dual. Group spaces may be CMYK, calibrated, or ICCBased. A direct shading inside a
shading pattern and direct stitching children are revised through their parents. Annotations
accept `/NeedAppearances true`, static XFA forms (removed when a changed document keeps its
AcroForm fields), actions whose scripts do not name colors, icons, or rich text, rich text colors,
widgets outside the field tree, and new strings in encrypted files, including members of object
streams. The raw scanner no longer reads `<<` inside an array as a hex string, and a stroke that
accompanies a shading-pattern fill is recolored. Of the 131 corpus files still rejected, 106 now
publish with all T1 and T2 comparisons passing.
Verification-failure follow-ups (2026-10-29): Replaying the 1,590 earlier full-tier rejections
through the CLI publishes 675, rejects 911, and found 4 plans that verification rejected. The
verifier now compares `/MK` entries such as an icon stream by reference, since the content
verifier checks a recolored icon. The planner decodes every page and invoked stream with the
strict independent decoder, so a stream that only libqpdf's recovery reads is rejected before
writing. The largest remaining rejections are `UNSUPPORTED_INLINE_IMAGE` (196),
`MISSING_SOURCE_PROFILE` (193), `RESOURCE_LIMIT` (177), `UNSUPPORTED_SHADING` (98),
`MALFORMED_INPUT` (78), and `PARSER_DISAGREEMENT` (56).
Rejection follow-ups (2026-10-30): Indirect Type 3 `/CharProcs` are inventoried, inline stencils
may state `/BPC 1` and inline images `/I`, Forms in colored pattern cells take the cell's initial
color, shadings resolve indirect and inherited resources, LZW streams may end with an end-of-line,
and xref offsets may point at whitespace before an object. A CLI replay of the 4,495 full-tier
files that reached inversion publishes 3,767 and rejects 728 with no verification failure; the 15
earlier passes now rejected hold dynamic XFA forms. The 250,000-token limit stays because a
600,000-token trial mostly reached the worker RSS limit instead.
Reader hardening (2026-10-30): pypdf dictionary reads in `pdf_v2` go through `resolved_get` or
`unresolved_get`, guarded by a source test; inline header names come from one native table that
both parsers read, with an agreement test; `corpus-run --sha-file` reruns a lock subset and
`corpus-minimize` applies the corpus T2 rule. Inline stencils in uncolored Type 3 glyphs, unused
page or Form `/Shading` bindings of a used shading, and filtered inline images in named color
spaces now qualify. The full-tier replay publishes 3,795 of 4,495 files with no verification
failure; the 28 new publications pass T1, T2, and T3 in PDFium and MuPDF. ICCBased shadings stay
rejected (the standard sRGB profile is 0.002 from screen sRGB) and the token limit stays until the
verifier parses content as a stream.
Worker memory and image qualification (2026-10-30): native workers enforce a hard allocation budget
equal to the 512 MiB RSS limit: an accounted malloc zone on macOS, `RLIMIT_AS` with 1 GiB of headroom
on Linux, and a job object on Windows (untested on Windows). Eight-bit ICCBased, CalGray, and CalRGB
images are rewritten as 16-bit screen color, images in owned annotation appearances recolor, and
1-bit CCITT and JBIG2 images invert through `/Decode`. The five-engine full-tier run records 3,757
PASS, 1,152 REJECTED, and 91 FAIL files; every new FAIL is renderer behavior.
Structure-level qualification (2026-10-30): RC4 and renamed crypt filters, signed and certified input
(with a report warning), and byte-checked benign xref quirks are accepted; the replay of all 5,000
full-tier files publishes 3,992 with no verification failure.

Integrate the explicit V2 command group, dry-run, JSON reports, partial mode, migration docs,
platform wheels, local renderer qualification, and the published feature/viewer matrix. Qualify
the installed native package from built wheels on every target platform, including bundled or
external libqpdf and Little CMS linkage, version constraints, and installation from release
archives without a source checkout. Keep unsupported features
honest and visible; the release need not falsely claim every PDF feature is transformable.

Acceptance:

- All four user scenarios work for their supported feature sets with verified preservation.
- Strict rejection and page-atomic partial output have end-to-end CLI tests and stable exit codes.
- Full repository checks and strict documentation build pass; lowest-dependency and platform wheel
  jobs pass; license/profile provenance is recorded.
- Worker memory isolation is qualified on every supported platform; any remaining soft-limit
  behavior is documented before enabling the V2 CLI.
- Release viewer matrix is executed and results are attached to qualification artifacts.
- Available local corpus passes full structural checks and selected/full render lanes as specified.
- Local render qualification passes on the full external corpus tier, with Poppler, PDF.js, and PDFKit added
  through the same engine adapter; only counts and engine identities are recorded here.
- V1 is never invoked as a hidden fallback. Migration and known limitations are documented.

Suggested handoff: `feat(cli): expose and qualify the V2 PDF color engine`.

## 13. Resume instructions

For a new implementation session, use:

> Read AGENTS.md and agents/plans/pdf-v2-plan.md. Implement the first incomplete V2 stage. Preserve the
> accepted decisions and exact preservation contract. Do not use V1 as an architectural foundation
> or silently fall back to it. Run the stage's checks, update its status and evidence in the plan,
> and stop at the stage boundary. Do not create commits.

When reporting progress, distinguish implemented capability, tested capability, and planned
capability. Completion requires both the intended color changes and preservation of every protected
invariant. A successfully opened output PDF alone is not an acceptance criterion.
