"""Finished runs in a relational database, out of Redis and for good.

Tables:
- `runs`: one row per stored run, with its verdict, good or bad;
- `items`: one row per *version* of an item. Collecting the same item again adds a row only if
  its content changed, so nothing is overwritten and nothing is repeated;
- `run_items`: which versions each run saw. It rebuilds any run exactly as it was collected.

The items of a run are only stored when its verdict is good (and never with `keep_items=False`,
for a database that will be public: a gazette names people). An incomplete run leaves its
verdict here and no items: a query over `items` never mixes in half a day.

Everything about a run goes in one transaction. When two processes store the same thing at the
same time, the unique keys (or a deadlock) refuse one of them, which starts over and finds what
the other one wrote.
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    Engine,
    ForeignKey,
    Integer,
    MetaData,
    String,
    UniqueConstraint,
    insert,
    select,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from .state import GOOD_STATUSES

BATCH = 500
ATTEMPTS = 6


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(referred_table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
        }
    )


def _key(length: int) -> String:
    """Text compared byte by byte. MySQL's default collation takes "a", "A" and "á" as equal."""
    return String(length).with_variant(mysql.VARCHAR(length, collation="utf8mb4_bin"), "mysql")


_BigId = BigInteger().with_variant(Integer, "sqlite")  # SQLite only numbers INTEGER keys by itself


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(_key(40), primary_key=True)
    source: Mapped[str] = mapped_column(_key(32), index=True)
    params: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(_key(20))
    item_count: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime)  # UTC
    stored_at: Mapped[datetime] = mapped_column(DateTime)  # UTC
    verdict: Mapped[dict[str, Any]] = mapped_column(JSON)


