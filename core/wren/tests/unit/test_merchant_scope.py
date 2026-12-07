"""HTTP MCP 商户身份和受控模型的请求级回归测试。"""

# Optional MCP and MySQL dependencies must be checked before the Wren imports.
# ruff: noqa: E402

import asyncio
import base64
import json
import secrets
import time
from unittest.mock import Mock

import httpx
import jwt
import pyarrow as pa
import pytest
from loguru import logger

pytest.importorskip("mcp")
# 商户模式的数据源固定为 MySQL，错误号只从该驱动自己的异常里取。
MySQLdb = pytest.importorskip("MySQLdb")
from wren.mcp_server import ServeContext, build_server, run_server
from wren.merchant_scope import (
    _NOT_PLANNED,
    _OUTSIDE_SCOPE,
    MerchantScope,
    _failure_hint,
)
from wren.model.data_source import DataSource
from wren.model.error import (
    DIALECT_SQL,
    DatabaseTimeoutError,
    ErrorCode,
    ErrorPhase,
    RowLimitError,
    WrenError,
)


def manifest():
    return {
        "models": [
            {
                "name": "orders",
                "columns": [{"name": "amount", "type": "integer"}],
                "rowLevelAccessControls": [
                    {
                        "name": "merchant_scope",
                        "requiredProperties": [{"name": "one_id", "required": True}],
                        "condition": "merchant_id = @one_id",
                    }
                ],
            }
        ]
    }


def engine(mdl):
    obj = Mock()
    obj.manifest_str = base64.b64encode(json.dumps(mdl).encode()).decode()
    obj.data_source = DataSource.mysql
    return obj


def test_merchant_scope_requires_complete_model_coverage(tmp_path):
    mdl = manifest()
    mdl["models"].append({"name": "unreviewed"})
    with pytest.raises(ValueError, match="mandatory one_id"):
        MerchantScope(engine(mdl), tmp_path)


def test_configured_scope_rejects_policy_for_another_column_or_incomplete_filter(
    tmp_path,
):
    mdl = manifest()
    mdl["models"][0]["columns"].append({"name": "owner_id", "type": "VARCHAR"})
    rule = mdl["models"][0]["rowLevelAccessControls"][0]
    for condition in ["merchant_id = @one_id", "`owner_id` = @one_id"]:
        rule["condition"] = condition
        with pytest.raises(ValueError, match="mandatory one_id"):
            MerchantScope(engine(mdl), tmp_path, {"orders": "owner_id"})


def test_merchant_project_refuses_unscoped_http(tmp_path):
    ctx = ServeContext(tmp_path, engine(manifest()), False, False)
    with pytest.raises(ValueError, match="requires --merchant-scoped"):
        run_server(ctx, transport="http")


def test_merchant_mode_refuses_missing_signing_key(tmp_path, monkeypatch):
    monkeypatch.delenv("WREN_MCP_SIGNING_KEY", raising=False)
    e = engine(manifest())
    with pytest.raises(ValueError, match="WREN_MCP_SIGNING_KEY"):
        build_server(
            ServeContext(tmp_path, e, False, False, MerchantScope(e, tmp_path))
        )


@pytest.mark.parametrize(
    "condition", ["merchant_id = @one_id OR amount = 0", "amount > 0"]
)
def test_mandatory_scope_is_a_top_level_conjunct(tmp_path, condition):
    mdl = manifest()
    mdl["models"][0]["rowLevelAccessControls"][0]["condition"] = condition
    with pytest.raises(ValueError, match="mandatory one_id"):
        MerchantScope(engine(mdl), tmp_path)


