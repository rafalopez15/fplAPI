"""The gameweek pass: store what each team in a tracked league did each gameweek.
GitHub Actions runs it hourly, after the bootstrap sync, as its own job.

    python -m src.jobs.gameweek_pass

It stops tracking leagues nobody has asked about for 14 days, refreshes each tracked
league's teams, then for every team behind the latest gameweek whose deadline has
passed fetches its transfers once and its picks for each gameweek it's missing,
backfilling a new team's season from the gameweek it started. Last, for every team
missing final points, season totals or transfers for a data_checked gameweek, it
fetches its history once and stores them all. Calls are paced at about 5 a second, and
the pass stops at a time limit; teams_tracked.last_event and totals_event let the next
run carry on.
Each team commits on its own, so a migration waits seconds, not the whole pass. FPL
being down or updating stops the pass until the next run.
Every run is recorded in sync_runs (kind "team_gameweeks").

    python -m src.jobs.gameweek_pass --new-leagues

The new-league pass, started by a league's first activity request, reads the teams of
each league not read yet and stores each team's latest gameweek, so the league shows
it within a minute, then each team's season totals. The hourly pass backfills the
rest, skipping gameweeks already stored. The two take turns calling FPL, so together
they keep the same pace. Its runs are recorded with kind "new_leagues".
"""

import logging
import sys
import time
from contextlib import contextmanager
from typing import Callable, Optional
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from src.db.models import Element, TrackedLeague
from src.jobs.sync_bootstrap import SYNC_ERRORS, describe, finish_run, start_run
from src.services import league_activity, leagues, team_gameweeks
from src.services.transfer_points import real_transfers
from src.util import database
from src.util.config import GAMEWEEK_PASS_MINUTES
from src.util.fpl_client import (
    FplNotFoundError,
    fetch_manager,
    fetch_manager_history,
    fetch_manager_picks,
    fetch_manager_transfers,
)
from src.util.fpl_metrics import calls_from

logger = logging.getLogger(__name__)

PACE = 0.2  # seconds between FPL calls, about 5 a second
# Enough for 20 new leagues of 50 teams, at three calls a team; the hourly pass picks
# up any left over.
NEW_LEAGUES_MINUTES = 12


class TimeUp(Exception):
    """The pass reached its time limit."""


class Pacer:
    """Spaces FPL calls PACE apart, and raises TimeUp once the time limit passes."""

    def __init__(self, minutes: float):
        self.deadline = time.monotonic() + minutes * 60
        self.last: Optional[float] = None

    def wait(self) -> None:
        now = time.monotonic()
        if now >= self.deadline:
            raise TimeUp
        if self.last is not None and now - self.last < PACE:
            time.sleep(PACE - (now - self.last))
        self.last = time.monotonic()


@contextmanager
def turn(engine: Engine):
    """Hold the turn to call FPL. The hourly pass takes it for each league or team,
    and the new-league pass for its whole run, so they never call FPL at once."""
    with engine.begin() as connection:
        connection.execute(
            select(
                func.pg_advisory_xact_lock(func.hashtextextended("gameweek_pass", 0))
            )
        )
        yield


def stop_tracking(engine: Engine, league_id: int) -> None:
    with Session(engine) as session, session.begin():
        session.execute(
            delete(TrackedLeague).where(TrackedLeague.league_id == league_id)
        )


def refresh_league(engine: Engine, pacer: Pacer, league_id: int) -> None:
    """Store the league's current teams. A league FPL no longer has, or that has
    outgrown the team limit, is dropped."""
    pacer.wait()
    try:
        standings = leagues.get_standings(league_id)
    except FplNotFoundError:
        logger.info("League %s no longer exists; stopped tracking it", league_id)
        stop_tracking(engine, league_id)
        return
    if league_activity.too_big(standings):
        # Its next request checks its size again and gets the 422.
        logger.info("League %s is too big now; stopped tracking it", league_id)
        stop_tracking(engine, league_id)
        return
    with Session(engine) as session, session.begin():
        league_activity.save_teams(session, league_id, standings)


