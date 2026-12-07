"""商户 HTTP MCP 的身份验证、受控模型检查及公开元数据。"""

from __future__ import annotations

import base64
import json
import os
import re
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

import jwt
from loguru import logger
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.server import request_ctx
from mcp.types import ToolAnnotations
from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from wren.merchant_policy import merchant_condition
from wren.model.error import (
    DatabaseTimeoutError,
    ErrorCode,
    ErrorPhase,
    RowLimitError,
    WrenError,
)
from wren.read_only import check_read_only_query, cte_reference_ids

_MERCHANT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)
_REQUEST_ONE_ID = "wren.verified_one_id"
# 与 MCP 规范对工具名的约束一致；不符合的值不写进日志。
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}", re.ASCII)
_FAILURE = "Merchant query failed. Check the model and query arguments."
_OUTSIDE_SCOPE = (
    "The query is outside the supported scope of published models and "
    "read-only statements."
)
_NOT_PLANNED = (
    "The query could not be planned. Check the model names, column names "
    "and SQL syntax."
)
_PLANNING_PHASES = (
    ErrorPhase.SQL_PARSING,
    ErrorPhase.SQL_PLANNING,
    ErrorPhase.SQL_TRANSPILE,
    ErrorPhase.MDL_EXTRACTION,
)
_EXECUTION_PHASES = (ErrorPhase.SQL_EXECUTION, ErrorPhase.SQL_DRY_RUN)


def _scope_rejected() -> WrenError:
    """查询超出商户可用范围。消息是固定文本，不含查询内容。"""
    return WrenError(
        ErrorCode.BLOCKED_STATEMENT,
        "Query outside the supported merchant model scope.",
        phase=ErrorPhase.SQL_POLICY_CHECK,
    )


def _unknown_model() -> WrenError:
    """查询引用了未发布的模型；名字存在与否得到同一结果，不构成存在性探测。"""
    return WrenError(
        ErrorCode.MODEL_NOT_FOUND,
        "Query references a model that is not published to merchants.",
        phase=ErrorPhase.SQL_POLICY_CHECK,
    )


def _unparsable_query() -> WrenError:
    """sqlglot 解析不了的查询。"""
    return WrenError(
        ErrorCode.INVALID_SQL,
        "Query could not be parsed.",
        phase=ErrorPhase.SQL_PARSING,
    )


def _driver_errno(wren_error: WrenError) -> int | None:
    """取 MySQL 驱动异常携带的整数错误号。

    其它异常的 args[0] 即使是整数（套接字错误码、普通校验错误）也不是数据库错误号。
    延迟导入是因为本模块随所有数据源的 MCP 服务加载，而驱动只随 mysql extra 安装。
    """
    driver = wren_error.__cause__
    if driver is None or not driver.args or type(driver.args[0]) is not int:
        return None
    from MySQLdb import Error  # noqa: PLC0415

    return driver.args[0] if isinstance(driver, Error) else None


def _loggable_tool_name(name) -> str:
    """工具名来自请求，只把符合标识符格式的值写进日志，防止伪造日志行。"""
    if isinstance(name, str) and _TOOL_NAME.fullmatch(name):
        return name
    return "unknown"


def _failure_hint(error: BaseException) -> str:
    """把工具失败映射为固定的模型可见提示，不回显任何上游文本。"""
    wren_error = error.__cause__
    if not isinstance(wren_error, WrenError):
        return _FAILURE
    if isinstance(wren_error, RowLimitError):
        return (
            "The row limit could not be applied to this query. Write the LIMIT "
            "row count as a plain integer, or remove LIMIT and pass the limit "
            "argument instead."
        )
    if isinstance(wren_error, DatabaseTimeoutError):
        return "The query timed out. Narrow the date range or store list and try again."
    phase = wren_error.phase
    if phase in _EXECUTION_PHASES:
        errno = _driver_errno(wren_error)
        if errno == 1064:
            return "The data source rejected the SQL as a syntax error (error 1064)."
        if errno is not None:
            return f"The data source failed to run the query (error {errno})."
    # 模型名不在已发布范围内时，提示检查模型名比“超出范围”更有用。
    if (
        phase is ErrorPhase.SQL_POLICY_CHECK
        and wren_error.error_code is not ErrorCode.MODEL_NOT_FOUND
    ):
        return _OUTSIDE_SCOPE
    if phase in _PLANNING_PHASES or wren_error.error_code in (
        ErrorCode.INVALID_SQL,
        ErrorCode.MODEL_NOT_FOUND,
        ErrorCode.NOT_FOUND,
    ):
        return _NOT_PLANNED
    return _FAILURE


def _failure_summary(error: BaseException) -> str:
    """服务端日志用的摘要，只含类型名与枚举名。"""
    chain = []
    current = error
    while current is not None and len(chain) < 8:
        chain.append(type(current).__name__)
        current = current.__cause__
    summary = "types=" + ">".join(chain)
    wren_error = error.__cause__
    if isinstance(wren_error, WrenError):
        phase = wren_error.phase.name if wren_error.phase else None
        summary += (
            f" phase={phase} code={wren_error.error_code.name}"
            f" errno={_driver_errno(wren_error)}"
        )
    return summary


