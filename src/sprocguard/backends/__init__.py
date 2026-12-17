"""Database backends: everything that depends on the database engine.

sprocguard was written for SQL Server. To support other engines (PostgreSQL is
next, see the design issue), the engine-specific SQL lives behind the
``Backend`` protocol. The rest of sprocguard asks the backend instead of writing
engine SQL itself.

The backend owns the connection, the protective transaction, the server clock,
the current database, table snapshots, catalog introspection (used by
``analysis.py``), the static risk rules and the batch that calls a procedure.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Protocol

from ..config import Config, ConfigError
from ..db import Database, ResultSet, SafetyError
from .postgres import PostgresBackend
from .sqlserver import SqlServerBackend

if TYPE_CHECKING:
    from ..analysis import ProcedureInfo


class Backend(Protocol):
    """What sprocguard needs to know about one database engine."""

    name: str

    def connect(self, config: Config) -> Database:
        """Open a connection with the driver of this engine. No safety checks here."""
        ...

    def quote_name(self, *parts: str) -> str:
        """Return a safely quoted, dot-separated object name."""
        ...

    def begin_protective_transaction(self, db: Database, lock_timeout_seconds: float) -> None:
        """Open the transaction every execution runs in. Raise ``SafetyError`` if it fails."""
        ...

    def end_protective_transaction(self, db: Database) -> None:
        """Roll back everything since ``begin_protective_transaction``. Must never commit."""
        ...

    def clock(self, db: Database) -> tuple[Any, Any]:
        """Return the server's (local, UTC) time, used to spot columns that hold "now"."""
        ...

    def current_database(self, db: Database) -> str: ...

    def primary_key(self, db: Database, table: str) -> list[str]:
        """Primary key columns of ``schema.table``, in key order (empty if there is none)."""
        ...

    def count_rows(self, db: Database, table: str) -> int: ...

    def snapshot(self, db: Database, table: str) -> list[dict[str, Any]]:
        """Every row of ``schema.table``."""
        ...

    def clean_error(self, exc: BaseException) -> str:
        """Turn a driver exception into the database's own message."""
        ...

    # Static analysis of routine text.
    risk_rules: list[tuple[str, str, str, str]]
    """(code, severity, regex, message) checked against the routine text."""
    own_header: re.Pattern[str]
    """Matches the routine's own CREATE header, which is not DDL the routine runs."""
    branch_pattern: re.Pattern[str]
    """Decision points for the suggested case count: each match of its ``kw`` group is one."""

    def strip_comments_and_strings(self, sql: str) -> str: ...

    # Catalog introspection.
    def find_routine(self, db: Database, name: str) -> dict[str, Any] | None: ...

    def routine_kind(self, routine: dict[str, Any]) -> str: ...

    def definition(self, db: Database, object_id: int) -> str | None: ...

    def definition_by_name(self, db: Database, name: str) -> str | None: ...

    def parameters(self, db: Database, object_id: int) -> list[dict[str, Any]]: ...

    def references(self, db: Database, qualified: str) -> list[dict[str, Any]]: ...

    def resolve_table(self, db: Database, candidate: str) -> str | None: ...

    def triggers(self, db: Database, table: str) -> list[str]: ...

    def first_result_set(self, db: Database, object_id: int) -> list[dict[str, Any]] | None: ...

    def has_column(self, db: Database, table: str, column: str) -> bool: ...

    def sample_values(self, db: Database, table: str, column: str, limit: int) -> list[Any]: ...

    # Calling a routine.
    def build_call(
        self, info: ProcedureInfo, params: dict[str, Any], return_column: str
    ) -> tuple[str, list[Any]]: ...

    def run_call(
        self, db: Database, sql: str, values: list[Any], return_column: str
    ) -> list[ResultSet]:
        """Run the call from ``build_call`` inside the protective transaction.

        The last result set holds the return value (column ``return_column``) and the
        OUTPUT parameters. A database error from the routine itself is raised as is.
        """
        ...


SQL_SERVER = SqlServerBackend()
POSTGRES = PostgresBackend()

BACKENDS: dict[str, Backend] = {SQL_SERVER.name: SQL_SERVER, POSTGRES.name: POSTGRES}


def backend_named(engine: str) -> Backend:
    """The backend for ``[connection].engine``."""
    try:
        return BACKENDS[engine]
    except KeyError:
        raise ConfigError(
            f"Unknown [connection].engine {engine!r}. Supported: {', '.join(BACKENDS)}."
        ) from None


def connect(config: Config) -> Database:
    """Open a connection for ``config`` and check that it points at an allowed database."""
    backend = backend_named(config.connection.engine)
    db = backend.connect(config)
    db.backend = backend  # type: ignore[attr-defined]
    check_allowed_database(db, config.safety.allowed_databases)
    return db


def check_allowed_database(db: Database, allowed: list[str]) -> str:
    """Return the current database, or close ``db`` and raise if it is not in ``allowed``."""
    current = backend_for(db).current_database(db)
    if current.lower() not in {name.lower() for name in allowed}:
        db.close()
        raise SafetyError(
            f"Connected to database '{current}', which is not in [safety].allowed_databases "
            f"({', '.join(allowed)}). sprocguard only runs against development databases you list."
        )
    return current


def backend_for(db: Database) -> Backend:
    """The backend of a connection. Connections that do not say are SQL Server."""
    backend: Backend = getattr(db, "backend", None) or SQL_SERVER
    return backend


__all__ = [
    "BACKENDS",
    "POSTGRES",
    "SQL_SERVER",
    "Backend",
    "PostgresBackend",
    "SqlServerBackend",
    "backend_for",
    "backend_named",
    "check_allowed_database",
    "connect",
]
