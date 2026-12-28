from typing import Annotated, Optional, Union
from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy.orm import Session
from src.models.league import (
    LeagueActivityResponse,
    LeagueStandingsResponse,
    PastStandingsResponse,
)
from src.routers.live import STALE_CACHE, Live, LiveRoute
from src.routers.params import LeagueId, POSTGRES_INT_MAX
from src.services import league_activity, leagues, past_standings
from src.util.database import DataSession, get_data_session
from src.util.fpl_client import FplNotFoundError, FplUnavailableError

leagues_router = APIRouter()

# Standings move during a gameweek, but a few minutes old is fine for a league page.
LEAGUE_CACHE = "s-maxage=300, stale-while-revalidate=600"
# The gameweek pass updates activity hourly, and FPL its live points about every 5
# minutes.
ACTIVITY_CACHE = "s-maxage=300"
# The new-league pass stores a new league's teams one at a time, over a minute or so.
NEW_LEAGUE_CACHE = "s-maxage=10"
# A final gameweek's table only changes when teams join, leave or are renamed.
PAST_CACHE = "s-maxage=86400"

# Only the first page is saved: the apps show the top 50 only. A new league's first
# page has no standings but lists its teams in new_entries, so it's kept.
LEAGUE = LiveRoute(
    LeagueStandingsResponse,
    LEAGUE_CACHE,
    keep=lambda page: page.page == 1 and bool(page.standings or page.new_entries),
)


@leagues_router.get("/leagues/{league_id}")
def get_league(
    league_id: LeagueId,
    live: Live,
    response: Response,
    page: Annotated[
        int, Query(gt=0, le=POSTGRES_INT_MAX, description="The page, 50 teams each")
    ] = 1,
    event: Annotated[
        Optional[int],
        Query(
            gt=0,
            le=POSTGRES_INT_MAX,
            description="An earlier gameweek, for the table after it",
        ),
    ] = None,
) -> Union[PastStandingsResponse, LeagueStandingsResponse]:
    """Get a page of a classic league's standings, by rank. Never managers' real
    names.

    With event, for a gameweek before the latest: the table as it stood after it, for
    the teams in the league today, with ranks and the ranks before. It's worked out
    from stored totals and ignores page. A league's first request starts tracking it,
    and answers pending until its totals are stored. 404: unknown gameweek, or
    deadline not passed. 422: over 50 teams. 429: tracking limit reached.

    A page past the end has no standings. Returns 404 if FPL has no such classic
    league (head-to-head ones included). If FPL can't be reached, returns the first
    page's last copy saved, with X-Data-Stale-As-Of, or 503 without one or for any
    other page.
    """
    if event is not None:
        session = get_data_session(live.session)
        if resolve_event(session, event) < league_activity.latest_event(session):
            track(
                session, league_id, "Past standings need a league of 50 teams or fewer"
            )
            past = past_standings.get_past_standings(session, league_id, event)
            response.headers["Cache-Control"] = (
                NEW_LEAGUE_CACHE if past.pending else PAST_CACHE
            )
            return past
        # Don't hold a pooler connection while FPL answers.
        session.commit()
    try:
        return live.call(
            f"leagues/{league_id}/{page}",
            LEAGUE,
            lambda: leagues.get_standings(league_id, page),
        )
    except FplNotFoundError as exc:
        raise not_found("League not found") from exc


@leagues_router.get("/leagues/{league_id}/activity")
def get_league_activity(
    league_id: LeagueId,
    session: DataSession,
    live: Live,
    response: Response,
    event: Annotated[
        Optional[int],
        Query(
            gt=0,
            le=POSTGRES_INT_MAX,
            description="The gameweek; by default the latest past its deadline",
        ),
    ] = None,
) -> LeagueActivityResponse:
    """Get what each team in a classic league did in a gameweek: real transfers,
    hit, chip, captain and points, by team id. Never managers' real names.

    Read from the hourly gameweek pass. Until it stores a team's final points for the
    latest gameweek, points are live from FPL's standings, before any hit, with
    points_live true. A league's first request starts tracking it and the new-league
    pass, and answers pending until that has stored the latest gameweek.

    404: unknown league (head-to-head too) or gameweek, or deadline not passed. 422:
    over 50 teams. 429: tracking limit reached. 503: FPL down when checking a new
    league.
    """
    gameweek = resolve_event(session, event)
    track(session, league_id, "League too big for activity")
    activity = league_activity.get_activity(session, league_id, gameweek)
    activity.new = activity.pending and league_activity.is_new(session, league_id)
    standings_event = league_activity.standings_gameweek(session, activity)
    if standings_event is not None:
        # Don't hold a pooler connection while FPL answers.
        session.commit()
        try:
            standings = live.call(
                f"leagues/{league_id}/1",
                LEAGUE,
                lambda: leagues.get_standings(league_id),
            )
            league_activity.add_live_points(activity, standings, standings_event)
        except FplNotFoundError:
            pass
        except FplUnavailableError:
            response.headers["Cache-Control"] = STALE_CACHE
    # Without fresh standings, keep the short cache so live points come back soon.
    if response.headers.get("Cache-Control") != STALE_CACHE:
        response.headers["Cache-Control"] = (
            NEW_LEAGUE_CACHE if activity.new else ACTIVITY_CACHE
        )
    return activity


def resolve_event(session: Session, event: Optional[int]) -> int:
    """league_activity.resolve_event, with its errors as 404s."""
    try:
        return league_activity.resolve_event(session, event)
    except league_activity.EventNotFoundError as exc:
        raise not_found("Event not found") from exc
    except league_activity.DeadlineNotPassedError as exc:
        raise not_found("Event deadline hasn't passed") from exc


def track(session: Session, league_id: int, too_big: str) -> None:
    """league_activity.track, with its errors as responses; too_big is the 422's
    detail."""
    try:
        league_activity.track(session, league_id)
    except FplNotFoundError as exc:
        raise not_found("League not found") from exc
    except league_activity.LeagueTooBigError as exc:
        # A big league stays big, so the CDN can answer repeats for an hour.
        raise HTTPException(
            status_code=422,
            detail=too_big,
            headers={"Cache-Control": "s-maxage=3600"},
        ) from exc
    except league_activity.TooManyLeaguesError as exc:
        raise HTTPException(
            status_code=429,
            detail="Too many leagues tracked, try again later",
            headers={
                "Retry-After": str(league_activity.RETRY_AFTER),
                "Cache-Control": "no-store",
            },
        ) from exc


def not_found(detail: str) -> HTTPException:
    return HTTPException(
        status_code=404, detail=detail, headers={"Cache-Control": "no-store"}
    )
