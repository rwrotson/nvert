def invert_gray(g: float) -> float:
    """Invert a DeviceGray component."""
    return 1.0 - g


def invert_rgb(r: float, g: float, b: float) -> tuple[float, float, float]:
    """Invert DeviceRGB components."""
    return 1.0 - r, 1.0 - g, 1.0 - b


def cmyk_to_rgb(c: float, m: float, y: float, k: float) -> tuple[float, float, float]:
    """Convert CMYK to RGB with the naive device formula."""
    s = 1.0 - k
    return (1.0 - c) * s, (1.0 - m) * s, (1.0 - y) * s


def rgb_to_cmyk(r: float, g: float, b: float) -> tuple[float, float, float, float]:
    """Convert RGB to CMYK with maximal black generation."""
    k = 1.0 - max(r, g, b)
    if k >= 1.0:
        return 0.0, 0.0, 0.0, 1.0
    inv_k = 1.0 - k
    return (1.0 - r - k) / inv_k, (1.0 - g - k) / inv_k, (1.0 - b - k) / inv_k, k


def invert_cmyk(c: float, m: float, y: float, k: float) -> tuple[float, float, float, float]:
    """Invert CMYK through RGB; a per-component complement over-saturates blacks."""
    return rgb_to_cmyk(*invert_rgb(*cmyk_to_rgb(c, m, y, k)))
