from enum import StrEnum


class ImageMode(StrEnum):
    """How embedded raster images are inverted."""

    skip = "skip"
    decode = "decode"
    pixels = "pixels"
