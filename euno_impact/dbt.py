"""dbt impact analysis: compare a proposed build's artifacts with the production models Euno has.

The proposed manifest and catalog come from a build against staging, so their databases and schemas are staging
names. Models are matched to Euno by their dbt unique ID instead, and Euno gives each model's production table (its
`defines`) and that table's columns. Euno's side is as of its last crawl of the production project.
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path

from euno_impact.euno_client import EunoClient, eql_string, uri_in_clause
from euno_impact.matching import Match, MatchMethod
from euno_impact.report import AnalysisReport, ChangeKind, Evidence, OutputChange

MODEL_PROPERTIES = ["uri", "unique_id", "name", "raw_code", "defines", "dbt_materialization_strategy", "source_path"]
TABLE_PROPERTIES = ["uri", "name", "type", "database", "database_schema"]
COLUMN_PROPERTIES = ["uri", "name", "type", "parent_container"]
URIS_PER_QUERY = 100
# Models without a table of their own, so nothing downstream reads them directly.
NO_TABLE_MATERIALIZATIONS = ("ephemeral",)


class ArtifactError(ValueError):
    """The dbt artifacts are missing or not in the expected format."""


@dataclass(frozen=True)
class DbtArtifacts:
    manifest: Path
    catalog: Path


@dataclass(frozen=True)
class ProposedModel:
    unique_id: str
    name: str
    alias: str
    raw_code: str
    path: str
    columns: frozenset[str] | None
    """Lowercased column names from the catalog, or None when the build left the model out of the catalog."""


@dataclass(frozen=True)
class ProposedBuild:
    project: str
    adapter: str
    models: dict[str, ProposedModel]


@dataclass(frozen=True)
class BaselineModel:
    unique_id: str
    name: str
    raw_code: str | None
    path: str
    table: dict | None
    columns: dict[str, dict]
    """The production table's columns by lowercased name."""
    problem: str = ""


@dataclass(frozen=True)
class DbtComparison:
    report: AnalysisReport
    matches: list[Match]


def load_build(artifacts: DbtArtifacts) -> ProposedBuild:
    manifest = _read_json(artifacts.manifest, "manifest")
    catalog = _read_json(artifacts.catalog, "catalog")
    metadata = manifest.get("metadata") or {}
    project, adapter = metadata.get("project_name"), metadata.get("adapter_type")
    if not project or not adapter:
        raise ArtifactError("The manifest names no project or adapter. Build it with dbt 1.6 or later.")
    catalog_nodes = catalog.get("nodes") or {}
    models = {}
    for unique_id, node in (manifest.get("nodes") or {}).items():
        if (node.get("resource_type") != "model" or node.get("package_name") != project
                or (node.get("config") or {}).get("materialized") in NO_TABLE_MATERIALIZATIONS):
            continue
        cataloged = catalog_nodes.get(unique_id)
        models[unique_id] = ProposedModel(
            unique_id=unique_id, name=node["name"], alias=node.get("alias") or node["name"],
            raw_code=node.get("raw_code") or node.get("raw_sql") or "", path=node.get("original_file_path") or "",
            columns=frozenset(c.lower() for c in cataloged.get("columns") or {}) if cataloged else None)
    return ProposedBuild(project=project, adapter=adapter, models=models)


def load_baseline(client: EunoClient, build: ProposedBuild) -> dict[str, BaselineModel]:
    """Euno's production models of the same project, with their tables on the build's warehouse."""
    found = client.search(f"type = 'dbt_model' and dbt_project = {eql_string(build.project)}", MODEL_PROPERTIES)
    # The project's own models: Euno also lists the models of installed packages (such as dbt_utils) under it.
    own = f"model.{build.project}."
    models = [m for m in found if (m.get("unique_id") or "").startswith(own)
              and m.get("dbt_materialization_strategy") not in NO_TABLE_MATERIALIZATIONS]
    # A model can define several resources (a table and a BI explore), so keep only the tables.
    defined = sorted({uri for m in models for uri in m.get("defines") or []})
    tables = {t["uri"]: t for t in _search_uris(client, uris=defined, eql="type = 'table'",
                                                 properties=TABLE_PROPERTIES)}
    on_warehouse = {uri: table for uri, table in tables.items() if uri.startswith(f"{build.adapter}.")}
    columns: dict[str, dict[str, dict]] = {}
    for column in _search_parents(client, sorted(on_warehouse)):
        columns.setdefault(column["parent_container"], {})[column["name"].lower()] = column
    baseline = {}
    for model in models:
        model_tables = [uri for uri in model.get("defines") or [] if uri in tables]
        candidates = [on_warehouse[uri] for uri in model_tables if uri in on_warehouse]
        if model_tables and not candidates:
            # Built only on another warehouse: the same project built elsewhere, which Euno can file under the same
            # dbt project.
            continue
        table = candidates[0] if len(candidates) == 1 else None
        problem = "" if table else (f"Euno has {len(candidates)} production tables for this model" if candidates else
                                    f"Euno has no production {build.adapter} table for this model")
        baseline[model["unique_id"]] = BaselineModel(
            unique_id=model["unique_id"], name=model.get("name") or model["unique_id"],
            raw_code=model.get("raw_code"), path=model.get("source_path") or "", table=table,
            columns=columns.get(table["uri"], {}) if table else {}, problem=problem)
    return baseline


