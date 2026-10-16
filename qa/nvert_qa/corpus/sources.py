import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from nvert_qa.corpus.store import CORPUS_TIERS, CorpusError

_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
_MONTH = re.compile(r"\d{4}\Z")
_KINDS = frozenset({"git", "zip-sample", "arxiv"})
_TIERS = frozenset(CORPUS_TIERS)


@dataclass(frozen=True, slots=True)
class Source:
    """Pin one upstream PDF origin and its local-use policy."""

    id: str
    kind: str
    url: str
    revision: str = ""
    path: str = ""
    license: str = ""
    policy: str = ""
    archives: int = 0
    """Number of archives for `zip-sample`, numbered from zero."""
    digits: int = 0
    """Zero-padded width of an archive number."""
    group_size: int = 0
    """Archives per `{group}` directory, or zero when the URL has no group."""
    first_month: str = ""
    """First `YYMM` arXiv month to sample."""
    last_month: str = ""
    """Last `YYMM` arXiv month to sample."""
    delay_seconds: float = 0
    """Pause between arXiv requests."""
    samples: dict[str, int] = field(default_factory=dict)
    """Archives (`zip-sample`) or documents (`arxiv`) per tier."""
    members: dict[str, int] = field(default_factory=dict)
    """PDF members read from each sampled archive per tier."""

    def __post_init__(self) -> None:
        url = urlparse(self.url.replace("{", "").replace("}", ""))
        if (
            not self.id.isidentifier()
            or self.kind not in _KINDS
            or url.scheme != "https"
            or not url.hostname
            or not self.license
            or self.policy != "local-only"
            or not self._kind_valid()
        ):
            raise ValueError("invalid pinned corpus source")

    def _kind_valid(self) -> bool:
        if self.kind == "git":
            return (
                bool(_COMMIT.fullmatch(self.revision))
                and not self.path.startswith("/")
                and ".." not in Path(self.path).parts
            )
        if set(self.samples) != _TIERS or any(value <= 0 for value in self.samples.values()):
            return False
        if self.kind == "zip-sample":
            return (
                self.archives > 0
                and self.digits > 0
                and "{number}" in self.url
                and (self.group_size > 0) == ("{group}" in self.url)
                and set(self.members) == _TIERS
                and all(value > 0 for value in self.members.values())
            )
        return (
            "{id}" in self.url
            and bool(_MONTH.fullmatch(self.first_month))
            and bool(_MONTH.fullmatch(self.last_month))
            and self.first_month <= self.last_month
            and self.delay_seconds >= 3  # noqa: PLR2004 - arXiv API terms require three seconds
        )

    @property
    def pin(self) -> str:
        """Return the value that fixes seeded ranking for this source."""
        return self.revision if self.kind == "git" else self.url

    def archive_url(self, number: int) -> str:
        """Return the HTTPS URL of one numbered archive."""
        if not 0 <= number < self.archives:
            raise ValueError("archive number out of range")
        group = ""
        if self.group_size:
            start = number // self.group_size * self.group_size
            group = f"{start:0{self.digits}d}-{start + self.group_size - 1:0{self.digits}d}"
        return self.url.format(number=f"{number:0{self.digits}d}", group=group)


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