class Item(Base):
    __tablename__ = "items"
    __table_args__ = (UniqueConstraint("source", "external_id", "content_hash"),)

    id: Mapped[int] = mapped_column(_BigId, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(_key(32))
    external_id: Mapped[str] = mapped_column(_key(64))
    content_hash: Mapped[str] = mapped_column(_key(64))
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class RunItem(Base):
    __tablename__ = "run_items"

    run_id: Mapped[str] = mapped_column(ForeignKey(Run.id), primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey(Item.id), primary_key=True, index=True)


@dataclass
class Stored:
    run: str
    status: str
    items: int = 0
    new_versions: int = 0
    already: bool = False  # it was in the database with a good verdict: nothing was done


@dataclass
class Record:
    """A stored run of a source collected by day."""

    day: str
    run: str
    status: str
    items: int  # how many it read, stored or not
    minutes: float  # from its creation to the database
    reason: str
    reader: str | None = None  # sources.reader_version; None before 22/12/2026

    @property
    def good(self) -> bool:
        return self.status in GOOD_STATUSES


def migrate(engine: Engine) -> None:
    """Creates or updates the tables."""
    config = AlembicConfig()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations").replace("%", "%%"))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def content_hash(item: dict[str, Any]) -> str:
    text = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def store_run(engine: Engine, verdict: dict[str, Any], items: list[dict[str, Any]], keep_items: bool = True) -> Stored:
    """Stores a finished run. Doing it again changes nothing, unless the verdict was bad before."""
    for attempt in range(ATTEMPTS):
        try:
            return _store_run(engine, verdict, items, keep_items)
        except (IntegrityError, OperationalError):
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(0.05 * 2**attempt * (1 + random.random()))
    raise AssertionError("unreachable")


def _store_run(engine: Engine, verdict: dict[str, Any], items: list[dict[str, Any]], keep_items: bool) -> Stored:
    run_id, status, source = verdict["run"], verdict["status"], verdict["source"]
    if status in ("running", "not_found"):
        raise ValueError(f"run {run_id} is {status}: only a finished run can be stored")
    good = status in GOOD_STATUSES
    if good and len({i["id"] for i in items}) != verdict["detailed"]:
        raise ValueError(f"run {run_id}: {len(items)} items to store, the verdict says {verdict['detailed']}")
    kept = items if good and keep_items else []

    with Session(engine) as session, session.begin():
        run = session.get(Run, run_id)
        if run is not None and run.status in GOOD_STATUSES:
            return Stored(run_id, run.status, run.item_count, already=True)
        if run is None:
            created = datetime.fromisoformat(verdict["created_at"]).astimezone(UTC).replace(tzinfo=None)
            run = Run(id=run_id, source=source, params=verdict["params"], created_at=created)
            session.add(run)
        run.status, run.item_count, run.verdict, run.stored_at = status, len(kept), verdict, _utc_now()
        session.flush()

        new_versions = 0
        for batch in batched(kept, BATCH):
            wanted = {(i["id"], content_hash(i)): i for i in batch}
            ids = _version_ids(session, source, wanted)
            missing = [
                {"source": source, "external_id": key[0], "content_hash": key[1], "data": item}
                for key, item in wanted.items()
                if key not in ids
            ]
            if missing:
                session.execute(insert(Item), missing)
                ids = _version_ids(session, source, wanted)
                new_versions += len(missing)
            session.execute(insert(RunItem), [{"run_id": run_id, "item_id": ids[key]} for key in wanted])
    return Stored(run_id, status, len(kept), new_versions)


def _version_ids(session: Session, source: str, wanted: dict[tuple[str, str], Any]) -> dict[tuple[str, str], int]:
    rows = session.execute(
        select(Item.external_id, Item.content_hash, Item.id).where(
            Item.source == source, Item.external_id.in_({external_id for external_id, _ in wanted})
        )
    )
    return {(external_id, digest): item_id for external_id, digest, item_id in rows}


def run_items(engine: Engine, run_id: str) -> list[dict[str, Any]]:
    """The items of a stored run, exactly as it collected them."""
    with Session(engine) as session:
        query = select(Item.data).join(RunItem).where(RunItem.run_id == run_id)
        return sorted(session.scalars(query), key=lambda i: (len(i["id"]), i["id"]))


def good_runs(engine: Engine, source: str) -> list[dict[str, Any]]:
    """The parameters of every run of the source stored with a good verdict."""
    with Session(engine) as session:
        return list(session.scalars(select(Run.params).where(Run.source == source, Run.status.in_(GOOD_STATUSES))))


def history(engine: Engine, source: str, **params: str) -> list[Record]:
    """Every stored run of a source collected by day, with these other parameters, oldest first."""
    with Session(engine) as session:
        runs = session.scalars(select(Run).where(Run.source == source).order_by(Run.created_at, Run.id)).all()
        return [
            Record(
                day=r.params["day"],
                run=r.id,
                status=r.status,
                items=r.verdict["detailed"],
                minutes=(r.stored_at - r.created_at).total_seconds() / 60,
                reason=r.verdict.get("reason", ""),
                reader=r.verdict.get("reader"),
            )
            for r in runs
            if {k: v for k, v in r.params.items() if k != "day"} == params
        ]


def days_back(until: date, since: date) -> Iterator[date]:
    """Every day of the range, the most recent first."""
    for n in range((until - since).days + 1):
        yield until - timedelta(days=n)


@dataclass
class Changes:
    """What differs between the last two runs of a source that both ended `ok`."""

    before: str | None
    after: str | None
    opened: list[dict[str, Any]]  # in the last run only
    gone: list[dict[str, Any]]  # in the one before only
    changed: list[tuple[dict[str, Any], list[str]]]  # in both, different: the item now and the fields that changed


def changes(engine: Engine, source: str) -> Changes:
    """Only between runs proven complete: a solicitation missing from a run that may have missed
    some proves nothing, so a run that is not `ok` is never one of the two."""
    with Session(engine) as session:
        query = select(Run.id).where(Run.source == source, Run.status == "ok").order_by(Run.created_at.desc(), Run.id)
        runs = list(session.scalars(query.limit(2)))
    if len(runs) < 2:
        return Changes(None, runs[0] if runs else None, [], [], [])
    after, before = ({i["id"]: i for i in run_items(engine, r)} for r in runs)
    return Changes(
        before=runs[1],
        after=runs[0],
        opened=[after[k] for k in sorted(after.keys() - before.keys())],
        gone=[before[k] for k in sorted(before.keys() - after.keys())],
        changed=[
            (after[k], sorted(f for f in after[k].keys() | before[k].keys() if after[k].get(f) != before[k].get(f)))
            for k in sorted(after.keys() & before.keys())
            if after[k] != before[k]
        ],
    )