def compare(build: ProposedBuild, baseline: dict[str, BaselineModel]) -> DbtComparison:
    changes: list[OutputChange] = []
    matches: list[Match] = []
    for unique_id in sorted(set(build.models) | set(baseline)):
        proposed, current = build.models.get(unique_id), baseline.get(unique_id)
        if current is None:
            changes.append(_change(ChangeKind.ADDED, proposed.alias, proposed.path, "a new model"))
        elif proposed is None:
            matches.append(_table_match(ChangeKind.REMOVED, current, "the model is no longer in the project"))
        else:
            matches += _compare_model(proposed, current)
    changes += [m.change for m in matches]
    return DbtComparison(report=AnalysisReport(changes=tuple(changes)), matches=matches)


def _compare_model(proposed: ProposedModel, current: BaselineModel) -> list[Match]:
    if current.table and proposed.alias.lower() != current.table["name"].lower():
        return [_table_match(ChangeKind.REMOVED, current, f"the model now builds {proposed.alias} instead")]
    matches = []
    if proposed.columns is None:
        matches.append(_unknown(current, "the staging build has no catalog entry for this model, so its columns "
                                         "were not compared"))
    elif current.table is None:
        matches.append(_unknown(current, f"{current.problem}, so its columns were not compared"))
    else:
        removed = sorted(set(current.columns) - proposed.columns)
        matches += [_column_match(current, current.columns[name]) for name in removed]
    if current.raw_code is None:
        matches.append(_unknown(current, "Euno has no code for this model, so a change to its logic was not checked"))
    elif _normalized(proposed.raw_code) != _normalized(current.raw_code):
        matches.append(_table_match(ChangeKind.CHANGED, current, "the model's code changed, so its values may change"))
    return matches


def _table_match(kind: ChangeKind, model: BaselineModel, explanation: str) -> Match:
    change = _model_change(kind, model, explanation)
    if model.table is None:
        return Match(change, None, problem=model.problem)
    return Match(change, model.table, MatchMethod.DBT_MODEL)


def _column_match(model: BaselineModel, column: dict) -> Match:
    change = _model_change(ChangeKind.REMOVED, model, "the column is not in the staging build",
                           columns=(column["name"],))
    return Match(change, column, MatchMethod.DBT_MODEL)


def _unknown(model: BaselineModel, explanation: str) -> Match:
    return Match(_model_change(ChangeKind.UNCERTAIN, model, explanation), None, problem=explanation)


def _model_change(kind: ChangeKind, model: BaselineModel, explanation: str, *,
                  columns: tuple[str, ...] | None = None) -> OutputChange:
    table = model.table or {}
    return OutputChange(kind=kind, table=table.get("name") or model.name, database=table.get("database"),
                        schema=table.get("database_schema"), columns=columns, writer=None,
                        evidence=(Evidence(file=model.path, line=None),) if model.path else (),
                        explanation=explanation)


def _change(kind: ChangeKind, table: str, path: str, explanation: str) -> OutputChange:
    return OutputChange(kind=kind, table=table, database=None, schema=None, columns=None, writer=None,
                        evidence=(Evidence(file=path, line=None),) if path else (), explanation=explanation)


def _normalized(code: str) -> str:
    """Whitespace-only edits don't change what a model builds."""
    return re.sub(r"\s+", " ", code).strip()


def _search_uris(client: EunoClient, *, uris: list[str], eql: str, properties: list[str]) -> list[dict]:
    found = []
    for start in range(0, len(uris), URIS_PER_QUERY):
        found += client.search(f"{uri_in_clause(uris[start:start + URIS_PER_QUERY])} and {eql}", properties)
    return found


def _search_parents(client: EunoClient, table_uris: list[str]) -> list[dict]:
    found = []
    for start in range(0, len(table_uris), URIS_PER_QUERY):
        parents = ", ".join(eql_string(u) for u in table_uris[start:start + URIS_PER_QUERY])
        found += client.search(f"type = 'column' and parent_container in ({parents})", COLUMN_PROPERTIES)
    return found


def _read_json(path: Path, label: str) -> dict:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError as error:
        raise ArtifactError(f"The dbt {label} is missing at {path}") from error
    except json.JSONDecodeError as error:
        raise ArtifactError(f"The dbt {label} at {path} is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise ArtifactError(f"The dbt {label} at {path} is not a JSON object")
    return data