class MerchantAuthMiddleware:
    """每个 HTTP 请求单独验签，身份仅保存在本次 ASGI 请求上。"""

    def __init__(self, app, key: bytes):
        self.app = app
        self.key = key

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            values = Headers(scope=scope).getlist("authorization")
            scheme, _, token = (
                values[0].partition(" ") if len(values) == 1 else ("", "", "")
            )
            try:
                if scheme.lower() != "bearer":
                    raise ValueError("missing bearer")
                claims = jwt.decode(
                    token,
                    self.key,
                    algorithms=["HS256"],
                    issuer="rich_agent",
                    audience="wren",
                    options={"require": ["iat", "exp", "iss", "aud", "merchant_id"]},
                )
                identity = claims["merchant_id"]
                if (
                    type(claims["iat"]) is not int
                    or type(claims["exp"]) is not int
                    or not 0 < claims["exp"] - claims["iat"] <= 300
                ):
                    raise ValueError("invalid token lifetime")
                if not isinstance(identity, str) or not _MERCHANT_ID.fullmatch(
                    identity
                ):
                    raise ValueError("invalid identity")
            except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
                response = JSONResponse(
                    {"error": "invalid_token"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
            scope[_REQUEST_ONE_ID] = identity
        await self.app(scope, receive, send)


class MerchantMCP(FastMCP):
    """使用无状态传输，工具发现和调用使用相同的 HTTP 身份校验。"""

    def __init__(self):
        key = os.environ.get("WREN_MCP_SIGNING_KEY", "")
        if len(key.strip().encode()) < 32:
            raise ValueError("WREN_MCP_SIGNING_KEY must contain at least 32 bytes.")
        self._signing_key = key.encode()
        super().__init__("wren", stateless_http=True, json_response=True)
        public_address = os.getenv("WREN_MCP_PUBLIC_ADDRESS")
        if public_address:
            self._allow_public_address(public_address)

    def _allow_public_address(self, address: str) -> None:
        """Allow the configured HTTP authority alongside the SDK's loopback defaults."""
        try:
            endpoint = urlsplit(f"http://{address}")
            ip = ip_address(endpoint.hostname or "")
            port = endpoint.port
            if (
                endpoint.netloc != address
                or endpoint.username is not None
                or not port
                or ip.is_unspecified
                or ip.is_multicast
                or "%" in address
            ):
                raise ValueError
        except ValueError:
            raise ValueError(
                "WREN_MCP_PUBLIC_ADDRESS must be a server IP and port, "
                "for example 192.0.2.10:8080 or [2001:db8::10]:8080."
            ) from None

        host = f"[{ip}]" if ip.version == 6 else str(ip)
        authorities = [f"{host}:{port}"]
        if port == 80:
            authorities.append(host)
        security = self.settings.transport_security
        security.allowed_hosts.extend(authorities)
        security.allowed_origins.extend(f"http://{item}" for item in authorities)

    def streamable_http_app(self):
        app = super().streamable_http_app()
        app.add_middleware(MerchantAuthMiddleware, key=self._signing_key)
        return app

    async def call_tool(self, name, arguments):
        if {"one_id", "merchant_id", "_merchant_id", "properties"}.intersection(
            arguments
        ):
            raise ValueError("Merchant identity is set by the authenticated request.")
        try:
            return await super().call_tool(name, arguments)
        except Exception as error:
            # 上游异常的消息可能附带含身份的物理 SQL，而 MCP 输出会进入模型和跟踪系统：
            # 模型只拿到固定提示，服务端日志只记类型和错误码。
            logger.warning(
                "Merchant tool {} failed: {}",
                _loggable_tool_name(name),
                _failure_summary(error),
            )
            raise ValueError(_failure_hint(error)) from None


def uses_one_id(manifest: dict) -> bool:
    return any(
        prop.get("name", "").casefold() == "one_id"
        for model in manifest.get("models", [])
        for rule in model.get("rowLevelAccessControls", [])
        for prop in rule.get("requiredProperties", [])
    )


def _has_conjunct(predicate, term) -> bool:
    predicate = predicate.unnest()
    if isinstance(predicate, exp.And):
        return _has_conjunct(predicate.this, term) or _has_conjunct(
            predicate.expression, term
        )
    return predicate == term


def _has_merchant_rule(model, required) -> bool:
    for rule in model.get("rowLevelAccessControls", []):
        if rule["name"] == "merchant_scope" and rule.get("requiredProperties") == [
            {"name": "one_id", "required": True}
        ]:
            predicate = parse_one(rule["condition"], dialect="mysql")
            if all(_has_conjunct(predicate, term) for term in required):
                return True
    return False


class MerchantScope:
    def __init__(self, engine, project: Path, columns: dict[str, str] | None = None):
        self.manifest = json.loads(base64.b64decode(engine.manifest_str))
        self.models = {m["name"]: m for m in self.manifest["models"]}
        if engine.data_source.name != "mysql" or not self.models:
            raise ValueError("Merchant scope requires MySQL models.")
        for model in self.models.values():
            if columns is None:
                # Existing profiles accept their original mandatory conjunct.
                required = [parse_one("merchant_id = @one_id", dialect="mysql")]
            else:
                column = columns.get(model["name"])
                if column is None or not any(
                    c["name"] == column
                    and c["type"].upper() in {"CHAR", "VARCHAR", "TEXT"}
                    for c in model.get("columns", [])
                ):
                    raise ValueError(
                        f"Missing configured merchant column on model {model['name']}."
                    )
                required = list(
                    parse_one(merchant_condition(column), dialect="mysql").flatten()
                )
            if not _has_merchant_rule(model, required):
                raise ValueError(
                    f"Missing mandatory one_id policy on model {model['name']}."
                )
        engine.use_strict_models()
        # 只有明确发布的公共说明进入商户端，知识索引和历史 SQL 由管理端保管。
        public_file = project / "knowledge" / "merchant-public.md"
        self.instructions = (
            public_file.read_text(encoding="utf-8") if public_file.is_file() else ""
        )
        self.cubes = {
            c["name"]: c
            for c in self.manifest.get("cubes", [])
            if c.get("baseObject") in self.models
        }

    def query_properties(self, sql: str) -> dict:
        request = request_ctx.get().request
        identity = request.scope.get(_REQUEST_ONE_ID) if request is not None else None
        if identity is None:
            raise PermissionError("Authenticated merchant required.")
        # 检查器和 sqlglot 的消息可能带语句片段：模型只拿到类别，日志只记异常类型名。
        try:
            check_read_only_query(sql, "mysql", extra_builtins=frozenset({"hex"}))
        except SqlglotError as error:
            raise _unparsable_query() from error
        except Exception as error:
            raise _scope_rejected() from error
        # 检查器刚用同一方言把这条 SQL 解析成恰好一条语句，这里不会再失败。
        ast = parse_one(sql, dialect="mysql")
        if (
            "/*" in sql
            or "@" in sql
            or any(w.args.get("recursive") for w in ast.find_all(exp.With))
            or any(node.comments for node in ast.walk())
        ):
            raise _scope_rejected()
        model_names = {name.casefold() for name in self.models}
        if any(c.alias.casefold() in model_names for c in ast.find_all(exp.CTE)):
            raise _scope_rejected()
        ctes = cte_reference_ids(ast, "mysql")
        for table in ast.find_all(exp.Table):
            if table.db or table.catalog or not isinstance(table.this, exp.Identifier):
                raise _scope_rejected()
            if table.name not in self.models and id(table) not in ctes:
                raise _unknown_model()
        # 身份通过 ASCII 白名单验证，不允许引号、空白或 SQL 表达式。
        return {"properties": {"one_id": f"'{identity}'"}}

    def register_metadata(self, mcp: FastMCP):
        readonly = ToolAnnotations(readOnlyHint=True)

        def description(item):
            return item.get("description") or (item.get("properties") or {}).get(
                "description"
            )

        @mcp.tool(annotations=readonly)
        def merchant_scope() -> dict:
            """声明该端点要求每次请求具备已验证的商户身份。"""
            return {"property": "one_id"}

        @mcp.tool(annotations=readonly)
        def list_models() -> dict:
            """列出商户查询可用的业务模型。"""
            return {
                "models": [
                    {"name": m["name"], "description": description(m)}
                    for m in self.models.values()
                ]
            }

        @mcp.tool(annotations=readonly)
        def describe_model(name: str) -> dict:
            """查询模型的公开字段口径。"""
            m = self.models[name]
            return {
                "name": name,
                "description": description(m),
                "columns": [
                    {
                        "name": c["name"],
                        "type": c["type"],
                        "description": description(c),
                    }
                    for c in m.get("columns", [])
                    if not c.get("isHidden")
                ],
            }

        @mcp.tool(annotations=readonly)
        def describe_cube(name: str) -> dict:
            """查询指标及维度的业务口径。"""
            c = self.cubes[name]
            return {
                "name": name,
                **{
                    kind: [
                        {"name": item["name"], "description": description(item)}
                        for item in c.get(kind, [])
                    ]
                    for kind in ("measures", "dimensions", "timeDimensions")
                },
            }

        @mcp.tool(annotations=readonly)
        def list_cubes() -> dict:
            """列出受控指标。"""
            return {"cubes": [describe_cube(name) for name in self.cubes]}

        @mcp.tool(annotations=readonly)
        def get_instructions() -> dict:
            """读取部署方公开给所有商户的业务说明。"""
            return {"instructions": self.instructions}

        @mcp.tool(annotations=readonly)
        def get_context(question: str = "") -> dict:
            """获取受控模型、指标及公共说明。"""
            return {**list_models(), **list_cubes(), **get_instructions()}
