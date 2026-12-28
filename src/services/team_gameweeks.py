"""What teams did each gameweek, stored by the gameweek pass: one team_gameweeks row
per team and gameweek, teams_tracked.last_event to show how far it got, and each
gameweek's points once they're final. The new-league pass stores a team's latest
gameweek ahead of last_event, and the hourly pass fills in the ones before it.
team_totals holds each team's season total, points and season transfers for every final
gameweek, and teams_tracked.totals_event how far its history was read."""

from typing import Optional
from sqlalchemy import Row, and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from src.db.models import Event, LeagueTeam, TeamGameweek, TeamTotal, TrackedTeam


def build(
    manager_id: int,
    event: int,
    picks: dict,
    transfers: list[dict],
    previous_captain: Optional[int],
) -> dict:
    """A team_gameweeks row from FPL's picks for the gameweek and its real transfers.

    previous_captain is the captain of the team's last stored gameweek, None if it
    has none, which leaves captain_changed null.
    """
    chosen = picks.get("picks") or []
    captain = next((p["element"] for p in chosen if p.get("is_captain")), None)
    vice = next((p["element"] for p in chosen if p.get("is_vice_captain")), None)
    history = picks.get("entry_history") or {}
    return {
        "manager_id": manager_id,
        "event": event,
        "transfers": transfers,
        "transfers_cost": history.get("event_transfers_cost") or 0,
        "chip": picks.get("active_chip"),
        "captain": captain,
        "vice_captain": vice,
        "captain_changed": (
            None if previous_captain is None else captain != previous_captain
        ),
    }


def teams_behind(session: Session, latest: int) -> list[Row]:
    """(manager_id, last_event) for each tracked league's team that the pass hasn't
    taken up to the latest gameweek, by team id."""
    return session.execute(
        select(TrackedTeam.manager_id, TrackedTeam.last_event)
        .where(
            TrackedTeam.manager_id.in_(select(LeagueTeam.manager_id)),
            or_(TrackedTeam.last_event.is_(None), TrackedTeam.last_event < latest),
        )
        .order_by(TrackedTeam.manager_id)
    ).all()


def missing_latest(session: Session, league_ids: list[int], latest: int) -> list[int]:
    """Each team in these leagues that the hourly pass hasn't reached yet and has no
    row for the latest gameweek, by team id."""
    return list(
        session.scalars(
            select(LeagueTeam.manager_id)
            .distinct()
            .join(TrackedTeam, TrackedTeam.manager_id == LeagueTeam.manager_id)
            .outerjoin(
                TeamGameweek,
                and_(
                    TeamGameweek.manager_id == LeagueTeam.manager_id,
                    TeamGameweek.event == latest,
                ),
            )
            .where(
                LeagueTeam.league_id.in_(league_ids),
                TrackedTeam.last_event.is_(None),
                TeamGameweek.manager_id.is_(None),
            )
            .order_by(LeagueTeam.manager_id)
        )
    )


def stored_after(session: Session, manager_id: int, event: int) -> dict:
    """{event: (captain, captain_changed)} for the team's rows after this gameweek."""
    return {
        row.event: (row.captain, row.captain_changed)
        for row in session.execute(
            select(
                TeamGameweek.event, TeamGameweek.captain, TeamGameweek.captain_changed
            ).where(TeamGameweek.manager_id == manager_id, TeamGameweek.event > event)
        )
    }


def last_captain(session: Session, manager_id: int, before: int) -> Optional[int]:
    """The captain in the team's latest stored gameweek before this one, or None if
    none is."""
    return session.scalar(
        select(TeamGameweek.captain)
        .where(TeamGameweek.manager_id == manager_id, TeamGameweek.event < before)
        .order_by(TeamGameweek.event.desc())
        .limit(1)
    )


