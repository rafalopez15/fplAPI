"""Sync FPL's bootstrap-static and fixtures into Postgres. GitHub Actions runs it
hourly.

    python -m src.jobs.sync_bootstrap

Upserts teams, element_types, elements, events and fixtures in one transaction, so
a failed run leaves the previous data in place. Unchanged rows aren't rewritten, and
rows are never deleted: players FPL drops stay for their history. Every run is
recorded in sync_runs.

Then stores each newly finished gameweek's points per player (element_event_points),
one gameweek per transaction, so a failure there doesn't undo the bootstrap data.
Then it fetches the names of teams on accounts that teams_tracked doesn't have, and
deletes snapshots of live FPL routes nobody has loaded for a month. Last, it totals
FPL calls per day and deletes calls older than 30 days.
"""

import logging
import sys
from datetime import datetime, timezone
from typing import Callable, Optional
import requests
from sqlalchemy import Engine, bindparam, column, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from src.db.models import (
    Base,
    Element,
    ElementEventPoints,
    ElementType,
    Event,
    Fixture,
    SyncRun,
    Team,
    TrackedTeam,
    UserTeam,
)
from src.services import fpl_calls, snapshots
from src.services.user_teams import remember_team
from src.util import database
from src.util.fpl_client import (
    FplNotFoundError,
    FplUnavailableError,
    fetch_bootstrap_static,
    fetch_event_live,
    fetch_fixtures,
    fetch_manager,
)
from src.util.fpl_metrics import calls_from

logger = logging.getLogger(__name__)

# FPL's collection name and its table, in foreign-key order. "fixtures" comes
# from FPL's /fixtures/ endpoint; the rest from bootstrap-static.
COLLECTIONS = (
    ("teams", Team),
    ("element_types", ElementType),
    ("elements", Element),
    ("events", Event),
    ("fixtures", Fixture),
)

# Failures this job records and survives. Anything else is a bug and should crash.
SYNC_ERRORS = (
    requests.exceptions.RequestException,
    FplNotFoundError,
    FplUnavailableError,
    SQLAlchemyError,
    KeyError,
    TypeError,
    AttributeError,
)

MAX_ERROR_LENGTH = 2000
NAME_BATCH = 100  # team names fetched per run, at most


def to_row(model: type[Base], item: dict) -> dict:
    """Map one FPL record onto a table row.

    Every column gets a value and FPL's extra fields are dropped. A column FPL
    doesn't send becomes None, so a missing required field fails the sync instead
    of leaving a stale value behind.
    """
    row = {
        column.name: item.get(column.name)
        for column in model.__table__.columns
        if column.name != "updated_at"
    }
    if model is Event:
        row["top_element_points"] = (item.get("top_element_info") or {}).get("points")
    return row


def upsert(session: Session, model: type[Base], rows: list[dict]) -> int:
    """Insert new rows and update changed ones. Returns how many were written.

    Rows identical to what's stored are skipped by Postgres itself, so they get no
    new row version and keep their updated_at: updated_at means "last changed".

    The rows go as one JSON parameter, so the SQL is short and never varies:
    pg_stat_statements keeps every distinct text, and Supabase rereads it each minute.
    """
    if not rows:
        return 0
    table = model.__table__
    names = list(rows[0])
    source = (
        func.jsonb_to_recordset(bindparam("rows", rows, JSONB))
        .table_valued(*(column(name, table.c[name].type) for name in names))
        .render_derived(with_types=True)
    )
    statement = insert(model).from_select(names, select(source))
    keys = [key.name for key in table.primary_key]
    columns = [name for name in names if name not in keys]
    changes = {name: statement.excluded[name] for name in columns}
    changes["updated_at"] = func.now()
    stored = tuple_(*(table.c[name] for name in columns))
    incoming = tuple_(*(statement.excluded[name] for name in columns))
    statement = statement.on_conflict_do_update(
        index_elements=keys, set_=changes, where=stored.is_distinct_from(incoming)
    )
    # RETURNING lists only the rows Postgres inserted or updated, not skipped ones.
    # (rowcount isn't reliable for multi-row inserts.)
    returned = session.execute(statement.returning(*table.primary_key))
    return len(returned.all())


def describe(error: Exception) -> str:
    """A short error message for sync_runs and the log.

    Database errors keep only the driver's message: the full SQLAlchemy message
    includes every parameter, which is hundreds of rows here.
    """
    return str(getattr(error, "orig", None) or error)[:MAX_ERROR_LENGTH]


def start_run(engine: Engine, kind: str, event_id: Optional[int] = None) -> int:
    """Record a sync run as running and return its id."""
    with Session(engine) as session, session.begin():
        run = SyncRun(kind=kind, event_id=event_id, status="running")
        session.add(run)
        session.flush()
        return run.id


def finish_run(engine: Engine, run_id: int, status: str, error: Optional[str]) -> None:
    with Session(engine) as session, session.begin():
        session.execute(
            update(SyncRun)
            .where(SyncRun.id == run_id)
            .values(status=status, error=error, finished_at=func.now())
        )


def sync_bootstrap(
    engine: Optional[Engine] = None,
    fetch: Callable[[], dict] = fetch_bootstrap_static,
    fetch_fixtures_list: Callable[[], list] = fetch_fixtures,
) -> bool:
    """Run one sync and return whether it succeeded.

    Raises SQLAlchemyError only if the run can't be recorded at all, e.g. when the
    database is unreachable.
    """
    engine = engine or database.engine
    run_id = start_run(engine, "bootstrap")

    try:
        # Both fetches happen before any write, so a failed fetch writes nothing.
        data = {**fetch(), "fixtures": fetch_fixtures_list()}
        with Session(engine) as session, session.begin():
            for collection, model in COLLECTIONS:
                rows = [to_row(model, item) for item in data[collection]]
                written = upsert(session, model, rows)
                logger.info(
                    "Upserted %s %s (%s new or changed)", len(rows), collection, written
                )
        status, error = "succeeded", None
    except SYNC_ERRORS as exc:
        status, error = "failed", describe(exc)
        logger.error("Bootstrap sync failed: %s", error)

    finish_run(engine, run_id, status, error)
    return status == "succeeded"


