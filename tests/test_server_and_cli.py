import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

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
        "verify_procedure",
        "generate_tsqlt_tests",
        "list_baselines",
    }
    assert names["verify_procedure"].annotations.read_only_hint is True
    assert names["capture_baseline"].annotations.read_only_hint is False
    schema = names["capture_baseline"].input_schema
    assert set(schema["required"]) == {"procedure", "cases"}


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
