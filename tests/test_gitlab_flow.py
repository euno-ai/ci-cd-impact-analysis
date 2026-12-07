import json

import pytest

from euno_impact import cli, code_analysis
from euno_impact.code_analysis import AnalysisRequest, AnalysisStatus, extract_json, run_analysis
from euno_impact.comment import plain
from euno_impact.euno_client import EunoApiError
from euno_impact.gitlab import COMMENT_MARKER, GitLabError, merge_request_from_env, publish_comment
from euno_impact.verdict import Outcome

REQUEST = AnalysisRequest(repository_url="https://gitlab.example/acme/etl", source_branch="feature/x",
                          source_commit="abc123", target_branch="main",
                          deployment_context="prefect deployment orders-prod")
MR_ENV = {"CI_MERGE_REQUEST_IID": "7", "CI_API_V4_URL": "https://gitlab.example/api/v4", "CI_PROJECT_ID": "42",
          "CI_PROJECT_URL": "https://gitlab.example/acme/etl", "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": "feature/x",
          "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main",
          "CI_COMMIT_SHA": "abc123"}


class FakeAnalyses:
    def __init__(self, statuses: list[str]):
        self.statuses = statuses
        self.submitted = None

    def submit_code_analysis(self, body: dict) -> dict:
        self.submitted = body
        return self._next()

    def get_code_analysis(self, analysis_id: str) -> dict:
        return self._next()

    def _next(self) -> dict:
        status = self.statuses.pop(0)
        return {"analysis_id": "a1", "status": status, "output": '{"changed": []}' if status == "complete" else None,
                "failure_reason": "boom" if status == "failed" else None}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(code_analysis.time, "sleep", lambda _seconds: None)


def test_the_analysis_is_submitted_for_the_pipeline_commit_and_polled_until_it_ends():
    client = FakeAnalyses(["running", "running", "complete"])
    outcome = run_analysis(client, REQUEST, timeout_seconds=60)
    assert (outcome.status, outcome.problem) == (AnalysisStatus.COMPLETE, None)
    assert client.submitted["branch"] == "feature/x"
    assert "git diff origin/main...abc123" in client.submitted["prompt"]
    assert "prefect deployment orders-prod" in client.submitted["prompt"]


@pytest.mark.parametrize(("statuses", "timeout", "problem"), [
    (["running"] * 5, 0, "stopped waiting for the code analysis, which may still be running"),
    (["running", "failed"], 60, "ended as failed: boom"),
])
def test_an_analysis_without_a_result_says_why(statuses, timeout, problem):
    assert problem in run_analysis(FakeAnalyses(statuses), REQUEST, timeout_seconds=timeout).problem


@pytest.mark.parametrize("output", ['{"changed": []}', 'Here it is:\n```json\n{"changed": []}\n```'])
def test_the_json_object_is_taken_out_of_the_answer(output):
    assert json.loads(extract_json(output)) == {"changed": []}


def test_a_pipeline_that_is_not_for_a_merge_request_is_refused():
    with pytest.raises(GitLabError):
        merge_request_from_env({k: v for k, v in MR_ENV.items() if k != "CI_MERGE_REQUEST_IID"})


class FakeResponse:
    def __init__(self, payload=None, status_code=200, next_page=""):
        self.payload, self.status_code, self.headers, self.text = payload, status_code, {"X-Next-Page": next_page}, ""

    def json(self):
        return self.payload


class FakeGitLab:
    def __init__(self, notes: list[dict], latest_commit: str = "abc123"):
        self.headers = {}
        self.notes = notes
        self.latest_commit = latest_commit
        self.calls = []

    def get(self, url, **kwargs):
        return FakeResponse(self.notes if url.endswith("/notes") else {"sha": self.latest_commit})

    def post(self, url, **kwargs):
        self.calls.append(("POST", url))
        return FakeResponse({})

    def put(self, url, **kwargs):
        self.calls.append(("PUT", url))
        return FakeResponse({})


