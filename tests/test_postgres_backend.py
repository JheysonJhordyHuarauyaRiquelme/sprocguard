"""PostgresBackend: protective transaction, catalog questions and the call it builds.

The database is a scripted fake: it records every statement and answers catalog
queries with canned rows, so these tests run without PostgreSQL.
"""

from __future__ import annotations

import re
import sys
import types
from typing import Any

import pytest

from sprocguard import backends
from sprocguard.analysis import (
    InspectionError,
    Parameter,
    ProcedureInfo,
    analyze_risks,
    inspect_procedure,
)
from sprocguard.backends import POSTGRES, PostgresBackend, backend_named
from sprocguard.capture import RETURN_COLUMN, run_case
from sprocguard.config import Config, ConfigError, ConnectionConfig, SafetyConfig, StorageConfig
from sprocguard.db import ResultSet, SafetyError

PLACE_ORDER = """CREATE OR REPLACE PROCEDURE public.usp_placeorder(IN customer_id integer, \
IN product_id integer, IN quantity integer, INOUT order_id integer DEFAULT NULL::integer)
 LANGUAGE plpgsql
AS $procedure$
BEGIN
    -- dblink('x') only in a comment: must not be flagged
    SELECT price INTO v_price FROM products WHERE products.product_id = usp_placeorder.product_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Product not found';
    END IF;
    INSERT INTO orders (customer_id, order_date, total)
    VALUES (customer_id, clock_timestamp()::timestamp(0), v_price * quantity)
    RETURNING orders.order_id INTO order_id;
    UPDATE products SET stock = stock - quantity WHERE products.product_id = usp_placeorder.product_id;
END;
$procedure$
"""

GET_ORDERS = """CREATE OR REPLACE FUNCTION public.usp_getcustomerorders(customer_id integer)
 RETURNS TABLE(order_id integer, total numeric)
 LANGUAGE plpgsql
AS $function$
BEGIN
    RETURN QUERY SELECT o.order_id, o.total FROM orders o JOIN customers c ON c.customer_id = o.customer_id;
END;
$function$
"""


class DbError(Exception):
    pass


class ScriptedDb:
    """Records statements; ``answers`` maps a regex to the rows (or exception) to return."""

    error_types = (DbError,)

    def __init__(self, answers: list[tuple[str, Any]] | None = None) -> None:
        self.answers = answers or []
        self.log: list[tuple[str, tuple[Any, ...]]] = []
        self.backend = POSTGRES
        self.closed = False

    def execute(self, sql: str, params: Any = ()) -> list[ResultSet]:
        self.log.append((sql, tuple(params)))
        for pattern, answer in self.answers:
            if re.search(pattern, sql, flags=re.DOTALL):
                if isinstance(answer, BaseException):
                    raise answer
                if callable(answer):
                    answer = answer(tuple(params))
                if not answer:
                    return [ResultSet(columns=[], rows=[])]
                columns = list(answer[0])
                return [ResultSet(columns=columns, rows=[[r[c] for c in columns] for r in answer])]
        return []

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        sets = self.execute(sql, params)
        if not sets:
            return []
        return [dict(zip(sets[0].columns, row, strict=True)) for row in sets[0].rows]

    def close(self) -> None:
        self.closed = True

    def statements(self) -> list[str]:
        return [sql for sql, _ in self.log]


def _info(definition: str, parameters: list[Parameter]) -> ProcedureInfo:
    return ProcedureInfo(
        schema="public",
        name="usp_placeorder",
        object_id=1,
        definition=definition,
        definition_hash="x",
        parameters=parameters,
        reads=[],
        writes=[],
        calls=[],
        triggers=[],
        first_result_set=None,
        risks=[],
        suggested_case_count=2,
    )


def _config(tmp_path, **connection: Any) -> Config:
    return Config(
        connection=ConnectionConfig(engine="postgresql", server="localhost", **connection),
        safety=SafetyConfig(allowed_databases=["demoshop"]),
        storage=StorageConfig(),
        root=tmp_path,
    )


PLACE_ORDER_PARAMS = [
    Parameter("@customer_id", "integer", False, False),
    Parameter("@product_id", "integer", False, False),
    Parameter("@quantity", "integer", False, False),
    Parameter("@order_id", "integer", True, False),
]


# ---- registration and names ------------------------------------------------------------


def test_postgres_backend_is_registered():
    assert backend_named("postgresql") is POSTGRES
    assert isinstance(POSTGRES, PostgresBackend)