def test_authenticated_http_tools(tmp_path, monkeypatch):
    key = secrets.token_hex(32)
    monkeypatch.setenv("WREN_MCP_SIGNING_KEY", key)
    monkeypatch.setenv("WREN_MCP_PUBLIC_ADDRESS", "192.0.2.10:18080")
    mdl = manifest()
    mdl.update(
        catalog="wren",
        schema="public",
        dataSource="mysql",
        cubes=[
            {
                "name": "totals",
                "baseObject": "orders",
                "measures": [
                    {"name": "total", "expression": "SUM(amount)", "type": "BIGINT"}
                ],
            }
        ],
    )
    mdl["models"][0].update(tableReference={"schema": "public", "table": "orders"})
    e = engine(mdl)
    e.query.side_effect = lambda sql, limit, properties: pa.table(
        {"scope": [properties["one_id"]]}
    )
    server = build_server(
        ServeContext(tmp_path, e, False, False, MerchantScope(e, tmp_path))
    )
    app = server.streamable_http_app()

    def bearer(merchant_id, **overrides):
        claims = {
            "iss": "rich_agent",
            "aud": "wren",
            "iat": int(time.time()),
            "exp": int(time.time()) + 60,
            "merchant_id": merchant_id,
        }
        return jwt.encode(claims | overrides, key, algorithm="HS256")

    async def run():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:8080",
                headers={"Accept": "application/json, text/event-stream"},
            ) as client,
        ):

            async def rpc(token, method, params=None, *, url="/mcp", origin=None):
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                if origin:
                    headers["Origin"] = origin
                response = await asyncio.wait_for(
                    client.post(
                        url,
                        headers=headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": method,
                            "params": params or {},
                        },
                    ),
                    5,
                )
                if response.status_code != 200:
                    return response.status_code
                return response.json()["result"]

            for token in [
                None,
                bearer("A", aud="other"),
                bearer("A", exp=int(time.time()) - 10),
                bearer("A", iss="other"),
                bearer("A", merchant="A") + ".",
                bearer("a b"),
                bearer("A", exp=int(time.time()) + 601),
                bearer("A", iat=str(int(time.time()))),
            ]:
                assert await rpc(token, "tools/list") == 401
            tools = await rpc(bearer("A"), "tools/list")
            origin = "http://192.0.2.10:18080"
            url = f"{origin}/mcp"
            assert await rpc(bearer("A"), "tools/list", url=url, origin=origin) == tools
            assert await rpc(None, "tools/list", url=url) == 401
            assert (
                await rpc(bearer("A"), "tools/list", url="http://192.0.2.10:80/mcp")
                == 421
            )
            assert (
                await rpc(
                    bearer("A"), "tools/list", url=url, origin="http://other.invalid"
                )
                == 403
            )
            names = {t["name"] for t in tools["tools"]}
            assert {
                "merchant_scope",
                "run_sql",
                "dry_plan",
                "dry_run",
                "query_cube",
                "get_instructions",
            } <= names
            assert (
                not {"get_mdl", "list_stored_queries", "recall_queries", "store_query"}
                & names
            )
            assert not (await rpc(bearer("A"), "resources/list"))["resources"]

            async def call(
                tenant, name="run_sql", sql="SELECT SUM(amount) FROM orders", **kw
            ):
                return await rpc(
                    bearer(tenant),
                    "tools/call",
                    {"name": name, "arguments": {"sql": sql, **kw}},
                )

            a, b = await asyncio.gather(call("ShopA"), call("shopa"))
            for tenant, result in [("ShopA", a), ("shopa", b)]:
                assert not result["isError"], result
                assert json.loads(result["content"][0]["text"])["rows"] == [
                    {"scope": f"'{tenant}'"}
                ]
            await call("A", "dry_run")
            e.dry_run.assert_called_once_with(
                "SELECT SUM(amount) FROM orders", properties={"one_id": "'A'"}
            )
            await call("B", "dry_plan")
            e.dry_plan.assert_called_once_with(
                "SELECT SUM(amount) FROM orders", properties={"one_id": "'B'"}
            )
            for result in [
                await call("A", sql="SELECT id FROM unreviewed"),
                await call("A", one_id="B"),
            ]:
                assert result["isError"]
            assert e.query.call_count == 2
            cube = await rpc(
                bearer("A"),
                "tools/call",
                {
                    "name": "query_cube",
                    "arguments": {"cube": "totals", "measures": ["total"]},
                },
            )
            assert not cube["isError"], cube
            assert e.query.call_args.kwargs == {"properties": {"one_id": "'A'"}}
            assert e.query.call_count == 3

    asyncio.run(run())


