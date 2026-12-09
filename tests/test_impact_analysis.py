import json

import pytest

from euno_impact.cli import app_url_for, run
from euno_impact.impact import Tiers
from euno_impact.matching import MatchMethod, TableDefaults, match_change, with_defaults
from euno_impact.report import ChangeKind, ReportError, parse_report
from euno_impact.verdict import Outcome
from tests.fake_euno import FakeEuno

ORDERS = {"uri": "sf.prod_dw.analytics.fct_orders", "name": "fct_orders", "type": "table",
          "database": "prod_dw", "database_schema": "analytics"}
ATTRIBUTION = {"uri": "sf.prod_dw.mkt_prod.campaign_attribution", "name": "campaign_attribution", "type": "table",
               "database": None, "database_schema": "mkt_prod"}
OTHER_ORDERS = {"uri": "sf.sandbox.raw.fct_orders", "name": "fct_orders", "type": "table",
                "database": "sandbox", "database_schema": "raw"}
JOB = {"uri": "openlineage.job.1", "name": "marketing_flow", "defines": [ATTRIBUTION["uri"]]}
CLOSE = "sf.prod_dw.finance.monthly_close"
AUDIENCE = "sf.prod_dw.crm.email_audience"
CRITICAL = "tags in ('critical')"


def report(**kinds) -> str:
    return json.dumps({kind: kinds.get(kind, []) for kind in ("removed", "changed", "added", "uncertain")})


def item(table, database=None, schema=None, writer=None, columns=None) -> dict:
    return {"table": table, "database": database, "schema": schema, "writer": writer, "columns": columns,
            "evidence": [{"file": "flows/x.py", "line": 3}], "explanation": "why"}


def fake(**overrides) -> FakeEuno:
    settings = {"tables": [ORDERS, ATTRIBUTION], "jobs": [JOB],
                "downstream": {ORDERS["uri"]: [CLOSE, AUDIENCE], ATTRIBUTION["uri"]: [AUDIENCE]},
                "tiers": {CRITICAL: {CLOSE}}}
    return FakeEuno(**(settings | overrides))


def test_parse_report_reads_every_kind():
    parsed = parse_report(report(removed=[item("FCT_ORDERS", "PROD_DW", "ANALYTICS", columns=["email"])],
                                 added=[item("NEW_TABLE")], uncertain=[{"table": None, "reason": "env var"}]))
    assert [c.kind for c in parsed.changes] == [ChangeKind.REMOVED, ChangeKind.ADDED, ChangeKind.UNCERTAIN]
    assert parsed.changes[0].label == "PROD_DW.ANALYTICS.FCT_ORDERS (email)"
    assert len(parsed.affecting) == 2


@pytest.mark.parametrize("text", ["not json", "[]", report(changed=[item(None)])])
def test_parse_report_rejects_malformed_results(text):
    with pytest.raises(ReportError):
        parse_report(text)


@pytest.mark.parametrize(("change", "expected_uri", "method"), [
    (item("FCT_ORDERS", "PROD_DW", "ANALYTICS"), ORDERS["uri"], MatchMethod.QUALIFIED_NAME),
    (item("CAMPAIGN_ATTRIBUTION", "PROD_DW", None, writer="flows.marketing.marketing_flow()"), ATTRIBUTION["uri"],
     MatchMethod.WRITER_JOB),
])
def test_matching_uses_the_strongest_available_evidence(change, expected_uri, method):
    match = match_change(fake(), parse_report(report(changed=[change])).changes[0])
    assert (match.resource["uri"], match.method) == (expected_uri, method)


@pytest.mark.parametrize(("change", "problem"), [
    (item("campaign_attribution"), "could not tell its database and schema"),
    (item("FCT_ORDERS", "SANDBOX", "ANALYTICS"), "no table in Euno has this database, schema and name"),
])
def test_a_table_name_alone_is_never_matched(change, problem):
    parsed = parse_report(report(changed=[change])).changes[0]
    match = match_change(fake(tables=[ORDERS, OTHER_ORDERS, ATTRIBUTION]), parsed)
    assert not match.resolved
    assert problem in match.problem


def test_critical_impact_fails_and_other_resources_are_only_counted():
    comment, verdict = run(report(changed=[item("FCT_ORDERS", "PROD_DW", "ANALYTICS")], added=[item("LTV")]),
                           fake(), Tiers(fail_on=CRITICAL), fail_on_unresolved=False)
    assert verdict.outcome == Outcome.FAILED
    assert "Critical resources affected (1" in comment
    assert "monthly_close" in comment and "1 other resources" in comment
    assert "**added** LTV" in comment


def test_without_tiers_every_affected_resource_is_reported_and_the_job_passes():
    comment, verdict = run(report(changed=[item("FCT_ORDERS", "PROD_DW", "ANALYTICS")]), fake(), Tiers(), False)
    assert verdict.outcome == Outcome.PASSED
    assert "Affected resources (2" in comment and "monthly_close" in comment and "email_audience" in comment


def test_unresolved_outputs_are_reported_and_fail_only_when_configured():
    text = report(removed=[item("UNKNOWN_TABLE")])
    comment, verdict = run(text, fake(), Tiers(fail_on=CRITICAL), fail_on_unresolved=False)
    assert verdict.outcome == Outcome.PASSED
    assert "Unknown is not the same as no impact" in comment
    _, strict = run(text, fake(), Tiers(fail_on=CRITICAL), fail_on_unresolved=True)
    assert strict.outcome == Outcome.FAILED


@pytest.mark.parametrize("kind", ["changed", "uncertain"])
def test_only_unmatched_removals_can_fail_the_job(kind):
    _, verdict = run(report(**{kind: [item("UNKNOWN_TABLE")]}), fake(), Tiers(), fail_on_unresolved=True)
    assert verdict.outcome == Outcome.PASSED


@pytest.mark.parametrize(("text", "client"), [
    (None, fake()),
    ("not json", fake()),
    (report(changed=[item("FCT_ORDERS", "PROD_DW", "ANALYTICS")]), fake(fail_with="Euno returned 500")),
])
def test_an_incomplete_analysis_is_not_checked_rather_than_failed(text, client):
    comment, verdict = run(text, client, Tiers(), fail_on_unresolved=False)
    assert verdict.outcome == Outcome.NOT_CHECKED
    assert "This change has not been checked." in comment


@pytest.mark.parametrize(("api_url", "app_url"), [
    ("https://api.app.euno.ai", "https://app.euno.ai"),
    ("https://api.app.eu.euno.ai/", "https://app.eu.euno.ai"),
    ("http://localhost:8000", "http://localhost:8000"),
])
def test_app_url_follows_the_api_region(api_url, app_url):
    assert app_url_for(api_url) == app_url


@pytest.mark.parametrize(("change", "expected"), [
    (item("FCT_ORDERS"), ORDERS["uri"]),
    (item("FCT_ORDERS", "SANDBOX", "RAW"), OTHER_ORDERS["uri"]),
])
def test_default_database_and_schema_fill_only_what_the_analysis_left_out(change, expected):
    defaults = TableDefaults(database="PROD_DW", schema="ANALYTICS")
    parsed = parse_report(report(changed=[change])).changes[0]
    match = match_change(fake(tables=[ORDERS, OTHER_ORDERS]), with_defaults(parsed, defaults))
    assert match.resource["uri"] == expected


def test_defaults_do_not_name_an_output_the_analysis_could_not_name():
    unnamed = parse_report(report(uncertain=[item(None)])).changes[0]
    assert with_defaults(unnamed, TableDefaults(database="PROD_DW", schema="ANALYTICS")).label == (
        "an output the analysis could not name")
