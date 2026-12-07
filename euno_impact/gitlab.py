"""GitLab merge request pipelines: what to analyze, and the comment that reports it.

The job keeps one comment per merge request and edits it on every run, so pushing several commits leaves one
current report instead of a trail of stale ones. A run whose commit is no longer the merge request's latest does
not touch the comment, so an older analysis that finishes late cannot replace the newer result.
"""
from dataclasses import dataclass
from http import HTTPStatus
from urllib.parse import quote

import requests

from euno_impact.comment import COMMENT_MARKER

REQUEST_TIMEOUT_SECONDS = 60
NOTES_PER_PAGE = 100


class GitLabError(RuntimeError):
    """The job is not running for a merge request, or GitLab refused the comment."""


@dataclass(frozen=True)
class MergeRequest:
    api_url: str
    project_id: str
    iid: str
    source_project_url: str
    source_branch: str
    source_commit: str
    target_branch: str

    @property
    def url(self) -> str:
        return f"{self.api_url}/projects/{quote(self.project_id, safe='')}/merge_requests/{self.iid}"

    @property
    def notes_url(self) -> str:
        return f"{self.url}/notes"


def merge_request_from_env(env: dict[str, str]) -> MergeRequest:
    if not env.get("CI_MERGE_REQUEST_IID"):
        raise GitLabError("this job must run in a merge request pipeline")
    return MergeRequest(
        api_url=env["CI_API_V4_URL"].rstrip("/"),
        project_id=env["CI_PROJECT_ID"],
        iid=env["CI_MERGE_REQUEST_IID"],
        # The source branch lives in the fork for a merge request from a fork.
        source_project_url=env.get("CI_MERGE_REQUEST_SOURCE_PROJECT_URL") or env["CI_PROJECT_URL"],
        source_branch=env["CI_MERGE_REQUEST_SOURCE_BRANCH_NAME"],
        # In a merged results pipeline CI_COMMIT_SHA is GitLab's temporary merge commit, not the source branch's.
        source_commit=env.get("CI_MERGE_REQUEST_SOURCE_BRANCH_SHA") or env["CI_COMMIT_SHA"],
        target_branch=env["CI_MERGE_REQUEST_TARGET_BRANCH_NAME"],
    )


def publish_comment(merge_request: MergeRequest, token: str, comment: str,
                    session: requests.Session | None = None) -> bool:
    """Edit this job's earlier comment on the merge request, or add one. False when a newer commit exists."""
    session = session or requests.Session()
    session.headers["PRIVATE-TOKEN"] = token
    latest = _check(session.get(merge_request.url, timeout=REQUEST_TIMEOUT_SECONDS)).json().get("sha")
    if latest != merge_request.source_commit:
        return False
    body = {"body": f"{COMMENT_MARKER}\n{comment}"}
    existing = _existing_note_id(session, merge_request)
    if existing is not None:
        response = session.put(f"{merge_request.notes_url}/{existing}", json=body, timeout=REQUEST_TIMEOUT_SECONDS)
        # Only the note's author can edit it. A new token (a rotated project access token is a new user) adds a
        # fresh comment instead.
        if response.status_code != HTTPStatus.FORBIDDEN:
            _check(response)
            return True
    _check(session.post(merge_request.notes_url, json=body, timeout=REQUEST_TIMEOUT_SECONDS))
    return True


def _existing_note_id(session: requests.Session, merge_request: MergeRequest) -> int | None:
    page = "1"
    while page:
        response = _check(session.get(merge_request.notes_url, timeout=REQUEST_TIMEOUT_SECONDS,
                                      params={"per_page": NOTES_PER_PAGE, "page": page, "sort": "asc"}))
        for note in response.json():
            if not note.get("system") and note.get("body", "").startswith(COMMENT_MARKER):
                return note["id"]
        page = response.headers.get("X-Next-Page", "")
    return None


def _check(response: requests.Response) -> requests.Response:
    if response.status_code >= 400:
        raise GitLabError(f"GitLab returned {response.status_code} for the merge request comment: "
                          f"{response.text[:300]}")
    return response
