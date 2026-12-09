"""The backend layer: capture asks the backend, and the rollback always runs."""

from __future__ import annotations

import copy

import pytest
from conftest import PLACE_ORDER_CASES

from sprocguard import backends
from sprocguard.analysis import analyze_risks, inspect_procedure
from sprocguard.backends import SQL_SERVER, SqlServerBackend, backend_for
from sprocguard.capture import capture_baseline, plan_tables, run_case
from sprocguard.config import ConfigError, load_config
from sprocguard.db import SafetyError


class RecordingBackend(SqlServerBackend):
    """SQL Server behavior, plus a log of what capture asked for."""

    def __init__(self, fail_begin: bool = False) -> None:
        self.calls: list[str] = []
        self.fail_begin = fail_begin

    def begin_protective_transaction(self, db, lock_timeout_seconds):
        self.calls.append("begin")
        super().begin_protective_transaction(db, lock_timeout_seconds)
        if self.fail_begin:
            raise SafetyError("simulated failure after BEGIN")

    def end_protective_transaction(self, db):
        self.calls.append("end")
        super().end_protective_transaction(db)

    def snapshot(self, db, table):
        self.calls.append(f"snapshot:{table}")
        return super().snapshot(db, table)


def test_connections_default_to_sql_server(db):
    assert backend_for(db) is SQL_SERVER
    assert SQL_SERVER.name == "sqlserver"
    assert SQL_SERVER.quote_name("dbo", "we]ird") == "[dbo].[we]]ird]"


def test_capture_goes_through_the_connection_backend(db, config):
    backend = RecordingBackend()
    db.backend = backend
    original = copy.deepcopy(db.tables)
    capture_baseline(db, config, "dbo.usp_PlaceOrder", PLACE_ORDER_CASES[:1])
    assert db.tables == original
    assert db.trancount == 0
    # Two runs per case, each one opened and closed by the backend.
    assert backend.calls.count("begin") == 2
    assert backend.calls.count("end") == 2
    first_run = backend.calls[: backend.calls.index("end") + 1]
    assert first_run[0] == "begin" and first_run[-1] == "end"
    assert "snapshot:dbo.Orders" in first_run


def test_rollback_runs_even_if_opening_the_transaction_fails(db, config):
    backend = RecordingBackend(fail_begin=True)
    db.backend = backend
    info = inspect_procedure(db, "dbo.usp_PlaceOrder")
    tables, skipped = plan_tables(db, info.writes, config.safety.max_rows_per_table)
    original = copy.deepcopy(db.tables)
    with pytest.raises(SafetyError, match="simulated failure"):
        run_case(db, info, PLACE_ORDER_CASES[0]["params"], tables, skipped, config)
    assert backend.calls == ["begin", "end"], "nothing may run outside the transaction"
    assert db.trancount == 0
    assert db.tables == original


class ConnectingBackend(SqlServerBackend):
    """Hands out the in-memory database instead of opening a real connection."""

    def __init__(self, database) -> None:
        self.database = database
        self.connected_with = None

    def connect(self, config):
        self.connected_with = config
        return self.database


def _config(tmp_path, allowed):
    path = tmp_path / "sprocguard.toml"
    path.write_text(
        f'[connection]\nodbc = "x"\n[safety]\nallowed_databases = {allowed!r}\n'.replace("'", '"'),
        encoding="utf-8",
    )
    return load_config(path)


def test_connect_uses_the_engine_backend_and_checks_the_database(db, tmp_path, monkeypatch):
    backend = ConnectingBackend(db)
    monkeypatch.setitem(backends.BACKENDS, "sqlserver", backend)
    config = _config(tmp_path, ["DemoShop"])

    connected = backends.connect(config)

    assert connected is db
    assert backend.connected_with is config
    assert backend_for(connected) is backend


def test_connect_refuses_a_database_that_is_not_allowed(db, tmp_path, monkeypatch):
    monkeypatch.setitem(backends.BACKENDS, "sqlserver", ConnectingBackend(db))
    with pytest.raises(SafetyError, match=r"not in \[safety\]\.allowed_databases"):
        backends.connect(_config(tmp_path, ["OtherDb"]))


def test_backend_named_refuses_unknown_engines():
    assert backends.backend_named("sqlserver") is SQL_SERVER
    with pytest.raises(ConfigError, match="Unknown"):
        backends.backend_named("oracle")


class CatalogRecordingBackend(SqlServerBackend):
    """SQL Server introspection, plus a log of which catalog questions were asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def find_routine(self, db, name):
        self.asked.append("find_routine")
        return super().find_routine(db, name)

    def parameters(self, db, object_id):
        self.asked.append("parameters")
        return super().parameters(db, object_id)

    def references(self, db, qualified):
        self.asked.append("references")
        return super().references(db, qualified)

    def build_call(self, info, params, return_column):
        self.asked.append("build_call")
        return super().build_call(info, params, return_column)


def test_inspection_and_the_call_go_through_the_backend(db, config):
    backend = CatalogRecordingBackend()
    db.backend = backend

    info = inspect_procedure(db, "dbo.usp_PlaceOrder")
    assert {"find_routine", "parameters", "references"} <= set(backend.asked)
    assert [p.name for p in info.parameters] == [
        "@CustomerId",
        "@ProductId",
        "@Quantity",
        "@OrderId",
    ]

    tables, skipped = plan_tables(db, info.writes, config.safety.max_rows_per_table)
    run_case(db, info, PLACE_ORDER_CASES[0]["params"], tables, skipped, config)
    assert "build_call" in backend.asked


def test_risk_rules_come_from_the_backend():
    no_rules = SqlServerBackend()
    no_rules.risk_rules = []

    sql = "CREATE PROCEDURE dbo.p AS EXEC xp_cmdshell 'dir'"
    assert [r.code for r in analyze_risks(sql)] == ["external_side_effect"]
    assert analyze_risks(sql, no_rules) == []
