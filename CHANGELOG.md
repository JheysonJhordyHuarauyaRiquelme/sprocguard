# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed
- The suggested case count understands PL/pgSQL: on PostgreSQL it counts `IF`, `ELSIF`, `CASE`,
  loops (once each, on `LOOP`, so `WHILE`/`FOR`/`FOREACH ... LOOP` are covered), `RAISE EXCEPTION`
  and `EXCEPTION WHEN`, ignores `END IF`/`END LOOP`/`END CASE`, and strips the text with the
  PostgreSQL rules so keywords in dollar-quoted strings and comments do not count (#45). Each
  backend has a `branch_pattern`; the SQL Server count is unchanged.

## [0.5.0] - 2026-12-17

PostgreSQL support (preview), designed in #25.

### Added
- PostgreSQL 14+ as a second engine: set `[connection].engine = "postgresql"` (or `"postgres"`)
  and install `pip install "sprocguard[postgres]"`. The CLI, the MCP server and the GitHub Action
  work with procedures (`CALL`, with `OUT`/`INOUT` values as outputs) and functions
  (`SELECT * FROM`); overloads are resolved by signature. Each call runs under a `SAVEPOINT`
  inside a transaction that is always rolled back, with `SET LOCAL lock_timeout`. Catalog
  introspection, risk rules for PL/pgSQL and edge values for PostgreSQL types in
  `suggest_cases` are included. An ODBC string is refused on PostgreSQL with a clear message.
- GitHub Action: new `engine` input (defaults to `[connection].engine`) and `postgres-image`
  input (default `postgres:17`). With PostgreSQL it starts the server in Docker, runs the setup
  scripts with `psql` and recreates the database between the base branch and the pull request
  in `mode: base-branch`. `SPROCGUARD_ENGINE` replaces the engine from the configuration file.
- PostgreSQL demo: cases for both routines, a "harmless refactor" in
  `examples/postgres/regression.sql` and `examples/postgres/sprocguard.postgres.toml`.
- MCP tool `capture_cases`: captures the baselines for every cases file in the given files or
  folders over one connection, like `sprocguard capture-cases` (#16, thanks @techkayacodes).
- The integration workflow runs the PostgreSQL demo against a real PostgreSQL 17, directly and
  through the action.
- `glama.json` for the Glama listing.

### Changed
- `[connection].port` is now optional and defaults to the engine's port (1433 or 5432).
- The connection, catalog introspection, risk rules and the call batch live in the database
  backend (`backends` package). SQL Server behavior and every SQL Server statement are
  unchanged; `sprocguard.db.connect()` still works.

### Known limitations on PostgreSQL
- `capture-cases` (and the action's `mode: base-branch`) adds `dbo.` to bare file names; name
  the files `public.usp_x.json` for now (#43).
- tSQLt export is SQL Server only (#44).

## [0.4.0] - 2026-12-09

### Added
- `sprocguard list --table NAME` shows only the baselines that watch that table; the name is
  matched case-insensitively and with or without brackets or schema. `list` output now includes
  `watched_tables` (#23, thanks @techkayacodes).
- Tests for `explain_errors()`: SQL Server driver errors reach the AI agent as a clear tool
  error, and other exceptions pass through unchanged (#17, thanks @techkayacodes).
- The Spanish README gains the full command list and the MCP tools table (#15).
- Normalize intervals as exact ISO 8601 durations, arrays/JSON values recursively,
  and PostgreSQL range bounds without requiring psycopg. Network addresses retain
  their string form; existing scalar normalization, including bool-to-int, is unchanged (#27, thanks @jwalith4418-Mj).
- PostgreSQL port of the demo database in `examples/postgres/demo.sql` (#26, thanks @alessiodicomo).
- `analysis.strip_comments_and_strings_pg()` for PostgreSQL comments, escape strings, double-quoted identifiers, and dollar-quoted bodies/literals (#28, thanks @techkayacodes).

### Changed
- Clearer message when a procedure is blocked because of table-valued parameters, with a test for that path (#24, thanks @AzalHoseinian).
- Engine-specific SQL for the protective transaction, the server clock, the current database
  and table snapshots moved to a new `backends` package (`SqlServerBackend`), the first step
  towards PostgreSQL support (#25). SQL Server behavior is unchanged.
- If opening the protective transaction fails halfway, the rollback still runs.

## [0.3.1] - 2026-11-29

### Added
- Unit tests for `db.normalize_value()` (#6, thanks @O1sumitkumar).
- Copyable base-branch comparison workflow in `examples/workflows/sprocguard.yml`, linked from the README (#18, thanks @CyberKun).
- The Spanish README links the copyable workflow too.

## [0.3.0] - 2026-11-14

### Added
- GitHub Action `mode: base-branch`: captures the baselines from the base branch in the same
  run (inputs `cases`, `base-ref`, `base-setup-scripts`), so nothing has to be committed.
- GitHub Action input `fail-on-change: false` reports behavior changes without failing.
- `sprocguard capture-cases <folder or files>` captures every cases file in one connection;
  the procedure comes from the file name. `--skip-missing` skips procedures that do not exist.
- `SPROCGUARD_BASELINE_DIR` stores baselines in another folder.
- Integration jobs that run `mode: base-branch` against a real SQL Server.
- `sprocguard verify --only-failures` keeps passing procedures to one line and shows
  only failing cases and their differences in text output (#9, thanks @enidchen0125).
- Troubleshooting section in the READMEs (#11, thanks @stepheng223).

### Fixed
- `sprocguard capture` reports a missing, unreadable or invalid `--cases` file with a
  one-line error instead of a Python traceback (#10, thanks @bfs2021).

### Changed
- The helper that reads cases files moved from `cli.py` to the new `cases` module, so the CLI
  and `capture-cases` share it.
- READMEs: "Three ways to use it" overview, GitHub Marketplace badge and links; the Spanish
  README gains badges, the roadmap and the pymssql install line.

## [0.2.0] - 2026-11-13

### Added
- GitHub Action (`action.yml`): starts a throwaway SQL Server, builds the database from your
  scripts and fails the pull request when a procedure no longer matches its baseline.
- `sprocguard verify --markdown-report PATH` writes a Markdown report for pull requests and
  CI job summaries.
- `SPROCGUARD_SERVER`, `SPROCGUARD_PORT`, `SPROCGUARD_USER` and `SPROCGUARD_DATABASE`
  environment variables point an existing configuration at another server.
- Integration workflow that runs the demo against a real SQL Server on every change.
- Linting and formatting with ruff, type checking with mypy, and a coverage floor in CI.
- pre-commit hooks that run the same checks before each commit.
- Dependabot updates for Python dependencies and GitHub Actions.
- Contributing guide, security policy, issue templates and pull request template.
- End-to-end tests for the command-line interface.

### Changed
- pymssql connections use TDS 7.4, so dates come back as Python dates as with pyodbc.
- Every `zip()` call now states whether both sides must have the same length.

## [0.1.1] - 2026-11-12

### Added
- Published to PyPI (`pip install sprocguard`) and listed in the official MCP Registry.
- Release workflow with PyPI Trusted Publishing.

## [0.1.0] - 2026-11-12

### Added
- First release: `inspect`, `suggest`, `capture`, `verify`, `tsqlt`, `list` and `serve` commands.
- MCP server with six tools, an Agent Skill and a Claude Code plugin.
- Every run happens inside a transaction that is always rolled back.

[Unreleased]: https://github.com/JheysonJhordyHuarauyaRiquelme/sprocguard/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/JheysonJhordyHuarauyaRiquelme/sprocguard/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/JheysonJhordyHuarauyaRiquelme/sprocguard/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/JheysonJhordyHuarauyaRiquelme/sprocguard/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/JheysonJhordyHuarauyaRiquelme/sprocguard/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/JheysonJhordyHuarauyaRiquelme/sprocguard/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/JheysonJhordyHuarauyaRiquelme/sprocguard/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/JheysonJhordyHuarauyaRiquelme/sprocguard/releases/tag/v0.1.0
