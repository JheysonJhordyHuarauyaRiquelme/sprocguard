"""High-level operations shared by the CLI and the MCP server."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from . import analysis, capture, tsqlt
from .backends import backend_for, connect
from .capture import CaptureError
from .cases import collect_case_files, load_cases, procedure_for
from .config import Config, load_config
from .db import Database


@contextmanager
def session(config_path: str | None = None) -> Iterator[tuple[Config, Database]]:
    config = load_config(config_path)
    db = connect(config)
    try:
        yield config, db
    finally:
        db.close()


def inspect(
    procedure: str, include_definition: bool = False, config_path: str | None = None
) -> dict[str, Any]:
    with session(config_path) as (config, db):
        info = analysis.inspect_procedure(db, procedure)
        data = info.to_dict(include_definition=include_definition)
        data["has_baseline"] = capture.baseline_file(config, info).exists()
        data["can_run"] = not info.blocked or (
            all(r.code in ("external_side_effect", "linked_server") for r in info.blocked)
            and config.safety.allow_external_side_effects
        )
        return data


def suggest(procedure: str, config_path: str | None = None) -> dict[str, Any]:
    with session(config_path) as (_config, db):
        info = analysis.inspect_procedure(db, procedure)
        return analysis.suggest_cases(db, info)


def capture_baseline(
    procedure: str,
    cases: list[dict[str, Any]],
    watch_tables: list[str] | None = None,
    overwrite: bool = False,
    config_path: str | None = None,
) -> dict[str, Any]:
    with session(config_path) as (config, db):
        return capture.capture_baseline(db, config, procedure, cases, watch_tables, overwrite)


def capture_cases(
    paths: list[str],
    overwrite: bool = False,
    skip_missing: bool = False,
    config_path: str | None = None,
) -> list[dict[str, Any]]:
    """Capture a baseline for every cases file in ``paths`` (files or folders).

    The procedure comes from the file name (``usp_PlaceOrder.json`` is ``dbo.usp_PlaceOrder``).
    With ``skip_missing``, procedures that do not exist yet are reported as skipped instead
    of stopping the run, which is what a pull request that adds a procedure needs.
    """
    files = collect_case_files(paths)
    results: list[dict[str, Any]] = []
    with session(config_path) as (config, db):
        for path in files:
            procedure = procedure_for(path)
            cases = load_cases(path)
            try:
                result = capture.capture_baseline(db, config, procedure, cases, None, overwrite)
            except analysis.ProcedureNotFoundError as exc:
                if not skip_missing:
                    raise
                results.append(
                    {
                        "procedure": procedure,
                        "file": str(path),
                        "status": "skipped",
                        "reason": str(exc),
                    }
                )
                continue
            results.append(
                {
                    "procedure": procedure,
                    "file": str(path),
                    "status": "captured",
                    "cases": len(cases),
                    "baseline_file": result.get("baseline_file"),
                    "warnings": result.get("warnings", []),
                }
            )
    return results


def verify(procedure: str, config_path: str | None = None) -> dict[str, Any]:
    with session(config_path) as (config, db):
        return capture.verify(db, config, procedure)


TSQLT_SQL_SERVER_ONLY = (
    "tSQLt export is only available for SQL Server. "
    "On PostgreSQL, use sprocguard verify against the baseline."
)


def generate_tsqlt(procedure: str, config_path: str | None = None) -> dict[str, Any]:
    with session(config_path) as (config, db):
        # tSQLt is a SQL Server framework: stop before generating T-SQL for another engine.
        if backend_for(db).name != "sqlserver":
            raise CaptureError(TSQLT_SQL_SERVER_ONLY)
        info = analysis.inspect_procedure(db, procedure)
        baseline = capture.load_baseline(config, info)
        result = tsqlt.write_tests(config, info, baseline)
        if result.get("file"):
            result.pop("sql", None)  # the script is in the file; keep the response short
        return result


def list_baselines(
    config_path: str | None = None, table: str | None = None
) -> list[dict[str, Any]]:
    config = load_config(config_path)
    want = capture._normalize_table(table.strip()).lower() if table is not None else None
    items = []
    if config.baseline_path.exists():
        for path in sorted(config.baseline_path.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            watched = list(data.get("watched_tables", []))
            if want is not None and not any(
                capture._normalize_table(t.strip()).lower() == want for t in watched
            ):
                continue
            items.append(
                {
                    "procedure": data.get("procedure"),
                    "cases": len(data.get("cases", [])),
                    "watched_tables": watched,
                    "captured_at": data.get("captured_at"),
                    "file": str(path),
                }
            )
    return items
