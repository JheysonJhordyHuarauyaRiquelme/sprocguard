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
from typing import TYPE_CHECKING, Any

from ..config import Config, ConfigError
from ..db import Database, DriverDatabase, ResultSet, SafetyError

if TYPE_CHECKING:
    from ..analysis import ProcedureInfo

CLOCK_SQL = "SELECT SYSDATETIME() AS l, SYSUTCDATETIME() AS u"


# --------------------------------------------------------------------------------------
# T-SQL text helpers and risk rules
# --------------------------------------------------------------------------------------


def type_decl(type_name: str, max_length: int, precision: int, scale: int) -> str:
    """Build a T-SQL type declaration (e.g. ``nvarchar(50)``) from catalog values."""
    t = type_name.lower()
    if t in ("varchar", "char", "varbinary", "binary"):
        return f"{t}(max)" if max_length == -1 else f"{t}({max_length})"
    if t in ("nvarchar", "nchar"):
        return f"{t}(max)" if max_length == -1 else f"{t}({max_length // 2})"
    if t in ("decimal", "numeric"):
        return f"{t}({precision},{scale})"
    if t in ("datetime2", "time", "datetimeoffset"):
        return f"{t}({scale})"
    return t


def strip_comments_and_strings(sql: str) -> str:
    """Remove comments and blank out string literals so patterns don't match inside them."""
    out: list[str] = []
    i, n = 0, len(sql)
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
        else:
            out.append(ch)
            i += 1
    return "".join(out)


RISK_RULES: list[tuple[str, str, str, str]] = [
    # (code, severity, regex, message)
    (
        "external_side_effect",
        "block",
        r"\b(xp_cmdshell|sp_send_dbmail|sp_OA\w+|sp_start_job|OPENQUERY|OPENROWSET|OPENDATASOURCE|BULK\s+INSERT)\b"
        r"|\bEXEC(UTE)?\s*\(.*?\)\s*AT\s+\w+",
        "The procedure can affect things outside the database (e-mail, files, other servers, jobs). "
        "A rollback cannot undo that, so sprocguard will not run it unless "
        "[safety].allow_external_side_effects = true.",
    ),
    (
        "linked_server",
        "block",
        r"(?<![\w\].])(\[?\w+\]?\.){3}\[?\w+\]?(?![\w.])",
        "Four-part names point to a linked server. Changes there may not be rolled back.",
    ),
    (
        "dynamic_sql",
        "warn",
        r"\bsp_executesql\b|\bEXEC(UTE)?\s*\(\s*(@|N?'')",
        "Dynamic SQL: sprocguard cannot see which tables it writes. Data changes are still rolled back, "
        "but changes to tables it did not detect will not be compared. Use watch_tables to add them.",
    ),
    (
        "inner_rollback",
        "warn",
        r"\bROLLBACK(\s+(TRAN|TRANSACTION|WORK))?\b",
        "The procedure rolls back on its own. sprocguard still undoes all changes, but SQL Server may "
        "report error 266 (transaction count mismatch) during capture.",
    ),
    (
        "waitfor",
        "warn",
        r"\bWAITFOR\b",
        "WAITFOR makes captures slow and can hold locks.",
    ),
    (
        "ddl",
        "warn",
        r"\b(CREATE|ALTER|DROP)\s+(TABLE|INDEX|VIEW|PROC|PROCEDURE|FUNCTION|TRIGGER|SCHEMA)\s+(?!#)",
        "The procedure changes database structure (DDL). It is rolled back, but behavior may depend on it.",
    ),
    (
        "nondeterministic",
        "info",
        r"\b(GETDATE|GETUTCDATE|SYSDATETIME|SYSUTCDATETIME|SYSDATETIMEOFFSET|NEWID|NEWSEQUENTIALID|RAND|CRYPT_GEN_RANDOM)\s*\("
        r"|\bCURRENT_TIMESTAMP\b",
        "Uses values that change on every run (dates, random values). sprocguard runs each case twice and "
        "ignores the columns that change by themselves.",
    ),
    (
        "identity",
        "info",
        r"\bSCOPE_IDENTITY\s*\(|@@IDENTITY\b|\bIDENT_CURRENT\s*\(|\bOUTPUT\s+inserted\.",
        "Returns generated IDs. IDENTITY values are not reused after a rollback, so they are treated "
        "as volatile.",
    ),
    (
        "error_paths",
        "info",
        r"\b(THROW|RAISERROR)\b",
        "Has error paths. Errors are behavior too: add cases that trigger them.",
    ),
]


