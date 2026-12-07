# wren-mcp

基于 [WrenAI](https://github.com/Canner/WrenAI) 的业务 MCP 服务，支持按商户查询 MySQL 经营数据。

`core/wren/` 提供 Python SDK、`wren` 命令和 MCP 服务。原生查询引擎使用锁文件指定的 `wren-core-py` 预编译包。`business_demo/` 提供从 MySQL 生成商户模型的配置和部署工具，开发时直接使用同仓的 `core/wren`。

可选的 `wren serve agent` 示例使用外部 `wren-context-loader`，通过 `WREN_CONTEXT_LOADER_BIN` 指定。业务 MCP 的 `wren serve mcp` 命令可独立运行。

## 打包 Wren

在仓库根目录运行。需要 Python 3.11+ 和 uv。

```bash
uv build --directory core/wren
```

wheel 和源码包生成在 `core/wren/dist/`。修改包版本时更新 `core/wren/pyproject.toml` 并分别在 `core/wren`、`business_demo` 执行 `uv lock`。构建业务镜像时同步更新 Compose 镜像标签和部署示例。

## 运行与部署业务示例

从 `business_demo/` 导入 MySQL Profile、生成并编译 `context/`，然后启动本机服务或构建 Docker 镜像。基础安装支持文本检索，向量 memory 可按需启用。

完整命令见[从零部署业务 MCP](business_demo/deploy.md)。Wren CLI 的开发与测试命令见[包说明](core/wren/README.md)。