@pytest.mark.parametrize(("notes", "expected"), [
    ([{"id": 1, "body": "LGTM"}], ("POST", "https://gitlab.example/api/v4/projects/42/merge_requests/7/notes")),
    ([{"id": 1, "body": "LGTM"}, {"id": 9, "body": f"{COMMENT_MARKER}\nold"}],
     ("PUT", "https://gitlab.example/api/v4/projects/42/merge_requests/7/notes/9")),
])
def test_the_job_keeps_one_comment_per_merge_request(notes, expected):
    gitlab = FakeGitLab(notes)
    assert publish_comment(merge_request_from_env(MR_ENV), "token", "report", session=gitlab)
    assert gitlab.calls == [expected]


def test_an_older_commit_does_not_replace_the_newer_result():
    gitlab = FakeGitLab([{"id": 9, "body": f"{COMMENT_MARKER}\nnewer"}], latest_commit="def456")
    assert not publish_comment(merge_request_from_env(MR_ENV), "token", "report", session=gitlab)
    assert gitlab.calls == []


def test_a_merged_results_pipeline_analyzes_the_source_branch_commit():
    merge_request = merge_request_from_env(MR_ENV | {"CI_MERGE_REQUEST_SOURCE_BRANCH_SHA": "src999"})
    assert merge_request.source_commit == "src999"


def test_a_fork_is_cloned_from_the_fork():
    fork = {"CI_MERGE_REQUEST_SOURCE_PROJECT_URL": "https://gitlab.example/me/etl"}
    merge_request = merge_request_from_env(MR_ENV | fork)
    assert merge_request.source_project_url == "https://gitlab.example/me/etl"


class FlakyAnalyses(FakeAnalyses):
    def __init__(self, statuses: list[str], failures: int):
        super().__init__(statuses)
        self.failures = failures

    def get_code_analysis(self, analysis_id: str) -> dict:
        if self.failures:
            self.failures -= 1
            raise EunoApiError("Euno returned 503")
        return super().get_code_analysis(analysis_id)


@pytest.mark.parametrize(("failures", "finishes"), [(2, True), (3, False)])
def test_polling_survives_a_few_failed_status_checks(failures, finishes):
    client = FlakyAnalyses(["running", "complete"], failures)
    if finishes:
        assert run_analysis(client, REQUEST, timeout_seconds=60).status == AnalysisStatus.COMPLETE
    else:
        with pytest.raises(EunoApiError):
            run_analysis(client, REQUEST, timeout_seconds=60)


def test_a_comment_the_token_cannot_edit_is_replaced_by_a_new_one():
    gitlab = FakeGitLab([{"id": 9, "body": f"{COMMENT_MARKER}\nold"}])
    gitlab.put = lambda url, **kwargs: gitlab.calls.append(("PUT", url)) or FakeResponse({}, status_code=403)
    assert publish_comment(merge_request_from_env(MR_ENV), "token", "report", session=gitlab)
    assert [method for method, _ in gitlab.calls] == ["PUT", "POST"]


def broken_run(env, merge_request, artifacts=None):
    raise KeyError("status")


def test_an_unexpected_error_is_not_checked_rather_than_failed(monkeypatch, capsys):
    monkeypatch.setattr(cli, "run_change", broken_run)
    assert cli._gitlab(MR_ENV) == Outcome.NOT_CHECKED  # pylint: disable=protected-access
    assert "This change has not been checked." in capsys.readouterr().out


def test_an_empty_api_key_is_not_checked_and_says_why(capsys):
    assert cli._gitlab(MR_ENV | {"EUNO_API_KEY": ""}) == Outcome.NOT_CHECKED  # pylint: disable=protected-access
    assert "protected CI/CD variable" in capsys.readouterr().out


def test_text_from_the_analysis_cannot_mention_people_or_add_html():
    assert "@all" not in plain("ping @all <img src=x>")
    assert "<img" not in plain("ping @all <img src=x>")


def test_template_inputs_reach_the_settings_they_name():
    env = {"EUNO_API_KEY": "from-project", "EUNO_IMPACT_INPUT_EUNO_API_KEY": "from-input",
           "EUNO_IMPACT_INPUT_EUNO_PERSONA": "", "EUNO_PERSONA": "admin"}

    assert cli.with_template_inputs(env) == env | {"EUNO_API_KEY": "from-input"}
