# pytest fixtures are injected as same-named arguments.
# pylint: disable=redefined-outer-name
"""Starting the new-league pass in GitHub Actions (mocked here)."""

import logging
from unittest.mock import Mock

import pytest
import requests
from src.util import github

TOKEN = "github_pat_test"


@pytest.fixture
def post(monkeypatch):
    mock = Mock(return_value=Mock(ok=True, status_code=204))
    monkeypatch.setattr(github, "GITHUB_DISPATCH_TOKEN", TOKEN)
    monkeypatch.setattr(github, "VERCEL_ENV", "production")
    monkeypatch.setattr(github.requests, "post", mock)
    return mock


@pytest.mark.parametrize(
    "vercel_env, database",
    [("production", "production"), ("preview", "staging")],
)
def test_starts_the_pass_against_this_deployments_database(
    monkeypatch, post, vercel_env, database
):
    monkeypatch.setattr(github, "VERCEL_ENV", vercel_env)

    github.start_new_league_pass()

    post.assert_called_once()
    assert post.call_args.args == (github.NEW_LEAGUES_URL,)
    kwargs = post.call_args.kwargs
    assert kwargs["json"] == {"ref": "main", "inputs": {"database": database}}
    assert kwargs["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert kwargs["timeout"] == github.TIMEOUT


@pytest.mark.parametrize("token, vercel_env", [(None, "production"), (TOKEN, None)])
def test_without_a_token_or_off_vercel_nothing_is_started(
    monkeypatch, post, token, vercel_env
):
    monkeypatch.setattr(github, "GITHUB_DISPATCH_TOKEN", token)
    monkeypatch.setattr(github, "VERCEL_ENV", vercel_env)
    github.start_new_league_pass()
    post.assert_not_called()


def test_github_refusing_is_logged_without_the_token(post, caplog):
    post.return_value = Mock(ok=False, status_code=403)
    with caplog.at_level(logging.WARNING):
        github.start_new_league_pass()
    assert "GitHub answered 403" in caplog.text
    assert TOKEN not in caplog.text


def test_github_unreachable_is_logged_not_raised(post, caplog):
    post.side_effect = requests.ConnectTimeout("timed out")
    with caplog.at_level(logging.WARNING):
        github.start_new_league_pass()
    assert "Couldn't start the new-league pass: ConnectTimeout" in caplog.text
