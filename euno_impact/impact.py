"""Downstream impact of the matched outputs, grouped by the customer's EQL tiers."""
from dataclasses import dataclass, field

from euno_impact.euno_client import EunoClient
from euno_impact.matching import Match


@dataclass(frozen=True)
class Tiers:
    """Customer EQL settings. All optional: with none set, every affected resource is reported."""

    fail_on: str | None = None
    warn_on: str | None = None
    comment_on: str | None = None

    @property
    def any_set(self) -> bool:
        return bool(self.fail_on or self.warn_on or self.comment_on)


@dataclass
class AffectedResource:
    resource: dict
    caused_by: list[Match] = field(default_factory=list)


@dataclass(frozen=True)
class ImpactResult:
    affected: dict[str, AffectedResource]
    critical: set[str]
    warning: set[str]
    noteworthy: set[str]

    @property
    def other(self) -> set[str]:
        return set(self.affected) - self.critical - self.warning - self.noteworthy


def analyze_impact(client: EunoClient, matches: list[Match], tiers: Tiers) -> ImpactResult:
    affected: dict[str, AffectedResource] = {}
    for match in matches:
        if not match.resolved:
            continue
        for resource in client.impacted_resources(match.resource["uri"]):
            entry = affected.setdefault(resource["uri"], AffectedResource(resource))
            entry.caused_by.append(match)
    uris = sorted(affected)
    critical = _matching(client, uris, tiers.fail_on)
    warning = _matching(client, uris, tiers.warn_on) - critical
    noteworthy = _matching(client, uris, tiers.comment_on) - critical - warning
    return ImpactResult(affected=affected, critical=critical, warning=warning, noteworthy=noteworthy)


def _matching(client: EunoClient, uris: list[str], eql: str | None) -> set[str]:
    return client.search_uris(uris, eql) if uris and eql else set()
