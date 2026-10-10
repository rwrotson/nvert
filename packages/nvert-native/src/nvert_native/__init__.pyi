class ReaderSummary:
    pdf_version: str
    page_count: int
    approximate_object_count: int
    encrypted: bool
    qpdf_version: str
    lcms_version: int

class LexicalSpan:
    object_number: int
    generation: int
    offset: int
    length: int
    kind: str
    raw: bytes

def inspect_file(path: str) -> ReaderSummary: ...
def scan_stream(
    path: str,
    object_number: int,
    generation: int,
    max_decoded_bytes: int,
    max_tokens: int,
) -> list[LexicalSpan]: ...
def scan_page_contents(
    path: str,
    page_index: int,
    max_decoded_bytes: int,
    max_tokens: int,
    max_streams: int,
) -> list[LexicalSpan]: ...
