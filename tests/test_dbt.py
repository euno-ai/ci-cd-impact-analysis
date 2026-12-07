import dataclasses
import json
from pathlib import Path

import pytest

from euno_impact.cli import run_dbt
from euno_impact.dbt import DbtArtifacts
from euno_impact.impact import Tiers
from euno_impact.verdict import Outcome
from tests.fake_euno import QUOTED

PROJECT = "jaffle_shop"
CUSTOMERS_SQL = "select customer_id, customer_name, lifetime_spend from {{ ref('stg_customers') }}"
CUSTOMERS = {"uri": "bigquery.prod.marts.customers", "name": "customers", "type": "table", "database": "prod",
             "database_schema": "marts"}
ORDERS = {"uri": "bigquery.prod.marts.orders", "name": "orders", "type": "table", "database": "prod",
          "database_schema": "marts"}
SNOWFLAKE_CUSTOMERS = {"uri": "snowflake.acct.prod.marts.customers", "name": "customers", "type": "table",
                       "database": "PROD", "database_schema": "MARTS"}
DASHBOARD = "looker.dashboard.revenue"
CRITICAL = "tags in ('critical')"


@dataclasses.dataclass
class FakeDbtEuno:
    """Answers the queries the dbt comparison and impact analysis send."""

    models: list[dict]
    tables: list[dict]
    columns: list[dict]
    downstream: dict[str, list[str]]
    tiers: dict[str, set[str]] = dataclasses.field(default_factory=dict)

    def search(self, eql: str, properties: list[str]) -> list[dict]:
        if eql.startswith("type = 'dbt_model'"):
            return [m for m in self.models if f"dbt_project = '{PROJECT}'" in eql]
        if "type = 'column'" in eql:
            return [c for c in self.columns if c["parent_container"] in _quoted(eql)]
        return [t for t in self.tables if t["uri"] in _quoted(eql)]

    def search_uris(self, uris: list[str], eql: str) -> set[str]:
        return set(uris) & self.tiers.get(eql, set())

    def impacted_resources(self, anchor_uri: str) -> list[dict]:
        return [{"uri": uri, "name": uri.rsplit(".", 1)[-1], "type": "looker_dashboard"}
                for uri in self.downstream.get(anchor_uri, [])]

    def resource_url(self, uri: str) -> str:
        return f"https://app.example/r/{uri}"

    def search_url(self, eql: str) -> str:
        return "https://app.example/search"


def _quoted(eql: str) -> set[str]:
    return set(QUOTED.findall(eql))


def model(name: str, raw_code: str = CUSTOMERS_SQL, defines: tuple[str, ...] = ()) -> dict:
    return {"uri": f"dbt.{PROJECT}.model.{PROJECT}.{name}", "unique_id": f"model.{PROJECT}.{name}", "name": name,
            "raw_code": raw_code, "defines": list(defines), "dbt_materialization_strategy": "table",
            "source_path": f"models/{name}.sql"}


def column(table: dict, name: str) -> dict:
    return {"uri": f"{table['uri']}.column.{name}", "name": name, "type": "column", "parent_container": table["uri"]}


def euno(**overrides) -> FakeDbtEuno:
    settings = {
        "models": [model("customers", defines=(CUSTOMERS["uri"], "looker.explore.customers")),
                   model("orders", raw_code="select 1", defines=(ORDERS["uri"],))],
        "tables": [CUSTOMERS, ORDERS],
        "columns": [column(CUSTOMERS, c) for c in ("customer_id", "customer_name", "lifetime_spend")],
        "downstream": {f"{CUSTOMERS['uri']}.column.lifetime_spend": [DASHBOARD], ORDERS["uri"]: [DASHBOARD],
                       CUSTOMERS["uri"]: [DASHBOARD]},
    }
    return FakeDbtEuno(**(settings | overrides))


def node(name: str, raw_code: str, alias: str | None = None, materialized: str = "table") -> dict:
    return {"resource_type": "model", "package_name": PROJECT, "name": name, "alias": alias or name,
            "raw_code": raw_code, "original_file_path": f"models/{name}.sql", "config": {"materialized": materialized}}


def write_build(tmp_path: Path, nodes: dict[str, dict], columns: dict[str, list[str]]) -> tuple[Path, Path]:
    """Artifacts as a staging build writes them: staging names, upper-case columns on some warehouses."""
    manifest = {"metadata": {"project_name": PROJECT, "adapter_type": "bigquery"},
                "nodes": {f"model.{PROJECT}.{name}": spec for name, spec in nodes.items()}}
    catalog = {"nodes": {f"model.{PROJECT}.{name}": {"columns": {c.upper(): {"name": c.upper()} for c in cols}}
                         for name, cols in columns.items()}}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "catalog.json").write_text(json.dumps(catalog))
    return tmp_path / "manifest.json", tmp_path / "catalog.json"


def run_build(tmp_path: Path, client: FakeDbtEuno, nodes: dict, columns: dict, tiers: Tiers = Tiers(),
              fail_on_unresolved: bool = False):
    manifest, catalog = write_build(tmp_path, nodes, columns)
    return run_dbt(DbtArtifacts(manifest=manifest, catalog=catalog), client, tiers=tiers,
                   fail_on_unresolved=fail_on_unresolved)


UNCHANGED = {"customers": node("customers", CUSTOMERS_SQL), "orders": node("orders", "select 1")}
ALL_COLUMNS = {"customers": ["customer_id", "customer_name", "lifetime_spend"], "orders": ["order_id"]}