def gameweeks_to_store(engine: Engine) -> list[int]:
    """Finished gameweeks (bonus confirmed) whose points aren't stored yet, in order."""
    stored = select(ElementEventPoints.event).distinct()
    with Session(engine) as session:
        return list(
            session.scalars(
                select(Event.id)
                .where(Event.data_checked, Event.id.not_in(stored))
                .order_by(Event.id)
            )
        )


def sync_event_points(
    engine: Optional[Engine] = None,
    fetch_live: Callable[[int], dict] = fetch_event_live,
) -> bool:
    """Store every player's points for each newly finished gameweek.

    A gameweek's points are final once FPL confirms its bonus (data_checked), so each
    is fetched once. Every gameweek is its own run and transaction; the first
    failure stops the job, and the next run retries from that gameweek. Returns
    whether every gameweek succeeded.
    """
    engine = engine or database.engine
    for event in gameweeks_to_store(engine):
        run_id = start_run(engine, "event_points", event)
        try:
            rows = [
                {
                    "element": item["id"],
                    "event": event,
                    "total_points": item["stats"].get("total_points"),
                    "minutes": item["stats"].get("minutes"),
                }
                for item in fetch_live(event)["elements"]
            ]
            with Session(engine) as session, session.begin():
                written = upsert(session, ElementEventPoints, rows)
            logger.info(
                "Stored gameweek %s points: %s players (%s new or changed)",
                event,
                len(rows),
                written,
            )
            finish_run(engine, run_id, "succeeded", None)
        except SYNC_ERRORS as exc:
            error = describe(exc)
            logger.error("Gameweek %s points sync failed: %s", event, error)
            finish_run(engine, run_id, "failed", error)
            return False
    return True


def sync_team_names(
    engine: Optional[Engine] = None,
    fetch: Callable[[int], dict] = fetch_manager,
) -> bool:
    """Fetch the names of teams on accounts that teams_tracked doesn't have yet.

    A team added through the API gets its name then (FPL-101); this fills in the
    rest, such as teams added before that, NAME_BATCH per run. A team FPL doesn't
    have is stored with a null name, so it isn't asked for again. The first other
    failure stops it until the next run. Returns whether it finished without one.
    """
    engine = engine or database.engine
    with Session(engine) as session:
        missing = list(
            session.scalars(
                select(UserTeam.manager_id)
                .distinct()
                .where(UserTeam.manager_id.not_in(select(TrackedTeam.manager_id)))
                .order_by(UserTeam.manager_id)
                .limit(NAME_BATCH)
            )
        )
    for manager_id in missing:
        try:
            name = fetch(manager_id).get("name")
        except FplNotFoundError:
            name = None
        except SYNC_ERRORS as exc:
            logger.error(
                "Team name sync stopped at team %s: %s", manager_id, describe(exc)
            )
            return False
        with Session(engine) as session, session.begin():
            remember_team(session, manager_id, name)
    if missing:
        logger.info("Stored the names of %s team(s)", len(missing))
    return True


def purge_snapshots(engine: Optional[Engine] = None) -> bool:
    """Delete the live routes' snapshots older than snapshots.MAX_AGE, so the table
    only holds teams and leagues people still look at. Returns whether it worked."""
    engine = engine or database.engine
    try:
        with Session(engine) as session, session.begin():
            deleted = snapshots.purge(session)
    except SQLAlchemyError as exc:
        logger.error("Snapshot purge failed: %s", describe(exc))
        return False
    if deleted:
        logger.info("Deleted %s old snapshot(s)", deleted)
    return True


def rollup_fpl_calls(
    engine: Optional[Engine] = None, now: Optional[datetime] = None
) -> bool:
    """Total FPL calls per day into fpl_calls_daily, then delete calls older than
    fpl_calls.MAX_AGE. Returns whether both worked.

    Separate transactions, so a failed delete keeps the totals. The delete runs
    only after a successful rollup, so it never removes calls that aren't counted.
    """
    engine = engine or database.engine
    now = now or datetime.now(timezone.utc)
    try:
        with Session(engine) as session, session.begin():
            written = fpl_calls.rollup(session)
    except SQLAlchemyError as exc:
        logger.error("FPL call rollup failed: %s", describe(exc))
        return False
    logger.info("Rolled up FPL calls: %s daily row(s) written", written)
    try:
        with Session(engine) as session, session.begin():
            deleted = fpl_calls.purge(session, now)
    except SQLAlchemyError as exc:
        logger.error("FPL call purge failed: %s", describe(exc))
        return False
    if deleted:
        logger.info("Deleted %s FPL call(s) older than 30 days", deleted)
    return True


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        # The points sync runs even if the bootstrap one failed: it only needs
        # events.data_checked, which an older bootstrap sync has already stored.
        with calls_from("sync_bootstrap"):
            succeeded = sync_bootstrap()
        with calls_from("sync_event_points"):
            succeeded = sync_event_points() and succeeded
        with calls_from("sync_team_names"):
            succeeded = sync_team_names() and succeeded
        succeeded = purge_snapshots() and succeeded
        # Monitoring only: a failure is logged but doesn't fail the run.
        rollup_fpl_calls()
    except SQLAlchemyError as exc:
        logger.error("Could not record the sync run: %s", describe(exc))
        return 1
    return 0 if succeeded else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
