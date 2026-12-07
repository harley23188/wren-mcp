"""CLI model generation with isolated dictionary rows and no business database."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from typer.testing import CliRunner

from wren.context_cli import context_app
from wren.mysql_model import _column_type


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "wren_project.yml").write_text(
        "name: shop\nschema_version: 5\nprofile: test-db\ndata_source: mysql\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("MODEL_TEST_SECRET=dummy\n", encoding="utf-8")
    monkeypatch.setattr(
        "wren.profile._load_raw",
        lambda: {
            "profiles": {
                "test-db": {
                    "datasource": "mysql",
                    "database": "shop",
                    "host": "localhost",
                    "user": "test",
                    "password": "${MODEL_TEST_SECRET}",
                    "port": "3306",
                }
            }
        },
    )
    monkeypatch.setitem(sys.modules, "MySQLdb", SimpleNamespace(Error=RuntimeError))
    rows = [
        ("shop", "经营日报", "id", "bigint", "bigint unsigned", "NO", "", 2),
        ("shop", "经营日报", "merchant_id", "varchar", "varchar(32)", "NO", "", 1),
        (
            "shop",
            "经营日报",
            "amount",
            "decimal",
            "decimal(12,2)",
            "YES",
            "交易金额",
            None,
        ),
    ]
    connector = Mock()
    cursor = connector.connection.cursor.return_value
    cursor.fetchall.return_value = rows
    factory = Mock(return_value=connector)
    monkeypatch.setattr("wren.connector.mysql.MySqlConnector", factory)
    return tmp_path, factory, cursor


def run(path, *args):
    return CliRunner().invoke(
        context_app, ["generate-model", "--path", str(path), *args]
    )


def test_generates_only_model(project):
    path, connector, cursor = project
    result = run(path, "--table", "daily", "--merchant-scoped")
    assert result.exit_code == 0, result.output
    sql, params = cursor.execute.call_args.args
    assert "information_schema.COLUMNS" in sql and params == ("daily",)
    assert connector.call_args.args[0].password.get_secret_value() == "dummy"
    connector.return_value.close.assert_called_once()
    cursor.close.assert_called_once()
    model = yaml.safe_load(
        (path / "models/daily/metadata.yml").read_text(encoding="utf-8")
    )
    assert model["table_reference"] == {
        "catalog": "",
        "schema": "shop",
        "table": "daily",
    }
    assert model["primary_key"] == ["merchant_id", "id"]
    assert model["properties"]["description"] == "经营日报"
    assert [c["type"] for c in model["columns"]] == [
        "UBIGINT",
        "VARCHAR",
        "Decimal128(12, 2)",
    ]
    assert model["columns"][2]["properties"]["description"] == "交易金额"
    assert not model["columns"][2]["not_null"]
    assert model["row_level_access_controls"][0]["required_properties"] == [
        {"name": "one_id", "required": True}
    ]
    assert not (path / "target").exists()


def test_existing_model_is_preserved(project):
    path, factory, _ = project
    directory = path / "models" / "existing"
    directory.mkdir(parents=True)
    model = directory / "metadata.yml"
    model.write_text("custom", encoding="utf-8")
    assert run(path, "--table", "existing").exit_code == 1
    assert model.read_text() == "custom"
    factory.assert_not_called()


@pytest.mark.parametrize("column", ["owner_id", "Tenant-Key"])
def test_configured_merchant_column_generates_working_filter(
    project, column, monkeypatch
):
    from wren.profile import _load_raw  # noqa: PLC0415
    from wren.profile_cli import profile_app  # noqa: PLC0415
    from wren.serve_cli import serve_app  # noqa: PLC0415

    path, _, cursor = project
    raw = _load_raw()
    monkeypatch.setattr("wren.profile._load_raw", lambda: raw)
    monkeypatch.setattr("wren.profile._save_raw", lambda data: raw.update(data))
    profile_file = path / "business-db.yml"
    profile_file.write_text(
        yaml.safe_dump(
            raw["profiles"]["test-db"]
            | {"merchant_scope": {"models": {"daily_stat": column}}}
        ),
        encoding="utf-8",
    )
    imported = CliRunner().invoke(
        profile_app,
        ["add", "test-db", "--from-file", str(profile_file), "--no-validate"],
    )
    assert imported.exit_code == 0, imported.output
    cursor.fetchall.return_value = [
        ("shop", "", "id", "int", "int", "NO", "", 1),
        ("shop", "", column, "varchar", "varchar(64)", "NO", "", None),
    ]
    result = run(path, "--table", "daily_stat")
    assert result.exit_code == 0, result.output
    build = CliRunner().invoke(context_app, ["build", "--path", str(path)])
    assert build.exit_code == 0, build.output
    server = Mock()
    monkeypatch.setattr("wren.mcp_server.run_server", server)
    start = [
        "mcp",
        "--project",
        str(path),
        "--merchant-scoped",
        "--transport",
        "http",
        "--quiet",
    ]
    if column == "Tenant-Key":
        start.extend(["--profile", "test-db"])
    result = CliRunner().invoke(serve_app, start)
    assert result.exit_code == 0, result.exception
    with server.call_args.args[0].engine as engine:
        plan = engine.dry_plan(
            "SELECT id FROM daily_stat", properties={"one_id": "'A'"}
        )
        assert column in plan and "'A'" in plan and "REPLACE(" in plan.upper()
    raw["profiles"]["test-db"]["merchant_scope"]["models"]["daily_stat"] = (
        "wrong_column"
    )
    invalid = CliRunner().invoke(serve_app, start)
    assert invalid.exit_code != 0
    unscoped = CliRunner().invoke(
        serve_app, [arg for arg in start if arg != "--merchant-scoped"]
    )
    assert unscoped.exit_code != 0
    assert "requires --merchant-scoped" in unscoped.output
    server.assert_called_once()


def test_missing_table_and_invalid_scope_write_nothing(project):
    path, _, cursor = project
    cursor.fetchall.return_value = []
    assert run(path, "--table", "missing").exit_code == 1
    cursor.fetchall.return_value = [("shop", "", "id", "int", "int", "NO", "", None)]
    assert run(path, "--table", "orders", "--merchant-scoped").exit_code == 1
    assert not (path / "models").exists()
    assert run(path, "--table", "orders").exit_code == 0
    model = yaml.safe_load((path / "models/orders/metadata.yml").read_text())
    assert "primary_key" not in model and "row_level_access_controls" not in model


@pytest.mark.parametrize(
    "mapping", [{"other": "merchant_id"}, {"daily": "amount"}, {"daily": "absent"}]
)
def test_configured_profile_never_generates_unprotected_model(
    project, mapping, monkeypatch
):
    from wren.profile import _load_raw  # noqa: PLC0415

    path, _, _ = project
    raw = _load_raw()
    raw["profiles"]["test-db"]["merchant_scope"] = {"models": mapping}
    monkeypatch.setattr("wren.profile._load_raw", lambda: raw)
    assert run(path, "--table", "daily").exit_code == 1
    assert not (path / "models").exists()


@pytest.mark.parametrize(
    ("name", "raw", "expected"),
    [
        ("longtext", "longtext", "VARCHAR"),
        ("datetime", "datetime(3)", "DATETIME"),
        ("mediumint", "mediumint unsigned", "UINTEGER"),
        ("bigint", "bigint(20)", "BIGINT"),
    ],
)
def test_model_types(name, raw, expected):
    assert _column_type(name, raw) == expected
