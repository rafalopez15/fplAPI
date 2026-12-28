# pytest fixtures are injected as same-named arguments.
# pylint: disable=redefined-outer-name
"""GET /api/leagues/{id}/activity: what the gameweek pass stored for a league's
teams. FPL is called (mocked here) only to check a league before tracking it, and
for live points from its standings."""

from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import delete, func, select, update
from src.db.models import (
    Event,
    FplSnapshot,
    LeagueTeam,
    SyncRun,
    TeamGameweek,
    TrackedLeague,
    TrackedTeam,
)
from src.services import league_activity
from src.util import fpl_client
from src.util.fpl_client import FplNotFoundError, FplUnavailableError
from tests.conftest import (
    make_fpl_league_standings,
    make_fpl_new_entry,
    make_fpl_standing,
)

PATH = "/api/leagues/5508/activity"
TEAM_A, TEAM_B = 7700093, 1


@pytest.fixture
def api(client, seeded_session):
    """The seeded gameweeks 8 and 9 past their deadline, 10 still to come."""
    seeded_session.execute(
        update(Event)
        .where(Event.id == 10)
        .values(deadline_time=func.now() + timedelta(days=1))
    )
    seeded_session.flush()
    return client


@pytest.fixture
def fetch(monkeypatch):
    mock = Mock(return_value=make_fpl_league_standings())
    monkeypatch.setattr(fpl_client, "fetch_league_standings", mock)
    return mock


