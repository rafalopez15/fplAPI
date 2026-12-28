from typing import Annotated, Optional
from fastapi import APIRouter, HTTPException, Query, Response
from src.models.league import LeagueActivityResponse, LeagueStandingsResponse
from src.routers.live import STALE_CACHE, Live, LiveRoute
from src.routers.params import LeagueId, POSTGRES_INT_MAX
from src.services import league_activity, leagues
from src.util.database import DataSession
from src.util.fpl_client import FplNotFoundError, FplUnavailableError

leagues_router = APIRouter()

# Standings move during a gameweek, but a few minutes old is fine for a league page.
LEAGUE_CACHE = "s-maxage=300, stale-while-revalidate=600"
# The gameweek pass updates activity hourly, and FPL its live points about every 5
# minutes.
ACTIVITY_CACHE = "s-maxage=300"
# The new-league pass stores a new league's teams one at a time, over a minute or so.
NEW_LEAGUE_CACHE = "s-maxage=10"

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
    page: Annotated[
        int, Query(gt=0, le=POSTGRES_INT_MAX, description="The page, 50 teams each")
    ] = 1,
) -> LeagueStandingsResponse:
    """Get a page of a classic league's standings, by rank. Never managers' real
    names.

    A page past the end has no standings. Returns 404 if FPL has no such classic
    league (head-to-head ones included). If FPL can't be reached, returns the first
    page's last copy saved, with X-Data-Stale-As-Of, or 503 without one or for any
    other page.
    """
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
    try:
        gameweek = league_activity.resolve_event(session, event)
    except league_activity.EventNotFoundError as exc:
        raise not_found("Event not found") from exc
    except league_activity.DeadlineNotPassedError as exc:
        raise not_found("Event deadline hasn't passed") from exc
    try:
        league_activity.track(session, league_id)
    except FplNotFoundError as exc:
        raise not_found("League not found") from exc
    except league_activity.LeagueTooBigError as exc:
        # A big league stays big, so the CDN can answer repeats for an hour.
        raise HTTPException(
            status_code=422,
            detail="League too big for activity",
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


def not_found(detail: str) -> HTTPException:
    return HTTPException(
        status_code=404, detail=detail, headers={"Cache-Control": "no-store"}
    )