@pytest.mark.parametrize(("nodes", "columns", "expected"), [
    (UNCHANGED, ALL_COLUMNS, []),
    (UNCHANGED | {"customers": node("customers", f"  {CUSTOMERS_SQL}\n")}, ALL_COLUMNS, []),
    (UNCHANGED, ALL_COLUMNS | {"customers": ["customer_id", "customer_name"]},
     ["**removed** prod.marts.customers (lifetime_spend): matched to [lifetime_spend]"]),
    ({"customers": node("customers", CUSTOMERS_SQL)}, ALL_COLUMNS,
     ["**removed** prod.marts.orders: matched to [orders]", "the model is no longer in the project"]),
    (UNCHANGED | {"orders": node("orders", "select 2")}, ALL_COLUMNS,
     ["**changed** prod.marts.orders: matched to [orders]", "its values may change"]),
    (UNCHANGED | {"orders": node("orders", "select 1", alias="orders_v2")}, ALL_COLUMNS,
     ["**removed** prod.marts.orders", "the model now builds orders_v2 instead"]),
    (UNCHANGED | {"returns": node("returns", "select 3")}, ALL_COLUMNS | {"returns": ["id"]},
     ["**added** returns: a new output"]),
], ids=["unchanged", "whitespace-only", "removed-column", "removed-model", "changed-code", "renamed", "added-model"])
def test_a_build_is_compared_with_the_production_models_in_euno(tmp_path, nodes, columns, expected):
    comment, verdict = run_build(tmp_path, euno(), nodes, columns)

    assert verdict.outcome == Outcome.PASSED
    changes = comment.split("### What this change does to its outputs")[1]
    assert all(text in changes for text in expected), changes
    if not expected:
        assert "**" not in changes
    assert f"dbt project {PROJECT} in Euno, as of Euno's last crawl" in comment


def test_a_removed_column_fails_through_its_own_lineage(tmp_path):
    comment, verdict = run_build(tmp_path, euno(tiers={CRITICAL: {DASHBOARD}}), UNCHANGED,
                                 ALL_COLUMNS | {"customers": ["customer_id", "customer_name"]}, Tiers(fail_on=CRITICAL))

    assert verdict.outcome == Outcome.FAILED
    assert "through prod.marts.customers (lifetime_spend)" in comment


@pytest.mark.parametrize(("client", "columns", "fail_on_unresolved", "outcome", "problem"), [
    (euno(tables=[ORDERS]), ALL_COLUMNS, False, Outcome.PASSED,
     "**uncertain** customers: not matched, Euno has no production bigquery table for this model, so its "
     "columns were not compared"),
    (euno(models=[model("customers", defines=(CUSTOMERS["uri"], SNOWFLAKE_CUSTOMERS["uri"])),
                  model("orders", raw_code="select 1", defines=(ORDERS["uri"],))],
          tables=[CUSTOMERS, SNOWFLAKE_CUSTOMERS, ORDERS]), ALL_COLUMNS, False, Outcome.PASSED, None),
    (euno(), {"orders": ["order_id"]}, False, Outcome.PASSED,
     "the staging build has no catalog entry for this model, so its columns were not compared"),
    (euno(models=[model("customers", raw_code=None, defines=(CUSTOMERS["uri"],)),
                  model("orders", raw_code="select 1", defines=(ORDERS["uri"],))]), ALL_COLUMNS, False,
     Outcome.PASSED, "Euno has no code for this model, so a change to its logic was not checked"),
], ids=["no-production-table", "same-model-on-two-warehouses", "not-in-catalog", "no-code-in-euno"])
def test_what_cannot_be_compared_is_reported_as_unknown(tmp_path, client, columns, fail_on_unresolved, outcome,
                                                         problem):
    comment, verdict = run_build(tmp_path, client, UNCHANGED, columns, fail_on_unresolved=fail_on_unresolved)

    assert verdict.outcome == outcome
    if problem:
        assert problem in comment
        assert "Unknown is not the same as no impact" in comment
    else:
        assert "not matched" not in comment


def test_a_removed_model_without_a_production_table_can_fail_the_job(tmp_path):
    _, verdict = run_build(tmp_path, euno(tables=[CUSTOMERS]), {"customers": node("customers", CUSTOMERS_SQL)},
                           ALL_COLUMNS, fail_on_unresolved=True)

    assert verdict.outcome == Outcome.FAILED
    assert verdict.reasons == ("1 removed outputs could not be matched to Euno",)


def test_missing_artifacts_are_not_checked(tmp_path):
    artifacts = DbtArtifacts(manifest=tmp_path / "manifest.json", catalog=tmp_path / "catalog.json")
    comment, verdict = run_dbt(artifacts, euno(), tiers=Tiers(), fail_on_unresolved=False)

    assert verdict.outcome == Outcome.NOT_CHECKED
    assert "The dbt manifest is missing" in comment


@pytest.mark.parametrize("other", [
    model("dbt_utils_helper") | {"unique_id": "model.dbt_utils.dbt_utils_helper"},
    model("snowflake_only", defines=(SNOWFLAKE_CUSTOMERS["uri"],)),
], ids=["installed-package-model", "model-built-on-another-warehouse"])
def test_models_that_are_not_this_builds_are_not_reported_as_removed(tmp_path, other):
    client = euno(tables=[CUSTOMERS, ORDERS, SNOWFLAKE_CUSTOMERS])
    client.models = client.models + [other]

    comment, _ = run_build(tmp_path, client, UNCHANGED, ALL_COLUMNS)

    assert other["name"] not in comment
