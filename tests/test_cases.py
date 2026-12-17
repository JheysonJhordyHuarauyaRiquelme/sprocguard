import pytest

from sprocguard.capture import CaptureError
from sprocguard.cases import collect_case_files, procedure_for


@pytest.mark.parametrize(
    ("file_name", "procedure"),
    [
        ("usp_PlaceOrder.json", "dbo.usp_PlaceOrder"),
        ("sales.usp_PlaceOrder.json", "sales.usp_PlaceOrder"),
        ("dbo.usp_GetCustomerOrders.json", "dbo.usp_GetCustomerOrders"),
    ],
)
def test_procedure_name_comes_from_the_file_name(file_name, procedure):
    assert procedure_for(f"cases/{file_name}") == procedure


def test_collect_expands_folders_and_removes_duplicates(tmp_path):
    folder = tmp_path / "cases"
    folder.mkdir()
    for name in ("b.json", "a.json", "notes.txt"):
        (folder / name).write_text("[]", encoding="utf-8")

    files = collect_case_files([str(folder), str(folder / "a.json")])

    assert [f.name for f in files] == ["a.json", "b.json"]


def test_collect_reports_missing_paths_and_empty_folders(tmp_path):
    with pytest.raises(CaptureError, match="not found"):
        collect_case_files([str(tmp_path / "nope")])
    with pytest.raises(CaptureError, match=r"no \.json cases files"):
        collect_case_files([str(tmp_path)])


def test_baseline_dir_can_come_from_the_environment(tmp_path, monkeypatch):
    from sprocguard.config import load_config

    config_file = tmp_path / "sprocguard.toml"
    config_file.write_text(
        '[connection]\nserver = "x"\nuser = "sa"\n[safety]\nallowed_databases = ["D"]\n',
        encoding="utf-8",
    )
    target = tmp_path / "temp-baselines"
    monkeypatch.setenv("SPROCGUARD_BASELINE_DIR", str(target))

    assert load_config(config_file).baseline_path == target.resolve()


@pytest.mark.parametrize(
    ("file_name", "procedure"),
    [
        ("usp_PlaceOrder.json", "usp_PlaceOrder"),
        ("sales.usp_PlaceOrder.json", "sales.usp_PlaceOrder"),
        ("public.place_order.json", "public.place_order"),
    ],
)
def test_procedure_name_without_default_schema_keeps_the_file_name(file_name, procedure):
    # PostgreSQL has no dbo schema: a bare name is resolved through the search_path.
    assert procedure_for(f"cases/{file_name}", default_schema=None) == procedure


def _capture_cases_procedures(tmp_path, monkeypatch, connection: str) -> list[str]:
    """Run service.capture_cases on two cases files and return the procedure names it used."""
    from sprocguard import capture, service

    config_file = tmp_path / "sprocguard.toml"
    config_file.write_text(
        f'[connection]\n{connection}\n[safety]\nallowed_databases = ["demoshop"]\n',
        encoding="utf-8",
    )
    folder = tmp_path / "db-cases"
    folder.mkdir()
    for name in ("usp_PlaceOrder.json", "sales.usp_Refund.json"):
        (folder / name).write_text('[{"name": "x", "params": {}}]', encoding="utf-8")

    class _NoDb:
        def close(self) -> None:
            pass

    seen: list[str] = []

    def fake_capture(db, config, procedure, cases, watch_tables, overwrite):
        seen.append(procedure)
        return {"baseline_file": None, "warnings": []}

    monkeypatch.setattr(service, "connect", lambda cfg: _NoDb())
    monkeypatch.setattr(capture, "capture_baseline", fake_capture)
    service.capture_cases([str(folder)], config_path=str(config_file))
    return sorted(seen)


def test_capture_cases_qualifies_bare_names_with_dbo_on_sql_server(tmp_path, monkeypatch):
    assert _capture_cases_procedures(tmp_path, monkeypatch, 'odbc = "fake"') == [
        "dbo.usp_PlaceOrder",
        "sales.usp_Refund",
    ]


def test_capture_cases_keeps_bare_names_on_postgresql(tmp_path, monkeypatch):
    connection = 'engine = "postgresql"\nserver = "localhost"\ndatabase = "demoshop"\nuser = "dev"'
    assert _capture_cases_procedures(tmp_path, monkeypatch, connection) == [
        "sales.usp_Refund",
        "usp_PlaceOrder",
    ]
