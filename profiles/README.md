# `profiles/` — Codex Worker 配置模板

本目录存放面向终端用户的轻量模板配置文件：

| 文件 | 用途 | 安装/升级策略 |
| :--- | :--- | :--- |
| `worker.config.toml` | 安装时复制到 `~/.codex/worker.config.toml`，为 `config_mode="profile"`（或用户自定义）提供安全的 Worker 默认选项模板。 | 默认**保留用户已有编辑**（`install.py` 仅在目标不存在时写入，传 `--force` 才会覆盖）。 |

## 约束

- 严禁在 `worker.config.toml` 中写入任何 API Key、Token、Cookie 或带凭据的 `base_url`。
- 默认隔离运行模式（`config_mode="isolated"`）会基于用户 `~/.codex/config.toml` 与工作台白名单动态生成运行时参数，不要求用户手动修改此模板。
