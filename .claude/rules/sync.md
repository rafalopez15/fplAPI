---
paths:
  - "src/jobs/sync_bootstrap.py"
  - "src/services/teams.py"
  - "tests/test_sync_bootstrap.py"
  - "src/jobs/gameweek_pass.py"
  - "src/services/team_gameweeks.py"
  - "tests/test_gameweek_pass.py"
---

# Hourly sync

- `sync_bootstrap.py` upserts bootstrap-static and `/fixtures/` in one transaction, recording each run in `sync_runs`. On failure the previous data stays.
- Then, even if that failed, in order:
  1. `sync_event_points()` stores points for each `data_checked` gameweek not stored yet, one transaction per gameweek, stopping at the first failure.
  2. `sync_team_names()` fetches names for up to 100 account teams `teams_tracked` doesn't have. A team FPL doesn't have is stored with a null name, so it isn't asked for again.
  3. `purge_snapshots()` deletes snapshots older than 30 days.
  4. `rollup_fpl_calls()` totals `fpl_calls` per UTC day into `fpl_calls_daily`, starting the day before the last rolled-up day (everything on the first run), so an outage leaves no gap and late calls from the gameweek pass are counted. Then, in a separate transaction and only if the rollup worked, it deletes calls older than 30 days. A failure is logged and doesn't change the exit code.
- Nothing is fetched at startup or per request.

## Gameweek pass

`gameweek_pass.py` runs as its own job after the sync, even if the sync failed, never after a failed migration.

- **Own concurrency groups** (`gameweek-pass`, `staging-gameweek-pass`) and a 55-minute timeout. Never put it in `database` / `staging-database`: a 40-minute job there holds migrations up, and GitHub cancels a migration run left waiting (why: FPL-139).
- Order: purge leagues idle 14 days, refresh each tracked league's teams (dropping a league FPL no longer has or that has outgrown 50 teams, so its next request gets the 422), then each team behind the latest passed deadline: `/transfers/` once, `picks` per missing gameweek. Last, `history/` once for each team with a `data_checked` gameweek whose `points` are null, whose `totals_event` is behind the latest one, or with totals stored without `transfers`, storing them all; the gameweek in progress stays null.
- **A row per team per gameweek,** even a quiet one. A team seen for the first time starts at its `started_event` (one `entry/{id}/` call), so one created after the deadline isn't left pending all week. After that, a picks 404 for the latest gameweek means not published yet and waits for the next run.
- **Season totals** go in `team_totals`, hits taken off, with the gameweek's `points` before any hit and the season's `transfers` so far, up to the latest `data_checked` gameweek. `teams_tracked.totals_event` says how far a team's history was read: use it, not a missing total, to tell whether totals are still to come, because a team created later never has one for an earlier gameweek. A history 404 counts as read.
- **Commit per team,** saving progress in a `finally`, so the time limit or FPL's first 503 stops it without losing work. `teams_tracked.last_event` is where the next run carries on.
- New FPL calls go through `Pacer.wait()`. Tests patch `job.time` with a fake clock.

### New-league pass

`--new-leagues` (`new-leagues.yml`, started by the API via `src/util/github.py`) reads each league whose `teams_updated_at` is null and stores only the latest gameweek for its teams with a null `last_event`, leaving `last_event` alone. Then it reads `history/` once for each of the league's teams still missing totals or final points. A picks 404 there costs one `entry/{id}/` call: a team started after the deadline gets `last_event` set to the latest, anything else waits for the hourly pass.

- **The hourly pass skips gameweeks already stored only on a team's first backfill** (`last_event` null), filling in their `captain_changed`. A team whose `last_event` is set back to a number is fetched again, and so is one whose first backfill stopped part-way: one extra picks call, same result.
- **Take turns with `turn(engine)`** (a transaction-level advisory lock) around every FPL call: the new-league pass holds it for its whole run, the hourly pass per league, team and points fetch. Two passes calling at once would double the pace.
- Own concurrency groups (`new-leagues`, `staging-new-leagues`), never the database ones.

## Kit colors

`KIT_COLORS` in `src/services/teams.py` is keyed by FPL's team `code` (stable across seasons, unlike `id`). **Each summer, add the promoted clubs and drop the relegated ones.** Nothing flags a missing club: the test only checks there are 20 entries, so CI stays green while new clubs get `null` colors.
