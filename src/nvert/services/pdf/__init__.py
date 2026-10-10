from nvert.services.pdf.processor import PdfProcessor
from nvert.services.registry import register

register("pdf", PdfProcessor)

__all__ = ["PdfProcessor"]
