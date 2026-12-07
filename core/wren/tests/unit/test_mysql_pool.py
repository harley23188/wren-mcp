"""Regression tests for the MySQL pool used by the concurrent MCP handlers."""

import asyncio
import threading
from contextlib import closing
from unittest.mock import MagicMock

import pytest

pytest.importorskip("sqlalchemy")
MySQLdb = pytest.importorskip("MySQLdb")

from wren.connector import mysql  # noqa: E402
from wren.model.data_source import DataSource  # noqa: E402


@pytest.fixture
def pool(monkeypatch):
    connections = []

    def connect(**kwargs):
        connection = MagicMock()
        connections.append(connection)
        return connection

    monkeypatch.setattr(MySQLdb, "connect", connect)
    monkeypatch.setattr(mysql, "_build_mysql_arrow_table", lambda cursor: cursor)
    info = DataSource.mysql.get_connection_info(
        {"host": "test", "port": "3306", "database": "test", "user": "test"}
    )
    with closing(mysql.create_connector(DataSource.mysql, info)) as connector:
        connector.query("SELECT 1")
        yield connector, connections


def test_idle_connection_replaced_before_running_sql(pool):
    connector, connections = pool
    connections[0].ping.side_effect = MySQLdb.OperationalError(4031, "expired")
    connector.query("SELECT my_function()")
    assert len(connections) == 2
    connections[0].close.assert_called_once()
    cursor = connections[1].cursor.return_value
    assert "ANSI_QUOTES" in cursor.execute.call_args_list[0].args[0]
    cursor.execute.assert_called_with("SELECT my_function()")


def test_closing_pool_allows_busy_lease_to_finish_then_closes_it(pool):
    connector, connections = pool
    with connector._cursor() as cursor:
        connector.close()
        connections[0].close.assert_not_called()
        cursor.execute("SELECT 1")
    connections[0].close.assert_called_once()
    with pytest.raises(RuntimeError, match="closed"):
        connector.query("SELECT 1")


def test_disconnected_lease_does_not_close_another_active_connection(pool):
    connector, connections = pool
    with connector._cursor() as busy:
        with pytest.raises(MySQLdb.OperationalError):
            with connector._cursor():
                raise MySQLdb.OperationalError(2013, "connection lost")
        connections[0].close.assert_not_called()
        connections[1].close.assert_called_once()
        busy.execute("SELECT 1")


@pytest.mark.parametrize("code", [2006, 2013, 4031])
def test_replay_verifiable_report_after_inflight_disconnect(pool, code):
    connector, connections = pool
    connections[0].cursor.return_value.execute.side_effect = MySQLdb.OperationalError(
        code, "disconnected during query"
    )
    sql = "SELECT COUNT(*) FROM receipts WHERE HEX(merchant_id) = HEX('demo')"
    connector.query(sql)
    assert len(connections) == 2
    connections[1].cursor.return_value.execute.assert_called_with(sql)


def test_second_disconnect_is_returned(pool, monkeypatch):
    connector, connections = pool

    def fail(cursor):
        raise MySQLdb.OperationalError(2013, "connection lost while reading")

    monkeypatch.setattr(mysql, "_build_mysql_arrow_table", fail)
    with pytest.raises(MySQLdb.OperationalError):
        connector.query("SELECT 1")
    assert len(connections) == 2
    assert all(c.close.call_count == 1 for c in connections)


@pytest.mark.parametrize(
    "code, sql",
    [
        (2006, "SELECT my_function()"),
        (2013, "SELECT @running_total"),
        (2006, "SELECT 1 /*! + 1 */"),
        (1064, "SELECT 1"),
    ],
)
def test_unclassified_sql_and_application_errors_do_not_replay(pool, code, sql):
    connector, connections = pool
    connections[0].cursor.return_value.execute.side_effect = MySQLdb.OperationalError(
        code, "query failed"
    )
    with pytest.raises(MySQLdb.OperationalError) as error:
        connector.query(sql)
    assert error.value.args[0] == code
    assert len(connections) == 1


def test_mcp_mysql_queries_overlap_on_separate_leases(pool, tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import pyarrow as pa  # noqa: PLC0415

    from wren.mcp_server import ServeContext, build_server  # noqa: PLC0415

    connector, connections = pool
    barrier = threading.Barrier(2, timeout=3)

    def read(cursor):
        barrier.wait()
        return pa.table({"ok": [1]})

    monkeypatch.setattr(mysql, "_build_mysql_arrow_table", read)
    engine = MagicMock(data_source=DataSource.mysql)
    engine.query.side_effect = connector.query
    mcp = build_server(ServeContext(tmp_path, engine, False, False))

    async def exercise():
        await asyncio.gather(
            *(mcp.call_tool("run_sql", {"sql": "SELECT 1"}) for _ in range(2))
        )

    asyncio.run(exercise())
    assert engine.query.call_count == 2
    assert len(connections) == 2
