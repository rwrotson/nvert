class ReaderSummary:
    pdf_version: str
    page_count: int
    approximate_object_count: int
    encrypted: bool
    qpdf_version: str
    lcms_version: int

def inspect_file(path: str) -> ReaderSummary: ...