def save(
    session: Session,
    manager_id: int,
    rows: list[dict],
    last_event: Optional[int],
    captain_changes: Optional[dict[int, bool]] = None,
) -> None:
    """Store the team's new gameweeks, captain_changed for ones already stored, and
    how far the pass got, unless last_event is None. Doesn't commit."""
    if rows:
        statement = insert(TeamGameweek).values(rows)
        session.execute(
            statement.on_conflict_do_update(
                index_elements=[TeamGameweek.manager_id, TeamGameweek.event],
                set_={
                    name: statement.excluded[name]
                    for name in rows[0]
                    if name not in ("manager_id", "event")
                },
            )
        )
    for event, changed in (captain_changes or {}).items():
        session.execute(
            update(TeamGameweek)
            .where(TeamGameweek.manager_id == manager_id, TeamGameweek.event == event)
            .values(captain_changed=changed)
        )
    if last_event is not None:
        session.execute(
            update(TrackedTeam)
            .where(TrackedTeam.manager_id == manager_id)
            .values(last_event=last_event)
        )


def latest_final(session: Session) -> Optional[int]:
    """The latest data_checked gameweek, or None before the first."""
    return session.scalar(select(func.max(Event.id)).where(Event.data_checked))


def teams_to_settle(
    session: Session, final: int, league_ids: Optional[list[int]] = None
) -> list[int]:
    """Each team in these leagues, or in any tracked one, whose history has something
    to store, by team id: points for a data_checked gameweek, totals up to the latest
    final one, or transfers for totals stored without them."""
    unsettled = (
        select(TeamGameweek.manager_id)
        .join(Event, Event.id == TeamGameweek.event)
        .where(Event.data_checked, TeamGameweek.points.is_(None))
    )
    without_transfers = select(TeamTotal.manager_id).where(
        TeamTotal.transfers.is_(None)
    )
    query = (
        select(LeagueTeam.manager_id)
        .distinct()
        .join(TrackedTeam, TrackedTeam.manager_id == LeagueTeam.manager_id)
        .where(
            or_(
                LeagueTeam.manager_id.in_(unsettled),
                LeagueTeam.manager_id.in_(without_transfers),
                TrackedTeam.totals_event.is_(None),
                TrackedTeam.totals_event < final,
            )
        )
        .order_by(LeagueTeam.manager_id)
    )
    if league_ids is not None:
        query = query.where(LeagueTeam.league_id.in_(league_ids))
    return list(session.scalars(query))


def save_points(session: Session, manager_id: int, history: dict) -> None:
    """Store the team's points from FPL's entry/{id}/history/ for its stored
    gameweeks that are data_checked. Doesn't commit."""
    checked = select(Event.id).where(Event.data_checked)
    for gameweek in history.get("current") or []:
        session.execute(
            update(TeamGameweek)
            .where(
                TeamGameweek.manager_id == manager_id,
                TeamGameweek.event == gameweek["event"],
                # Until then they're live and still change.
                TeamGameweek.event.in_(checked),
            )
            .values(points=gameweek["points"])
        )


def save_totals(session: Session, manager_id: int, history: dict, final: int) -> None:
    """Store the team's season totals, points and season transfers from its history, up
    to the latest final gameweek, and that they were read. A gameweek before the team
    was created isn't in the history, so it gets no row. Doesn't commit."""
    rows, transfers = [], 0
    for gameweek in history.get("current") or []:
        if gameweek["event"] > final:
            continue
        transfers += gameweek["event_transfers"]
        rows.append(
            {
                "manager_id": manager_id,
                "event": gameweek["event"],
                "total": gameweek["total_points"],
                "points": gameweek["points"],
                "transfers": transfers,
            }
        )
    if rows:
        statement = insert(TeamTotal)
        new = statement.excluded
        session.execute(
            statement.on_conflict_do_update(
                index_elements=[TeamTotal.manager_id, TeamTotal.event],
                set_={
                    "total": new.total,
                    "points": new.points,
                    "transfers": new.transfers,
                },
                # Most never change; don't rewrite them every gameweek.
                where=or_(
                    TeamTotal.total != new.total,
                    TeamTotal.points != new.points,
                    TeamTotal.transfers.is_distinct_from(new.transfers),
                ),
            ),
            rows,
        )
    session.execute(
        update(TrackedTeam)
        .where(TrackedTeam.manager_id == manager_id)
        .values(totals_event=final)
    )
