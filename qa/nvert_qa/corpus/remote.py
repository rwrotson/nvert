import hashlib
import io
import random
import re
import time
import zipfile
import zlib
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterator
from http.client import HTTPMessage, HTTPResponse
from typing import IO, BinaryIO, override
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from nvert_qa.corpus.sources import Source
from nvert_qa.corpus.store import MAX_PDF_BYTES, CorpusError

_USER_AGENT = "nvert-local-qa/1"
_BLOCK_BYTES = 256 * 1024
_CACHED_BLOCKS = 8
_RETRIES = 3
_HEADER_WINDOW = 1024
_CONTENT_RANGE = re.compile(r"bytes \d+-\d+/(\d+)\Z")
_OLD_ARXIV_LAST = "1412"
_OLD_ARXIV_MAX = 3000
_NEW_ARXIV_MAX = 8000

type Opener = Callable[[Request], HTTPResponse]


class _HttpsRedirects(HTTPRedirectHandler):
    @override
    def redirect_request(
        self,
        request: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request:
        if urlparse(newurl).scheme != "https":
            raise CorpusError("SOURCE_INVALID", "download redirected outside HTTPS")
        redirected = super().redirect_request(request, fp, code, msg, headers, newurl)
        if redirected is None:
            raise CorpusError("UNAVAILABLE", "download redirect was refused")
        return redirected


def _urlopen(request: Request) -> HTTPResponse:
    response: HTTPResponse = build_opener(_HttpsRedirects()).open(request, timeout=60)
    return response


def _request(url: str, headers: dict[str, str] | None = None) -> Request:
    if urlparse(url).scheme != "https":
        raise CorpusError("SOURCE_INVALID", "download requires HTTPS")
    return Request(  # noqa: S310 - HTTPS validated above and on redirects
        url, headers={"User-Agent": _USER_AGENT, **(headers or {})}
    )


def download(url: str, limit: int = MAX_PDF_BYTES) -> bytes:
    """Download one HTTPS resource with a byte limit."""
    try:
        with _urlopen(_request(url)) as response:
            data: bytes = response.read(limit + 1)
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise CorpusError("UNAVAILABLE", "resource cannot be fetched") from error
    if len(data) > limit:
        raise CorpusError("EXPECTED_REJECT", "resource exceeds qualified input size")
    return data


def is_pdf(data: bytes) -> bool:
    """Accept data whose `%PDF-` header appears within the first kilobyte."""
    return b"%PDF-" in data[:_HEADER_WINDOW]


class RangeFile(io.RawIOBase):
    """Read a remote HTTPS object through cached, ETag-checked range requests."""

    def __init__(self, url: str) -> None:
        super().__init__()
        self.url = url
        self._position = 0
        self._blocks: OrderedDict[int, bytes] = OrderedDict()
        self.etag = ""
        first, headers = self._fetch(0, 0)
        match = _CONTENT_RANGE.fullmatch(headers.get("Content-Range", ""))
        if match is None or len(first) != 1:
            raise CorpusError("SOURCE_IO", "archive host does not support range reads")
        self.size = int(match.group(1))
        self.etag = headers.get("ETag", "")
        if not self.etag:
            raise CorpusError("SOURCE_IO", "archive has no ETag")

    def _fetch_once(self, headers: dict[str, str], length: int) -> tuple[bytes, HTTPMessage]:
        with _urlopen(_request(self.url, headers)) as response:
            if response.status != 206:  # noqa: PLR2004 - HTTP Partial Content
                raise CorpusError("SOURCE_IO", "archive host ignored range")
            return response.read(length + 1), response.headers

    def _fetch(self, start: int, end: int) -> tuple[bytes, HTTPMessage]:
        headers = {"Range": f"bytes={start}-{end}"}
        if self.etag:
            headers["If-Match"] = self.etag
        failure: Exception | None = None
        for attempt in range(_RETRIES):
            try:
                return self._fetch_once(headers, end - start + 1)
            except HTTPError as error:
                error.close()
                if error.code == 412:  # noqa: PLR2004 - HTTP Precondition Failed
                    raise CorpusError("SOURCE_MOVED", "archive changed during read") from error
                failure = error
            except (URLError, TimeoutError, OSError) as error:
                failure = error
            if attempt < _RETRIES - 1:
                time.sleep(2**attempt)
        raise CorpusError("UNAVAILABLE", "archive range cannot be fetched") from failure

    def _block(self, index: int) -> bytes:
        if index in self._blocks:
            self._blocks.move_to_end(index)
            return self._blocks[index]
        start = index * _BLOCK_BYTES
        end = min(start + _BLOCK_BYTES, self.size) - 1
        data, _ = self._fetch(start, end)
        if len(data) != end - start + 1:
            raise CorpusError("SOURCE_IO", "archive range has the wrong length")
        self._blocks[index] = data
        if len(self._blocks) > _CACHED_BLOCKS:
            self._blocks.popitem(last=False)
        return data

    @override
    def readable(self) -> bool:
        """Report that the object can be read."""
        return True

    @override
    def seekable(self) -> bool:
        """Report that the object supports random access."""
        return True

    @override
    def tell(self) -> int:
        """Return the current offset."""
        return self._position

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        """Move the read offset."""
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._position, io.SEEK_END: self.size}[whence]
        self._position = max(0, base + offset)
        return self._position

    @override
    def readinto(self, buffer: memoryview | bytearray) -> int:  # type: ignore[override]  # RawIOBase accepts any writable buffer
        """Fill the buffer from the current offset."""
        view = memoryview(buffer).cast("B")
        written = 0
        while written < len(view) and self._position < self.size:
            wanted = min(len(view) - written, self.size - self._position)
            if wanted >= _BLOCK_BYTES:
                # One request per large read: each request costs a full HTTPS round trip.
                data, _ = self._fetch(self._position, self._position + wanted - 1)
                if len(data) != wanted:
                    raise CorpusError("SOURCE_IO", "archive range has the wrong length")
                view[written : written + wanted] = data
                written += wanted
                self._position += wanted
                continue
            index, offset = divmod(self._position, _BLOCK_BYTES)
            chunk = self._block(index)[offset : offset + len(view) - written]
            view[written : written + len(chunk)] = chunk
            written += len(chunk)
            self._position += len(chunk)
        return written


