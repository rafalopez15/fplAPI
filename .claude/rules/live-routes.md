---
paths:
  - "src/util/fpl_client.py"
  - "src/util/fpl_metrics.py"
  - "src/middleware/fpl_calls.py"
  - "src/routers/live.py"
  - "src/routers/managers.py"
  - "src/routers/leagues.py"
  - "src/routers/events.py"
  - "src/services/managers.py"
  - "src/services/leagues.py"
  - "src/services/league_activity.py"
  - "src/services/past_standings.py"
  - "src/services/events.py"
  - "src/services/snapshots.py"
  - "src/services/transfer_points.py"
  - "src/services/fpl_rows.py"
  - "src/models/manager.py"
  - "src/models/league.py"
  - "tests/test_snapshots.py"
  - "tests/test_managers.py"
  - "tests/test_leagues.py"
  - "tests/test_league_activity.py"
  - "tests/test_past_standings.py"
  - "tests/test_event_*.py"
  - "tests/test_transfer_points.py"
  - "tests/test_fpl_client.py"
  - "tests/test_fpl_metrics.py"
---

# Live routes

`/managers/...`, `/leagues/{id}`, `/events/{id}/live` and `/events/{id}/fixtures` call FPL per request; `/leagues/{id}/activity` only to check a league it isn't tracking yet and for live points; nothing else does.

## Calling FPL

- All FPL calls go through `fpl_client.py`, with a timeout and `HEADERS`. Live fetches use `_get_live_json()` and `FPL_PROXY_TIMEOUT` (5s), raising `FplNotFoundError` for FPL's 404 and `FplUnavailableError` for everything else, FPL's HTML "game is being updated" page included.
- **Every call is recorded in `fpl_calls`** by `_get_json()`, in its own transaction; a failed write only logs. `endpoint` and `caller` are templates and never hold ids. Requests get their caller from the `FplCallContext` middleware; **a new sync step wraps its FPL calls in `calls_from("<step>")`**, or they're recorded as `unknown`. Writes go through `database.metrics_engine()`, a small pool of its own with a 1s timeout, so recording can't wait on the request pool, and any error in recording is logged, never raised.
- **End the read transaction before calling FPL** in a request that queried first, so a slow FPL doesn't hold a pooler connection.
- A row FPL sends that we can't read is skipped and logged (`fpl_rows.readable()`), never a 500.

## Snapshots

- Every live route goes through `Live.call(key, route, fetch)` with a `LiveRoute(model, cache, keep=...)`. It saves each good answer to `fpl_snapshots`; on `FplUnavailableError` it serves the saved copy as 200 with `X-Data-Stale-As-Of` and `s-maxage=30`, else 503.
- **Save the response model's output, never FPL's raw JSON**, so real names can't reach the table (`tests/test_snapshots.py` checks every route).
- 404s are never served from a snapshot. Saving and loading never fail a request.
- A snapshot is validated against the current model when loaded. Adding a required field to a live model makes every old snapshot unusable (503 while FPL is down) until it's refreshed, so make new fields optional.
- `keep` limits what public routes can write: league standings page 1 only and not empty; no `[]` live points or fixtures; no picks before the first deadline.
- A stale `/picks` without `?event=` is the last squad saved, so clients must read the gameweek from `entry_history.event`.

## Route behaviour

- **Leagues on `/managers/{id}`:** classic leagues from the same `entry/{id}/` call, invitational first then smallest. Head-to-head or unreadable leagues are left out.
- **League standings:** never `player_name`. `start_event` is the gameweek the league counts points from, on past standings too (null there until the pass has read the league). Teams that just joined are only in FPL's `new_entries` until the next gameweek update, so the response returns them as `new_entries` (first page of 50). A page past the end is 200 with no standings. FPL's 404 for a head-to-head league is `"League not found"`.
- **Past standings** (`/leagues/{id}?event=n`, before the latest gameweek) come from `team_totals`, not FPL, and use league activity's tracking, limits and errors (its own 422 detail). `pending`, with no standings, until every team's `totals_event` reaches the gameweek and its transfers are stored. Points count from the league's `start_event`, without taking off a hit made in it, as FPL does; before it the table is empty. Teams level on points rank by fewest transfers since `start_event`, as FPL does; level on both, they share a rank and go by team id; a team with no total is last, with null total, rank and `event_total`. Only today's teams are listed, so one that left is missing from past tables too. `event_total` is the gameweek's points before any hit, so it can differ from the change in `total`. The latest gameweek, or no `event`, is FPL's live standings.
- **League activity** reads what the gameweek pass stored, so it isn't a `Live` route. While a listed team has no final points for the latest gameweek, it fetches standings page 1 through `Live` (same snapshot key as `/leagues/{id}`) and fills those teams' `points` from `event_total`, with `points_live: true` unless the gameweek is `data_checked` (the new-league pass stores a final gameweek before its points); FPL's standings refresh about every 5 minutes. Standings with no `last_updated`, or one before the gameweek's deadline, are the gameweek before's and leave points null. FPL down without a snapshot leaves them null with `s-maxage=30`, never a 503. A new league costs one standings call (404, 422 past one page and CDN-cached an hour, 503 if FPL is down) and is tracked within 200 leagues and 20 new an hour (429, `Retry-After: 3600`). Once tracked, it starts the new-league pass (`sync.md`) if `GITHUB_DISPATCH_TOKEN` is set and it runs on Vercel; a failed start is only logged. `pending` is true while any team has no row for the gameweek and its `last_event` is behind it; `new` is true while it's pending in the league's first 5 minutes of tracking, when the new-league pass is storing it rather than the hourly one. A gameweek whose deadline hasn't passed is 404 `"Event deadline hasn't passed"`.
- **Picks:** without `?event=`, one extra call to `fetch_manager()` for `current_event`; 404 before the first deadline.
- **Live points:** flattened to `id`, `total_points`, `minutes` per player. 200 `[]` before the gameweek starts.
- **Live fixtures:** FPL answers 200 `[]` both for a gameweek it doesn't have and for one with every match postponed, so on `[]` the route checks `events`: stored is 200 `[]`, otherwise 404 `"Event not found"`. Clients treat `finished_provisional` as full time; `finished` lags a day.
- **Net points per transfer** (`transfer_points.py`): Wildcard and Free Hit weeks list every swap tried, so each gameweek is reduced to its real changes and the rest are `is_churn`. Points are null for churn, before the gameweek is stored, and when the database can't be read.
- A web client needs `X-Data-Stale-As-Of` in CORS's `Access-Control-Expose-Headers` (FPL-69).