def test_quote_name_doubles_quotes():
    assert POSTGRES.quote_name("public", 'we"ird') == '"public"."we""ird"'


# ---- protective transaction ------------------------------------------------------------


def test_begin_opens_a_transaction_and_proves_it():
    db = ScriptedDb([(r"current_setting", [{"guard": "on"}])])
    POSTGRES.begin_protective_transaction(db, 2.5)
    assert db.statements()[:2] == ["BEGIN", "SET LOCAL lock_timeout = 2500"]
    assert "set_config('sprocguard.protected', 'on', true)" in db.statements()[2]


def test_begin_refuses_when_not_inside_a_transaction():
    db = ScriptedDb([(r"current_setting", [{"guard": ""}])])
    with pytest.raises(SafetyError, match="protective transaction"):
        POSTGRES.begin_protective_transaction(db, 1)


def test_end_rolls_back():
    db = ScriptedDb()
    POSTGRES.end_protective_transaction(db)
    assert db.statements() == ["ROLLBACK"]


def test_run_case_rolls_back_to_the_savepoint_after_an_error_and_still_snapshots(tmp_path):
    snapshots = iter([[{"id": 1}], [{"id": 1}]])
    db = ScriptedDb(
        [
            (r"current_setting", [{"guard": "on"}]),
            (r"clock_timestamp", [{"l": "2026-12-11T10:00:00", "u": "2026-12-11T15:00:00"}]),
            (r"^CALL ", DbError("Product not found")),
            (r'^SELECT \* FROM "public"\."orders"', lambda _: next(snapshots)),
        ]
    )
    info = _info(PLACE_ORDER, PLACE_ORDER_PARAMS)
    run = run_case(db, info, {"@product_id": 99}, {"public.orders": ["id"]}, {}, _config(tmp_path))
    assert run["error"] == "Product not found"
    statements = db.statements()
    call = next(i for i, s in enumerate(statements) if s.startswith("CALL "))
    assert statements[call - 1] == "SAVEPOINT sprocguard_call"
    assert statements[call + 1] == "ROLLBACK TO SAVEPOINT sprocguard_call"
    # The "after" snapshot happens after the savepoint rollback, and ROLLBACK is last.
    assert statements[call + 2 :].count('SELECT * FROM "public"."orders"') == 1
    assert statements[-1] == "ROLLBACK"


def test_run_call_turns_the_out_row_into_the_return_value_row():
    db = ScriptedDb([(r"^CALL ", [{"order_id": 7}])])
    sets = POSTGRES.run_call(db, "CALL x()", [], RETURN_COLUMN)
    assert sets == [ResultSet(columns=[RETURN_COLUMN, "@order_id"], rows=[[None, 7]])]
    assert db.statements() == [
        "SAVEPOINT sprocguard_call",
        "CALL x()",
        "RELEASE SAVEPOINT sprocguard_call",
    ]


def test_run_call_keeps_function_results_as_result_sets():
    db = ScriptedDb([(r"^SELECT \* FROM ", [{"order_id": 1, "total": "25.00"}])])
    sets = POSTGRES.run_call(db, "SELECT * FROM f()", [], RETURN_COLUMN)
    assert sets == [ResultSet(columns=["order_id", "total"], rows=[[1, "25.00"]])]


# ---- the call ------------------------------------------------------------------------


def test_build_call_for_a_procedure_uses_named_arguments_and_casts():
    info = _info(PLACE_ORDER, PLACE_ORDER_PARAMS)
    sql, values = POSTGRES.build_call(
        info, {"@customer_id": 1, "@product_id": 10, "@quantity": 2}, RETURN_COLUMN
    )
    assert sql == (
        'CALL "public"."usp_placeorder"("customer_id" => CAST(? AS integer), '
        '"product_id" => CAST(? AS integer), "quantity" => CAST(? AS integer), '
        '"order_id" => CAST(NULL AS integer))'
    )
    assert values == [1, 10, 2]


def test_build_call_leaves_out_inputs_that_are_not_given():
    info = _info(PLACE_ORDER, PLACE_ORDER_PARAMS)
    sql, values = POSTGRES.build_call(info, {"@quantity": 2}, RETURN_COLUMN)
    assert '"customer_id"' not in sql
    assert values == [2]


def test_build_call_for_a_function_selects_from_it():
    info = _info(GET_ORDERS, [Parameter("@customer_id", "integer", False, False)])
    sql, values = POSTGRES.build_call(info, {"@customer_id": 1}, RETURN_COLUMN)
    assert sql == 'SELECT * FROM "public"."usp_placeorder"("customer_id" => CAST(? AS integer))'
    assert values == [1]