def _member_rank(seed_key: str, name: str) -> str:
    return hashlib.sha256(f"{seed_key}:{name}".encode()).hexdigest()


def _read_member(bundle: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes | str:
    """Return member bytes, or a rejection code when the member is unusable."""
    try:
        with bundle.open(info) as stream:
            # One extra byte detects a member that inflates beyond its declared size.
            data = stream.read(info.file_size + 1)
    except zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, OSError:
        return "ZIP_INVALID"
    if len(data) != info.file_size:
        return "ZIP_INVALID"
    if not is_pdf(data):
        return "NOT_PDF"
    return data


def sample_archive(  # noqa: PLR0913 - every limit is explicit at the call site
    archive: io.RawIOBase | BinaryIO,
    *,
    seed_key: str,
    count: int,
    remaining: int,
    outcomes: Counter[str],
    source_id: str,
) -> Iterator[tuple[str, bytes]]:
    """Yield seeded PDF members from a zip without extracting paths to disk."""
    try:
        bundle = zipfile.ZipFile(archive)
    except (zipfile.BadZipFile, OSError) as error:
        raise CorpusError("ZIP_INVALID", "archive is not a readable zip") from error
    with bundle:
        members = [
            info
            for info in bundle.infolist()
            if not info.is_dir() and info.filename.lower().endswith(".pdf")
        ]
        members.sort(key=lambda info: (_member_rank(seed_key, info.filename), info.filename))
        taken = 0
        for info in members:
            if taken == count:
                break
            if info.file_size > MAX_PDF_BYTES:
                outcomes[f"{source_id}:EXPECTED_REJECT"] += 1
                continue
            if info.file_size > remaining:
                outcomes[f"{source_id}:BUDGET"] += 1
                continue
            data = _read_member(bundle, info)
            if isinstance(data, str):
                outcomes[f"{source_id}:{data}"] += 1
                continue
            taken += 1
            remaining -= len(data)
            yield info.filename, data


def sample_archive_numbers(source: Source, seed: int, count: int) -> tuple[int, ...]:
    """Choose archive numbers deterministically from the seed and source pin."""
    ranked = sorted(
        range(source.archives),
        key=lambda number: _member_rank(f"{seed}:{source.pin}", str(number)),
    )
    return tuple(ranked[:count])


def _months(first: str, last: str) -> list[str]:
    months = []
    year, month = int(first[:2]), int(first[2:])
    while f"{year:02d}{month:02d}" <= last:
        months.append(f"{year:02d}{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)  # noqa: PLR2004 - December
    return months


def arxiv_ids(source: Source, seed: int) -> Iterator[str]:
    """Yield distinct seeded arXiv identifiers within the source's month range."""
    # Deterministic sampling, not security: string seeds hash identically across Python versions.
    generator = random.Random(f"{seed}:{source.pin}")  # noqa: S311
    months = _months(source.first_month, source.last_month)
    seen: set[str] = set()
    while True:
        month = generator.choice(months)
        if month <= _OLD_ARXIV_LAST:
            identifier = f"{month}.{generator.randint(1, _OLD_ARXIV_MAX):04d}"
        else:
            identifier = f"{month}.{generator.randint(1, _NEW_ARXIV_MAX):05d}"
        if identifier not in seen:
            seen.add(identifier)
            yield identifier