@pytest.fixture
def dispatch(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(league_activity.github, "start_new_league_pass", mock)
    return mock


def track(
    session, league_id=5508, teams=(), refreshed=True, created_ago=timedelta(days=1)
):
    """A tracked league with these (manager_id, name, last_event) teams."""
    session.add(
        TrackedLeague(
            league_id=league_id,
            created_at=func.now() - created_ago,
            last_requested_at=func.now() - timedelta(days=1),
            teams_updated_at=func.now() if refreshed else None,
        )
    )
    for manager_id, name, last_event in teams:
        session.add(
            TrackedTeam(manager_id=manager_id, name=name, last_event=last_event)
        )
    session.flush()
    session.add_all(LeagueTeam(league_id=league_id, manager_id=m) for m, _, _ in teams)
    session.flush()


def gameweek(session, manager_id, event=9, **fields):
    row = {
        "transfers": [],
        "transfers_cost": 0,
        "chip": None,
        "captain": 2,
        "vice_captain": 1,
        "captain_changed": False,
        **fields,
    }
    session.add(TeamGameweek(manager_id=manager_id, event=event, **row))
    session.flush()


def tracked_ids(session):
    return list(session.scalars(select(TrackedLeague.league_id)))


# --- a league seen for the first time --------------------------------------------


def test_a_new_league_is_tracked_and_pending(api, fetch, seeded_session):
    response = api.get(PATH)

    assert response.status_code == 200
    assert response.json() == {
        "league_id": 5508,
        "event": 9,
        "pending": True,
        "new": True,
        "teams": [],
    }
    assert response.headers["cache-control"] == "s-maxage=10"
    fetch.assert_called_once_with(5508, 1)
    assert tracked_ids(seeded_session) == [5508]


@pytest.mark.parametrize(
    "standings",
    [
        make_fpl_league_standings(has_next=True),
        {
            **make_fpl_league_standings(results=[]),
            "new_entries": {
                "has_next": True,
                "page": 1,
                "results": [make_fpl_new_entry(8533420, "Kt")],
            },
        },
        make_fpl_league_standings(
            results=[make_fpl_standing(n, f"T{n}", n) for n in range(1, 41)],
            new_entries=[make_fpl_new_entry(n, f"T{n}") for n in range(41, 52)],
        ),
    ],
)
def test_a_league_over_one_page_is_too_big(api, fetch, seeded_session, standings):
    fetch.return_value = standings
    response = api.get(PATH)
    assert response.status_code == 422
    assert response.json() == {"detail": "League too big for activity"}
    assert response.headers["cache-control"] == "s-maxage=3600"
    assert not tracked_ids(seeded_session)


def test_an_unknown_league_is_404(api, fetch, seeded_session):
    fetch.side_effect = FplNotFoundError("league")
    response = api.get(PATH)
    assert response.status_code == 404
    assert response.json() == {"detail": "League not found"}
    assert response.headers["cache-control"] == "no-store"
    assert not tracked_ids(seeded_session)


def test_fpl_down_for_a_new_league_is_503(api, fetch, seeded_session):
    fetch.side_effect = FplUnavailableError("updating")
    response = api.get(PATH)
    assert response.status_code == 503
    assert response.json() == {"detail": "FPL is unavailable right now"}
    assert not tracked_ids(seeded_session)


@pytest.mark.usefixtures("fetch")
def test_a_new_league_starts_the_new_league_pass_once(api, dispatch):
    api.get(PATH)
    api.get(PATH)
    dispatch.assert_called_once_with()


def test_a_league_not_tracked_doesnt_start_it(api, fetch, dispatch):
    fetch.side_effect = FplNotFoundError("league")
    api.get(PATH)
    dispatch.assert_not_called()


# --- limits on tracking ----------------------------------------------------------


def add_leagues(session, count, created_ago, first=1000):
    session.add_all(
        TrackedLeague(league_id=first + n, created_at=func.now() - created_ago)
        for n in range(count)
    )
    session.flush()


@pytest.mark.parametrize(
    "count, created_ago",
    [
        (league_activity.LEAGUE_LIMIT, timedelta(days=2)),
        (league_activity.NEW_LEAGUE_LIMIT, timedelta(minutes=30)),
    ],
)
def test_past_a_limit_a_new_league_is_429(
    api, fetch, seeded_session, count, created_ago
):
    add_leagues(seeded_session, count, created_ago)

    response = api.get(PATH)

    assert response.status_code == 429
    assert response.headers["retry-after"] == "3600"
    assert response.headers["cache-control"] == "no-store"
    fetch.assert_not_called()
    assert 5508 not in tracked_ids(seeded_session)


@pytest.mark.usefixtures("fetch")
def test_just_under_both_limits_a_new_league_is_tracked(api, seeded_session):
    new = league_activity.NEW_LEAGUE_LIMIT - 1
    add_leagues(seeded_session, new, timedelta(minutes=30))
    add_leagues(
        seeded_session,
        league_activity.LEAGUE_LIMIT - 1 - new,
        timedelta(hours=2),
        first=5000,
    )
    assert api.get(PATH).status_code == 200


def test_a_tracked_league_answers_at_the_limit(api, fetch, seeded_session):
    track(seeded_session)
    add_leagues(seeded_session, league_activity.LEAGUE_LIMIT, timedelta(0))
    assert api.get(PATH).status_code == 200
    fetch.assert_not_called()


# --- a tracked league ------------------------------------------------------------


def test_a_tracked_league_is_read_without_calling_fpl(api, fetch, seeded_session):
    track(seeded_session, teams=[(TEAM_A, "Amos's Team", 9), (TEAM_B, "Solio", 9)])
    gameweek(
        seeded_session,
        TEAM_A,
        transfers=[{"element_in": 3, "element_out": 1}],
        transfers_cost=4,
        chip="wildcard",
        captain=3,
        captain_changed=True,
        points=71,
    )
    gameweek(seeded_session, TEAM_B, points=55)
    before = seeded_session.scalar(select(TrackedLeague.last_requested_at))

    response = api.get(PATH)

    assert response.status_code == 200
    assert response.json() == {
        "league_id": 5508,
        "event": 9,
        "pending": False,
        "new": False,
        "teams": [
            {
                "entry": TEAM_B,
                "entry_name": "Solio",
                "event": 9,
                "transfers": [],
                "transfers_cost": 0,
                "chip": None,
                "captain": 2,
                "vice_captain": 1,
                "captain_changed": False,
                "points": 55,
                "points_live": False,
            },
            {
                "entry": TEAM_A,
                "entry_name": "Amos's Team",
                "event": 9,
                "transfers": [{"element_in": 3, "element_out": 1}],
                "transfers_cost": 4,
                "chip": "wildcard",
                "captain": 3,
                "vice_captain": 1,
                "captain_changed": True,
                "points": 71,
                "points_live": False,
            },
        ],
    }
    fetch.assert_not_called()
    seeded_session.expire_all()
    assert seeded_session.scalar(select(TrackedLeague.last_requested_at)) > before


# The new-league pass takes a minute or so; a league pending for longer is waiting
# for the hourly pass.
PENDING_AGES = pytest.mark.parametrize(
    "created_ago, new", [(timedelta(minutes=4), True), (timedelta(minutes=6), False)]
)


def pending_cache(new):
    return "s-maxage=10" if new else "s-maxage=300"


@pytest.mark.usefixtures("fetch")
@PENDING_AGES
def test_pending_while_a_team_is_behind_with_the_rest_listed(
    api, seeded_session, created_ago, new
):
    track(
        seeded_session,
        teams=[(TEAM_A, "Amos's Team", 9), (TEAM_B, "Solio", 8)],
        created_ago=created_ago,
    )
    gameweek(seeded_session, TEAM_A)
    gameweek(seeded_session, TEAM_B, event=8)

    response = api.get(PATH)
    body = response.json()

    assert (body["pending"], body["new"]) == (True, new)
    assert [team["entry"] for team in body["teams"]] == [TEAM_A]
    assert response.headers["cache-control"] == pending_cache(new)


def test_fpl_down_keeps_the_stale_cache_for_a_new_league(api, fetch, seeded_session):
    track(
        seeded_session,
        teams=[(TEAM_A, "Amos's Team", 9), (TEAM_B, "Solio", 8)],
        created_ago=timedelta(0),
    )
    gameweek(seeded_session, TEAM_A)
    fetch.side_effect = FplUnavailableError("down")

    response = api.get(PATH)

    body = response.json()
    assert (body["pending"], body["new"]) == (True, True)
    assert response.headers["cache-control"] == "s-maxage=30"


@pytest.mark.usefixtures("fetch")
@pytest.mark.parametrize(
    "league",
    [{"refreshed": False}, {"teams": [(TEAM_A, "Amos's Team", None)]}],
)
@PENDING_AGES
def test_pending_before_the_pass_reaches_the_league(
    api, seeded_session, league, created_ago, new
):
    track(seeded_session, created_ago=created_ago, **league)
    response = api.get(PATH)
    body = response.json()
    assert (body["pending"], body["new"], body["teams"]) == (True, new, [])
    assert response.headers["cache-control"] == pending_cache(new)


@pytest.mark.usefixtures("fetch")
def test_a_gameweek_stored_before_the_backfill_is_not_pending(api, seeded_session):
    track(seeded_session, teams=[(TEAM_A, "Amos's Team", None)])
    gameweek(seeded_session, TEAM_A, captain_changed=None)

    body = api.get(PATH).json()

    assert body["pending"] is False
    assert [team["entry"] for team in body["teams"]] == [TEAM_A]


@pytest.mark.usefixtures("fetch")
def test_an_empty_league_after_the_pass_is_not_pending(api, seeded_session):
    track(seeded_session, created_ago=timedelta(0))
    response = api.get(PATH)
    assert response.json()["pending"] is False
    assert response.headers["cache-control"] == "s-maxage=300"


@pytest.mark.usefixtures("fetch")
def test_an_earlier_gameweek(api, seeded_session):
    track(seeded_session, teams=[(TEAM_A, "Amos's Team", 9)])
    gameweek(seeded_session, TEAM_A, event=8, captain=1, points=48)
    gameweek(seeded_session, TEAM_A, points=90)

    body = api.get(PATH, params={"event": 8}).json()

    assert (body["event"], body["pending"]) == (8, False)
    assert [(t["captain"], t["points"]) for t in body["teams"]] == [(1, 48)]


# --- live points ----------------------------------------------------------------


def live_standings(**event_totals):
    """Standings with each team's event_total, keyed "a" and "b"."""
    return make_fpl_league_standings(
        results=[
            make_fpl_standing(TEAM_A, "Amos's Team", 1, event_total=event_totals["a"]),
            make_fpl_standing(TEAM_B, "Solio Moose", 2, event_total=event_totals["b"]),
        ]
    )


def two_teams(session, **points):
    track(session, teams=[(TEAM_A, "Amos's Team", 9), (TEAM_B, "Solio", 9)])
    gameweek(session, TEAM_A, points=points.get("a"))
    gameweek(session, TEAM_B, points=points.get("b"))


def points_of(body):
    return [(t["entry"], t["points"], t["points_live"]) for t in body["teams"]]


def test_live_points_fill_teams_without_final_ones(api, fetch, seeded_session):
    two_teams(seeded_session, a=71)
    fetch.return_value = live_standings(a=60, b=23)

    response = api.get(PATH)

    assert response.status_code == 200
    assert points_of(response.json()) == [(TEAM_B, 23, True), (TEAM_A, 71, False)]
    assert response.headers["cache-control"] == "s-maxage=300"
    fetch.assert_called_once_with(5508, 1)
    assert seeded_session.get(FplSnapshot, "leagues/5508/1") is not None


def test_points_of_a_final_gameweek_arent_live(api, fetch, seeded_session):
    # The new-league pass stores a final gameweek before its points.
    seeded_session.execute(update(Event).where(Event.id == 9).values(data_checked=True))
    two_teams(seeded_session, a=71)
    fetch.return_value = live_standings(a=71, b=23)

    body = api.get(PATH).json()

    assert points_of(body) == [(TEAM_B, 23, False), (TEAM_A, 71, False)]


def test_a_team_missing_from_the_standings_stays_null(api, fetch, seeded_session):
    two_teams(seeded_session)
    fetch.return_value = live_standings(a=60, b=None)
    assert points_of(api.get(PATH).json()) == [
        (TEAM_B, None, False),
        (TEAM_A, 60, True),
    ]


@pytest.mark.parametrize(
    "error, cache",
    [
        (FplUnavailableError("down"), "s-maxage=30"),
        (FplNotFoundError("x"), "s-maxage=300"),
    ],
)
def test_fpl_down_without_a_copy_leaves_live_points_null(
    api, fetch, seeded_session, error, cache
):
    two_teams(seeded_session)
    fetch.side_effect = error

    response = api.get(PATH)

    assert response.status_code == 200
    assert points_of(response.json()) == [(TEAM_B, None, False), (TEAM_A, None, False)]
    assert response.headers["cache-control"] == cache


@pytest.mark.parametrize("last_updated", ["2026-10-31T10:59:59Z", None])
@pytest.mark.parametrize("fpl_down_later", [False, True])
def test_standings_from_before_the_deadline_leave_live_points_null(
    api, fetch, seeded_session, last_updated, fpl_down_later
):
    # Gameweek 9's deadline is 2026-10-31T11:00Z: these totals are gameweek 8's.
    two_teams(seeded_session)
    fetch.return_value = {
        **live_standings(a=60, b=23),
        "last_updated_data": last_updated,
    }
    if fpl_down_later:
        api.get(PATH)
        fetch.side_effect = FplUnavailableError("down")

    response = api.get(PATH)

    assert points_of(response.json()) == [(TEAM_B, None, False), (TEAM_A, None, False)]
    assert ("x-data-stale-as-of" in response.headers) is fpl_down_later


def test_fpl_down_serves_the_saved_standings_marked_stale(api, fetch, seeded_session):
    two_teams(seeded_session)
    fetch.return_value = live_standings(a=60, b=23)
    api.get(PATH)
    fetch.side_effect = FplUnavailableError("down")

    response = api.get(PATH)

    assert points_of(response.json()) == [(TEAM_B, 23, True), (TEAM_A, 60, True)]
    assert response.headers["cache-control"] == "s-maxage=30"
    assert "x-data-stale-as-of" in response.headers


def test_an_earlier_gameweek_never_gets_live_points(api, fetch, seeded_session):
    track(seeded_session, teams=[(TEAM_A, "Amos's Team", 9)])
    gameweek(seeded_session, TEAM_A, event=8)
    body = api.get(PATH, params={"event": 8}).json()
    assert points_of(body) == [(TEAM_A, None, False)]
    fetch.assert_not_called()


def test_real_names_never_leave_the_api(api, fetch, seeded_session):
    # FPL sends each manager's name on standings and new entries.
    fetch.return_value = make_fpl_league_standings(
        new_entries=[make_fpl_new_entry(8533420, "Kt")]
    )
    texts = [api.get(PATH).text]
    track(seeded_session, league_id=314, teams=[(TEAM_A, "Amos's Team", 9)])
    gameweek(seeded_session, TEAM_A)
    texts.append(api.get("/api/leagues/314/activity").text)
    for text in texts:
        assert "Chris" not in text and "Musson" not in text
        assert "player_name" not in text
        assert "player_first_name" not in text and "player_last_name" not in text


# --- gameweeks -------------------------------------------------------------------


@pytest.mark.parametrize(
    "event, detail",
    [(99, "Event not found"), (10, "Event deadline hasn't passed")],
)
def test_unknown_or_future_gameweeks_are_404(api, fetch, seeded_session, event, detail):
    response = api.get(PATH, params={"event": event})
    assert response.status_code == 404
    assert response.json() == {"detail": detail}
    assert response.headers["cache-control"] == "no-store"
    fetch.assert_not_called()
    assert not tracked_ids(seeded_session)


@pytest.mark.parametrize("event", [0, 2_147_483_648])
def test_an_invalid_gameweek_is_422(api, event):
    assert api.get(PATH, params={"event": event}).status_code == 422


def test_before_the_first_deadline_is_404(api, seeded_session):
    seeded_session.execute(
        update(Event).values(deadline_time=func.now() + timedelta(days=1))
    )
    seeded_session.flush()
    response = api.get(PATH)
    assert response.status_code == 404
    assert response.json() == {"detail": "Event deadline hasn't passed"}


def test_503_before_the_first_sync(api, seeded_session):
    seeded_session.execute(delete(SyncRun))
    seeded_session.flush()
    assert api.get(PATH).status_code == 503
