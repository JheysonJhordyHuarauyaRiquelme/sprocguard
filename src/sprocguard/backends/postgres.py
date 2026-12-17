"""PostgreSQL backend (PostgreSQL 14 or newer, psycopg 3).

Protective transaction
----------------------
1. sprocguard opens ``BEGIN`` itself. A procedure called with ``CALL`` inside an
   explicit transaction block runs in an *atomic* context, so a ``COMMIT`` or
   ``ROLLBACK`` inside it fails with "invalid transaction termination" instead
   of committing. That error is captured as behavior, like error 266 on SQL Server.
2. ``SET LOCAL lock_timeout`` only lives inside that transaction.
3. The call runs under a ``SAVEPOINT``. After an error PostgreSQL aborts the
   transaction, so sprocguard rolls back to the savepoint and can still take the
   "after" snapshot. Unlike SQL Server, a failed call leaves no partial changes.
4. ``ROLLBACK`` always runs at the end, in a ``finally`` block.

Routines
--------
Procedures run with ``CALL`` and functions with ``SELECT * FROM``. Arguments use
named notation with an explicit cast to the declared type, so overloads resolve
the same way every time. Parameter names are shown with an ``@`` in front, like
on SQL Server, so cases files look the same for both engines.

Sequences are not rolled back (like ``IDENTITY`` on SQL Server); running each
case twice already marks those values as volatile.
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

from ..config import Config, ConfigError
from ..db import Database, DriverDatabase, ResultSet, SafetyError

if TYPE_CHECKING:
    from ..analysis import ProcedureInfo

DEFAULT_PORT = 5432
SAVEPOINT = "sprocguard_call"
GUARD_SETTING = "sprocguard.protected"

# Server time while the routine runs. now() inside the routine is the start of the
# transaction, a few milliseconds before this; the comparison margin covers that.
CLOCK_SQL = "SELECT clock_timestamp()::timestamp AS l, clock_timestamp() AT TIME ZONE 'UTC' AS u"

RISK_RULES: list[tuple[str, str, str, str]] = [
    # (code, severity, regex, message)
    (
        "external_side_effect",
        "block",
        r"\b(dblink\w*|pg_file_write|pg_file_rename|pg_file_unlink|lo_import|lo_export)\s*\("
        r"|\bCOPY\b[^;]*?\b(TO|FROM)\s+(PROGRAM\b|'')",
        "The routine can affect things outside the database (other connections, files, programs). "
        "A rollback cannot undo that, so sprocguard will not run it unless "
        "[safety].allow_external_side_effects = true.",
    ),
    (
        "dynamic_sql",
        "warn",
        r"\bEXECUTE\s+(?!(PROCEDURE|FUNCTION)\b)",
        "Dynamic SQL (EXECUTE): sprocguard cannot see which tables it writes. Data changes are "
        "still rolled back, but changes to tables it did not detect will not be compared. "
        "Use watch_tables to add them.",
    ),
    (
        "inner_transaction",
        "warn",
        r"\b(COMMIT|ROLLBACK)\b",
        "The routine ends the transaction on its own. Inside sprocguard's transaction PostgreSQL "
        'refuses it with "invalid transaction termination", and that error is captured as behavior.',
    ),
    (
        "sleep",
        "warn",
        r"\bpg_sleep(_for|_until)?\s*\(",
        "pg_sleep makes captures slow and can hold locks.",
    ),
    (
        "ddl",
        "warn",
        r"\b(CREATE|ALTER|DROP)\s+(TABLE|INDEX|VIEW|PROCEDURE|FUNCTION|TRIGGER|SCHEMA|TYPE|SEQUENCE)\b",
        "The routine changes database structure (DDL). It is rolled back, but behavior may depend on it.",
    ),
    (
        "nondeterministic",
        "info",
        r"\b(now|clock_timestamp|statement_timestamp|transaction_timestamp|timeofday|random|"
        r"gen_random_uuid|uuid_generate_v\d\w*)\s*\("
        r"|\bCURRENT_(TIMESTAMP|DATE|TIME)\b|\bLOCAL(TIMESTAMP|TIME)\b",
        "Uses values that change on every run (dates, random values). sprocguard runs each case twice and "
        "ignores the columns that change by themselves.",
    ),
    (
        "sequence",
        "info",
        r"\b(nextval|currval|lastval)\s*\(|\bRETURNING\b",
        "Returns generated IDs. Sequence values are not reused after a rollback, so they are treated "
        "as volatile.",
    ),
    (
        "error_paths",
        "info",
        r"\bRAISE\b(?!\s+(NOTICE|INFO|LOG|DEBUG|WARNING)\b)|\bASSERT\b",
        "Has error paths. Errors are behavior too: add cases that trigger them.",
    ),
]

OWN_HEADER = re.compile(r"^\s*CREATE\s+(OR\s+REPLACE\s+)?(PROCEDURE|FUNCTION)\b", re.IGNORECASE)

# Decision points in PL/pgSQL for the suggested case count; each ``kw`` match is one branch.
# ``END IF`` / ``END LOOP`` / ``END CASE`` close a block and are matched first so they do not count.
# Every loop (``LOOP``, ``WHILE ... LOOP``, ``FOR ... LOOP``, ``FOREACH ... LOOP``) has exactly one
# ``LOOP`` keyword, so loops are counted there and not twice. ``ELSEIF`` is an alias of ``ELSIF``.
BRANCH_PATTERN = re.compile(
    r"\bEND\s+(?:IF|LOOP|CASE)\b"
    r"|\b(?P<kw>ELSE?IF|IF|CASE|LOOP|RAISE\s+EXCEPTION|EXCEPTION\s+WHEN)\b",
    re.IGNORECASE,
)

_IS_PROCEDURE = re.compile(r"^\s*CREATE\s+(OR\s+REPLACE\s+)?PROCEDURE\b", re.IGNORECASE)

# Tables a routine reads: names after FROM or JOIN (PostgreSQL has no catalog view
# with the tables a PL/pgSQL body uses).
_READ_SOURCE = re.compile(
    r"\b(?:FROM|JOIN)\s+((?:\"[^\"]+\"|\w+)(?:\s*\.\s*(?:\"[^\"]+\"|\w+))?)(?!\s*\()",
    flags=re.IGNORECASE,
)

_PARAMETERS_SQL = (
    "SELECT a.name, a.mode, format_type(a.type_oid, NULL) AS type, a.ord "
    "FROM pg_proc p, unnest("
    "COALESCE(p.proallargtypes, p.proargtypes::oid[]), "
    "COALESCE(p.proargmodes, array_fill('i'::\"char\", "
    "ARRAY[cardinality(COALESCE(p.proallargtypes, p.proargtypes::oid[]))])), "
    "p.proargnames) WITH ORDINALITY AS a(type_oid, mode, name, ord) "
    "WHERE p.oid = CAST(? AS oid) ORDER BY a.ord"
)


def _split_name(name: str) -> tuple[str | None, str]:
    """Split ``schema.name`` (either part may be double-quoted)."""
    parts = re.findall(r'"((?:[^"]|"")*)"|([^.]+)', name.strip())
    names = [quoted.replace('""', '"') if quoted else bare.strip() for quoted, bare in parts]
    if len(names) == 1:
        return None, names[0]
    return names[-2], names[-1]


class PostgresBackend:
    name = "postgresql"

    def connect(self, config: Config) -> DriverDatabase:
        """Open a psycopg 3 connection in autocommit mode; sprocguard opens the transaction."""
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - depends on the machine
            raise ConfigError(
                'psycopg is not installed: pip install "sprocguard[postgres]"'
            ) from exc
        conn_cfg = config.connection
        password = os.environ.get(conn_cfg.password_env)
        if password is None:
            raise ConfigError(
                f"Set the {conn_cfg.password_env} environment variable with the password."
            )
        raw = psycopg.connect(
            host=conn_cfg.server or "",
            port=conn_cfg.port or DEFAULT_PORT,
            user=conn_cfg.user or "",
            password=password,
            dbname=conn_cfg.database or "",
            autocommit=True,
        )
        return DriverDatabase(raw, "pyformat", (psycopg.Error,))

    def quote_name(self, *parts: str) -> str:
        return ".".join('"' + part.replace('"', '""') + '"' for part in parts)

    def _regclass(self, table: str) -> str:
        schema, name = table.split(".", 1)
        return self.quote_name(schema, name)

    # ----------------------------------------------------------------------------------
    # Protective transaction
    # ----------------------------------------------------------------------------------

    def begin_protective_transaction(self, db: Database, lock_timeout_seconds: float) -> None:
        timeout_ms = int(lock_timeout_seconds * 1000)
        db.execute("BEGIN")
        db.execute(f"SET LOCAL lock_timeout = {timeout_ms}")
        # A transaction-local setting survives into the next statement only inside
        # a transaction block, so this proves the BEGIN took effect.
        db.execute(f"SELECT set_config('{GUARD_SETTING}', 'on', true)")
        row = db.query(f"SELECT current_setting('{GUARD_SETTING}', true) AS guard")
        if not row or row[0]["guard"] != "on":
            raise SafetyError("Could not open the protective transaction; nothing was executed.")

    def end_protective_transaction(self, db: Database) -> None:
        db.execute("ROLLBACK")

    def clock(self, db: Database) -> tuple[Any, Any]:
        row = db.query(CLOCK_SQL)[0]
        return row["l"], row["u"]

    def current_database(self, db: Database) -> str:
        name: str = db.query("SELECT current_database() AS name")[0]["name"]
        return name

    def primary_key(self, db: Database, table: str) -> list[str]:
        rows = db.query(
            "SELECT a.attname AS name FROM pg_index i "
            "CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) "
            "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
            "WHERE i.indrelid = to_regclass(?) AND i.indisprimary ORDER BY k.ord",
            (self._regclass(table),),
        )
        return [r["name"] for r in rows]

    def count_rows(self, db: Database, table: str) -> int:
        count: int = db.query(f"SELECT count(*) AS n FROM {self._regclass(table)}")[0]["n"]
        return count

    def snapshot(self, db: Database, table: str) -> list[dict[str, Any]]:
        return db.query(f"SELECT * FROM {self._regclass(table)}")

    def clean_error(self, exc: BaseException) -> str:
        diag = getattr(exc, "diag", None)
        message = getattr(diag, "message_primary", None)
        if not message:
            text = str(exc).strip()
            message = text.splitlines()[0] if text else type(exc).__name__
        return " ".join(str(message).split())

    # ----------------------------------------------------------------------------------
    # Static analysis
    # ----------------------------------------------------------------------------------

    risk_rules = RISK_RULES
    own_header = OWN_HEADER
    branch_pattern = BRANCH_PATTERN

    def strip_comments_and_strings(self, sql: str) -> str:
        from ..analysis import strip_comments_and_strings_pg

        return strip_comments_and_strings_pg(sql)

    # ----------------------------------------------------------------------------------
    # Catalog introspection
    # ----------------------------------------------------------------------------------

    def find_routine(self, db: Database, name: str) -> dict[str, Any] | None:
        """object_id, schema_name, name and type of ``name``, or None if it does not exist.

        ``name`` may carry a signature (``sales.place_order(integer, text)``) to pick one
        overload. A bare name that matches several overloads is refused with the list.
        """
        select = (
            "SELECT p.oid::bigint AS object_id, n.nspname AS schema_name, p.proname AS name, "
            "p.prokind AS type, pg_get_function_identity_arguments(p.oid) AS signature "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        )
        if "(" in name:
            rows = db.query(select + "WHERE p.oid = to_regprocedure(?)", (name,))
        else:
            schema, routine = _split_name(name)
            rows = []
            for candidate in dict.fromkeys([routine, routine.lower()]):
                if schema is not None:
                    rows = db.query(
                        select + "WHERE n.nspname = ? AND p.proname = ?", (schema, candidate)
                    )
                else:
                    rows = db.query(
                        select + "WHERE p.proname = ? AND n.nspname = ANY (current_schemas(false)) "
                        "ORDER BY array_position(current_schemas(false), n.nspname::text)",
                        (candidate,),
                    )
                    rows = [r for r in rows if r["schema_name"] == rows[0]["schema_name"]]
                if rows:
                    break
        if not rows:
            return None
        if len(rows) > 1:
            from ..analysis import InspectionError

            signatures = ", ".join(
                f"{r['schema_name']}.{r['name']}({r['signature']})" for r in rows
            )
            raise InspectionError(
                f"'{name}' matches several overloads: {signatures}. Name one with its signature."
            )
        return rows[0]

    def routine_kind(self, routine: dict[str, Any]) -> str:
        """``"P"`` for procedures and functions (sprocguard runs both), else the prokind code."""
        kind = str(routine["type"]).strip()
        return "P" if kind in ("p", "f") else kind

    def definition(self, db: Database, object_id: int) -> str | None:
        rows = db.query(
            "SELECT pg_get_functiondef(CAST(? AS oid)) AS definition", (str(object_id),)
        )
        return rows[0]["definition"] if rows else None

    def definition_by_name(self, db: Database, name: str) -> str | None:
        schema, routine = _split_name(name)
        rows = db.query(
            "SELECT pg_get_functiondef(p.oid) AS definition FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = ? AND p.proname = ? AND p.prokind IN ('p', 'f') "
            "ORDER BY p.oid LIMIT 1",
            (schema or "public", routine),
        )
        return rows[0]["definition"] if rows else None

    def _arguments(self, db: Database, object_id: int) -> list[dict[str, Any]]:
        return db.query(_PARAMETERS_SQL, (str(object_id),))

    def _kind(self, db: Database, object_id: int) -> str:
        rows = db.query(
            "SELECT prokind AS kind FROM pg_proc WHERE oid = CAST(? AS oid)", (str(object_id),)
        )
        return str(rows[0]["kind"]).strip() if rows else "f"

    def parameters(self, db: Database, object_id: int) -> list[dict[str, Any]]:
        """Parameters you pass, in order. On procedures OUT and INOUT parameters are outputs.

        A function's OUT and TABLE parameters are its result columns, not parameters.
        """
        is_procedure = self._kind(db, object_id) == "p"
        params = []
        for r in self._arguments(db, object_id):
            mode = str(r["mode"]).strip()
            if mode == "t" or (mode == "o" and not is_procedure):
                continue
            params.append(
                {
                    "name": "@" + (r["name"] or f"${r['ord']}"),
                    "type": r["type"],
                    "is_output": is_procedure and mode in ("o", "b"),
                    "is_table_type": False,
                }
            )
        return params

    def references(self, db: Database, qualified: str) -> list[dict[str, Any]]:
        """Tables and views the routine reads (FROM and JOIN in its text).

        Written tables come from the shared text analysis in ``analysis.py``.
        """
        definition = self.definition_by_name(db, qualified) or ""
        text = self.strip_comments_and_strings(definition)
        found: dict[str, dict[str, Any]] = {}
        for match in _READ_SOURCE.finditer(text):
            candidate = re.sub(r"\s+", "", match.group(1))
            rows = db.query(
                "SELECT n.nspname AS schema_name, c.relname AS name, c.relkind AS kind "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.oid = to_regclass(?) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')",
                (candidate,),
            )
            for r in rows:
                kind = "U" if str(r["kind"]).strip() in ("r", "p", "f") else "V"
                found[f"{r['schema_name']}.{r['name']}"] = {
                    "schema_name": r["schema_name"],
                    "name": r["name"],
                    "type": kind,
                    "is_selected": 1,
                    "is_updated": 0,
                }
        return list(found.values())

    def resolve_table(self, db: Database, candidate: str) -> str | None:
        """``schema.table`` for a table name found in the routine text, or None."""
        rows = db.query(
            "SELECT n.nspname AS schema_name, c.relname AS name "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.oid = to_regclass(?) AND c.relkind IN ('r', 'p')",
            (candidate,),
        )
        if rows:
            return f"{rows[0]['schema_name']}.{rows[0]['name']}"
        return None

    def triggers(self, db: Database, table: str) -> list[str]:
        """The functions of the enabled triggers on ``table`` (their bodies hold the writes)."""
        rows = db.query(
            "SELECT DISTINCT n.nspname AS schema_name, p.proname AS name "
            "FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid "
            "JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE t.tgrelid = to_regclass(?) AND NOT t.tgisinternal AND t.tgenabled <> 'D'",
            (self._regclass(table),),
        )
        return [f"{r['schema_name']}.{r['name']}" for r in rows]

    def first_result_set(self, db: Database, object_id: int) -> list[dict[str, Any]] | None:
        """Result columns of a function (OUT/TABLE columns or its return type); None for procedures."""
        if self._kind(db, object_id) == "p":
            return None
        columns = [
            {"name": r["name"] or f"column{r['ord']}", "type": r["type"], "nullable": True}
            for r in self._arguments(db, object_id)
            if str(r["mode"]).strip() in ("o", "t")
        ]
        if columns:
            return columns
        rows = db.query(
            "SELECT p.proname AS name, format_type(p.prorettype, NULL) AS type "
            "FROM pg_proc p WHERE p.oid = CAST(? AS oid)",
            (str(object_id),),
        )
        if not rows or rows[0]["type"] in ("void", "record", "trigger"):
            return None
        return [{"name": rows[0]["name"], "type": rows[0]["type"], "nullable": True}]

    def has_column(self, db: Database, table: str, column: str) -> bool:
        return bool(
            db.query(
                "SELECT 1 AS ok FROM pg_attribute WHERE attrelid = to_regclass(?) "
                "AND attname = ? AND attnum > 0 AND NOT attisdropped",
                (self._regclass(table), column),
            )
        )

    def sample_values(self, db: Database, table: str, column: str, limit: int) -> list[Any]:
        col = self.quote_name(column)
        rows = db.query(
            f"SELECT DISTINCT {col} AS v FROM {self._regclass(table)} "
            f"WHERE {col} IS NOT NULL LIMIT {int(limit)}",
        )
        return [r["v"] for r in rows]

    # ----------------------------------------------------------------------------------
    # Calling the routine (used by capture.py)
    # ----------------------------------------------------------------------------------

    def build_call(
        self, info: ProcedureInfo, params: dict[str, Any], return_column: str
    ) -> tuple[str, list[Any]]:
        """``CALL`` for a procedure, ``SELECT * FROM`` for a function.

        Values always travel as placeholders, never inside the SQL text. Inputs that
        are not given are left out so their defaults apply; OUT parameters get NULL.
        """
        is_procedure = bool(_IS_PROCEDURE.match(info.definition))
        named = all(not p.name.startswith("@$") for p in info.parameters)
        args: list[str] = []
        values: list[Any] = []
        for p in info.parameters:
            bare = p.name[1:]
            if p.name in params:
                value_sql = f"CAST(? AS {p.type})"
                values.append(params[p.name])
            elif p.is_output or not named:
                value_sql = f"CAST(NULL AS {p.type})"
            else:
                continue
            args.append(f"{self.quote_name(bare)} => {value_sql}" if named else value_sql)
        target = f"{self.quote_name(info.schema, info.name)}({', '.join(args)})"
        sql = f"CALL {target}" if is_procedure else f"SELECT * FROM {target}"
        return sql, values

    def run_call(
        self, db: Database, sql: str, values: list[Any], return_column: str
    ) -> list[ResultSet]:
        """Run the call under a savepoint so the transaction is usable after an error.

        The row a ``CALL`` returns holds the OUT and INOUT values; it becomes the
        return-value row capture expects (procedures have no return value).
        """
        db.execute(f"SAVEPOINT {SAVEPOINT}")
        try:
            sets = db.execute(sql, values)
        except Exception:
            db.execute(f"ROLLBACK TO SAVEPOINT {SAVEPOINT}")
            raise
        db.execute(f"RELEASE SAVEPOINT {SAVEPOINT}")
        if sql.startswith("CALL "):
            outputs = sets.pop() if sets else ResultSet(columns=[], rows=[[]])
            row = outputs.rows[0] if outputs.rows else [None] * len(outputs.columns)
            sets.append(
                ResultSet(
                    columns=[return_column] + ["@" + c for c in outputs.columns],
                    rows=[[None, *row]],
                )
            )
        return sets
