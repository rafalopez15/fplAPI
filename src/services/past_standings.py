"""A tracked league's table as it stood after an earlier gameweek, worked out from the
season totals the gameweek passes store."""

from sqlalchemy import and_, select
from sqlalchemy.orm import Session
from src.db.models import LeagueTeam, TeamTotal, TrackedLeague, TrackedTeam
from src.models.league import PastStandingsResponse, Standing


def ranks(totals: dict[int, int]) -> dict[int, int]:
    """Each team's rank by total, highest first. Ties share the better rank."""
    ordered = sorted(totals.values(), reverse=True)
    return {team: ordered.index(total) + 1 for team, total in totals.items()}


def league_totals(
    session: Session, teams: list[int], event: int, start: int
) -> dict[int, int]:
    """{manager_id: points since the league's start gameweek} after this gameweek,
    for each of these teams with a total then. Empty before the start."""
    if event < start:
        return {}
    rows = session.execute(
        select(TeamTotal.manager_id, TeamTotal.event, TeamTotal.total).where(
            TeamTotal.manager_id.in_(teams), TeamTotal.event.in_([event, start - 1])
        )
    ).all()
    # A team created after that gameweek has nothing to take off.
    earlier = {row.manager_id: row.total for row in rows if row.event == start - 1}
    return {
        row.manager_id: row.total - earlier.get(row.manager_id, 0)
        for row in rows
        if row.event == event
    }


def get_past_standings(
    session: Session, league_id: int, event: int
) -> PastStandingsResponse:
    """The league's table after the gameweek, for the teams in it today. Teams level
    on points go by team id, and teams with no total come last.

    pending, with no standings, until every team's history has been read as far as
    the gameweek, or if the gameweek pass drops the league during the request. Empty
    for a gameweek before the league started.
    """
    past = PastStandingsResponse(id=league_id, event=event)
    league = session.get(TrackedLeague, league_id)
    if league is None or league.start_event is None:
        past.pending = True
        return past
    start = league.start_event
    past.name, past.start_event = league.name, start
    if event < start:
        return past
    teams = session.execute(
        select(
            LeagueTeam.manager_id,
            TrackedTeam.name,
            TrackedTeam.totals_event,
            TeamTotal.points,
        )
        .join(TrackedTeam, TrackedTeam.manager_id == LeagueTeam.manager_id)
        .outerjoin(
            TeamTotal,
            and_(
                TeamTotal.manager_id == LeagueTeam.manager_id, TeamTotal.event == event
            ),
        )
        .where(LeagueTeam.league_id == league_id)
        .order_by(LeagueTeam.manager_id)
    ).all()
    # No teams means the league was dropped since it was read above.
    if not teams or any(
        team.totals_event is None or team.totals_event < event for team in teams
    ):
        past.pending = True
        return past
    # Not read from the league again, which could be dropped by now.
    ids = [team.manager_id for team in teams]
    now = league_totals(session, ids, event, start)
    before = league_totals(session, ids, event - 1, start)
    rank, last_rank = ranks(now), ranks(before)
    past.standings = [
        Standing(
            entry=team.manager_id,
            entry_name=team.name or "",
            rank=rank.get(team.manager_id),
            last_rank=last_rank.get(team.manager_id),
            total=now.get(team.manager_id),
            event_total=team.points,
        )
        for team in teams
    ]
    past.standings.sort(key=lambda row: (row.rank is None, row.rank))
    return past
