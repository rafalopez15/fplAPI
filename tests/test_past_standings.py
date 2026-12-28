# pytest fixtures are injected as same-named arguments.
# pylint: disable=redefined-outer-name
"""GET /api/leagues/{id}?event=n: the table after an earlier gameweek, from stored
totals. FPL is called (mocked here) only to check a league before tracking it."""

from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import delete, func, select, update
from src.db.models import (
    Event,
    LeagueTeam,
    SyncRun,
    TeamTotal,
    TrackedLeague,
    TrackedTeam,
)
from src.jobs.sync_bootstrap import to_row
from src.services import league_activity, past_standings
from src.util import fpl_client
from src.util.fpl_client import FplNotFoundError, FplUnavailableError
from tests.conftest import make_event, make_fpl_league_standings

PATH = "/api/leagues/5508?event=8"


@pytest.fixture
def fetch(monkeypatch):
    mock = Mock(return_value=make_fpl_league_standings())
    monkeypatch.setattr(fpl_client, "fetch_league_standings", mock)
    return mock


@pytest.fixture
def api(client, seeded_session):
    """Gameweeks 7 to 9 past their deadline, 10 still to come."""
    seeded_session.add(Event(**to_row(Event, make_event(id=7, name="Gameweek 7"))))
    seeded_session.get(Event, 10).deadline_time = func.now() + timedelta(days=1)
    seeded_session.flush()
    return client


def track(session, teams, start_event=1, totals_event=8, transfers=None):
    """A tracked league with these {manager_id: {event: total}} teams, each scoring
    50 + the gameweek's number. transfers is {(manager_id, event): season transfers},
    0 unless given."""
    transfers = transfers or {}
    session.add(
        TrackedLeague(
            league_id=5508,
            name="FPLDev",
            start_event=start_event,
            teams_updated_at=func.now(),
            last_requested_at=func.now() - timedelta(days=10),
        )
    )
    session.flush()
    for team, totals in teams.items():
        session.add(
            TrackedTeam(manager_id=team, name=f"T{team}", totals_event=totals_event)
        )
        session.add(LeagueTeam(league_id=5508, manager_id=team))
        session.add_all(
            TeamTotal(
                manager_id=team,
                event=e,
                total=t,
                points=50 + e,
                transfers=transfers.get((team, e), 0),
            )
            for e, t in totals.items()
        )
    session.flush()


def table(response):
    """[(entry, rank, last_rank, total)] in the order returned."""
    assert response.status_code == 200
    return [
        (row["entry"], row["rank"], row["last_rank"], row["total"])
        for row in response.json()["standings"]
    ]


# --- the table -------------------------------------------------------------------


def test_the_table_after_a_past_gameweek(api, fetch, seeded_session):
    track(seeded_session, {1: {7: 300, 8: 340}, 2: {7: 290, 8: 350}})

    response = api.get(PATH)

    assert response.status_code == 200
    assert response.json() == {
        "id": 5508,
        "name": "FPLDev",
        "last_updated": None,
        "page": 1,
        "has_next": False,
        "standings": [
            {
                "entry": 2,
                "entry_name": "T2",
                "rank": 1,
                "last_rank": 2,
                "total": 350,
                "event_total": 58,
            },
            {
                "entry": 1,
                "entry_name": "T1",
                "rank": 2,
                "last_rank": 1,
                "total": 340,
                "event_total": 58,
            },
        ],
        "new_entries": [],
        "new_entries_has_next": False,
        "start_event": 1,
        "event": 8,
        "pending": False,
    }
    assert response.headers["cache-control"] == "s-maxage=86400"
    fetch.assert_not_called()


def test_teams_level_on_points_and_transfers_share_a_rank(api, seeded_session):
    track(
        seeded_session,
        {3: {8: 50}, 2: {8: 50}, 1: {8: 40}, 4: {8: 60}},
        transfers={(2, 8): 14, (3, 8): 14, (4, 8): 30},
    )
    assert [row[:2] for row in table(api.get(PATH))] == [(4, 1), (2, 2), (3, 2), (1, 4)]


def test_fewest_transfers_splits_teams_level_on_points(api, seeded_session):
    track(
        seeded_session,
        {1: {7: 30, 8: 50}, 2: {7: 30, 8: 50}},
        transfers={(1, 7): 3, (2, 7): 4, (1, 8): 6, (2, 8): 5},
    )
    assert table(api.get(PATH)) == [(2, 1, 2, 50), (1, 2, 1, 50)]


