"""What travels on the queue: a task is one URL to fetch, for one run, of one source."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class Task(BaseModel):
    run: str
    source: str = "notices"
    kind: str
    url: str
    data: dict[str, Any] = Field(default_factory=dict)
    attempts: int = 0
    deferrals: int = 0  # rescheduled because of a 429: does not count as an attempt
    last_error: str | None = None
    parent: str | None = None  # traceparent of the task that published this one (tracing.py)

    def key(self) -> str:
        """The task's identity within the run, used so the same thing is never published twice.

        By default it is the URL. A source can give another one in `data["key"]` when different
        URLs lead to the same content (for example, a gazette edition downloaded through any of
        its articles).
        """
        return f"{self.source}:{self.kind}:{self.data.get('key', self.url)}"
