"""Database backends: everything that depends on the database engine.

sprocguard was written for SQL Server. To support other engines (PostgreSQL is
next, see the design issue), the engine-specific SQL lives behind the
``Backend`` protocol. The rest of sprocguard asks the backend instead of writing
engine SQL itself.

This first step only covers the protective transaction, the server clock, the
current database and table snapshots. Catalog introspection (``analysis.py``)
and the call batch move here in later steps.
"""

from __future__ import annotations

from typing import Any, Protocol

from ..db import Database
from .sqlserver import SqlServerBackend


class Backend(Protocol):
    """What sprocguard needs to know about one database engine."""

    name: str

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


SQL_SERVER = SqlServerBackend()


def backend_for(db: Database) -> Backend:
    """The backend of a connection. Connections that do not say are SQL Server."""
    backend: Backend = getattr(db, "backend", None) or SQL_SERVER
    return backend


__all__ = ["SQL_SERVER", "Backend", "SqlServerBackend", "backend_for"]