def test_build_call_with_unnamed_parameters_is_positional():
    params = [Parameter("@$1", "integer", False, False), Parameter("@$2", "text", False, False)]
    info = _info(GET_ORDERS, params)
    sql, values = POSTGRES.build_call(info, {"@$2": "x"}, RETURN_COLUMN)
    assert sql.endswith("(CAST(NULL AS integer), CAST(? AS text))")
    assert values == ["x"]


# ---- static analysis -------------------------------------------------------------------


def test_risk_rules_for_postgresql():
    codes = {r.code for r in analyze_risks(PLACE_ORDER, POSTGRES)}
    assert codes == {"nondeterministic", "sequence", "error_paths"}


@pytest.mark.parametrize(
    ("body", "code", "severity"),
    [
        ("PERFORM dblink_exec('host=x', 'DELETE FROM t');", "external_side_effect", "block"),
        ("COPY t TO PROGRAM 'gzip > /tmp/x';", "external_side_effect", "block"),
        ("EXECUTE format('DELETE FROM %I', tbl);", "dynamic_sql", "warn"),
        ("COMMIT;", "inner_transaction", "warn"),
        ("PERFORM pg_sleep(5);", "sleep", "warn"),
        ("DROP TABLE t;", "ddl", "warn"),
        ("v := nextval('s');", "sequence", "info"),
    ],
)
def test_each_postgresql_risk_rule(body, code, severity):
    definition = f"CREATE OR REPLACE PROCEDURE p() LANGUAGE plpgsql AS $$ BEGIN {body} END $$"
    risks = {r.code: r.severity for r in analyze_risks(definition, POSTGRES)}
    assert risks.get(code) == severity


def test_notices_and_the_routine_header_are_not_risks():
    definition = (
        "CREATE OR REPLACE FUNCTION f() RETURNS void LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE NOTICE 'hi'; END $$"
    )
    assert analyze_risks(definition, POSTGRES) == []


# ---- catalog ---------------------------------------------------------------------------


def _catalog_db(routines: list[dict[str, Any]], kind: str = "p") -> ScriptedDb:
    arguments = [
        {"name": "customer_id", "mode": "i", "type": "integer", "ord": 1},
        {"name": "product_id", "mode": "i", "type": "integer", "ord": 2},
        {"name": "quantity", "mode": "i", "type": "integer", "ord": 3},
        {"name": "order_id", "mode": "b", "type": "integer", "ord": 4},
    ]

    def relation(params: tuple[Any, ...]) -> list[dict[str, Any]]:
        name = params[0].strip('"').split('"."')[-1].split(".")[-1]
        if name in ("orders", "products", "customers"):
            return [{"schema_name": "public", "name": name, "kind": "r"}]
        return []

    return ScriptedDb(
        [
            (r"FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE", routines),
            (r"pg_get_functiondef", [{"definition": PLACE_ORDER}]),
            (r"SELECT prokind AS kind", [{"kind": kind}]),
            (r"WITH ORDINALITY AS a", arguments),
            (r"FROM pg_class c", relation),
            (r"FROM pg_trigger", []),
        ]
    )


PLACE_ORDER_ROUTINE = {
    "object_id": 16400,
    "schema_name": "public",
    "name": "usp_placeorder",
    "type": "p",
    "signature": "customer_id integer, product_id integer, quantity integer, INOUT order_id integer",
}


def test_inspect_a_procedure_through_the_catalog():
    db = _catalog_db([PLACE_ORDER_ROUTINE])
    info = inspect_procedure(db, "usp_placeorder")
    assert info.full_name == "public.usp_placeorder"
    assert [(p.name, p.is_output) for p in info.parameters] == [
        ("@customer_id", False),
        ("@product_id", False),
        ("@quantity", False),
        ("@order_id", True),
    ]
    assert info.writes == ["public.orders", "public.products"]
    assert info.reads == []  # products is read and written: it counts as written
    assert info.first_result_set is None
    assert info.suggested_case_count == 4  # 2 + IF and RAISE EXCEPTION; END IF does not count


