"""Daily totals and retention for fpl_calls: the hourly sync rolls calls up into
fpl_calls_daily, kept forever, and deletes raw calls after MAX_AGE."""

from datetime import date, datetime, time, timedelta, timezone
from sqlalchemy import Date, Integer, cast, delete, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from src.db.models import FplCall, FplCallDaily

MAX_AGE = timedelta(days=30)

KEYS = ("day", "source", "endpoint", "caller", "client", "outcome")
TOTALS = ("calls", "p50_ms", "p95_ms", "max_ms", "total_bytes")


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), tzinfo=timezone.utc)


def rollup(session: Session, today: date) -> int:
    """Total yesterday's and today's calls (UTC) into fpl_calls_daily.

    Yesterday is redone so calls recorded after the last run, e.g. by the gameweek
    pass, are counted. Rows whose totals haven't changed aren't rewritten. Returns
    how many were.
    """
    day = cast(func.timezone("UTC", FplCall.called_at), Date)
    client = func.coalesce(FplCall.client, "").label("client_or_empty")
    percentile = func.percentile_cont
    totals = (
        select(
            day,
            FplCall.source,
            FplCall.endpoint,
            FplCall.caller,
            client,
            FplCall.outcome,
            func.count(),
            cast(percentile(0.5).within_group(FplCall.duration_ms), Integer),
            cast(percentile(0.95).within_group(FplCall.duration_ms), Integer),
            func.max(FplCall.duration_ms),
            func.coalesce(func.sum(FplCall.response_bytes), 0),
        )
        .where(
            FplCall.called_at >= _midnight(today - timedelta(days=1)),
            FplCall.called_at < _midnight(today + timedelta(days=1)),
        )
        .group_by(day, FplCall.source, FplCall.endpoint, FplCall.caller, client)
        .group_by(FplCall.outcome)
    )
    statement = insert(FplCallDaily).from_select(KEYS + TOTALS, totals)
    stored = tuple_(*(FplCallDaily.__table__.c[name] for name in TOTALS))
    incoming = tuple_(*(statement.excluded[name] for name in TOTALS))
    statement = statement.on_conflict_do_update(
        index_elements=KEYS,
        set_={name: statement.excluded[name] for name in TOTALS},
        where=stored.is_distinct_from(incoming),
    )
    return len(session.execute(statement.returning(FplCallDaily.day)).all())


def purge(session: Session, now: datetime) -> int:
    """Delete calls older than MAX_AGE. Returns how many."""
    result = session.execute(delete(FplCall).where(FplCall.called_at < now - MAX_AGE))
    return result.rowcount
