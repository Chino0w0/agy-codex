# `docs/` — 文档索引

本目录包含 Agy Codex 的安装文档、开发者/AI 架构导航，以及历史设计归档。

## 当前有效文档（优先阅读）

`v1.8.4` 补齐了主 Agent 主动协同脉搏、`needs_guidance` 异常早唤醒、按模型并发上限、宿主 MCP 未拉起恢复指引以及全链路交互与安全加固；模块与测试清单以磁盘源码为准。

| 文档 | 目标读者 | 说明 |
| :--- | :--- | :--- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 开发者 / AI Agent | **代码修改总导航**：分层架构图、“改什么去哪里”速查表、数据目录布局与不可破坏的安全红线 |
| [INSTALL_AGENT.md](INSTALL_AGENT.md) | 安装引导 Agent | 面向自动化安装/体检/卸载的标准指令与验证清单 |

其他目录内导航：
- 插件包结构：[../plugin/agy-codex/README.md](../plugin/agy-codex/README.md)
- 服务端模块清单：[../plugin/agy-codex/server/README.md](../plugin/agy-codex/server/README.md)
- 前端工作台指南：[../plugin/agy-codex/ui-src/README.md](../plugin/agy-codex/ui-src/README.md)
- 测试与发布门禁：[../tests/README.md](../tests/README.md)
- 配置模板说明：[../profiles/README.md](../profiles/README.md)

## 历史归档（`superpowers/` — 仅供参考，勿当作当前契约）

> [!NOTE]
> `docs/superpowers/specs/` 与 `docs/superpowers/plans/` 保存的是 `v1.6`–`v1.7.x` 演进期间的阶段性设计稿与实现计划。当前 `v1.8.x` 及后续模块化结构的真实契约请一律以 [ARCHITECTURE.md](ARCHITECTURE.md)、各目录 `README.md` 及源码为准。
