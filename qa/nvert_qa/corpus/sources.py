import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from nvert_qa.corpus.store import CorpusError

_COMMIT = re.compile(r"[0-9a-f]{40}\Z")


@dataclass(frozen=True, slots=True)
class Source:
    """Pin one upstream PDF tree and its local-use policy."""

    id: str
    kind: str
    url: str
    revision: str
    path: str
    license: str
    policy: str

    def __post_init__(self) -> None:
        url = urlparse(self.url)
        if (
            not self.id.isidentifier()
            or self.kind != "git"
            or url.scheme != "https"
            or not url.hostname
            or not _COMMIT.fullmatch(self.revision)
            or self.path.startswith("/")
            or ".." in Path(self.path).parts
            or self.policy != "local-only"
        ):
            raise ValueError("invalid pinned corpus source")


def load_sources(path: Path) -> tuple[Source, ...]:
    """Read the committed, immutable source definitions."""
    try:
        payload = tomllib.loads(path.read_text())
        sources = tuple(Source(**entry) for entry in payload["source"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise CorpusError("SOURCES_INVALID", "cannot read corpus sources") from error
    if len({item.id for item in sources}) != len(sources):
        raise CorpusError("SOURCES_INVALID", "duplicate corpus source ID")
    return sources