def test_a_late_starting_league_counts_transfers_from_its_start(api, seeded_session):
    # Team 1 made more over the season, but fewer since the league started.
    track(
        seeded_session,
        {1: {7: 100, 8: 158}, 2: {7: 100, 8: 158}},
        start_event=8,
        transfers={(1, 7): 10, (1, 8): 11, (2, 7): 2, (2, 8): 5},
    )
    assert table(api.get(PATH)) == [(1, 1, None, 58), (2, 2, None, 58)]


def test_pending_until_transfers_are_stored(api, seeded_session):
    track(seeded_session, {1: {8: 20}, 2: {8: 30}})
    seeded_session.execute(
        update(TeamTotal).where(TeamTotal.manager_id == 2).values(transfers=None)
    )
    response = api.get(PATH)
    assert table(response) == []
    assert response.json()["pending"] is True
    assert response.headers["cache-control"] == "s-maxage=10"


def test_a_team_created_later_is_last_with_no_total(api, seeded_session):
    track(seeded_session, {1: {}, 2: {7: 10, 8: 20}, 3: {8: 5}})
    response = api.get(PATH)
    assert table(response) == [
        (2, 1, 1, 20),
        (3, 2, None, 5),
        (1, None, None, None),
    ]
    assert response.json()["standings"][-1]["event_total"] is None


def test_a_late_starting_league_counts_from_its_start(api, seeded_session):
    # Team 1 took a hit of 4 in gameweek 7 and team 2 one of 8 in 8. Team 3 was created
    # in gameweek 7, so it has nothing to take off.
    track(
        seeded_session,
        {
            1: {5: 500, 6: 556, 7: 609, 8: 667},
            2: {5: 300, 6: 356, 7: 413, 8: 463},
            3: {7: 57, 8: 115},
        },
        start_event=6,
    )
    assert table(api.get(PATH)) == [(1, 1, 2, 167), (2, 2, 1, 163), (3, 3, 3, 115)]


def test_a_hit_in_the_leagues_first_gameweek_is_not_taken_off(api, seeded_session):
    # Both scored 57 in gameweek 7 and 58 in 8; team 1 took a hit of 4 in each.
    track(
        seeded_session,
        {1: {6: 100, 7: 153, 8: 207}, 2: {6: 90, 7: 147, 8: 205}},
        start_event=7,
    )
    assert table(api.get(PATH)) == [(2, 1, 1, 115), (1, 2, 1, 111)]


def test_the_leagues_first_gameweek_has_no_last_rank(api, seeded_session):
    track(seeded_session, {1: {7: 500, 8: 558}}, start_event=8)
    assert table(api.get(PATH)) == [(1, 1, None, 58)]


def test_before_the_league_started_the_table_is_empty(api, seeded_session):
    track(seeded_session, {1: {8: 540}}, start_event=9, totals_event=None)
    response = api.get(PATH)
    assert table(response) == []
    assert (response.json()["pending"], response.json()["start_event"]) == (False, 9)


# --- pending and tracking --------------------------------------------------------


def test_a_new_league_is_tracked_and_pending(api, fetch, seeded_session, monkeypatch):
    dispatch = Mock()
    monkeypatch.setattr(league_activity.github, "start_new_league_pass", dispatch)

    response = api.get(PATH)

    assert table(response) == []
    assert (response.json()["name"], response.json()["pending"]) == (None, True)
    assert response.headers["cache-control"] == "s-maxage=10"
    fetch.assert_called_once_with(5508, 1)
    dispatch.assert_called_once_with()
    assert list(seeded_session.scalars(select(TrackedLeague.league_id))) == [5508]


@pytest.mark.parametrize("totals_event", [None, 7])
def test_pending_until_every_teams_totals_are_read(api, seeded_session, totals_event):
    track(seeded_session, {1: {7: 10, 8: 20}, 2: {7: 5}})
    seeded_session.execute(
        update(TrackedTeam)
        .where(TrackedTeam.manager_id == 2)
        .values(totals_event=totals_event)
    )
    response = api.get(PATH)
    assert table(response) == []
    assert response.json()["pending"] is True
    assert response.headers["cache-control"] == "s-maxage=10"


