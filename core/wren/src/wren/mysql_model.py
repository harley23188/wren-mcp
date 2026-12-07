"""Generate one model from the MySQL dictionary of the project's database."""

from __future__ import annotations

import re
from contextlib import closing
from pathlib import Path, PureWindowsPath

import yaml

from wren.context import require_schema_version
from wren.merchant_policy import merchant_columns, merchant_condition
from wren.model.data_source import DataSource
from wren.profile import expand_profile_secrets, resolve_profile_for_project
from wren.type_mapping import parse_type

# Use the primary index sequence, which may differ from column declaration order.
_TABLE_COLUMNS = """
SELECT c.TABLE_SCHEMA, t.TABLE_COMMENT, c.COLUMN_NAME, c.DATA_TYPE,
       c.COLUMN_TYPE, c.IS_NULLABLE, c.COLUMN_COMMENT, k.ORDINAL_POSITION
FROM information_schema.COLUMNS AS c
JOIN information_schema.TABLES AS t
  ON BINARY t.TABLE_SCHEMA = BINARY c.TABLE_SCHEMA
 AND BINARY t.TABLE_NAME = BINARY c.TABLE_NAME
LEFT JOIN information_schema.KEY_COLUMN_USAGE AS k
  ON BINARY k.TABLE_SCHEMA = BINARY c.TABLE_SCHEMA
 AND BINARY k.TABLE_NAME = BINARY c.TABLE_NAME
 AND k.COLUMN_NAME = c.COLUMN_NAME AND k.CONSTRAINT_NAME = 'PRIMARY'
WHERE BINARY c.TABLE_SCHEMA = BINARY DATABASE() AND BINARY c.TABLE_NAME = BINARY %s
ORDER BY c.ORDINAL_POSITION
"""

# Wren's model types describe values, not MySQL storage/display widths.
_MYSQL_ALIASES = {
    "tinytext": "VARCHAR",
    "text": "VARCHAR",
    "mediumtext": "VARCHAR",
    "longtext": "VARCHAR",
    "enum": "VARCHAR",
    "set": "VARCHAR",
    "tinyblob": "BINARY",
    "mediumblob": "BINARY",
    "longblob": "BINARY",
    "bit": "BINARY",
    "timestamp": "TIMESTAMP",
    "time": "Duration(Microsecond)",
    "year": "SMALLINT",
    "mediumint": "INT",
}


def _column_type(data_type: str, column_type: str) -> str:
    if data_type in {"tinyint", "smallint", "mediumint", "int", "bigint"}:
        base = _MYSQL_ALIASES.get(data_type, data_type.upper())
        if "unsigned" in column_type.split():
            return "UINTEGER" if base == "INT" else f"U{base}"
        return base
    if data_type == "decimal":
        # Wren accepts Arrow's precision-bearing decimal type names.
        match = re.fullmatch(
            r"decimal\((\d+),(\d+)\)", column_type.split(maxsplit=1)[0]
        )
        if not match:
            raise ValueError(f"Invalid MySQL DECIMAL type: {column_type}")
        precision, scale = map(int, match.groups())
        width = 128 if precision <= 38 else 256
        return f"Decimal{width}({precision}, {scale})"
    return _MYSQL_ALIASES.get(data_type) or parse_type(data_type, "mysql")


def _read_columns(connection_info, table: str) -> tuple:
    from wren.connector.mysql import MySqlConnector  # noqa: PLC0415

    try:
        import MySQLdb  # noqa: PLC0415
    except ImportError:
        raise ValueError(
            "Install the wrenai[mysql] extra to inspect MySQL metadata."
        ) from None
    try:
        with closing(MySqlConnector(connection_info)) as connector:
            with closing(connector.connection.cursor()) as cursor:
                cursor.execute(_TABLE_COLUMNS, (table,))
                return cursor.fetchall()
    except MySQLdb.Error as exc:
        raise ValueError(f"MySQL metadata lookup failed: {exc}") from exc


def generate_mysql_model(project: Path, table: str, *, merchant_scoped: bool) -> Path:
    if (
        not table
        or table.startswith(".")
        or table.endswith((" ", "."))
        or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in table)
        or PureWindowsPath(table).is_reserved()
    ):
        raise ValueError("Table name must be a portable model directory name.")

    version = require_schema_version(project)
    if version < 2:
        raise ValueError(
            "Model directories require a Wren project with schema_version >= 2."
        )
    models = project.resolve() / "models"
    directory = models / table
    target = directory / "metadata.yml"
    if target.resolve() != target or (directory / "ref_sql.sql").exists():
        raise ValueError(f"Expected a local table-model directory at {directory}.")
    if target.exists():
        raise FileExistsError(f"Model already exists: {target}")

    _, profile = resolve_profile_for_project(project)
    if profile.pop("datasource", None) != "mysql":
        raise ValueError("Configure a MySQL profile for this project first.")
    mapping = merchant_columns(profile)
    profile.pop("merchant_scope", None)
    column_name = "merchant_id" if merchant_scoped else None
    if mapping is not None:
        if table not in mapping:
            raise ValueError(f"No merchant_scope.models entry for table {table!r}.")
        column_name = mapping[table]
    settings = expand_profile_secrets(profile, project_path=project)
    # Pydantic's validation errors can contain the original connection settings.
    try:
        info = DataSource.mysql.get_connection_info(settings)
    except ValueError:
        raise ValueError(
            "Invalid MySQL connection settings in the project profile."
        ) from None
    rows = _read_columns(info, table)
    if not rows:
        raise ValueError(
            f"Table {table!r} was not found or its metadata is not visible."
        )

    schema, description = rows[0][:2]
    columns = []
    key_parts = []
    for _, _, name, data_type, column_type, nullable, comment, key_order in rows:
        column = {
            "name": name,
            "type": _column_type(data_type, column_type),
            "not_null": nullable == "NO",
        }
        if comment:
            column["properties"] = {"description": comment}
        if key_order is not None:
            key_parts.append((key_order, name))
        columns.append(column)
    model = {
        "name": table,
        "table_reference": {"catalog": "", "schema": schema, "table": table},
        "columns": columns,
    }
    if description:
        model["properties"] = {"description": description}
    if key_parts:
        keys = [name for _, name in sorted(key_parts)]
        if len(keys) > 1 and version < 4:
            raise ValueError("Composite primary keys require schema_version >= 4.")
        model["primary_key"] = keys[0] if len(keys) == 1 else keys
    if column_name is not None:
        if not any(
            c["name"] == column_name and c["type"] in {"CHAR", "VARCHAR", "TEXT"}
            for c in columns
        ):
            raise ValueError(
                f"Merchant scope requires a text column {column_name!r} on {table!r}."
            )
        model["row_level_access_controls"] = [
            {
                "name": "merchant_scope",
                "required_properties": [{"name": "one_id", "required": True}],
                "condition": merchant_condition(column_name),
            }
        ]

    content = yaml.safe_dump(model, sort_keys=False, allow_unicode=True)
    directory.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as output:
        try:
            output.write(content)
            output.flush()
        except OSError:
            output.close()
            target.unlink()
            raise
    return target
