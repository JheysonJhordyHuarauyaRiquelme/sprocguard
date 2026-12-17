import asyncio
import json

import pytest
from conftest import PLACE_ORDER_CASES
from mcp.server.mcpserver.exceptions import ToolError

from sprocguard import service
from sprocguard.cli import main
from sprocguard.config import ConfigError, load_config
from sprocguard.server import build_server, explain_errors


def test_mcp_server_exposes_tools_with_annotations():
    server = build_server()
    tools = asyncio.run(server.list_tools())
    names = {t.name: t for t in tools}
    assert set(names) == {
        "inspect_procedure",
        "suggest_cases",
        "capture_baseline",
        "capture_cases",
        "verify_procedure",
        "generate_tsqlt_tests",
        "list_baselines",
    }
    assert names["verify_procedure"].annotations.read_only_hint is True
    assert names["capture_baseline"].annotations.read_only_hint is False
    assert names["capture_cases"].annotations.read_only_hint is False
    schema = names["capture_baseline"].input_schema
    assert set(schema["required"]) == {"procedure", "cases"}
    cases_schema = names["capture_cases"].input_schema
    assert set(cases_schema["required"]) == {"paths"}


def test_init_and_load_config(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    config = load_config()
    assert config.safety.allowed_databases == ["DemoShop"]
    assert config.connection.driver == "pyodbc"
    assert config.baseline_path == (tmp_path / ".sprocguard" / "baselines").resolve()
    assert main(["init"]) == 1  # never overwrites


def test_config_requires_allowed_databases(tmp_path):
    path = tmp_path / "sprocguard.toml"
    path.write_text('[connection]\nodbc = "x"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="allowed_databases"):
        load_config(path)
    path.write_text(
        '[connection]\nodbc = "x"\n[safety]\nallowed_databases=["A"]\ntypo = 1\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="Unknown keys"):
        load_config(path)


def test_cli_reports_missing_config(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["list"]) == 1
    assert "Configuration file not found" in capsys.readouterr().err


def test_tool_errors_reach_the_agent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no sprocguard.toml here
    server = build_server()
    with pytest.raises(Exception) as info:
        asyncio.run(server.call_tool("inspect_procedure", {"procedure": "dbo.x"}))
    assert "Configuration file not found" in str(info.value)


CONFIG_WITH_ODBC = """
[connection]
odbc = "Driver={ODBC Driver 18 for SQL Server};Server=dev-box;Trusted_Connection=yes"
[safety]
allowed_databases = ["DemoShop"]
"""


def test_environment_can_switch_the_connection_to_a_ci_server(tmp_path, monkeypatch):
    path = tmp_path / "sprocguard.toml"
    path.write_text(CONFIG_WITH_ODBC, encoding="utf-8")
    monkeypatch.setenv("SPROCGUARD_SERVER", "localhost")
    monkeypatch.setenv("SPROCGUARD_PORT", "14330")
    monkeypatch.setenv("SPROCGUARD_USER", "sa")
    monkeypatch.setenv("SPROCGUARD_DATABASE", "DemoShop")

    connection = load_config(path).connection

    assert connection.driver == "pymssql"
    assert (connection.server, connection.port, connection.user) == ("localhost", 14330, "sa")
    assert connection.database == "DemoShop"
    assert connection.password_env == "SPROCGUARD_PASSWORD"
    assert load_config(path).safety.allowed_databases == ["DemoShop"]


def test_environment_can_replace_the_odbc_string(tmp_path, monkeypatch):
    path = tmp_path / "sprocguard.toml"
    path.write_text(CONFIG_WITH_ODBC, encoding="utf-8")
    monkeypatch.setenv("SPROCGUARD_ODBC", "Driver={x};Server=ci")
    assert load_config(path).connection.odbc == "Driver={x};Server=ci"


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"SPROCGUARD_ODBC": "x", "SPROCGUARD_SERVER": "y"}, "not both"),
        ({"SPROCGUARD_SERVER": "y", "SPROCGUARD_PORT": "abc"}, "must be a number"),
    ],
)
def test_invalid_environment_overrides(tmp_path, monkeypatch, env, message):
    path = tmp_path / "sprocguard.toml"
    path.write_text(CONFIG_WITH_ODBC, encoding="utf-8")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ConfigError, match=message):
        load_config(path)


@pytest.mark.parametrize("module_name", ["pyodbc", "pymssql", "_mssql", "pymssql._pymssql"])
def test_explain_errors_wraps_database_driver_exceptions(module_name):
    driver_error = type("ProgrammingError", (Exception,), {"__module__": module_name})

    @explain_errors
    def failing_tool():
        raise driver_error("Login failed for user 'sa'")

    with pytest.raises(ToolError) as exc_info:
        failing_tool()

    assert str(exc_info.value).startswith("SQL Server error:")
    assert "Login failed for user 'sa'" in str(exc_info.value)


def test_explain_errors_preserves_non_driver_exceptions():
    @explain_errors
    def failing_tool():
        raise ValueError("unexpected bug")

    with pytest.raises(ValueError, match="unexpected bug"):
        failing_tool()


