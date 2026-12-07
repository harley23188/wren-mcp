# 仓库导航

- Wren SDK、CLI 和 MCP 实现在 `core/wren/src/wren/`。模块约定见 [Wren 开发说明](core/wren/.claude/CLAUDE.md)。
- 业务工程入口在 `business_demo/`。初始化后，模型、知识库和 Wren 生成的 `AGENTS.md` 位于 `business_demo/context/`。
- 打包 Wren 的命令见 [README](README.md)。启动、打包和部署业务服务见[业务 MCP 快速开始](business_demo/quickstart.md)。
- 本地数据库连接配置、签名密钥、虚拟环境、索引及构建产物由各环境自行管理。
