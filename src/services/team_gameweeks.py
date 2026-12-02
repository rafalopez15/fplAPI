"""What teams did each gameweek, stored by the gameweek pass: one team_gameweeks row
per team and gameweek, teams_tracked.last_event to show how far it got, and each
gameweek's points once they're final. The new-league pass stores a team's latest
gameweek ahead of last_event, and the hourly pass fills in the ones before it."""

from typing import Optional
from sqlalchemy import Row, and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from src.db.models import Event, LeagueTeam, TeamGameweek, TrackedTeam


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


def teams_to_settle(session: Session) -> list[int]:
    """Each tracked league's team with a data_checked gameweek whose points aren't
    stored yet, by team id."""
    return list(
        session.scalars(
            select(TeamGameweek.manager_id)
            .distinct()
            .join(Event, Event.id == TeamGameweek.event)
            .where(
                Event.data_checked,
                TeamGameweek.points.is_(None),
                TeamGameweek.manager_id.in_(select(LeagueTeam.manager_id)),
            )
            .order_by(TeamGameweek.manager_id)
        )
    )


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
