"""Match each output named in the analysis report to the Euno table it refers to.

Strongest evidence first: the fully qualified name, then the pipeline job that writes the table (its
`defines` relationship, from OpenLineage). A table name alone is never enough, even when only one table in Euno
has it: the real table may simply be missing from Euno. An output that matches nothing, or several tables, is
unresolved and never counts as "no impact".
"""
from dataclasses import dataclass, replace
from enum import StrEnum

from euno_impact.euno_client import EunoClient, eql_string, uri_in_clause
from euno_impact.report import OutputChange

TABLE_PROPERTIES = ["uri", "name", "type", "database", "database_schema"]
MAX_LISTED_CANDIDATES = 5


@dataclass(frozen=True)
class TableDefaults:
    """The job's fallback database and schema, for outputs whose database or schema the analysis could not tell."""

    database: str | None = None
    schema: str | None = None


def with_defaults(change: OutputChange, defaults: TableDefaults) -> OutputChange:
    """Fill only what the analysis left out: a database or schema it identified is never overridden, and an output it
    could not name gets none, since the defaults alone would read like a table name."""
    if change.table is None:
        return change
    return replace(change, database=change.database or defaults.database, schema=change.schema or defaults.schema)


class MatchMethod(StrEnum):
    QUALIFIED_NAME = "fully qualified name"
    WRITER_JOB = "the pipeline job that writes it"
    DBT_MODEL = "its dbt model"


@dataclass(frozen=True)
class Match:
    change: OutputChange
    resource: dict | None
    method: MatchMethod | None = None
    problem: str = ""

    @property
    def resolved(self) -> bool:
        return self.resource is not None


def match_change(client: EunoClient, change: OutputChange) -> Match:
    if change.table is None:
        return Match(change, None, problem="the analysis could not name this output")
    qualified = []
    if change.database and change.schema:
        qualified = client.search(f"type = 'table' and {_name_clause(change.table)} and "
                                  f"database_schema in ({_case_variants(change.schema)}) and "
                                  f"database in ({_case_variants(change.database)})", TABLE_PROPERTIES)
        if len(qualified) == 1:
            return Match(change, qualified[0], MatchMethod.QUALIFIED_NAME)
    if change.writer:
        written = _tables_written_by(client, _job_name(change.writer), change.table)
        if len(written) == 1:
            return Match(change, written[0], MatchMethod.WRITER_JOB)
    if not (change.database and change.schema):
        return Match(change, None, problem="the analysis could not tell its database and schema")
    if qualified:
        listed = ", ".join(r["uri"] for r in qualified[:MAX_LISTED_CANDIDATES])
        return Match(change, None, problem=f"{len(qualified)} tables in Euno have this database, schema and name "
                                           f"({listed})")
    return Match(change, None, problem="no table in Euno has this database, schema and name")


def _tables_written_by(client: EunoClient, job_name: str, table: str) -> list[dict]:
    jobs = client.search(f"type = 'openlineage_job' and {_name_clause(job_name)}", ["uri", "defines"])
    defined = sorted({uri for job in jobs for uri in job.get("defines") or []})
    if not defined:
        return []
    return client.search(f"{uri_in_clause(defined)} and {_name_clause(table)}", TABLE_PROPERTIES)


def _job_name(writer: str) -> str:
    """The flow or function name from a writer such as `flows.orders.orders_flow()`."""
    return writer.split("(")[0].rsplit(".", 1)[-1].strip()


def _name_clause(name: str) -> str:
    return f"name in ({_case_variants(name)})"


def _case_variants(value: str) -> str:
    return ", ".join(eql_string(variant) for variant in dict.fromkeys((value, value.lower(), value.upper())))
