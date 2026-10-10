import logging

import pikepdf

from nvert.services.modes import ImageMode

logger = logging.getLogger(__name__)

# Component counts of color spaces given by name.
_SIMPLE_CS: dict[str, int] = {
    "/DeviceGray": 1,
    "/DeviceRGB": 3,
    "/DeviceCMYK": 4,
    "/CalGray": 1,
    "/CalRGB": 3,
    "/Lab": 3,
}

# Color spaces whose /Decode semantics are not a plain per-component range.
_SKIP_CS: frozenset[str] = frozenset({"/Indexed", "/Separation", "/DeviceN", "/Pattern"})

_SUPPORTED_BPC: frozenset[int] = frozenset({1, 8, 16})


def _n_components(cs: pikepdf.Object | None) -> int | None:
    if cs is None:
        return None

    name = str(cs)
    if name in _SIMPLE_CS:
        return _SIMPLE_CS[name]

    if isinstance(cs, pikepdf.Array) and len(cs) >= 1:
        base = str(cs[0])
        if base in _SKIP_CS:
            return None
        if base == "/ICCBased":
            n = cs[1].get("/N")
            return int(n) if n is not None else None

    return None


def patch_image(image: pikepdf.Object, mode: ImageMode) -> None:
    """Invert the colors of an image XObject in place according to *mode*."""
    if mode == ImageMode.skip:
        return

    # Image masks are 1-bit stencils painted with the current fill color, not color images.
    if bool(image.get("/ImageMask", False)):
        return

    if mode == ImageMode.decode:
        _invert_via_decode(image)
    else:
        _invert_via_pixels(image)


def _invert_via_decode(image: pikepdf.Object) -> None:
    cs = image.get("/ColorSpace")
    n = _n_components(cs)
    if n is None:
        logger.warning(
            "Image color space %r not supported for Decode inversion; skipping",
            str(cs) if cs is not None else "(none)",
        )
        return

    existing = image.get("/Decode")
    if existing is None:
        # The default range is [0 1] per component.
        entries = [1.0, 0.0] * n
    else:
        if len(existing) % 2 != 0:
            logger.warning(
                "Malformed /Decode array has odd length %d; skipping decode inversion",
                len(existing),
            )
            return
        entries = []
        for i in range(0, len(existing), 2):
            entries += [float(existing[i + 1]), float(existing[i])]

    image["/Decode"] = pikepdf.Array([pikepdf.Real(v) for v in entries])


def _invert_via_pixels(image: pikepdf.Object) -> None:
    bpc_obj = image.get("/BitsPerComponent")
    if bpc_obj is None:
        logger.warning("Image missing /BitsPerComponent; skipping pixel inversion")
        return

    bpc = int(bpc_obj)
    if bpc not in _SUPPORTED_BPC:
        logger.warning("BitsPerComponent=%d not supported for pixel inversion; skipping", bpc)
        return

    try:
        data = image.read_bytes()
    except pikepdf.PdfError:
        # Lossy filters such as DCTDecode (JPEG) cannot be decoded by qpdf.
        logger.warning("Image stream cannot be decoded; falling back to Decode inversion")
        _invert_via_decode(image)
        return

    # Complementing every bit inverts packed 1-bit pixels, 8-bit samples (255 - v),
    # and big-endian 16-bit samples (65535 - v) alike.
    image.write(bytes(b ^ 0xFF for b in data))
