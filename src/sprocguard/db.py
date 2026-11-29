"""Thin database layer over pyodbc or pymssql.

All SQL in sprocguard is written with ``?`` placeholders; the layer converts
them for drivers that use a different parameter style. The connection runs in
autocommit mode on the driver side and sprocguard manages transactions itself
(see ``capture.py``), so the same safety logic works with both drivers.
"""

from __future__ import annotations

import datetime as _dt
import decimal
import ipaddress
import os
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from .config import Config, ConfigError


class SafetyError(Exception):
    """Raised when an operation is refused for safety reasons."""


@dataclass
class ResultSet:
    columns: list[str]
    rows: list[list[Any]]


class Database(Protocol):
    """What the rest of sprocguard needs from a database connection."""

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]: ...

    def execute(self, sql: str, params: Iterable[Any] = ()) -> list[ResultSet]: ...

    def close(self) -> None: ...


def _format_timedelta_iso(td: _dt.timedelta) -> str:
    """Format a timedelta into an ISO 8601 duration string (e.g. 'P1DT2H')."""
    total_seconds = td.total_seconds()
    if total_seconds == 0:
        return "PT0S"

    sign = "-" if total_seconds < 0 else ""
    td_abs = abs(td)
    days = td_abs.days
    seconds = td_abs.seconds
    microseconds = td_abs.microseconds

    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60

    parts: list[str] = ["P"]
    if days:
        parts.append(f"{days}D")

    time_parts: list[str] = []
    if hours:
        time_parts.append(f"{hours}H")
    if minutes:
        time_parts.append(f"{minutes}M")
    if secs or microseconds:
        if microseconds:
            s_str = f"{secs}.{microseconds:06d}".rstrip("0")
            time_parts.append(f"{s_str}S")
        else:
            time_parts.append(f"{secs}S")

    if time_parts:
        parts.append("T" + "".join(time_parts))

    return sign + "".join(parts)


def normalize_value(value: Any) -> Any:
    """Convert a driver value into a JSON-friendly, comparable value."""
    if value is None or (isinstance(value, (str, int, float)) and not isinstance(value, bool)):
        return value
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    if isinstance(value, _dt.datetime):
        return value.isoformat()
    if isinstance(value, (_dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, _dt.timedelta):
        return _format_timedelta_iso(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "0x" + bytes(value).hex().upper()
    if isinstance(value, uuid.UUID):
        return str(value).upper()
    if isinstance(
        value,
        (
            ipaddress.IPv4Address,
            ipaddress.IPv6Address,
            ipaddress.IPv4Network,
            ipaddress.IPv6Network,
            ipaddress.IPv4Interface,
            ipaddress.IPv6Interface,
        ),
    ):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [normalize_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): normalize_value(v) for k, v in value.items()}
    if hasattr(value, "lower") and hasattr(value, "upper") and hasattr(value, "bounds"):
        return {
            "lower": normalize_value(value.lower),
            "upper": normalize_value(value.upper),
            "bounds": value.bounds,
        }
    return str(value)


class DriverDatabase:
    """A ``Database`` backed by a real DB-API connection."""

    def __init__(
        self, connection: Any, paramstyle: str, error_types: tuple[type[BaseException], ...]
    ):
        self._conn = connection
        self._paramstyle = paramstyle
        self.error_types = error_types

    def _sql(self, sql: str) -> str:
        if self._paramstyle == "qmark":
            return sql
        # pymssql uses %s; escape literal percent signs first.
        return sql.replace("%", "%%").replace("?", "%s")

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        sets = self.execute(sql, params)
        if not sets:
            return []
        first = sets[0]
        return [dict(zip(first.columns, row, strict=True)) for row in first.rows]

    def execute(self, sql: str, params: Iterable[Any] = ()) -> list[ResultSet]:
        cursor = self._conn.cursor()
        try:
            params = tuple(params)
            if params:
                cursor.execute(self._sql(sql), params)
            else:
                cursor.execute(sql)
            results: list[ResultSet] = []
            while True:
                if cursor.description:
                    columns = [col[0] for col in cursor.description]
                    rows = [[normalize_value(v) for v in row] for row in cursor.fetchall()]
                    results.append(ResultSet(columns=columns, rows=rows))
                if not cursor.nextset():
                    break
            return results
        finally:
            cursor.close()

    def close(self) -> None:
        self._conn.close()


def connect(config: Config) -> DriverDatabase:
    """Open a connection and check that it points at an allowed database."""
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
        db = DriverDatabase(raw, "qmark", (pyodbc.Error,))
    else:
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
        db = DriverDatabase(raw, "pyformat", (pymssql.Error,))

    check_allowed_database(db, config.safety.allowed_databases)
    return db


def check_allowed_database(db: Database, allowed: list[str]) -> str:
    current = db.query("SELECT DB_NAME() AS name")[0]["name"]
    if current.lower() not in {name.lower() for name in allowed}:
        db.close()
        raise SafetyError(
            f"Connected to database '{current}', which is not in [safety].allowed_databases "
            f"({', '.join(allowed)}). sprocguard only runs against development databases you list."
        )
    return current