def test_function_out_and_table_parameters_are_results_not_inputs():
    db = _catalog_db([PLACE_ORDER_ROUTINE], kind="f")
    db.answers.insert(
        0,
        (
            r"WITH ORDINALITY AS a",
            [
                {"name": "customer_id", "mode": "i", "type": "integer", "ord": 1},
                {"name": "order_id", "mode": "t", "type": "integer", "ord": 2},
                {"name": "total", "mode": "t", "type": "numeric", "ord": 3},
            ],
        ),
    )
    assert [p["name"] for p in POSTGRES.parameters(db, 1)] == ["@customer_id"]
    assert POSTGRES.first_result_set(db, 1) == [
        {"name": "order_id", "type": "integer", "nullable": True},
        {"name": "total", "type": "numeric", "nullable": True},
    ]


def test_a_bare_name_with_several_overloads_is_refused():
    other = dict(PLACE_ORDER_ROUTINE, object_id=16401, signature="customer_id integer")
    db = _catalog_db([PLACE_ORDER_ROUTINE, other])
    with pytest.raises(InspectionError, match="several overloads"):
        inspect_procedure(db, "usp_placeorder")


def test_a_signature_picks_one_overload():
    db = _catalog_db([PLACE_ORDER_ROUTINE])
    POSTGRES.find_routine(db, "public.usp_placeorder(integer, integer, integer, integer)")
    sql, params = db.log[-1]
    assert "to_regprocedure(?)" in sql
    assert params == ("public.usp_placeorder(integer, integer, integer, integer)",)


def test_mixed_case_names_fall_back_to_lower_case():
    calls: list[tuple[Any, ...]] = []

    def routines(params: tuple[Any, ...]) -> list[dict[str, Any]]:
        calls.append(params)
        return [PLACE_ORDER_ROUTINE] if params[-1] == "usp_placeorder" else []

    db = _catalog_db(routines)  # type: ignore[arg-type]
    assert POSTGRES.find_routine(db, "public.usp_PlaceOrder") == PLACE_ORDER_ROUTINE
    assert calls == [("public", "usp_PlaceOrder"), ("public", "usp_placeorder")]


def test_aggregates_are_not_procedures():
    assert POSTGRES.routine_kind({"type": "a"}) == "a"
    assert POSTGRES.routine_kind({"type": "f"}) == "P"


def test_reads_come_from_from_and_join():
    db = _catalog_db([PLACE_ORDER_ROUTINE])
    db.answers.insert(0, (r"pg_get_functiondef", [{"definition": GET_ORDERS}]))
    refs = POSTGRES.references(db, "public.usp_getcustomerorders")
    assert sorted(r["name"] for r in refs) == ["customers", "orders"]
    assert all(r["type"] == "U" and not r["is_updated"] for r in refs)


# ---- errors and connection -------------------------------------------------------------


def test_clean_error_uses_the_primary_message():
    exc = DbError("ERROR:  Product not found\nCONTEXT: PL/pgSQL function ...")
    assert POSTGRES.clean_error(exc) == "ERROR: Product not found"
    exc.diag = types.SimpleNamespace(message_primary="Product not found")  # type: ignore[attr-defined]
    assert POSTGRES.clean_error(exc) == "Product not found"


def test_connect_uses_psycopg_in_autocommit_mode(tmp_path, monkeypatch):
    seen: dict[str, Any] = {}

    class FakePsycopg(types.ModuleType):
        Error = DbError

        @staticmethod
        def connect(**kwargs: Any) -> object:
            seen.update(kwargs)
            return object()

    monkeypatch.setitem(sys.modules, "psycopg", FakePsycopg("psycopg"))
    monkeypatch.setenv("SPROCGUARD_PASSWORD", "secret")
    db = POSTGRES.connect(_config(tmp_path, user="dev", database="demoshop"))
    assert seen == {
        "host": "localhost",
        "port": 5432,
        "user": "dev",
        "password": "secret",
        "dbname": "demoshop",
        "autocommit": True,
    }
    assert db.error_types == (DbError,)


def test_connect_needs_the_password(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", types.ModuleType("psycopg"))
    monkeypatch.delenv("SPROCGUARD_PASSWORD", raising=False)
    with pytest.raises(ConfigError, match="SPROCGUARD_PASSWORD"):
        POSTGRES.connect(_config(tmp_path))


def test_connect_checks_the_allowed_database(tmp_path, monkeypatch):
    db = ScriptedDb([(r"current_database", [{"name": "production"}])])
    monkeypatch.setattr(POSTGRES, "connect", lambda config: db)
    with pytest.raises(SafetyError, match="not in"):
        backends.connect(_config(tmp_path))
    assert db.closed