def reuse_stored(stored: dict, event: int, captain, captain_changes: dict):
    """The captain of a gameweek the new-league pass stored without the one before,
    noting its captain_changed in captain_changes if it's missing."""
    kept, changed = stored[event]
    if changed is None and captain is not None:
        captain_changes[event] = kept != captain
    return kept


def pass_team(engine: Engine, pacer: Pacer, team: tuple, latest: int, types: dict):
    """Store the gameweeks the team is missing, up to latest, and save how far it
    got even if the pass stops part-way.

    team is (manager_id, last_event). A team seen for the first time starts at its
    started_event, so a team created after the latest deadline is done at once
    instead of waiting for picks that will never come. After that, a 404 for the
    latest gameweek's picks means FPL hasn't published them yet: that's left for
    the next run.
    """
    manager_id, done = team[0], team[1] or 0
    rows, captain_changes = [], {}
    try:
        try:
            if team[1] is None:
                pacer.wait()
                done = min(
                    (fetch_manager(manager_id).get("started_event") or 1) - 1, latest
                )
            pacer.wait()
            real = real_transfers(fetch_manager_transfers(manager_id), types)
        except FplNotFoundError:
            logger.info(
                "Team %s no longer exists; skipped to gameweek %s", manager_id, latest
            )
            done = latest
            return
        with Session(engine) as session:
            captain = team_gameweeks.last_captain(session, manager_id, done + 1)
            # Only a first backfill skips: a team set back is passed again.
            stored = (
                team_gameweeks.stored_after(session, manager_id, done)
                if team[1] is None
                else {}
            )
        for event in range(done + 1, latest + 1):
            if event in stored:
                captain = reuse_stored(stored, event, captain, captain_changes)
                done = event
                continue
            pacer.wait()
            try:
                picks = fetch_manager_picks(manager_id, event)
            except FplNotFoundError:
                if event == latest:
                    break
                done = event
                continue
            rows.append(
                team_gameweeks.build(
                    manager_id, event, picks, real.get(event, []), captain
                )
            )
            captain, done = rows[-1]["captain"], event
    finally:
        if done > (team[1] or 0):
            with Session(engine) as session, session.begin():
                team_gameweeks.save(session, manager_id, rows, done, captain_changes)


def pass_latest(
    engine: Engine, pacer: Pacer, manager_id: int, latest: int, types: dict
) -> None:
    """Store the team's latest gameweek only, leaving last_event for the hourly pass
    to bring up to it. A team created after the deadline has no picks for it and is
    done at once, as in pass_team."""
    try:
        pacer.wait()
        try:
            picks = fetch_manager_picks(manager_id, latest)
        except FplNotFoundError:
            pacer.wait()
            if (fetch_manager(manager_id).get("started_event") or 1) > latest:
                with Session(engine) as session, session.begin():
                    team_gameweeks.save(session, manager_id, [], latest)
            return
        pacer.wait()
        real = real_transfers(fetch_manager_transfers(manager_id), types)
    except FplNotFoundError:
        # Gone, or picks not published yet: left to the hourly pass.
        return
    with Session(engine) as session, session.begin():
        captain = team_gameweeks.last_captain(session, manager_id, latest)
        row = team_gameweeks.build(
            manager_id, latest, picks, real.get(latest, []), captain
        )
        team_gameweeks.save(session, manager_id, [row], None)


def settle_team(engine: Engine, pacer: Pacer, manager_id: int, final: int) -> None:
    """Store the team's final points for its data_checked gameweeks, and its season
    totals and transfers up to the latest final one."""
    pacer.wait()
    try:
        history = fetch_manager_history(manager_id)
    except FplNotFoundError:
        # Points are tried again each run until the league refresh drops the team.
        # Totals count as read, so a team that's gone can't leave a league pending.
        logger.info("Team %s no longer exists; its points weren't stored", manager_id)
        history = {}
    with Session(engine) as session, session.begin():
        team_gameweeks.save_points(session, manager_id, history)
        team_gameweeks.save_totals(session, manager_id, history, final)


