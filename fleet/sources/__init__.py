"""Sources the fleet can read, by the name that goes in `Task.source`."""

from .base import Source
from .crossref import CrossrefSource
from .ncevp import NcevpSource
from .notices import NoticesSource
from .sigpub import SigpubSource

SOURCES: dict[str, Source] = {s.name: s for s in (NoticesSource(), SigpubSource(), NcevpSource(), CrossrefSource())}
