from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO

import pikepdf


@dataclass(frozen=True, slots=True)
class PageClass:
    """State whether the independent pixel-color oracle applies."""

    simple: bool
    reasons: tuple[str, ...]
    font_substitution: bool


def _name(value: object) -> str:
    return str(value)


def _colors(resources: pikepdf.Dictionary, reasons: set[str]) -> None:
    if "/Shading" in resources:
        reasons.add("shading")
    if "/Pattern" in resources:
        reasons.add("pattern")
    for space in resources.get("/ColorSpace", {}).values():
        name = _name(space[0] if isinstance(space, pikepdf.Array) else space)
        if name not in {"/DeviceGray", "/DeviceRGB", "/ICCBased"}:
            reasons.add("complex_color_space")
        elif name == "/ICCBased":
            reasons.add("icc_observe")


def _graphics_states(resources: pikepdf.Dictionary, reasons: set[str]) -> None:
    for state in resources.get("/ExtGState", {}).values():
        if _name(state.get("/BM", "/Normal")) != "/Normal":
            reasons.add("blend_mode")
        if any(key in state for key in ("/SMask", "/TR", "/TR2", "/OP", "/op")):
            reasons.add("complex_graphics_state")
        if float(state.get("/CA", 1)) < 1 or float(state.get("/ca", 1)) < 1:
            reasons.add("transparency")


def _type3_font(font: pikepdf.Object, reasons: set[str]) -> list[pikepdf.Object]:
    """Classify a Type 3 font's glyph descriptions and return its resources to walk."""
    reasons.add("type3")
    # Colored glyphs can draw images, which the inversion oracle only observes.
    for proc in font.get("/CharProcs", {}).values():
        _inline_images(proc, reasons)
    return [font["/Resources"]] if "/Resources" in font else []


def _fonts(
    resources: pikepdf.Dictionary, reasons: set[str], seen: set[tuple[int, int]]
) -> tuple[bool, list[pikepdf.Object]]:
    """Return whether a font needs substitution and the resources of Type 3 fonts."""
    font_substitution = False
    glyph_resources: list[pikepdf.Object] = []
    for font in resources.get("/Font", {}).values():
        if font.is_indirect:
            # A font shared by several resource dictionaries is classified once.
            if font.objgen in seen:
                continue
            seen.add(font.objgen)
        if _name(font.get("/Subtype", "")) == "/Type3":
            glyph_resources.extend(_type3_font(font, reasons))
        descriptor = font.get("/FontDescriptor")
        if descriptor is None and "/DescendantFonts" in font:
            descendants = font["/DescendantFonts"]
            if descendants:
                descriptor = descendants[0].get("/FontDescriptor")
        if descriptor is not None and not any(
            key in descriptor for key in ("/FontFile", "/FontFile2", "/FontFile3")
        ):
            font_substitution = True
    return font_substitution, glyph_resources


def _images(resources: pikepdf.Dictionary, reasons: set[str]) -> None:
    for xobject in resources.get("/XObject", {}).values():
        if _name(xobject.get("/Subtype", "")) == "/Image" and not xobject.get("/ImageMask", False):
            # Skipped images keep their samples, so the inversion oracle only observes them.
            reasons.add("image_observe")


def _inline_images(content: pikepdf.Page | pikepdf.Object, reasons: set[str]) -> None:
    try:
        if any(
            isinstance(instruction, pikepdf.ContentStreamInlineImage)
            and not instruction.iimage.image_mask
            for instruction in pikepdf.parse_content_stream(content)
        ):
            reasons.add("image_observe")
    except pikepdf.PdfError, ValueError, RuntimeError:
        reasons.add("invalid_content")
    except pikepdf.DependencyError:
        # A filter such as JBIG2 needs an external decoder that this host may not have.
        reasons.add("undecodable_content")


def _resources(resources: pikepdf.Object, reasons: set[str]) -> bool:
    # Forms can nest deeper than Python's recursion limit, so the walk keeps an explicit stack.
    font_substitution = False
    seen: set[tuple[int, int]] = set()
    pending = [resources]
    while pending:
        current = pending.pop()
        if not isinstance(current, pikepdf.Dictionary):
            reasons.add("invalid_resources")
            continue
        if current.is_indirect:
            if current.objgen in seen:
                continue
            seen.add(current.objgen)
        _colors(current, reasons)
        _graphics_states(current, reasons)
        substituted, glyph_resources = _fonts(current, reasons, seen)
        font_substitution |= substituted
        pending.extend(glyph_resources)
        _images(current, reasons)
        for xobject in current.get("/XObject", {}).values():
            if _name(xobject.get("/Subtype", "")) != "/Form" or xobject.objgen in seen:
                continue
            seen.add(xobject.objgen)
            _inline_images(xobject, reasons)
            # A form without its own resources inherits `current`, which is already scanned.
            if "/Resources" in xobject:
                pending.append(xobject["/Resources"])
    return font_substitution


def _classify(pdf: pikepdf.Pdf, page: int) -> PageClass:
    reasons: set[str] = set()
    current = pdf.pages[page]
    if "/OCProperties" in pdf.Root:
        reasons.add("optional_content")
    if "/Annots" in current.obj:
        reasons.add("annotations")
    resources = current.obj.get("/Resources", pikepdf.Dictionary())
    try:
        font_substitution = _resources(resources, reasons)
        _inline_images(current, reasons)
    except ValueError, TypeError, AttributeError, IndexError:
        # A resource object of an unexpected type makes the page ineligible for T2.
        reasons.add("invalid_resources")
        font_substitution = False
    return PageClass(not reasons, tuple(sorted(reasons)), font_substitution)


def classify_pages(pdf_bytes: bytes, pages: Sequence[int]) -> dict[int, PageClass]:
    """Classify pages of one document using pikepdf without consulting the planner."""
    with pikepdf.open(BytesIO(pdf_bytes)) as pdf:
        return {page: _classify(pdf, page) for page in pages}


def classify_page(pdf_bytes: bytes, page: int) -> PageClass:
    """Classify one page using pikepdf without consulting the planner."""
    return classify_pages(pdf_bytes, (page,))[page]
