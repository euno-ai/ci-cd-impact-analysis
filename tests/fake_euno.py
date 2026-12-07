"""An in-memory stand-in for EunoClient that understands the queries this package sends."""
import re

from euno_impact.euno_client import EunoApiError

QUOTED = re.compile(r"'((?:[^'\\]|\\.)*)'")


class FakeEuno:
    def __init__(self, tables: list[dict], jobs: list[dict] | None = None, downstream: dict | None = None,
                 tiers: dict | None = None, fail_with: str | None = None):
        self.tables = tables
        self.jobs = jobs or []
        self.downstream = downstream or {}
        self.tiers = tiers or {}
        self.fail_with = fail_with

    def search(self, eql: str, properties: list[str]) -> list[dict]:
        self._maybe_fail()
        if "openlineage_job" in eql:
            return [job for job in self.jobs if job["name"] in _values(eql, "name")]
        candidates = self.tables
        if eql.startswith("uri in ("):
            candidates = [t for t in candidates if t["uri"] in _values(eql, "uri")]
        if "database_schema in (" in eql:
            candidates = [t for t in candidates if t["database_schema"] in _values(eql, "database_schema")
                          and t["database"] in _values(eql, "database")]
        return [t for t in candidates if t["name"] in _values(eql, "name")]

    def search_uris(self, uris: list[str], eql: str) -> set[str]:
        self._maybe_fail()
        return set(uris) & self.tiers.get(eql, set())

    def impacted_resources(self, anchor_uri: str) -> list[dict]:
        self._maybe_fail()
        return [{"uri": uri, "name": uri.rsplit(".", 1)[-1], "type": "table"}
                for uri in self.downstream.get(anchor_uri, [])]

    def resource_url(self, uri: str) -> str:
        return f"https://app.example/r/{uri}"

    def search_url(self, eql: str) -> str:
        return "https://app.example/search"

    def _maybe_fail(self):
        if self.fail_with:
            raise EunoApiError(self.fail_with)


def _values(eql: str, prop: str) -> set[str]:
    clause = re.search(rf"(?<![a-z_]){prop} in \(([^)]*)\)", eql)
    return {value.replace("\\'", "'") for value in QUOTED.findall(clause.group(1))} if clause else set()
