"""Entry points. `gitlab` and `github` run the whole check for a merge request or pull request, from Euno's code
analysis or, given dbt artifacts, from those; `report` starts from a code analysis result saved to a file. The exit
code is the outcome: 0 passed, 1 failed, 3 not checked (on GitHub, not checked exits 0 with a warning, since a step
cannot be allowed to fail with one exit code only)."""
import argparse
import os
import sys
import traceback
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests

from euno_impact import github, gitlab
from euno_impact.code_analysis import AnalysisRequest, extract_json, run_analysis
from euno_impact.comment import render, render_not_checked
from euno_impact.dbt import ArtifactError, DbtArtifacts, compare, load_baseline, load_build
from euno_impact.euno_client import EunoApiError, EunoClient, EunoSettings, only_account_id
from euno_impact.github import GitHubError, PullRequest, pull_request_from_env, warning_annotations
from euno_impact.gitlab import GitLabError, MergeRequest, merge_request_from_env
from euno_impact.impact import Tiers, analyze_impact
from euno_impact.matching import Match, TableDefaults, match_change, with_defaults
from euno_impact.report import AnalysisReport, ReportError, parse_report
from euno_impact.verdict import Outcome, Verdict, decide, not_checked

DEFAULT_API_URL = "https://api.app.euno.ai"
# Euno ends an analysis at most 25 minutes after it starts (a 20-minute limit plus 5 minutes to check out the
# code), so waiting a little longer gets the final status instead of giving up while it still runs.
DEFAULT_TIMEOUT_SECONDS = 26 * 60
YES_VALUES = ("yes", "true", "1")
TEMPLATE_INPUT_PREFIX = "EUNO_IMPACT_INPUT_"


class SettingsError(ValueError):
    """A required setting is missing."""


def with_template_inputs(env: dict[str, str]) -> dict[str, str]:
    """The GitLab templates pass their inputs as EUNO_IMPACT_INPUT_<setting>, since a job variable named like the
    CI/CD variable it refers to (EUNO_API_KEY: $EUNO_API_KEY) would hide that variable's value. A set input wins."""
    inputs = {name.removeprefix(TEMPLATE_INPUT_PREFIX): value for name, value in env.items()
              if name.startswith(TEMPLATE_INPUT_PREFIX) and value}
    return env | inputs


def settings_from_env(env: dict[str, str]) -> EunoSettings:
    if not env.get("EUNO_API_KEY"):
        raise SettingsError("EUNO_API_KEY is empty. If it is a protected CI/CD variable, merge request pipelines for "
                            "unprotected branches cannot read it")
    api_url = env.get("EUNO_API_URL") or DEFAULT_API_URL
    account_id = env.get("EUNO_ACCOUNT_ID")
    return EunoSettings(
        api_url=api_url,
        app_url=env.get("EUNO_APP_URL") or app_url_for(api_url),
        account_id=int(account_id) if account_id else only_account_id(api_url, env["EUNO_API_KEY"]),
        api_key=env["EUNO_API_KEY"],
        persona=env.get("EUNO_PERSONA") or None,
    )


def app_url_for(api_url: str) -> str:
    """The web app is the API host without its `api.` prefix: api.app.euno.ai serves app.euno.ai."""
    parts = urlsplit(api_url)
    return urlunsplit((parts.scheme, parts.netloc.removeprefix("api."), "", "", ""))


def tiers_from_env(env: dict[str, str]) -> Tiers:
    return Tiers(
        fail_on=env.get("FAIL_ON_IMPACT_TO_EQL") or None,
        warn_on=env.get("WARN_ON_IMPACT_TO_EQL") or None,
        comment_on=env.get("COMMENT_ON_IMPACT_TO_EQL") or None,
    )


def run(report_text: str | None, client: EunoClient, tiers: Tiers, fail_on_unresolved: bool,
        defaults: TableDefaults = TableDefaults()) -> tuple[str, Verdict]:
    if report_text is None:
        return _not_checked("the code analysis returned no result")
    try:
        report = parse_report(report_text)
        matches = [match_change(client, with_defaults(change, defaults)) for change in report.affecting]
        return assess(client, report=report, matches=matches, tiers=tiers, fail_on_unresolved=fail_on_unresolved)
    except (ReportError, EunoApiError) as error:
        return _not_checked(str(error))


def run_dbt(artifacts: DbtArtifacts, client: EunoClient, *, tiers: Tiers,
            fail_on_unresolved: bool) -> tuple[str, Verdict]:
    try:
        build = load_build(artifacts)
        comparison = compare(build, load_baseline(client, build))
        comment, verdict = assess(client, report=comparison.report, matches=comparison.matches, tiers=tiers,
                                  fail_on_unresolved=fail_on_unresolved)
    except (ArtifactError, EunoApiError) as error:
        return _not_checked(str(error))
    note = (f"Compared with the production models of the dbt project {build.project} in Euno, as of Euno's last "
            f"crawl of it.")
    return f"{comment}{note}\n", verdict


def assess(client: EunoClient, *, report: AnalysisReport, matches: list[Match], tiers: Tiers,
           fail_on_unresolved: bool) -> tuple[str, Verdict]:
    impact = analyze_impact(client, matches, tiers)
    verdict = decide(impact, matches, fail_on_unresolved)
    return render(client, report, matches, impact, verdict, tiers), verdict