# ── 失败工具只返回固定类别，日志只含结构化字段 ───────────────────────────────

_MERCHANT = "Tenant-7c1f"
_MODEL_SQL = f"SELECT amount FROM orders WHERE merchant_id = '{_MERCHANT}'"
_PHYSICAL_SQL = f"SELECT `secret_col` FROM physical_table WHERE one_id = '{_MERCHANT}'"
_GENERIC = "Merchant query failed. Check the model and query arguments."


def _wren_error(code, phase, message, cause=None):
    return WrenError(
        code,
        message,
        phase=phase,
        metadata={DIALECT_SQL: _PHYSICAL_SQL},
        cause=cause,
    )


def _bearer(key: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": "rich_agent",
            "aud": "wren",
            "iat": now,
            "exp": now + 60,
            "merchant_id": _MERCHANT,
        },
        key,
        algorithm="HS256",
    )


def _call_tool(tmp_path, monkeypatch, name, arguments, *, failure=None):
    """以已验证的商户身份调用一个工具。

    ``failure`` 存在时让 engine 替身抛出它；返回 (isError, 给调用方的文本, engine 替身)。
    """
    key = secrets.token_hex(32)
    monkeypatch.setenv("WREN_MCP_SIGNING_KEY", key)
    e = engine(manifest())
    if failure is not None:
        getattr(e, "query" if name == "run_sql" else "dry_run").side_effect = failure
    server = build_server(
        ServeContext(tmp_path, e, False, False, MerchantScope(e, tmp_path))
    )
    app = server.streamable_http_app()

    async def run():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:8080",
                headers={"Accept": "application/json, text/event-stream"},
            ) as client,
        ):
            response = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {_bearer(key)}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            result = response.json()["result"]
            return result["isError"], result["content"][0]["text"]

    is_error, text = asyncio.run(run())
    return is_error, text, e


@pytest.fixture
def log_lines():
    """捕获 loguru 日志；交给 sink 的消息以换行结尾，这里去掉。"""
    lines = []
    handler = logger.add(
        lambda message: lines.append(str(message).rstrip("\n")), format="{message}"
    )
    try:
        yield lines
    finally:
        logger.remove(handler)


