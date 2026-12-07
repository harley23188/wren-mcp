# 业务 MCP 快速开始

以下命令从 `business_demo/` 执行。构建机需要 Python 3.11+、uv，以及能读取业务表结构的 MySQL 账号。使用 Docker 部署时还需要 Docker 和 Compose。Docker 直接从同仓 `core/wren` 安装 Wren。

## 1. 准备配置和依赖

首次使用时复制配置示例。已有配置可直接使用。

```bash
cp .env.example .env
cp business-db.example.yml business-db.yml
```

在 `business-db.yml` 填入数据库地址、端口、库名和只读账号。默认示例发布 `daily_stat`、`hourly_stat` 两张表，商户列均为文本型 `owner_id`。`merchant_scope.models` 中的配置用于生成模型的商户行权限。

在 `.env` 填写数据库密码 `WREN_DB_PASSWORD`、与 Agent 一致的 `WREN_MCP_SIGNING_KEY` 和客户端实际访问的 `WREN_MCP_PUBLIC_ADDRESS`（`主机:端口`）。

根据本机需要选择一条安装命令。基础安装支持 MySQL、MCP 和文本检索。可选的向量 memory 使用 LanceDB 和 ONNX。

| 本机用途 | 安装命令 |
| --- | --- |
| 基础服务 | `uv sync --locked` |
| 基础服务和向量 memory | `uv sync --locked --extra memory` |

## 2. 从 MySQL 生成 Context

先导入连接配置，确认终端显示 `Connection validated`。

```bash
uv run --no-sync --env-file .env wren profile add business-db --from-file business-db.yml
```

首次构建时执行以下命令。Wren 会创建 `context/`，绑定 MySQL Profile，并从数据库读取列、注释及主键，生成两张表的模型。

```bash
uv run --no-sync wren context init --path context --empty
uv run --no-sync wren context set-profile business-db --path context
uv run --no-sync --env-file .env wren context generate-model --path context --table daily_stat
uv run --no-sync --env-file .env wren context generate-model --path context --table hourly_stat
uv run --no-sync wren context validate --path context
uv run --no-sync wren context build --path context
```

编译结果为 `context/target/mdl.json`。业务规则、术语和 SQL 示例放入 `context/knowledge/`。已有 Context 要从零重建时，先将整个 `context/` 移到工程外备份，再执行本节命令并迁回仍适用的自定义内容。

本机启动命令如下。只在 Docker 中运行时，直接进入下一节。

```bash
uv run --no-sync --env-file .env wren serve mcp --project context --transport http --merchant-scoped --profile business-db --host 127.0.0.1 --port 8080
```

## 3. 构建镜像和部署包

根据部署目标选择一条构建命令。两个命令使用 Compose 中的同一镜像标签，最后一次构建决定该标签包含的依赖。本机安装选项和镜像选项可以分别选择。

| 镜像用途 | 在 `business_demo/` 执行 |
| --- | --- |
| 基础服务 | `docker build -f Dockerfile -t wren-mcp:0.18.0-rich.6 ..` |
| 基础服务和向量 memory | `docker build --build-arg WITH_MEMORY=true -f Dockerfile -t wren-mcp:0.18.0-rich.6 ..` |

需要使用 PyPI 镜像源时，可添加 `--build-arg PYPI_INDEX=https://mirrors.aliyun.com/pypi/simple`。同机部署可直接使用生成的 `context/` 和镜像。在首次启动 Compose 前创建索引卷的挂载目录，因为容器以只读方式挂载 Context。跨机使用的 ZIP 已包含这个空目录。

```bash
mkdir -p context/.wren/memory
```

跨机部署时，导出镜像，并选择下面一种打包方式。

```bash
docker save -o wren-mcp-0.18.0-rich.6.tar wren-mcp:0.18.0-rich.6

# 单独生成 wren-context.zip，配合镜像 tar 和 compose.yaml 传输
uv run --no-sync python package_deploy.py

# 或生成包含镜像、Context 和 compose.yaml 的完整部署包
uv run --no-sync python package_deploy.py --image-tar wren-mcp-0.18.0-rich.6.tar
```

## 4. 在服务器启动

单独传输时，将 `wren-context.zip` 解压到 `compose.yaml` 旁边。使用完整包时，解压后进入 `wren-deploy/`。在同一目录准备服务器的 `.env` 和 `business-db.yml`，数据库地址须能从容器访问。更新时整体替换 `context/`。

```bash
# 跨机部署时导入镜像
docker load -i wren-mcp-0.18.0-rich.6.tar

docker compose run --rm mcp profile add business-db --from-file /config/business-db.yml
# 确认 Connection validated 后启动
docker compose up -d --force-recreate mcp
```

Agent 访问地址为 `http://服务器IP:8080/mcp`。基础服务到这里即可使用。

## 5. 建立向量 memory 索引（可选）

选用 memory 镜像后，首次使用或更新模型、SQL 示例时运行以下命令。首次索引会下载 embedding 模型。

```bash
docker compose exec mcp wren memory index
docker compose exec mcp wren memory status
```

确认状态包含 `Backend: lancedb` 且 `schema_items` 大于 0。已有环境显式设置了 `WREN_MEMORY_BACKEND=grep` 时，启用向量检索需移除该设置或改为 `lancedb`，再重新创建容器。

**本机运行**时，在 `business_demo/context/` 执行 `uv run --no-sync --env-file ../.env wren memory index` 和 `uv run --no-sync --env-file ../.env wren memory status`。本机需先用第 1 节的 memory 选项安装依赖。

**离线部署**时，可复用已有的 `wren-embedding-cache.tar.gz`，也可在已成功建立索引的联网容器中导出模型缓存。以下二进制重定向命令使用 Linux shell。

```bash
# 联网机器
docker compose exec -T mcp tar -czf - -C /home/wren/.cache/huggingface . > wren-embedding-cache.tar.gz

# 复制缓存包到离线服务器，在 compose.yaml 所在目录执行
docker compose exec -T -u 0 mcp tar -xzf - -C /home/wren/.cache/huggingface < wren-embedding-cache.tar.gz
docker compose exec -e HF_HUB_OFFLINE=1 mcp wren memory index
docker compose exec mcp wren memory status
```
