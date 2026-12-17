"""Inspect a stored procedure: parameters, tables it reads and writes, and risks.

The inspection combines catalog metadata (on SQL Server,
``sys.dm_sql_referenced_entities``) with a light static analysis of the procedure
text. The engine-specific queries and rules live in the database backend. Neither is perfect on its
own, so sprocguard uses both and tells the user where the picture may be
incomplete (dynamic SQL, for example).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from .backends import SQL_SERVER, Backend, backend_for
from .backends.sqlserver import strip_comments_and_strings
from .backends.sqlserver import type_decl as type_decl  # re-exported
from .db import Database

# --------------------------------------------------------------------------------------
# Names and types
# --------------------------------------------------------------------------------------


def quote_name(*parts: str) -> str:
    """Return a safely bracketed, dot-separated SQL Server name."""
    return ".".join("[" + part.replace("]", "]]") + "]" for part in parts)


# --------------------------------------------------------------------------------------
# Static analysis
# --------------------------------------------------------------------------------------


_PG_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def _pg_precedes_body(out: list[str]) -> bool:
    """Return True when the output so far ends with a keyword introducing a PG body."""
    tail = "".join(out).rstrip()
    if not tail:
        return False
    m = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\Z", tail)
    if not m:
        return False
    word = m.group(1).upper()
    if word in ("AS", "DO"):
        return True
    # Handle `DO LANGUAGE plpgsql $$ ... $$`
    before = tail[: m.start()].rstrip()
    m_prev = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\Z", before)
    return bool(m_prev and m_prev.group(1).upper() == "LANGUAGE")


def _is_pg_escape_string(sql: str, i: int) -> bool:
    """Return True if ``sql[i]`` starts a PostgreSQL ``E'...'`` / ``e'...'`` literal."""
    if i + 1 >= len(sql) or sql[i] not in ("E", "e") or sql[i + 1] != "'":
        return False
    return i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] in ("_", "$"))


def strip_comments_and_strings_pg(sql: str) -> str:
    """Remove comments and blank out PostgreSQL string literals for risk analysis.

    Handles ``--`` and nested ``/* */`` comments, standard ``'...'`` and escape
    ``E'...'`` strings, double-quoted identifiers (kept intact), and dollar-quoted
    strings (``$$...$$``, ``$tag$...$tag$``). An outer dollar-quoted function or
    ``DO`` body is entered so its SQL stays visible while comments and inner
    dollar-quoted literals inside it are stripped.
    """
    out: list[str] = []
    i, n = 0, len(sql)
    body_tag: str | None = None
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = sql.find("\n", i)
            i = n if end == -1 else end
            out.append(" ")
        elif ch == "/" and nxt == "*":
            depth, i = 1, i + 2
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif sql.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            out.append(" ")
        elif ch == '"':
            # Double-quoted identifiers are names, not strings; keep them intact.
            start = i
            i += 1
            while i < n:
                if sql[i] == '"' and i + 1 < n and sql[i + 1] == '"':
                    i += 2
                elif sql[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            out.append(sql[start:i])
        elif _is_pg_escape_string(sql, i):
            i += 2
            while i < n:
                if sql[i] == "\\" or (sql[i] == "'" and i + 1 < n and sql[i + 1] == "'"):
                    i += 2
                elif sql[i] == "'":
                    i += 1
                    break
                else:
                    i += 1
            out.append("''")
        elif ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'" and i + 1 < n and sql[i + 1] == "'":
                    i += 2
                elif sql[i] == "'":
                    i += 1
                    break
                else:
                    i += 1
            out.append("''")
        elif ch == "$":
            m = _PG_DOLLAR_TAG_RE.match(sql, i)
            if m:
                tag = m.group(0)
                if body_tag is not None and tag == body_tag:
                    body_tag = None
                    i += len(tag)
                    out.append(" ")
                elif body_tag is None and _pg_precedes_body(out):
                    body_tag = tag
                    i += len(tag)
                    out.append(" ")
                else:
                    end = sql.find(tag, i + len(tag))
                    i = n if end == -1 else end + len(tag)
                    out.append("''")
            else:
                out.append(ch)
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


@dataclass
class Risk:
    code: str
    severity: str  # "block" | "warn" | "info"
    message: str
    evidence: list[str] = field(default_factory=list)


def analyze_risks(definition: str, backend: Backend = SQL_SERVER) -> list[Risk]:
    # The procedure's own "CREATE PROCEDURE" header is not DDL executed by the procedure.
    text = backend.own_header.sub(" ", backend.strip_comments_and_strings(definition), count=1)
    risks: list[Risk] = []
    for code, severity, pattern, message in backend.risk_rules:
        matches = list(re.finditer(pattern, text, flags=re.IGNORECASE | re.DOTALL))
        if matches:
            evidence = sorted({" ".join(m.group(0).split())[:60] for m in matches})[:5]
            risks.append(Risk(code=code, severity=severity, message=message, evidence=evidence))
    return risks


def count_branches(definition: str, backend: Backend = SQL_SERVER) -> int:
    """Rough number of decision points, used to suggest how many cases to capture."""
    text = backend.strip_comments_and_strings(definition)
    return sum(1 for m in backend.branch_pattern.finditer(text) if m.group("kw"))


_WRITE_TARGET = re.compile(
    r"\b(?:INSERT\s+(?:INTO\s+)?|UPDATE\s+|DELETE\s+(?:FROM\s+)?|MERGE\s+(?:INTO\s+)?|TRUNCATE\s+TABLE\s+)"
    r"((?:\[[^\]]+\]|\w+)(?:\s*\.\s*(?:\[[^\]]+\]|\w+))?)",
    flags=re.IGNORECASE,
)


def write_targets_from_text(definition: str) -> list[str]:
    """Candidate table names written by INSERT/UPDATE/DELETE/MERGE/TRUNCATE."""
    text = strip_comments_and_strings(definition)
    found = []
    for match in _WRITE_TARGET.finditer(text):
        name = re.sub(r"\s+", "", match.group(1))
        if name.startswith(("#", "@")) or name.upper() in {"TOP", "STATISTICS"}:
            continue
        found.append(name)
    return sorted(set(found))


# --------------------------------------------------------------------------------------
# Catalog queries
# --------------------------------------------------------------------------------------


@dataclass
class Parameter:
    name: str
    type: str
    is_output: bool
    is_table_type: bool


@dataclass
class ResultColumn:
    name: str
    type: str
    nullable: bool


@dataclass
class ProcedureInfo:
    schema: str
    name: str
    object_id: int
    definition: str
    definition_hash: str
    parameters: list[Parameter]
    reads: list[str]
    writes: list[str]
    calls: list[str]
    triggers: list[str]
    first_result_set: list[ResultColumn] | None
    risks: list[Risk]
    suggested_case_count: int
    notes: list[str] = field(default_factory=list)

    @property
    def full_name(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def quoted_name(self) -> str:
        return quote_name(self.schema, self.name)

    @property
    def blocked(self) -> list[Risk]:
        return [r for r in self.risks if r.severity == "block"]

    def to_dict(self, include_definition: bool = False) -> dict[str, Any]:
        data = asdict(self)
        data["full_name"] = self.full_name
        if not include_definition:
            data.pop("definition")
        return data


class InspectionError(Exception):
    pass


class ProcedureNotFoundError(InspectionError):
    """The procedure does not exist in the database (for example, it is new in a pull request)."""


def resolve_procedure(db: Database, name: str) -> tuple[int, str, str]:
    backend = backend_for(db)
    row = backend.find_routine(db, name)
    if row is None:
        raise ProcedureNotFoundError(
            f"Stored procedure '{name}' was not found in the current database."
        )
    kind = backend.routine_kind(row)
    if kind != "P":
        raise InspectionError(f"'{name}' is not a T-SQL stored procedure (type {kind}).")
    return row["object_id"], row["schema_name"], row["name"]


def _parameters(db: Database, object_id: int) -> list[Parameter]:
    return [Parameter(**p) for p in backend_for(db).parameters(db, object_id)]


def _first_result_set(db: Database, object_id: int) -> list[ResultColumn] | None:
    columns = backend_for(db).first_result_set(db, object_id)
    if columns is None:
        return None
    return [ResultColumn(**c) for c in columns]


def _collect_effects(
    db: Database,
    qualified: str,
    definition: str,
    depth: int,
    seen: set[str],
    reads: set[str],
    writes: set[str],
    calls: set[str],
    notes: list[str],
) -> None:
    """Walk the procedure (and procedures/triggers it reaches) collecting table reads and writes."""
    if qualified.lower() in seen or depth > 5:
        return
    seen.add(qualified.lower())
    backend = backend_for(db)
    try:
        refs = backend.references(db, qualified)
    except Exception as exc:  # metadata can fail when the code references missing objects
        notes.append(
            f"Could not read dependency metadata for {qualified}: {exc}. Falling back to text analysis."
        )
        refs = []
    for ref in refs:
        full = f"{ref['schema_name']}.{ref['name']}"
        kind = (ref["type"] or "").strip()
        if kind == "U":
            if ref["is_updated"]:
                writes.add(full)
            else:
                reads.add(full)
        elif kind == "P":
            calls.add(full)
            inner_def = backend.definition_by_name(db, full)
            if inner_def:
                _collect_effects(db, full, inner_def, depth + 1, seen, reads, writes, calls, notes)
        elif kind in ("V", "FN", "IF", "TF"):
            reads.add(full)
    for candidate in write_targets_from_text(definition):
        resolved = backend.resolve_table(db, candidate)
        if resolved:
            writes.add(resolved)
    reads.difference_update(writes)


def inspect_procedure(db: Database, name: str) -> ProcedureInfo:
    backend = backend_for(db)
    object_id, schema, proc = resolve_procedure(db, name)
    qualified = f"{schema}.{proc}"
    definition = backend.definition(db, object_id)
    if not definition:
        raise InspectionError(
            f"The definition of {qualified} is not readable (encrypted or no VIEW DEFINITION permission)."
        )

    reads: set[str] = set()
    writes: set[str] = set()
    calls: set[str] = set()
    notes: list[str] = []
    _collect_effects(db, qualified, definition, 0, set(), reads, writes, calls, notes)

    # Triggers on written tables can write more tables.
    triggers: list[str] = []
    pending = sorted(writes)
    seen_tables: set[str] = set()
    while pending:
        table = pending.pop()
        if table in seen_tables:
            continue
        seen_tables.add(table)
        for trigger in backend.triggers(db, table):
            triggers.append(trigger)
            trig_def = backend.definition_by_name(db, trigger) or ""
            before = set(writes)
            _collect_effects(db, trigger, trig_def, 1, set(), reads, writes, calls, notes)
            pending.extend(sorted(writes - before))

    risks = analyze_risks(definition, backend)
    if triggers:
        risks.append(
            Risk(
                "triggers",
                "info",
                "Triggers run when this procedure writes; their changes are included.",
                sorted(triggers),
            )
        )
    parameters = _parameters(db, object_id)
    if any(p.is_table_type for p in parameters):
        risks.append(
            Risk(
                "table_valued_parameter",
                "block",
                "sprocguard cannot capture procedures with table-valued parameters yet. "
                "See the roadmap: https://github.com/JheysonJhordyHuarauyaRiquelme/sprocguard#roadmap",
                [p.name for p in parameters if p.is_table_type],
            )
        )
    try:
        first = _first_result_set(db, object_id)
    except Exception:
        first = None

    return ProcedureInfo(
        schema=schema,
        name=proc,
        object_id=object_id,
        definition=definition,
        definition_hash=hashlib.sha256(definition.encode("utf-8")).hexdigest(),
        parameters=parameters,
        reads=sorted(reads),
        writes=sorted(writes),
        calls=sorted(calls),
        triggers=sorted(set(triggers)),
        first_result_set=first,
        risks=risks,
        suggested_case_count=min(12, 2 + count_branches(definition, backend)),
        notes=notes,
    )


# --------------------------------------------------------------------------------------
# Case suggestions
# --------------------------------------------------------------------------------------


_EDGE_VALUES: dict[str, list[Any]] = {
    "int": [0, -1],
    "bigint": [0, -1],
    "smallint": [0, -1],
    "tinyint": [0, 255],
    "bit": [0, 1],
    "decimal": ["0", "-1"],
    "numeric": ["0", "-1"],
    "money": ["0", "-1"],
    "float": [0.0, -1.0],
    "varchar": ["", "x" * 50],
    "nvarchar": ["", "ñandú"],
    "char": [""],
    "nchar": [""],
    "date": ["1900-01-01", "9999-12-31"],
    "datetime": ["1900-01-01T00:00:00"],
    "datetime2": ["0001-01-01T00:00:00"],
    # PostgreSQL names, as format_type() spells them.
    "integer": [0, -1],
    "boolean": [0, 1],
    "real": [0.0, -1.0],
    "double precision": [0.0, -1.0],
    "text": ["", "ñandú"],
    "character varying": ["", "ñandú"],
    "character": [""],
    "timestamp without time zone": ["0001-01-01T00:00:00"],
    "timestamp with time zone": ["0001-01-01T00:00:00+00:00"],
}


def suggest_cases(db: Database, info: ProcedureInfo, samples_per_param: int = 3) -> dict[str, Any]:
    """Suggest parameter values: real values from matching columns plus edge values."""
    backend = backend_for(db)
    tables = info.reads + info.writes
    suggestions: dict[str, Any] = {}
    for param in info.parameters:
        if param.is_table_type:
            continue
        column = param.name.lstrip("@")
        real: list[Any] = []
        source = None
        for table in tables:
            if backend.has_column(db, table, column):
                real = backend.sample_values(db, table, column, samples_per_param)
                source = f"{table}.{column}"
                break
        base_type = param.type.split("(")[0]
        suggestions[param.name] = {
            "type": param.type,
            "is_output": param.is_output,
            "real_values": real,
            "real_values_from": source,
            "edge_values": [*_EDGE_VALUES.get(base_type, []), None],
        }
    return {
        "procedure": info.full_name,
        "suggested_case_count": info.suggested_case_count,
        "parameters": suggestions,
        "advice": (
            "Pick cases that cover each branch (IF/CASE), each error path (THROW/RAISERROR), "
            "an empty result, and boundary values. Use real values so the procedure finds data."
        ),
    }
