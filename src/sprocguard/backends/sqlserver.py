"""SQL Server backend.

Protective transaction
----------------------
1. ``SET IMPLICIT_TRANSACTIONS ON`` so that even if the procedure ends the
   transaction on its own (``ROLLBACK``), any later change opens a new one.
2. Two nested ``BEGIN TRANSACTION`` so a stray ``COMMIT`` inside the procedure
   only lowers the nesting level instead of committing.
3. ``IF @@TRANCOUNT > 0 ROLLBACK`` at the end, in a ``finally`` block.
"""

from __future__ import annotations

import os
import re
from typing import Any

from ..config import Config, ConfigError
from ..db import Database, DriverDatabase, SafetyError

CLOCK_SQL = "SELECT SYSDATETIME() AS l, SYSUTCDATETIME() AS u"


class SqlServerBackend:
    name = "sqlserver"

    def connect(self, config: Config) -> DriverDatabase:
        """Open a pyodbc (ODBC string) or pymssql (SQL authentication) connection."""
        conn_cfg = config.connection
        if conn_cfg.driver == "pyodbc":
            try:
                import pyodbc
            except ImportError as exc:  # pragma: no cover - depends on the machine
                raise ConfigError(
                    "pyodbc could not be loaded. Install the 'ODBC Driver 17 or 18 for SQL Server' "
                    "or use pymssql (see README)."
                ) from exc
            raw = pyodbc.connect(conn_cfg.odbc, autocommit=True)
            return DriverDatabase(raw, "qmark", (pyodbc.Error,))

        try:
            import pymssql
        except ImportError as exc:  # pragma: no cover
            raise ConfigError(
                'pymssql is not installed: pip install "sprocguard[pymssql]"'
            ) from exc
        password = os.environ.get(conn_cfg.password_env)
        if password is None:
            raise ConfigError(
                f"Set the {conn_cfg.password_env} environment variable with the password."
            )
        raw = pymssql.connect(
            server=conn_cfg.server or "",
            port=str(conn_cfg.port),
            user=conn_cfg.user,
            password=password,
            database=conn_cfg.database or "",  # "" means the login's default database
            autocommit=True,
            # TDS 7.4 returns date, time and datetime2 as Python dates, like pyodbc does,
            # so baselines captured with one driver compare cleanly with the other.
            tds_version="7.4",
        )
        return DriverDatabase(raw, "pyformat", (pymssql.Error,))

    def quote_name(self, *parts: str) -> str:
        return ".".join("[" + part.replace("]", "]]") + "]" for part in parts)

    def begin_protective_transaction(self, db: Database, lock_timeout_seconds: float) -> None:
        timeout_ms = int(lock_timeout_seconds * 1000)
        db.execute(
            f"SET IMPLICIT_TRANSACTIONS ON; SET LOCK_TIMEOUT {timeout_ms}; "
            "BEGIN TRANSACTION; BEGIN TRANSACTION;"
        )
        level = db.query("SELECT @@TRANCOUNT AS n")[0]["n"]
        if level < 2:
            raise SafetyError("Could not open the protective transaction; nothing was executed.")

    def end_protective_transaction(self, db: Database) -> None:
        db.execute("IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION; SET IMPLICIT_TRANSACTIONS OFF;")

    def clock(self, db: Database) -> tuple[Any, Any]:
        row = db.query(CLOCK_SQL)[0]
        return row["l"], row["u"]

    def current_database(self, db: Database) -> str:
        name: str = db.query("SELECT DB_NAME() AS name")[0]["name"]
        return name

    def primary_key(self, db: Database, table: str) -> list[str]:
        rows = db.query(
            "SELECT c.name FROM sys.indexes i "
            "JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
            "JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
            "WHERE i.object_id = OBJECT_ID(?) AND i.is_primary_key = 1 ORDER BY ic.key_ordinal",
            (table,),
        )
        return [r["name"] for r in rows]

    def count_rows(self, db: Database, table: str) -> int:
        schema, name = table.split(".", 1)
        count: int = db.query(f"SELECT COUNT_BIG(*) AS n FROM {self.quote_name(schema, name)}")[0][
            "n"
        ]
        return count

    def snapshot(self, db: Database, table: str) -> list[dict[str, Any]]:
        schema, name = table.split(".", 1)
        return db.query(f"SELECT * FROM {self.quote_name(schema, name)}")

    def clean_error(self, exc: BaseException) -> str:
        args = tuple(getattr(exc, "args", ()))
        if args and isinstance(args[0], tuple):  # some drivers wrap (number, message) in a tuple
            args = args[0]
        if len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], (bytes, str)):
            # pymssql: (number, b'message ...DB-Lib error message ...')
            text = args[1].decode("utf-8", "replace") if isinstance(args[1], bytes) else args[1]
        else:
            parts = [a for a in args if isinstance(a, str)]
            text = max(parts, key=len) if parts else str(exc)
        text = re.sub(r"(\[[^\]]*\])+", "", text)
        text = re.sub(r"\s*\(\d+\)\s*\(SQL\w+\)\s*$", "", text)
        text = re.sub(r"DB-Lib error message \d+, severity \d+:.*", "", text, flags=re.DOTALL)
        return " ".join(text.split())
