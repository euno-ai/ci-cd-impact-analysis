"""GitHub pull request workflows: what to analyze, the comment that reports it, and warning annotations.

Like the GitLab job, the action keeps one comment per pull request and edits it on every run, and a run whose commit
is no longer the pull request's head leaves the comment alone.
"""
import json
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

import requests

from euno_impact.comment import COMMENT_MARKER

REQUEST_TIMEOUT_SECONDS = 60
COMMENTS_PER_PAGE = 100
MAX_ANNOTATIONS = 10


class GitHubError(RuntimeError):
    """The workflow is not running for a pull request, or GitHub refused the comment."""


@dataclass(frozen=True)
class PullRequest:
    api_url: str
    repository: str
    number: int
    source_project_url: str
    source_branch: str
    source_commit: str
    target_branch: str

    @property
    def url(self) -> str:
        return f"{self.api_url}/repos/{self.repository}/pulls/{self.number}"

    @property
    def comments_url(self) -> str:
        return f"{self.api_url}/repos/{self.repository}/issues/{self.number}/comments"


def pull_request_from_env(env: dict[str, str]) -> PullRequest:
    event_path = env.get("GITHUB_EVENT_PATH")
    event = json.loads(Path(event_path).read_text()) if event_path and Path(event_path).exists() else {}
    pull = event.get("pull_request")
    if not pull:
        raise GitHubError("this workflow must run on a pull_request event")
    return PullRequest(
        api_url=env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
        repository=env["GITHUB_REPOSITORY"],
        number=pull["number"],
        # The head branch lives in the fork for a pull request from a fork.
        source_project_url=pull["head"]["repo"]["html_url"],
        source_branch=pull["head"]["ref"],
        # GITHUB_SHA is GitHub's temporary merge commit, not the head branch's.
        source_commit=pull["head"]["sha"],
        target_branch=pull["base"]["ref"],
    )


def publish_comment(pull_request: PullRequest, token: str, comment: str,
                    session: requests.Session | None = None) -> bool:
    """Edit this action's earlier comment on the pull request, or add one. False when a newer commit exists."""
    session = session or requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    latest = _check(session.get(pull_request.url, timeout=REQUEST_TIMEOUT_SECONDS)).json()["head"]["sha"]
    if latest != pull_request.source_commit:
        return False
    body = {"body": f"{COMMENT_MARKER}\n{comment}"}
    existing = _existing_comment_url(session, pull_request)
    if existing is not None:
        response = session.patch(existing, json=body, timeout=REQUEST_TIMEOUT_SECONDS)
        # Only the comment's author can edit it, so a different token adds a fresh comment instead.
        if response.status_code != HTTPStatus.FORBIDDEN:
            _check(response)
            return True
    _check(session.post(pull_request.comments_url, json=body, timeout=REQUEST_TIMEOUT_SECONDS))
    return True


def warning_annotations(titles: list[str]) -> list[str]:
    """Workflow commands that show each important resource as a warning on the run's summary page."""
    lines = [f"::warning title=Euno impact analysis::{_escape(title)} is affected" for title in titles[:MAX_ANNOTATIONS]]
    if len(titles) > MAX_ANNOTATIONS:
        lines.append(f"::warning title=Euno impact analysis::and {len(titles) - MAX_ANNOTATIONS} more important "
                     f"resources are affected (see the pull request comment)")
    return lines


def _escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _existing_comment_url(session: requests.Session, pull_request: PullRequest) -> str | None:
    page = 1
    while True:
        response = _check(session.get(pull_request.comments_url, timeout=REQUEST_TIMEOUT_SECONDS,
                                      params={"per_page": COMMENTS_PER_PAGE, "page": page}))
        comments = response.json()
        for comment in comments:
            if comment.get("body", "").startswith(COMMENT_MARKER):
                return comment["url"]
        if len(comments) < COMMENTS_PER_PAGE:
            return None
        page += 1


def _check(response: requests.Response) -> requests.Response:
    if response.status_code >= 400:
        raise GitHubError(f"GitHub returned {response.status_code} for the pull request comment: "
                          f"{response.text[:300]}")
    return response
