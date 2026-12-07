"""The code analysis report: which outputs a code change removes, changes or adds."""
import json
from dataclasses import dataclass, field
from enum import StrEnum


class ReportError(ValueError):
    """The report is missing or does not follow the expected format."""


class ChangeKind(StrEnum):
    REMOVED = "removed"
    CHANGED = "changed"
    ADDED = "added"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class Evidence:
    file: str
    line: int | None


@dataclass(frozen=True)
class OutputChange:
    kind: ChangeKind
    table: str | None
    database: str | None
    schema: str | None
    columns: tuple[str, ...] | None
    writer: str | None
    evidence: tuple[Evidence, ...]
    explanation: str

    @property
    def label(self) -> str:
        qualified = ".".join(part for part in (self.database, self.schema, self.table) if part)
        name = qualified or "an output the analysis could not name"
        return f"{name} ({', '.join(self.columns)})" if self.columns else name


@dataclass(frozen=True)
class AnalysisReport:
    changes: tuple[OutputChange, ...]
    summary: str = ""
    affecting: tuple[OutputChange, ...] = field(init=False)
    added: tuple[OutputChange, ...] = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "affecting", tuple(c for c in self.changes if c.kind != ChangeKind.ADDED))
        object.__setattr__(self, "added", tuple(c for c in self.changes if c.kind == ChangeKind.ADDED))


def parse_report(text: str) -> AnalysisReport:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise ReportError(f"The analysis result is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise ReportError("The analysis result must be a JSON object.")
    changes = []
    for kind in ChangeKind:
        items = data.get(kind.value, [])
        if not isinstance(items, list):
            raise ReportError(f'"{kind.value}" must be a list.')
        changes += [_parse_change(kind, item) for item in items]
    return AnalysisReport(changes=tuple(changes), summary=str(data.get("summary") or ""))


def _parse_change(kind: ChangeKind, item: object) -> OutputChange:
    if not isinstance(item, dict):
        raise ReportError(f'Every "{kind.value}" entry must be an object.')
    table = _optional_text(item.get("table"))
    if table is None and kind != ChangeKind.UNCERTAIN:
        raise ReportError(f'A "{kind.value}" entry has no table name.')
    columns = item.get("columns")
    return OutputChange(
        kind=kind,
        table=table,
        database=_optional_text(item.get("database")),
        schema=_optional_text(item.get("schema")),
        columns=tuple(str(c) for c in columns) if isinstance(columns, list) and columns else None,
        writer=_optional_text(item.get("writer")),
        evidence=tuple(_parse_evidence(e) for e in item.get("evidence") or [] if isinstance(e, dict)),
        explanation=str(item.get("explanation") or item.get("reason") or ""),
    )


def _parse_evidence(item: dict) -> Evidence:
    line = item.get("line")
    return Evidence(file=str(item.get("file") or ""), line=line if isinstance(line, int) else None)


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    return str(value).strip() or None
