"""Euno's code analysis service: the built-in prompt, submitting it, and waiting for the result."""
import json
import time
from dataclasses import dataclass
from enum import StrEnum

from euno_impact.euno_client import EunoApiError, EunoClient

REQUEST_FORMAT_VERSION = "1"
POLL_INTERVAL_SECONDS = 10
MAX_CONSECUTIVE_POLL_ERRORS = 3

PROMPT = """You are reviewing a proposed change to a data pipeline repository before it is merged.
The proposed version is commit {commit} on the branch origin/{source}. The base is origin/{target}. Compare them
from their merge base with `git diff origin/{target}...{commit}`, so changes made only on the base are not
counted. Read the proposed files at that commit (for example `git show {commit}:path`), not at a later one.

List every warehouse table and column whose contents this change affects once it is deployed:
- removed: tables or columns the base writes and the proposed version no longer writes.
- changed: tables or columns both versions write, whose logic, filters, types or values may differ.
- added: tables or columns only the proposed version writes.
- uncertain: anything the change may affect that you could not confirm, with the reason.

Follow the change through everything it reaches: SQL, dbt models, Python, shared helpers called by changed code, and
configuration or environment defaults that changed code reads.

Deployment context from the CI job (may name the command line, environment variables or targets):
{context}

Rules:
- Name each table as it is in the warehouse when deployed: database, schema and table, resolved from configuration,
  profiles and defaults. Use null for any part you cannot determine and say why in the explanation.
- Keep confirmed findings separate from uncertain ones. Never leave out an output because it is uncertain: put it
  under "uncertain". Missing information is not a clean result.
- Cite the files and lines that support each finding.
- Do not run any code from the repository.

Return exactly one JSON object and no other text, in this format:
{{
  "summary": "one or two sentences on what the change does",
  "removed": [OUTPUT], "changed": [OUTPUT], "added": [OUTPUT], "uncertain": [OUTPUT]
}}
where OUTPUT is:
{{
  "database": "name or null", "schema": "name or null", "table": "name, or null only under uncertain",
  "columns": ["affected column names"] or null when the whole table is affected,
  "writer": "the job, flow or function that writes it, or null",
  "evidence": [{{"file": "path", "line": 12}}],
  "explanation": "what changes and why"
}}
"""


class AnalysisStatus(StrEnum):
    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


@dataclass(frozen=True)
class AnalysisRequest:
    repository_url: str
    source_branch: str
    source_commit: str
    target_branch: str
    deployment_context: str | None = None

    @property
    def prompt(self) -> str:
        return PROMPT.format(source=self.source_branch, commit=self.source_commit, target=self.target_branch,
                             context=self.deployment_context or "none")


@dataclass(frozen=True)
class AnalysisOutcome:
    analysis_id: str
    status: AnalysisStatus | None
    output: str | None = None
    failure_reason: str | None = None

    @property
    def problem(self) -> str | None:
        """Why the outcome has no usable result, or None when it has one."""
        if self.status is None:
            return ("the job stopped waiting for the code analysis, which may still be running. "
                    "Raise timeout_seconds if this happens often")
        if self.status != AnalysisStatus.COMPLETE:
            reason = f": {self.failure_reason}" if self.failure_reason else ""
            return f"the code analysis ended as {self.status}{reason}"
        if not self.output:
            return "the code analysis returned no output"
        return None


def run_analysis(client: EunoClient, request: AnalysisRequest, timeout_seconds: float) -> AnalysisOutcome:
    """Submit the analysis and poll it until it ends or timeout_seconds pass (status None)."""
    deadline = time.monotonic() + timeout_seconds
    analysis = client.submit_code_analysis({
        "request_format_version": REQUEST_FORMAT_VERSION,
        "repository_url": request.repository_url,
        "branch": request.source_branch,
        "prompt": request.prompt,
    })
    print(f"Code analysis {analysis['analysis_id']} started.", flush=True)
    errors = 0
    while analysis["status"] == AnalysisStatus.RUNNING:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return AnalysisOutcome(analysis_id=analysis["analysis_id"], status=None)
        time.sleep(min(POLL_INTERVAL_SECONDS, remaining))
        try:
            analysis = client.get_code_analysis(analysis["analysis_id"])
            errors = 0
        except EunoApiError as error:
            # The analysis keeps running on Euno's side, so one failed status check is not a result.
            errors += 1
            if errors >= MAX_CONSECUTIVE_POLL_ERRORS:
                raise
            print(f"Could not check the code analysis, retrying: {error}", flush=True)
    return AnalysisOutcome(
        analysis_id=analysis["analysis_id"],
        status=AnalysisStatus(analysis["status"]),
        output=analysis.get("output"),
        failure_reason=analysis.get("failure_reason"),
    )


def extract_json(output: str) -> str:
    """The JSON object in the agent's answer, which may be wrapped in a Markdown code fence or a sentence."""
    start, end = output.find("{"), output.rfind("}")
    if start == -1 or end < start:
        return output
    candidate = output[start:end + 1]
    try:
        json.loads(candidate)
    except json.JSONDecodeError:
        return output
    return candidate