@pytest.mark.parametrize("dropped", [TrackedLeague, LeagueTeam])
def test_pending_if_the_league_is_dropped_mid_request(
    api, seeded_session, monkeypatch, dropped
):
    track(seeded_session, {1: {8: 20}})
    monkeypatch.setattr(
        league_activity,
        "track",
        lambda session, league_id: session.execute(
            delete(dropped).where(dropped.league_id == league_id)
        ),
    )
    response = api.get(PATH)
    assert table(response) == []
    assert response.json()["pending"] is True
    assert response.headers["cache-control"] == "s-maxage=10"


@pytest.mark.parametrize("call", [1, 2])
def test_complete_if_the_league_is_dropped_before_its_totals_are_read(
    api, seeded_session, monkeypatch, call
):
    track(seeded_session, {1: {7: 10, 8: 20}, 2: {7: 5, 8: 30}})
    league_scores, calls = past_standings.league_scores, []

    def drop_then_read(session, *args):
        calls.append(args)
        if len(calls) == call:
            session.execute(
                delete(TrackedLeague).where(TrackedLeague.league_id == 5508)
            )
        return league_scores(session, *args)

    monkeypatch.setattr(past_standings, "league_scores", drop_then_read)
    assert table(api.get(PATH)) == [(2, 1, 2, 30), (1, 2, 1, 20)]


def test_a_request_keeps_the_league_tracked(api, seeded_session):
    track(seeded_session, {1: {8: 20}})
    api.get(PATH)
    assert seeded_session.scalar(
        select(TrackedLeague.last_requested_at > func.now() - timedelta(days=1))
    )


# --- errors, none of which track the league --------------------------------------


def untracked(session):
    return session.scalar(select(func.count()).select_from(TrackedLeague)) == 0


def test_a_big_league_is_422(api, fetch, seeded_session):
    fetch.return_value = make_fpl_league_standings(has_next=True)
    response = api.get(PATH)
    assert response.status_code == 422
    assert response.json() == {
        "detail": "Past standings need a league of 50 teams or fewer"
    }
    assert untracked(seeded_session)


@pytest.mark.parametrize(
    "error, answer",
    [
        (FplNotFoundError("league"), (404, "League not found")),
        (FplUnavailableError("updating"), (503, "FPL is unavailable right now")),
    ],
)
def test_a_league_fpl_cant_confirm(api, fetch, seeded_session, error, answer):
    fetch.side_effect = error
    response = api.get(PATH)
    assert (response.status_code, response.json()["detail"]) == answer
    assert untracked(seeded_session)


@pytest.mark.parametrize(
    "event, detail",
    [(30, "Event not found"), (10, "Event deadline hasn't passed")],
)
def test_an_invalid_gameweek_is_404(api, fetch, seeded_session, event, detail):
    response = api.get(f"/api/leagues/5508?event={event}")
    assert (response.status_code, response.json()) == (404, {"detail": detail})
    fetch.assert_not_called()
    assert untracked(seeded_session)


def test_past_the_limit_a_new_league_is_429(api, fetch, seeded_session):
    seeded_session.add_all(
        TrackedLeague(league_id=n + 1) for n in range(league_activity.NEW_LEAGUE_LIMIT)
    )
    seeded_session.flush()
    response = api.get(PATH)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "3600"
    fetch.assert_not_called()


@pytest.mark.usefixtures("fetch")
def test_503_before_the_first_sync(api, seeded_session):
    seeded_session.execute(delete(SyncRun))
    assert api.get(PATH).status_code == 503
    # Without event, the route doesn't depend on the sync.
    assert api.get("/api/leagues/5508").status_code == 200


# --- the live table --------------------------------------------------------------


def test_the_latest_gameweek_is_the_live_standings(api, fetch, seeded_session):
    response = api.get("/api/leagues/5508?event=9")
    assert response.json() == api.get("/api/leagues/5508").json()
    assert "pending" not in response.json()
    assert response.headers["cache-control"].startswith("s-maxage=300")
    fetch.assert_called_with(5508, 1)
    assert untracked(seeded_session)


@pytest.mark.usefixtures("fetch")
def test_real_names_never_leave_the_api(api, seeded_session):
    api.get(PATH)
    league_activity.save_teams(
        seeded_session, 5508, league_activity.leagues.get_standings(5508)
    )
    seeded_session.execute(update(TrackedTeam).values(totals_event=8))
    response = api.get(PATH)
    assert len(table(response)) == 2
    assert "Chris" not in response.text and "Musson" not in response.text
    assert "player_name" not in response.text
