"""Configuration loading for sprocguard.

Configuration lives in a ``sprocguard.toml`` file in the project folder (or the
path given in the ``SPROCGUARD_CONFIG`` environment variable). Secrets are never
stored in the file: passwords are read from an environment variable.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_NAME = "sprocguard.toml"

# Database engines sprocguard can talk to, and other names accepted for them.
SUPPORTED_ENGINES = ("sqlserver", "postgresql")
ENGINE_ALIASES = {"postgres": "postgresql"}


class ConfigError(Exception):
    """Raised when the configuration is missing or invalid."""


@dataclass
class ConnectionConfig:
    # Database engine: "sqlserver" (the default, so existing configuration files keep
    # working unchanged) or "postgresql".
    engine: str = "sqlserver"
    # Option A (SQL Server only): an ODBC connection string (works with Windows authentication).
    odbc: str | None = None
    # Option B: server parameters (pymssql on SQL Server, psycopg on PostgreSQL).
    server: str | None = None
    # None means the engine's default port (1433 for SQL Server, 5432 for PostgreSQL).
    port: int | None = None
    user: str | None = None
    password_env: str = "SPROCGUARD_PASSWORD"
    database: str | None = None

    @property
    def driver(self) -> str:
        return "pyodbc" if self.odbc else "pymssql"


@dataclass
class SafetyConfig:
    # sprocguard refuses to run against any database that is not listed here.
    allowed_databases: list[str] = field(default_factory=list)
    # Tables bigger than this are not snapshotted (their changes are not compared).
    max_rows_per_table: int = 5000
    # Procedures with external side effects (e-mail, xp_cmdshell, linked servers...)
    # are refused unless this is true, because a rollback cannot undo them.
    allow_external_side_effects: bool = False
    # Seconds to wait for a lock before giving up.
    lock_timeout_seconds: int = 10


@dataclass
class StorageConfig:
    baseline_dir: str = ".sprocguard/baselines"
    tsqlt_dir: str = ".sprocguard/tsqlt"


@dataclass
class Config:
    connection: ConnectionConfig
    safety: SafetyConfig
    storage: StorageConfig
    root: Path

    @property
    def baseline_path(self) -> Path:
        return (self.root / self.storage.baseline_dir).resolve()

    @property
    def tsqlt_path(self) -> Path:
        return (self.root / self.storage.tsqlt_dir).resolve()


def _section(data: dict, name: str) -> dict:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a table in {DEFAULT_CONFIG_NAME}")
    return value


def _build(cls, values: dict, section: str):
    allowed = set(cls.__dataclass_fields__)
    unknown = set(values) - allowed
    if unknown:
        raise ConfigError(f"Unknown keys in [{section}]: {', '.join(sorted(unknown))}")
    return cls(**values)


def _apply_environment(connection: ConnectionConfig) -> ConnectionConfig:
    """Let environment variables replace the connection from the file.

    This keeps one ``sprocguard.toml`` in the repository while CI points it at a
    throwaway server: ``SPROCGUARD_ODBC`` replaces it with an ODBC string, and
    ``SPROCGUARD_SERVER`` (with ``SPROCGUARD_PORT``, ``SPROCGUARD_USER`` and
    ``SPROCGUARD_DATABASE``) replaces it with a pymssql connection whose password
    is read from ``SPROCGUARD_PASSWORD``. ``SPROCGUARD_ENGINE`` replaces the engine.
    The [safety] rules still apply.
    """
    engine = os.environ.get("SPROCGUARD_ENGINE")
    if engine:
        connection.engine = engine
    odbc = os.environ.get("SPROCGUARD_ODBC")
    server = os.environ.get("SPROCGUARD_SERVER")
    if odbc and server:
        raise ConfigError("Set SPROCGUARD_ODBC or SPROCGUARD_SERVER, not both.")
    if odbc:
        connection.odbc = odbc
    elif server:
        port = os.environ.get("SPROCGUARD_PORT")
        if port is not None and not port.isdigit():
            raise ConfigError(f"SPROCGUARD_PORT must be a number, got {port!r}.")
        connection = ConnectionConfig(
            engine=connection.engine,
            server=server,
            port=int(port) if port is not None else None,
            user=os.environ.get("SPROCGUARD_USER") or connection.user,
            password_env="SPROCGUARD_PASSWORD",
            database=os.environ.get("SPROCGUARD_DATABASE") or connection.database,
        )
    return connection


def _check_engine(connection: ConnectionConfig) -> None:
    if not isinstance(connection.engine, str):
        raise ConfigError('[connection].engine must be a string, for example "sqlserver".')
    engine = connection.engine.strip().lower()
    engine = ENGINE_ALIASES.get(engine, engine)
    if engine not in SUPPORTED_ENGINES:
        raise ConfigError(
            f"Unknown [connection].engine {connection.engine!r}. "
            f"Supported: {', '.join(SUPPORTED_ENGINES)}."
        )
    connection.engine = engine
    if engine == "postgresql" and connection.odbc:
        raise ConfigError(
            "[connection].odbc is for SQL Server. On PostgreSQL set server, port, user, "
            "password_env and database instead."
        )


def load_config(path: str | os.PathLike | None = None) -> Config:
    """Load configuration from ``path``, ``$SPROCGUARD_CONFIG`` or ``./sprocguard.toml``."""
    candidate = path or os.environ.get("SPROCGUARD_CONFIG") or DEFAULT_CONFIG_NAME
    config_file = Path(candidate).expanduser()
    if not config_file.is_file():
        raise ConfigError(
            f"Configuration file not found: {config_file.resolve()}. "
            f"Run 'sprocguard init' to create one."
        )
    with config_file.open("rb") as fh:
        data = tomllib.load(fh)

    connection = _apply_environment(
        _build(ConnectionConfig, _section(data, "connection"), "connection")
    )
    safety = _build(SafetyConfig, _section(data, "safety"), "safety")
    storage = _build(StorageConfig, _section(data, "storage"), "storage")
    # Lets CI keep temporary baselines outside the repository (see the base-branch mode).
    if os.environ.get("SPROCGUARD_BASELINE_DIR"):
        storage.baseline_dir = os.environ["SPROCGUARD_BASELINE_DIR"]

    _check_engine(connection)
    if not connection.odbc and not connection.server:
        raise ConfigError("Set either [connection].odbc or [connection].server.")
    if not safety.allowed_databases:
        raise ConfigError(
            "[safety].allowed_databases is empty. List the development databases "
            "sprocguard may use; it refuses to run anywhere else."
        )
    return Config(
        connection=connection, safety=safety, storage=storage, root=config_file.parent.resolve()
    )


SAMPLE_CONFIG = """\
# sprocguard configuration. Point it ONLY at a development database.

[connection]
# Database engine: "sqlserver" (default) or "postgresql".
# On PostgreSQL use Option B (pip install "sprocguard[postgres]"); port defaults to 5432.
# engine = "sqlserver"

# Option A (recommended on Windows): an ODBC connection string.
# Use "ODBC Driver 17 for SQL Server" if that is the driver installed on your machine.
odbc = "Driver={ODBC Driver 18 for SQL Server};Server=localhost;Database=DemoShop;Trusted_Connection=yes;TrustServerCertificate=yes"

# Option B: SQL authentication through pymssql (pip install "sprocguard[pymssql]").
# The password is read from the environment variable named in password_env.
# server = "localhost"
# port = 1433
# user = "sa"
# password_env = "SPROCGUARD_PASSWORD"
# database = "DemoShop"

[safety]
# sprocguard refuses to connect to any database not in this list.
allowed_databases = ["DemoShop"]
max_rows_per_table = 5000
allow_external_side_effects = false
lock_timeout_seconds = 10

[storage]
# Commit these folders to git: they are your safety net.
baseline_dir = ".sprocguard/baselines"
tsqlt_dir = ".sprocguard/tsqlt"
"""