def run_change(env: dict[str, str], merge_request: MergeRequest | PullRequest,
               artifacts: DbtArtifacts | None = None) -> tuple[str, Verdict]:
    client = EunoClient(settings_from_env(env))
    if artifacts:
        comment, verdict = run_dbt(artifacts, client, tiers=tiers_from_env(env),
                                   fail_on_unresolved=fail_on_unresolved(env))
        return f"{comment}Analyzed commit {merge_request.source_commit[:12]}.\n", verdict
    request = AnalysisRequest(repository_url=merge_request.source_project_url,
                              source_branch=merge_request.source_branch, source_commit=merge_request.source_commit,
                              target_branch=merge_request.target_branch,
                              deployment_context=env.get("DEPLOYMENT_CONTEXT") or None)
    outcome = run_analysis(client, request, float(env.get("TIMEOUT_SECONDS") or DEFAULT_TIMEOUT_SECONDS))
    comment, verdict = (_not_checked(outcome.problem) if outcome.problem else
                        run(extract_json(outcome.output), client, tiers_from_env(env), fail_on_unresolved(env),
                            defaults_from_env(env)))
    footer = f"Analyzed commit {merge_request.source_commit[:12]}. Code analysis ID {outcome.analysis_id}."
    return f"{comment}\n{footer}\n", verdict


def _not_checked(reason: str) -> tuple[str, Verdict]:
    verdict = not_checked(reason)
    return render_not_checked(verdict), verdict


def defaults_from_env(env: dict[str, str]) -> TableDefaults:
    return TableDefaults(database=env.get("DEFAULT_DATABASE") or None, schema=env.get("DEFAULT_SCHEMA") or None)


def fail_on_unresolved(env: dict[str, str]) -> bool:
    return env.get("FAIL_ON_UNRESOLVED_OUTPUTS", "no").lower() in YES_VALUES


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, change in (("gitlab", "merge request this pipeline"), ("github", "pull request this workflow")):
        ci = commands.add_parser(name, help=f"Analyze the {change} runs for and comment on it")
        ci.add_argument("--manifest", type=Path, help="The proposed dbt build's manifest.json (with --catalog)")
        ci.add_argument("--catalog", type=Path, help="The proposed dbt build's catalog.json (with --manifest)")
    from_file = commands.add_parser("report", help="Start from a code analysis result saved to a file")
    from_file.add_argument("--report", type=Path, required=True, help="The code analysis result (JSON)")
    from_file.add_argument("--comment-out", type=Path, required=True, help="Where to write the Markdown comment")
    args = parser.parse_args(argv)
    env = with_template_inputs(dict(os.environ))
    if args.command in ("gitlab", "github"):
        if bool(args.manifest) != bool(args.catalog):
            parser.error("--manifest and --catalog go together")
        artifacts = DbtArtifacts(manifest=args.manifest, catalog=args.catalog) if args.manifest else None
        return _gitlab(env, artifacts) if args.command == "gitlab" else _github(env, artifacts)
    report_text = args.report.read_text() if args.report.exists() else None
    try:
        client = EunoClient(settings_from_env(env))
    except SettingsError as error:
        raise SystemExit(str(error)) from error
    comment, verdict = run(report_text, client, tiers_from_env(env), fail_on_unresolved(env), defaults_from_env(env))
    args.comment_out.write_text(comment)
    print(comment)
    return verdict.outcome


def _gitlab(env: dict[str, str], artifacts: DbtArtifacts | None = None) -> int:
    try:
        merge_request = merge_request_from_env(env)
    except GitLabError as error:
        print(f"Euno impact analysis: {error}.", file=sys.stderr)
        return not_checked(str(error)).outcome
    comment, verdict = _checked(env, merge_request, artifacts)
    print(comment)
    if not env.get("GITLAB_TOKEN"):
        print("GITLAB_TOKEN is not set, so the report is only in this job log.", file=sys.stderr)
        return verdict.outcome
    try:
        if not gitlab.publish_comment(merge_request, env["GITLAB_TOKEN"], comment):
            print("A newer commit is on the merge request, so this result is not posted.", file=sys.stderr)
    except (GitLabError, requests.RequestException) as error:
        print(f"Could not comment on the merge request: {error}", file=sys.stderr)
    return verdict.outcome


def _github(env: dict[str, str], artifacts: DbtArtifacts | None = None) -> int:
    try:
        pull_request = pull_request_from_env(env)
    except GitHubError as error:
        print(f"::warning title=Euno impact analysis::{error}")
        return Outcome.PASSED
    comment, verdict = _checked(env, pull_request, artifacts)
    print(comment)
    for line in warning_annotations(list(verdict.important)):
        print(line)
    if verdict.outcome == Outcome.NOT_CHECKED:
        print(f"::warning title=Euno impact analysis::This change has not been checked: {'; '.join(verdict.reasons)}")
    if not env.get("GITHUB_TOKEN"):
        print("::warning title=Euno impact analysis::No GitHub token, so the report is only in this log.")
    else:
        try:
            if not github.publish_comment(pull_request, env["GITHUB_TOKEN"], comment):
                print("A newer commit is on the pull request, so this result is not posted.", file=sys.stderr)
        except (GitHubError, requests.RequestException) as error:
            print(f"::warning title=Euno impact analysis::Could not comment on the pull request: {error}")
    return Outcome.FAILED if verdict.outcome == Outcome.FAILED else Outcome.PASSED


def _checked(env: dict[str, str], change: MergeRequest | PullRequest,
             artifacts: DbtArtifacts | None) -> tuple[str, Verdict]:
    try:
        return run_change(env, change, artifacts)
    except (EunoApiError, SettingsError) as error:
        return _not_checked(str(error))
    except Exception as error:  # pylint: disable=broad-exception-caught
        # Any other failure is ours, not the change's: report it as not checked instead of failing the job.
        traceback.print_exc()
        return _not_checked(f"unexpected error ({type(error).__name__})")

if __name__ == "__main__":
    sys.exit(main())