_CASES = [
    pytest.param(
        "run_sql",
        _wren_error(
            ErrorCode.GENERIC_USER_ERROR,
            ErrorPhase.SQL_EXECUTION,
            "(1064, \"You have an error in your SQL syntax near 'LIMIT 1001'\")",
            MySQLdb.ProgrammingError(1064, "near 'LIMIT 1001'"),
        ),
        "The data source rejected the SQL as a syntax error (error 1064).",
        "types=ToolError>WrenError>ProgrammingError"
        " phase=SQL_EXECUTION code=GENERIC_USER_ERROR errno=1064",
        id="syntax-error",
    ),
    pytest.param(
        "run_sql",
        _wren_error(
            ErrorCode.GENERIC_USER_ERROR,
            ErrorPhase.SQL_EXECUTION,
            "(1146, 'physical_table' doesn't exist)",
            MySQLdb.ProgrammingError(1146, "doesn't exist"),
        ),
        "The data source failed to run the query (error 1146).",
        "types=ToolError>WrenError>ProgrammingError"
        " phase=SQL_EXECUTION code=GENERIC_USER_ERROR errno=1146",
        id="other-driver-error",
    ),
    pytest.param(
        "dry_run",
        _wren_error(
            ErrorCode.GENERIC_USER_ERROR,
            ErrorPhase.SQL_DRY_RUN,
            "(1064, syntax error)",
            MySQLdb.ProgrammingError(1064, "syntax error"),
        ),
        "The data source rejected the SQL as a syntax error (error 1064).",
        "types=ToolError>WrenError>ProgrammingError"
        " phase=SQL_DRY_RUN code=GENERIC_USER_ERROR errno=1064",
        id="dry-run-syntax-error",
    ),
    pytest.param(
        "run_sql",
        RowLimitError("the LIMIT row count is not an integer literal in the statement"),
        "The row limit could not be applied to this query. Write the LIMIT row "
        "count as a plain integer, or remove LIMIT and pass the limit argument "
        "instead.",
        "types=ToolError>RowLimitError phase=SQL_EXECUTION code=INVALID_SQL errno=None",
        id="row-limit",
    ),
    pytest.param(
        "run_sql",
        DatabaseTimeoutError("QueuePool limit"),
        "The query timed out. Narrow the date range or store list and try again.",
        "types=ToolError>DatabaseTimeoutError phase=None code=DATABASE_TIMEOUT errno=None",
        id="timeout",
    ),
    pytest.param(
        "run_sql",
        _wren_error(
            ErrorCode.MODEL_NOT_FOUND, ErrorPhase.SQL_PLANNING, "model 'secret_model'"
        ),
        "The query could not be planned. Check the model names, column names and "
        "SQL syntax.",
        "types=ToolError>WrenError phase=SQL_PLANNING code=MODEL_NOT_FOUND errno=None",
        id="planning",
    ),
    pytest.param(
        "run_sql",
        _wren_error(
            ErrorCode.BLOCKED_STATEMENT, ErrorPhase.SQL_POLICY_CHECK, "secret_fn"
        ),
        "The query is outside the supported scope of published models and "
        "read-only statements.",
        "types=ToolError>WrenError phase=SQL_POLICY_CHECK code=BLOCKED_STATEMENT errno=None",
        id="policy",
    ),
    pytest.param(
        "run_sql",
        _wren_error(
            ErrorCode.GENERIC_USER_ERROR,
            ErrorPhase.SQL_EXECUTION,
            "secret detail",
            RuntimeError("secret detail"),
        ),
        _GENERIC,
        "types=ToolError>WrenError>RuntimeError phase=SQL_EXECUTION"
        " code=GENERIC_USER_ERROR errno=None",
        id="no-integer-errno",
    ),
    pytest.param(
        "run_sql",
        _wren_error(
            ErrorCode.GENERIC_USER_ERROR,
            ErrorPhase.SQL_EXECUTION,
            "secret detail",
            OSError(22, "secret detail"),
        ),
        # 整数首参数不是数据库错误号：套接字错误码不能冒充 MySQL 错误。
        _GENERIC,
        "types=ToolError>WrenError>OSError phase=SQL_EXECUTION"
        " code=GENERIC_USER_ERROR errno=None",
        id="integer-argument-of-a-non-driver-exception",
    ),
    pytest.param(
        "run_sql",
        ValueError(
            f"Query outside the supported merchant model scope: {_PHYSICAL_SQL}"
        ),
        _GENERIC,
        "types=ToolError>ValueError",
        id="not-a-wren-error",
    ),
]


@pytest.mark.parametrize(("tool", "error", "hint", "summary"), _CASES)
def test_failed_tool_returns_fixed_hint_and_logs_structured_fields(
    tmp_path, monkeypatch, log_lines, tool, error, hint, summary
):
    is_error, text, _ = _call_tool(
        tmp_path, monkeypatch, tool, {"sql": _MODEL_SQL}, failure=error
    )

    assert is_error
    assert text == hint
    assert log_lines == [f"Merchant tool {tool} failed: {summary}"]
    for leak in (_MERCHANT, "secret", "LIMIT 1001", "physical_table"):
        assert leak not in text + "".join(log_lines)


