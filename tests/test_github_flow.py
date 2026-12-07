import functools
import json

import pytest

from euno_impact import cli
from euno_impact.github import GitHubError, publish_comment, pull_request_from_env, warning_annotations
from euno_impact.comment import COMMENT_MARKER
from euno_impact.verdict import Outcome, Verdict, not_checked

EVENT = {"pull_request": {"number": 7, "head": {"ref": "feature/x", "sha": "abc123",
                                                "repo": {"html_url": "https://github.com/me/etl"}},
                          "base": {"ref": "main"}}}
PULLS = "https://api.github.com/repos/acme/etl/pulls/7"
COMMENTS = "https://api.github.com/repos/acme/etl/issues/7/comments"


@pytest.fixture(name="pr_env")
def pr_env_fixture(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps(EVENT))
    return {"GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "acme/etl"}


def test_the_head_commit_of_the_pull_request_is_analyzed_from_its_own_repository(pr_env):
    pull_request = pull_request_from_env(pr_env)
    assert (pull_request.source_project_url, pull_request.source_branch, pull_request.source_commit,
            pull_request.target_branch) == ("https://github.com/me/etl", "feature/x", "abc123", "main")


def test_a_workflow_that_is_not_for_a_pull_request_is_refused(tmp_path):
    (tmp_path / "push.json").write_text(json.dumps({"ref": "refs/heads/main"}))
    with pytest.raises(GitHubError):
        pull_request_from_env({"GITHUB_EVENT_PATH": str(tmp_path / "push.json"), "GITHUB_REPOSITORY": "acme/etl"})


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload, self.status_code, self.text = payload, status_code, ""

    def json(self):
        return self.payload


class FakeGitHub:
    def __init__(self, comments: list[dict], head: str = "abc123"):
        self.headers = {}
        self.comments = comments
        self.head = head
        self.calls = []

    def get(self, url, **kwargs):
        return FakeResponse(self.comments if url == COMMENTS else {"head": {"sha": self.head}})

    def post(self, url, **kwargs):
        self.calls.append(("POST", url))
        return FakeResponse({})

    def patch(self, url, **kwargs):
        self.calls.append(("PATCH", url))
        return FakeResponse({})


@pytest.mark.parametrize(("comments", "expected"), [
    ([{"url": f"{COMMENTS}/1", "body": "LGTM"}], ("POST", COMMENTS)),
    ([{"url": f"{COMMENTS}/1", "body": "LGTM"}, {"url": f"{COMMENTS}/9", "body": f"{COMMENT_MARKER}\nold"}],
     ("PATCH", f"{COMMENTS}/9")),
], ids=["first-run", "later-run"])
def test_the_action_keeps_one_comment_per_pull_request(pr_env, comments, expected):
    github = FakeGitHub(comments)
    assert publish_comment(pull_request_from_env(pr_env), "token", "report", session=github)
    assert github.calls == [expected]


def test_an_older_commit_does_not_replace_the_newer_result(pr_env):
    github = FakeGitHub([], head="def456")
    assert not publish_comment(pull_request_from_env(pr_env), "token", "report", session=github)
    assert github.calls == []


def test_important_resources_become_warning_annotations():
    lines = warning_annotations([f"dashboard {i}" for i in range(12)])
    assert lines[0] == "::warning title=Euno impact analysis::dashboard 0 is affected"
    assert lines[-1].endswith("and 2 more important resources are affected (see the pull request comment)")
    assert len(lines) == 11


@pytest.mark.parametrize(("verdict", "exit_code", "warning"), [
    (Verdict(Outcome.FAILED, ("1 critical resources are affected",)), Outcome.FAILED, None),
    (Verdict(Outcome.PASSED, (), important=("Revenue",)), Outcome.PASSED, "::warning title=Euno impact analysis::Revenue"),
    (not_checked("Euno returned 503"), Outcome.PASSED, "This change has not been checked: Euno returned 503"),
], ids=["failed", "important", "not-checked"])
def test_the_step_fails_only_on_critical_impact(pr_env, monkeypatch, capsys, verdict, exit_code, warning):
    monkeypatch.setattr(cli, "run_change", functools.partial(_reporting, verdict=verdict))

    assert cli._github(pr_env) == exit_code  # pylint: disable=protected-access
    if warning:
        assert warning in capsys.readouterr().out


def _reporting(env, change, artifacts=None, *, verdict):
    return "report", verdict
