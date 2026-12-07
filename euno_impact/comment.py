"""The merge request or pull request comment, in Markdown."""
from euno_impact.euno_client import EunoClient, uri_in_clause
from euno_impact.impact import ImpactResult, Tiers
from euno_impact.matching import Match
from euno_impact.report import AnalysisReport
from euno_impact.verdict import Outcome, Verdict

MAX_LISTED_RESOURCES = 25
HEADING = "## Euno impact analysis"
# Finds this job's earlier comment, to edit it instead of adding another.
COMMENT_MARKER = "<!-- euno-impact-analysis -->"
WORD_JOINER = "\u2060"


def plain(text: str) -> str:
    """Text the analysis wrote, made inert: no @mentions that notify people, and no HTML."""
    return text.replace("@", f"@{WORD_JOINER}").replace("<", "&lt;").replace(">", "&gt;")


def render(client: EunoClient, report: AnalysisReport, matches: list[Match], impact: ImpactResult,
           verdict: Verdict, tiers: Tiers) -> str:
    lines = [HEADING, "", _status_line(verdict, impact), ""]
    lines += _resource_section(client, impact, impact.critical, "Critical resources affected", tiers.fail_on)
    lines += _resource_section(client, impact, impact.warning, "Important resources affected", tiers.warn_on)
    lines += _resource_section(client, impact, impact.noteworthy, "Resources to review", tiers.comment_on)
    if not tiers.any_set:
        lines += _resource_section(client, impact, impact.other, "Affected resources", None)
    elif impact.other:
        uris = sorted(impact.other)
        lines += [f"Also affected: {len(uris)} other resources "
                  f"([open in Euno]({client.search_url(uri_in_clause(uris))})).", ""]
    lines += ["### What this change does to its outputs"]
    lines += [_change_line(client, match) for match in matches]
    lines += [f"- **added** {plain(change.label)}: a new output, so nothing depends on it yet."
              for change in report.added]
    unresolved = [m for m in matches if not m.resolved]
    if unresolved:
        lines += ["", f"The impact of {len(unresolved)} outputs is unknown because they could not be matched to "
                      f"Euno. Unknown is not the same as no impact."]
    return "\n".join(lines) + "\n"


def render_not_checked(verdict: Verdict) -> str:
    return "\n".join([HEADING, "", "**Impact analysis could not be completed. This change has not been checked.**",
                      "", f"Reason: {'; '.join(verdict.reasons)}.", ""]) + "\n"


def _status_line(verdict: Verdict, impact: ImpactResult) -> str:
    outcome = "Failed" if verdict.outcome == Outcome.FAILED else "Passed"
    reasons = f": {'; '.join(verdict.reasons)}" if verdict.reasons else ""
    return f"**{outcome}**{reasons}. {len(impact.affected)} downstream resources are affected."


def _resource_section(client: EunoClient, impact: ImpactResult, uris: set[str], title: str,
                      eql: str | None) -> list[str]:
    if not uris:
        return []
    ordered = sorted(uris)
    link = client.search_url(f"{uri_in_clause(ordered)} and ({eql})" if eql else uri_in_clause(ordered))
    lines = [f"### {title} ({len(ordered)}, [open in Euno]({link}))"] + ([f"Matching `{eql}`."] if eql else []) + [""]
    for uri in ordered[:MAX_LISTED_RESOURCES]:
        entry = impact.affected[uri]
        causes = ", ".join(sorted({plain(m.change.label) for m in entry.caused_by}))
        name = entry.resource.get("name") or uri
        lines.append(f"- [{name}]({client.resource_url(uri)}) ({entry.resource.get('type')}), through {causes}")
    if len(ordered) > MAX_LISTED_RESOURCES:
        lines.append(f"- and {len(ordered) - MAX_LISTED_RESOURCES} more")
    return lines + [""]


def _change_line(client: EunoClient, match: Match) -> str:
    change = match.change
    if match.resolved:
        uri = match.resource["uri"]
        target = f"[{match.resource.get('name') or uri}]({client.resource_url(uri)})"
        status = f"matched to {target} by {match.method}"
    else:
        status = f"not matched, {plain(match.problem)}"
    return f"- **{change.kind}** {plain(change.label)}: {status}. {plain(change.explanation)}".rstrip()