def settle_all(engine: Engine, pacer: Pacer) -> None:
    """Store the final points and totals of every team that has some to store."""
    with Session(engine) as session:
        final = team_gameweeks.latest_final(session)
        if final is None:
            return
        unsettled = team_gameweeks.teams_to_settle(session, final)
    for manager_id in unsettled:
        with turn(engine):
            settle_team(engine, pacer, manager_id, final)
    logger.info("Gameweek pass: points stored for %s team(s)", len(unsettled))


def record_run(
    engine: Optional[Engine],
    kind: str,
    minutes: float,
    work: Callable[[Engine, Pacer], None],
) -> bool:
    """Run work as a pass recorded in sync_runs, and return whether it finished
    without an error. Stopping at the time limit isn't one.

    Raises SQLAlchemyError only if the run can't be recorded at all.
    """
    engine = engine or database.engine
    run_id = start_run(engine, kind)
    status, error = "succeeded", None
    try:
        work(engine, Pacer(minutes))
    except TimeUp:
        logger.info("Pass %s stopped at its %s-minute limit", kind, minutes)
    except SYNC_ERRORS as exc:
        status, error = "failed", describe(exc)
        logger.error("Pass %s stopped: %s", kind, error)
    finish_run(engine, run_id, status, error)
    return status == "succeeded"


def element_types(session: Session) -> dict:
    return dict(session.execute(select(Element.id, Element.element_type)).all())


def hourly(engine: Engine, pacer: Pacer) -> None:
    with Session(engine) as session, session.begin():
        purged = league_activity.purge(session)
        latest = league_activity.latest_event(session)
        league_ids = list(
            session.scalars(
                select(TrackedLeague.league_id).order_by(TrackedLeague.league_id)
            )
        )
        types = element_types(session)
    if purged:
        logger.info("Stopped tracking %s idle league(s)", purged)
    if latest is None:
        return
    for league_id in league_ids:
        with turn(engine):
            refresh_league(engine, pacer, league_id)
    with Session(engine) as session:
        teams = team_gameweeks.teams_behind(session, latest)
    for team in teams:
        with turn(engine):
            pass_team(engine, pacer, team, latest, types)
    logger.info(
        "Gameweek pass: %s team(s) brought up to gameweek %s", len(teams), latest
    )
    settle_all(engine, pacer)


def new_leagues(engine: Engine, pacer: Pacer) -> None:
    with turn(engine):
        with Session(engine) as session:
            latest = league_activity.latest_event(session)
            league_ids = list(
                session.scalars(
                    select(TrackedLeague.league_id)
                    .where(TrackedLeague.teams_updated_at.is_(None))
                    .order_by(TrackedLeague.league_id)
                )
            )
            types = element_types(session)
        if latest is None:
            return
        for league_id in league_ids:
            refresh_league(engine, pacer, league_id)
        with Session(engine) as session:
            teams = team_gameweeks.missing_latest(session, league_ids, latest)
        for manager_id in teams:
            pass_latest(engine, pacer, manager_id, latest, types)
        with Session(engine) as session:
            final = team_gameweeks.latest_final(session)
            unsettled = (
                team_gameweeks.teams_to_settle(session, final, league_ids)
                if final
                else []
            )
        for manager_id in unsettled:
            settle_team(engine, pacer, manager_id, final)
        logger.info(
            "New-league pass: %s league(s), gameweek %s for %s team(s), totals for %s",
            len(league_ids),
            latest,
            len(teams),
            len(unsettled),
        )


def run_pass(
    engine: Optional[Engine] = None, minutes: float = GAMEWEEK_PASS_MINUTES
) -> bool:
    """Run the hourly pass; see record_run."""
    return record_run(engine, "team_gameweeks", minutes, hourly)


def run_new_leagues(
    engine: Optional[Engine] = None, minutes: float = NEW_LEAGUES_MINUTES
) -> bool:
    """Run the new-league pass; see record_run."""
    return record_run(engine, "new_leagues", minutes, new_leagues)


def main(args: Optional[list[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    new = "--new-leagues" in (sys.argv[1:] if args is None else args)
    try:
        with calls_from("new_leagues" if new else "gameweek_pass"):
            succeeded = run_new_leagues() if new else run_pass()
    except SQLAlchemyError as exc:
        logger.error("Could not record the gameweek pass: %s", describe(exc))
        return 1
    return 0 if succeeded else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
