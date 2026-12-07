# wren-mcp

基于 WrenAI 的业务 MCP 服务。Agent 通过 HTTP 查询 MySQL 经营数据，服务按商户身份限制可见行。[上游项目](https://github.com/Canner/WrenAI)

## 快速开始

准备 Python 3.11+、uv 和能读取业务表结构的 MySQL 账号。从 `business_demo/` 导入数据库连接配置、生成模型，即可在本机启动服务，也可用 Docker Compose 部署。基础服务支持文本检索，需要向量检索时可启用 memory。[业务 MCP 快速开始](business_demo/quickstart.md)

## 项目结构

`core/wren/` 提供 Python SDK、`wren` 命令和 MCP 服务。原生查询引擎使用锁文件指定的 `wren-core-py` 预编译包。`business_demo/` 提供从 MySQL 生成商户模型的配置和部署工具，开发时直接使用同仓的 `core/wren`。

业务示例使用 `wren serve mcp`。可选的 `wren serve agent` 示例通过 `WREN_CONTEXT_LOADER_BIN` 指定外部 `wren-context-loader`。CLI 的开发与测试命令见 [Wren 包说明](core/wren/README.md)。

## 打包 Wren

需要单独分发 Python SDK 或 CLI 时，在仓库根目录运行以下命令。业务 Docker 镜像直接从同仓源码安装 Wren。

```bash
uv build --directory core/wren
```

wheel 和源码包生成在 `core/wren/dist/`。修改包版本时更新 `core/wren/pyproject.toml` 并分别在 `core/wren`、`business_demo` 执行 `uv lock`。构建业务镜像时同步更新 Compose 中的镜像名和快速开始中的命令。
