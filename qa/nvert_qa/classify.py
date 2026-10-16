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


def _fonts(resources: pikepdf.Dictionary, reasons: set[str]) -> bool:
    font_substitution = False
    for font in resources.get("/Font", {}).values():
        if _name(font.get("/Subtype", "")) == "/Type3":
            reasons.add("type3")
        descriptor = font.get("/FontDescriptor")
        if descriptor is None and "/DescendantFonts" in font:
            descendants = font["/DescendantFonts"]
            if descendants:
                descriptor = descendants[0].get("/FontDescriptor")
        if descriptor is not None and not any(
            key in descriptor for key in ("/FontFile", "/FontFile2", "/FontFile3")
        ):
            font_substitution = True
    return font_substitution


def _resources(resources: pikepdf.Object, reasons: set[str], seen: set[tuple[int, int]]) -> bool:
    if not isinstance(resources, pikepdf.Dictionary):
        reasons.add("invalid_resources")
        return False
    _colors(resources, reasons)
    _graphics_states(resources, reasons)
    font_substitution = _fonts(resources, reasons)
    for xobject in resources.get("/XObject", {}).values():
        if _name(xobject.get("/Subtype", "")) != "/Form":
            continue
        ref = xobject.objgen
        if ref in seen:
            continue
        seen.add(ref)
        child = xobject.get("/Resources", resources)
        font_substitution |= _resources(child, reasons, seen)
    return font_substitution


def classify_page(pdf_bytes: bytes, page: int) -> PageClass:
    """Classify a page using pikepdf without consulting the V2 planner."""
    reasons: set[str] = set()
    with pikepdf.open(BytesIO(pdf_bytes)) as pdf:
        current = pdf.pages[page]
        if "/OCProperties" in pdf.Root:
            reasons.add("optional_content")
        if "/Annots" in current.obj:
            reasons.add("annotations")
        resources = current.obj.get("/Resources", pikepdf.Dictionary())
        try:
            font_substitution = _resources(resources, reasons, set())
        except ValueError, TypeError, AttributeError, IndexError:
            # A resource object of an unexpected type makes the page ineligible for T2.
            reasons.add("invalid_resources")
            font_substitution = False
    return PageClass(not reasons, tuple(sorted(reasons)), font_substitution)
