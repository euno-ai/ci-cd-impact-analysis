"""The job's outcome: passed, failed, or not checked because the analysis could not be completed.

Not checked does not fail the job, but it is never reported as a clean result: it exits with its own code, which
the GitLab job template allows to fail, so the job shows as passed with a warning.
"""
from dataclasses import dataclass
from enum import IntEnum

from euno_impact.impact import ImpactResult
from euno_impact.matching import Match
from euno_impact.report import ChangeKind


class Outcome(IntEnum):
    """Also the process exit code."""

    PASSED = 0
    FAILED = 1
    NOT_CHECKED = 3


@dataclass(frozen=True)
class Verdict:
    outcome: Outcome
    reasons: tuple[str, ...]
    important: tuple[str, ...] = ()
    """Names of the affected resources warn_on_impact_to_eql selects, for GitHub's warning annotations."""


def decide(impact: ImpactResult, matches: list[Match], fail_on_unresolved: bool) -> Verdict:
    reasons = []
    if impact.critical:
        reasons.append(f"{len(impact.critical)} critical resources are affected")
    unmatched_removals = [m for m in matches if not m.resolved and m.change.kind == ChangeKind.REMOVED]
    if fail_on_unresolved and unmatched_removals:
        reasons.append(f"{len(unmatched_removals)} removed outputs could not be matched to Euno")
    important = tuple(sorted(impact.affected[uri].resource.get("name") or uri for uri in impact.warning))
    return Verdict(outcome=Outcome.FAILED if reasons else Outcome.PASSED, reasons=tuple(reasons), important=important)


def not_checked(reason: str) -> Verdict:
    return Verdict(outcome=Outcome.NOT_CHECKED, reasons=(reason,))
