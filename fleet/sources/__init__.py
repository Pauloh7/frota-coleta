"""Sources the fleet can read, by the name that goes in `Task.source`."""

import hashlib
import sys
from functools import cache
from pathlib import Path

from .base import Source
from .crossref import CrossrefSource
from .ncevp import NcevpSource
from .notices import NoticesSource
from .sigpub import SigpubSource

SOURCES: dict[str, Source] = {s.name: s for s in (NoticesSource(), SigpubSource(), NcevpSource(), CrossrefSource())}


@cache
def reader_version(source: str) -> str:
    """Changes when the code that reads the source does. Of the code itself, so nobody has to remember it."""
    code = Path(str(sys.modules[type(SOURCES[source]).__module__].__file__)).read_bytes()
    return hashlib.sha256(code.replace(b"\r\n", b"\n")).hexdigest()[:12]
