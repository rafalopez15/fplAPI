"""Starts the new-league pass in GitHub Actions, so a league's first visitor doesn't
wait for the hourly pass. Needs a token with Actions write access on this repository.
The token is never logged.
"""

import logging
import requests
from src.util.config import GITHUB_DISPATCH_TOKEN, VERCEL_ENV

logger = logging.getLogger(__name__)

NEW_LEAGUES_URL = (
    "https://api.github.com/repos/rafalopez15/fplAPI/actions/workflows/"
    "new-leagues.yml/dispatches"
)
# (connect, read) seconds: the league's first request waits on this.
TIMEOUT = (2, 3)


def start_new_league_pass() -> None:
    """Ask GitHub to run the new-league pass against this deployment's database:
    production's from production, staging's from previews. Does nothing without a
    token or off Vercel, where the local database is neither, and a failure is only
    logged: the hourly pass covers the league anyway."""
    if not (GITHUB_DISPATCH_TOKEN and VERCEL_ENV):
        return
    database = "production" if VERCEL_ENV == "production" else "staging"
    try:
        response = requests.post(
            NEW_LEAGUES_URL,
            json={"ref": "main", "inputs": {"database": database}},
            headers={
                "Authorization": f"Bearer {GITHUB_DISPATCH_TOKEN}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        logger.warning("Couldn't start the new-league pass: %s", type(exc).__name__)
        return
    if not response.ok:
        # Status only: the body could echo the request.
        logger.warning(
            "Couldn't start the new-league pass: GitHub answered %s",
            response.status_code,
        )
