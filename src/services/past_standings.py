"""A tracked league's table as it stood after an earlier gameweek, worked out from the
season totals the gameweek passes store."""

from typing import NamedTuple
from sqlalchemy import and_, select
from sqlalchemy.orm import Session
from src.db.models import LeagueTeam, TeamTotal, TrackedLeague, TrackedTeam
from src.models.league import PastStandingsResponse, Standing


class Score(NamedTuple):
    """A team's points and transfers since the league's start gameweek."""

    total: int
    transfers: int


def ranks(scores: dict[int, Score]) -> dict[int, int]:
    """Each team's rank as FPL has it: most points, then fewest transfers. Teams level
    on both share the better rank."""
    keys = {team: (-score.total, score.transfers) for team, score in scores.items()}
    ordered = sorted(keys.values())
    return {team: ordered.index(key) + 1 for team, key in keys.items()}


def league_scores(
    session: Session, teams: list[int], event: int, start: int
) -> dict[int, Score]:
    """{manager_id: score} after this gameweek, for each of these teams with a total
    then. Empty before the league's start."""
    if event < start:
        return {}
    rows = session.execute(
        select(
            TeamTotal.manager_id,
            TeamTotal.event,
            TeamTotal.total,
            TeamTotal.transfers,
        ).where(
            TeamTotal.manager_id.in_(teams), TeamTotal.event.in_([event, start - 1])
        )
    ).all()
    # A team created after that gameweek has nothing to take off.
    earlier = {
        row.manager_id: Score(row.total, row.transfers)
        for row in rows
        if row.event == start - 1
    }
    scores = {}
    for row in rows:
        if row.event == event:
            before = earlier.get(row.manager_id, Score(0, 0))
            scores[row.manager_id] = Score(
                row.total - before.total, row.transfers - before.transfers
            )
    return scores


def get_past_standings(
    session: Session, league_id: int, event: int
) -> PastStandingsResponse:
    """The league's table after the gameweek, for the teams in it today. Teams level
    on points and transfers go by team id, and teams with no total come last.

    pending, with no standings, until every team's history has been read as far as
    the gameweek, transfers included, or if the gameweek pass drops the league during
    the request. Empty for a gameweek before the league started.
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
            TeamTotal.transfers,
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
        team.totals_event is None or team.totals_event < event
        # Stored before transfers were. A team's gameweeks are all filled in at once.
        or (team.points is not None and team.transfers is None)
        for team in teams
    ):
        past.pending = True
        return past
    # Not read from the league again, which could be dropped by now.
    ids = [team.manager_id for team in teams]
    now = league_scores(session, ids, event, start)
    before = league_scores(session, ids, event - 1, start)
    rank, last_rank = ranks(now), ranks(before)
    past.standings = [
        Standing(
            entry=team.manager_id,
            entry_name=team.name or "",
            rank=rank.get(team.manager_id),
            last_rank=last_rank.get(team.manager_id),
            total=now[team.manager_id].total if team.manager_id in now else None,
            event_total=team.points,
        )
        for team in teams
    ]
    past.standings.sort(key=lambda row: (row.rank is None, row.rank))
    return past