@pytest.mark.parametrize(
    ("cause", "hint"),
    [
        (
            MySQLdb.ProgrammingError(1064, "syntax"),
            "The data source rejected the SQL as a syntax error (error 1064).",
        ),
        (
            MySQLdb.ProgrammingError(1146, "missing table"),
            "The data source failed to run the query (error 1146).",
        ),
        (MySQLdb.OperationalError("1146", "string code"), _GENERIC),
        (MySQLdb.OperationalError(True, "bool"), _GENERIC),
        (MySQLdb.OperationalError(), _GENERIC),
        (RuntimeError(1146, "looks like a driver code"), _GENERIC),
        (OSError(22, "Invalid argument"), _GENERIC),
        (ConnectionResetError(10054, "reset"), _GENERIC),
    ],
)
def test_only_mysql_driver_exceptions_provide_the_error_code(cause, hint):
    wrapped = RuntimeError("Error executing tool run_sql: detail")
    wrapped.__cause__ = _wren_error(
        ErrorCode.GENERIC_USER_ERROR, ErrorPhase.SQL_EXECUTION, "detail", cause
    )

    assert _failure_hint(wrapped) == hint


# ── 前置校验的拒绝也要带类别，并且不触达 engine ─────────────────────────────

_POLICY_SCOPE = "phase=SQL_POLICY_CHECK code=BLOCKED_STATEMENT errno=None"
_ENTRY_REJECTIONS = [
    pytest.param(
        "SELECT amount FROM no_such_model",
        _NOT_PLANNED,
        "types=ToolError>WrenError phase=SQL_POLICY_CHECK code=MODEL_NOT_FOUND errno=None",
        id="unknown-model",
    ),
    pytest.param(
        "SELECT YEAR(amount) AS y FROM orders",
        _OUTSIDE_SCOPE,
        f"types=ToolError>WrenError>UnsupportedFunctionError {_POLICY_SCOPE}",
        id="unsupported-function",
    ),
    pytest.param(
        "SELECT amount FROM orders FOR UPDATE",
        _OUTSIDE_SCOPE,
        f"types=ToolError>WrenError>NotReadOnlyError {_POLICY_SCOPE}",
        id="locking-read",
    ),
    pytest.param(
        "SELECT amount FROM db.orders",
        _OUTSIDE_SCOPE,
        f"types=ToolError>WrenError {_POLICY_SCOPE}",
        id="qualified-table",
    ),
    pytest.param(
        "SELECT amount FROM orders /* note */",
        _OUTSIDE_SCOPE,
        f"types=ToolError>WrenError {_POLICY_SCOPE}",
        id="block-comment",
    ),
    pytest.param(
        "SELECT amount FROM orders WHERE amount = @x",
        _OUTSIDE_SCOPE,
        f"types=ToolError>WrenError {_POLICY_SCOPE}",
        id="user-variable",
    ),
    pytest.param(
        "SELECT amount FROM orders WHERE (",
        _NOT_PLANNED,
        "types=ToolError>WrenError>ParseError phase=SQL_PARSING code=INVALID_SQL errno=None",
        id="unparsable",
    ),
]


@pytest.mark.parametrize(("sql", "hint", "summary"), _ENTRY_REJECTIONS)
def test_entry_check_returns_a_category_without_reaching_the_engine(
    tmp_path, monkeypatch, log_lines, sql, hint, summary
):
    is_error, text, e = _call_tool(tmp_path, monkeypatch, "run_sql", {"sql": sql})

    assert is_error
    assert text == hint
    assert e.query.call_count == 0
    assert log_lines == [f"Merchant tool run_sql failed: {summary}"]


def test_request_supplied_tool_name_cannot_forge_log_lines(
    tmp_path, monkeypatch, log_lines
):
    forged = "no-such-tool\n2026-11-25 99:99:99 INFO  forged log line"
    is_error, text, e = _call_tool(tmp_path, monkeypatch, forged, {})

    assert is_error and text == _GENERIC
    assert log_lines == ["Merchant tool unknown failed: types=ToolError"]
    # 格式正常但拼错的工具名保留在日志里，便于排查客户端问题。
    log_lines.clear()
    _call_tool(tmp_path, monkeypatch, "run_SQL", {})
    assert log_lines == ["Merchant tool run_SQL failed: types=ToolError"]
    e.query.assert_not_called()