def _config_with_engine(tmp_path, engine_line):
    path = tmp_path / "sprocguard.toml"
    path.write_text(
        f'[connection]\n{engine_line}odbc = "x"\n[safety]\nallowed_databases = ["DemoShop"]\n',
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("engine_line", ["", 'engine = "sqlserver"\n', 'engine = "SQLServer"\n'])
def test_engine_defaults_to_sql_server(tmp_path, engine_line):
    config = load_config(_config_with_engine(tmp_path, engine_line))
    assert config.connection.engine == "sqlserver"


@pytest.mark.parametrize("engine", ["postgresql", "postgres", "PostgreSQL"])
def test_postgresql_engine(tmp_path, engine):
    path = tmp_path / "sprocguard.toml"
    path.write_text(
        f'[connection]\nengine = "{engine}"\nserver = "localhost"\nuser = "postgres"\n'
        'database = "demoshop"\n[safety]\nallowed_databases = ["demoshop"]\n',
        encoding="utf-8",
    )
    connection = load_config(path).connection
    assert connection.engine == "postgresql"
    assert connection.port is None


def test_postgresql_refuses_an_odbc_string(tmp_path):
    path = _config_with_engine(tmp_path, 'engine = "postgresql"\n')
    with pytest.raises(ConfigError, match=r"\[connection\]\.odbc is for SQL Server"):
        load_config(path)


@pytest.mark.parametrize("engine_line", ['engine = "oracle"\n', "engine = 1\n"])
def test_unknown_engine_is_refused(tmp_path, engine_line):
    with pytest.raises(ConfigError, match=r"\[connection\]\.engine"):
        load_config(_config_with_engine(tmp_path, engine_line))


def test_environment_override_keeps_the_engine(tmp_path, monkeypatch):
    path = _config_with_engine(tmp_path, 'engine = "sqlserver"\n')
    monkeypatch.setenv("SPROCGUARD_SERVER", "localhost")
    assert load_config(path).connection.engine == "sqlserver"


def test_mcp_capture_cases_captures_folder_and_respects_skip_missing(tmp_path, db, monkeypatch):
    config_file = tmp_path / "sprocguard.toml"
    config_file.write_text(
        '[connection]\nodbc = "fake"\n[safety]\nallowed_databases = ["DemoShop"]\n',
        encoding="utf-8",
    )
    folder = tmp_path / "db-cases"
    folder.mkdir()
    (folder / "usp_PlaceOrder.json").write_text(json.dumps(PLACE_ORDER_CASES), encoding="utf-8")
    (folder / "dbo.usp_GetCustomerOrders.json").write_text(
        json.dumps([{"name": "VIP orders", "params": {"@CustomerId": 1}}]),
        encoding="utf-8",
    )
    monkeypatch.setattr(service, "connect", lambda cfg: db)

    server = build_server(str(config_file))
    call_result = asyncio.run(server.call_tool("capture_cases", {"paths": [str(folder)]}))
    results = {r["procedure"]: r for r in call_result.structured_content["result"]}
    assert set(results) == {"dbo.usp_PlaceOrder", "dbo.usp_GetCustomerOrders"}
    assert results["dbo.usp_PlaceOrder"]["status"] == "captured"
    assert results["dbo.usp_GetCustomerOrders"]["status"] == "captured"

    # Existing baselines fail unless overwrite=True.
    with pytest.raises(Exception, match="already exists"):
        asyncio.run(server.call_tool("capture_cases", {"paths": [str(folder)]}))

    # Missing procedure fails unless skip_missing=True.
    (folder / "usp_NotCreatedYet.json").write_text(
        json.dumps([{"name": "new proc", "params": {}}]), encoding="utf-8"
    )
    with pytest.raises(Exception, match="usp_NotCreatedYet"):
        asyncio.run(server.call_tool("capture_cases", {"paths": [str(folder)], "overwrite": True}))

    skipped_call = asyncio.run(
        server.call_tool(
            "capture_cases",
            {"paths": [str(folder)], "overwrite": True, "skip_missing": True},
        )
    )
    skipped_results = {r["procedure"]: r for r in skipped_call.structured_content["result"]}
    assert skipped_results["dbo.usp_NotCreatedYet"]["status"] == "skipped"
    assert skipped_results["dbo.usp_PlaceOrder"]["status"] == "captured"


def test_mcp_generate_tsqlt_refuses_postgresql(tmp_path, db, monkeypatch):
    from sprocguard.backends import POSTGRES

    config_file = tmp_path / "sprocguard.toml"
    config_file.write_text(
        '[connection]\nodbc = "fake"\n[safety]\nallowed_databases = ["DemoShop"]\n',
        encoding="utf-8",
    )
    db.backend = POSTGRES
    monkeypatch.setattr(service, "connect", lambda cfg: db)
    server = build_server(str(config_file))
    with pytest.raises(Exception, match="only available for SQL Server"):
        asyncio.run(server.call_tool("generate_tsqlt_tests", {"procedure": "usp_X"}))


def test_environment_can_switch_the_engine(tmp_path, monkeypatch):
    path = _config_with_engine(tmp_path, "")
    monkeypatch.setenv("SPROCGUARD_ENGINE", "postgres")
    monkeypatch.setenv("SPROCGUARD_SERVER", "localhost")
    monkeypatch.setenv("SPROCGUARD_PORT", "5432")
    connection = load_config(path).connection
    assert connection.engine == "postgresql"
    assert connection.odbc is None
    assert connection.port == 5432