OWN_HEADER = re.compile(r"^\s*(CREATE|ALTER)\s+(OR\s+ALTER\s+)?PROC(EDURE)?\b", re.IGNORECASE)

# Decision points for the suggested case count; each ``kw`` match is one branch.
BRANCH_PATTERN = re.compile(r"\b(?P<kw>IF|CASE|WHILE|THROW|RAISERROR)\b", re.IGNORECASE)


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
            port=str(conn_cfg.port or 1433),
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

    # ----------------------------------------------------------------------------------
    # Catalog introspection (used by analysis.py). Methods return raw catalog values;
    # analysis.py turns them into ProcedureInfo.
    # ----------------------------------------------------------------------------------

    risk_rules = RISK_RULES
    own_header = OWN_HEADER
    branch_pattern = BRANCH_PATTERN

    def strip_comments_and_strings(self, sql: str) -> str:
        return strip_comments_and_strings(sql)

    def find_routine(self, db: Database, name: str) -> dict[str, Any] | None:
        """object_id, schema_name, name and type of ``name``, or None if it does not exist."""
        rows = db.query(
            "SELECT o.object_id, s.name AS schema_name, o.name AS name, o.type AS type "
            "FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id "
            "WHERE o.object_id = OBJECT_ID(?)",
            (name,),
        )
        return rows[0] if rows else None

    def routine_kind(self, routine: dict[str, Any]) -> str:
        """Catalog type code of a routine from ``find_routine``; ``"P"`` is a stored procedure."""
        return str(routine["type"]).strip()

    def definition(self, db: Database, object_id: int) -> str | None:
        rows = db.query("SELECT OBJECT_DEFINITION(?) AS definition", (object_id,))
        return rows[0]["definition"] if rows else None

    def definition_by_name(self, db: Database, name: str) -> str | None:
        rows = db.query("SELECT OBJECT_DEFINITION(OBJECT_ID(?)) AS definition", (name,))
        return rows[0]["definition"] if rows else None

    def parameters(self, db: Database, object_id: int) -> list[dict[str, Any]]:
        """name, declared type, is_output and is_table_type of each parameter, in order."""
        rows = db.query(
            "SELECT p.name, TYPE_NAME(p.system_type_id) AS system_type, TYPE_NAME(p.user_type_id) AS user_type, "
            "p.max_length, p.precision, p.scale, p.is_output, t.is_table_type "
            "FROM sys.parameters p JOIN sys.types t ON t.user_type_id = p.user_type_id "
            "WHERE p.object_id = ? AND p.parameter_id > 0 ORDER BY p.parameter_id",
            (object_id,),
        )
        params = []
        for r in rows:
            is_table = bool(r["is_table_type"])
            declared = (
                r["user_type"]
                if is_table
                else type_decl(r["system_type"], r["max_length"], r["precision"], r["scale"])
            )
            params.append(
                {
                    "name": r["name"],
                    "type": declared,
                    "is_output": bool(r["is_output"]),
                    "is_table_type": is_table,
                }
            )
        return params

    def references(self, db: Database, qualified: str) -> list[dict[str, Any]]:
        """Objects ``qualified`` references: schema_name, name, type, is_selected, is_updated."""
        return db.query(
            "SELECT COALESCE(OBJECT_SCHEMA_NAME(r.referenced_id), r.referenced_schema_name, 'dbo') AS schema_name, "
            "r.referenced_entity_name AS name, o.type AS type, "
            "MAX(CAST(r.is_selected AS int)) AS is_selected, MAX(CAST(r.is_updated AS int)) AS is_updated "
            "FROM sys.dm_sql_referenced_entities(?, 'OBJECT') r "
            "LEFT JOIN sys.objects o ON o.object_id = r.referenced_id "
            "WHERE r.referenced_class = 1 "
            "GROUP BY COALESCE(OBJECT_SCHEMA_NAME(r.referenced_id), r.referenced_schema_name, 'dbo'), "
            "r.referenced_entity_name, o.type",
            (qualified,),
        )

    def resolve_table(self, db: Database, candidate: str) -> str | None:
        """``schema.table`` for a table name found in the procedure text, or None."""
        rows = db.query(
            "SELECT OBJECT_SCHEMA_NAME(OBJECT_ID(?, 'U')) AS schema_name, OBJECT_NAME(OBJECT_ID(?, 'U')) AS name",
            (candidate, candidate),
        )
        if rows and rows[0]["name"]:
            return f"{rows[0]['schema_name']}.{rows[0]['name']}"
        return None

    def triggers(self, db: Database, table: str) -> list[str]:
        rows = db.query(
            "SELECT OBJECT_SCHEMA_NAME(t.object_id) AS schema_name, t.name "
            "FROM sys.triggers t WHERE t.parent_id = OBJECT_ID(?) AND t.is_disabled = 0",
            (table,),
        )
        return [f"{r['schema_name']}.{r['name']}" for r in rows]

    def first_result_set(self, db: Database, object_id: int) -> list[dict[str, Any]] | None:
        """name, type and nullable of each column of the first result set, or None if unknown."""
        rows = db.query(
            "SELECT name, system_type_name, is_nullable, error_message "
            "FROM sys.dm_exec_describe_first_result_set_for_object(?, 0) "
            "WHERE is_hidden = 0 OR is_hidden IS NULL ORDER BY column_ordinal",
            (object_id,),
        )
        if not rows or any(r.get("error_message") for r in rows):
            return None
        return [
            {"name": r["name"], "type": r["system_type_name"], "nullable": bool(r["is_nullable"])}
            for r in rows
        ]

    def has_column(self, db: Database, table: str, column: str) -> bool:
        return bool(
            db.query(
                "SELECT 1 AS ok FROM sys.columns WHERE object_id = OBJECT_ID(?) AND name = ?",
                (table, column),
            )
        )

    def sample_values(self, db: Database, table: str, column: str, limit: int) -> list[Any]:
        schema, tname = table.split(".", 1)
        rows = db.query(
            f"SELECT DISTINCT TOP ({int(limit)}) {self.quote_name(column)} AS v "
            f"FROM {self.quote_name(schema, tname)} WHERE {self.quote_name(column)} IS NOT NULL",
        )
        return [r["v"] for r in rows]

    # ----------------------------------------------------------------------------------
    # Calling the procedure (used by capture.py)
    # ----------------------------------------------------------------------------------

    def build_call(
        self, info: ProcedureInfo, params: dict[str, Any], return_column: str
    ) -> tuple[str, list[Any]]:
        """The batch that runs the procedure and returns its return value and OUTPUT parameters.

        ``params`` uses the procedure's own parameter names. Values always travel as
        placeholders, never inside the SQL text.
        """
        lines = ["SET NOCOUNT ON;", "DECLARE @__sg_rc int;"]
        values: list[Any] = []
        args: list[str] = []
        outputs: list[tuple[str, str]] = []
        for i, p in enumerate(info.parameters):
            if p.is_output:
                var = f"@__sg_out{i}"
                if p.name in params:
                    lines.append(f"DECLARE {var} {p.type} = ?;")
                    values.append(params[p.name])
                else:
                    lines.append(f"DECLARE {var} {p.type};")
                args.append(f"{p.name} = {var} OUTPUT")
                outputs.append((p.name, var))
            elif p.name in params:
                args.append(f"{p.name} = ?")
                values.append(params[p.name])
        call = f"EXEC @__sg_rc = {info.quoted_name}"
        if args:
            call += " " + ", ".join(args)
        lines.append(call + ";")
        select = [f"@__sg_rc AS {self.quote_name(return_column)}"] + [
            f"{var} AS {self.quote_name(name)}" for name, var in outputs
        ]
        lines.append("SELECT " + ", ".join(select) + ";")
        return "\n".join(lines), values

    def run_call(
        self, db: Database, sql: str, values: list[Any], return_column: str
    ) -> list[ResultSet]:
        """Run the batch from ``build_call``; its last result set is the return value row."""
        return db.execute(sql, values)
