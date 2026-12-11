# `plugin/agy-codex/` — Antigravity 插件包结构指南

本目录是 Agy Codex 插件的完整源码包。执行根目录 `install.py` 时，会将运行时必需的子目录与清单打包安装到 `~/.gemini/config/plugins/agy-codex`（并记录 SHA-256 清单到 `.agy-codex-install.json`）。

## 目录与清单总览（区分手写源码 vs 构建产物）

| 路径 | 类型 | 安装时是否打包 | 职责说明 |
| :--- | :---: | :---: | :--- |
| `plugin.json` | 清单 | 是 | 插件元数据与单一版本源之一（发版需与 `server/`、`ui-src/` 版本号同步） |
| `mcp_config.json` | 清单 | 是 | 注册 `codex` MCP Server；`install.py` 会把解释器与 `${PLUGIN_DATA}` 重写为本机绝对路径 |
| `hooks.json` | 清单 | 是 | 注册 `SessionStart` / `PreToolUse` / `PreInvocation` 钩子；`install.py` 会重写为绑定 Python 路径 |
| `rules/AGENTS.md` | 规则桩 | 是 | 常驻路由规则（**严格 `< 560` 字符上限**，详见 `test_release_smoke_e2e.py` 门禁） |
| `skills/*/SKILL.md` | 按需技能 | 是 | `codex-dispatch`、`codex-parallel-worktree`、`codex-second-opinion` 三套协作规范 |
| `sidecars/workbench/sidecar.json` | Sidecar 清单 | 是（`sidecar-capsule` 布局） | 声明右侧常驻工作台启动命令（`server/sidecar_server.py`） |
| `server/` | **手写源码** | 是（排除 `server/README.md`） | 纯 Python 3.11+ 标准库后端，详细模块导航见 [server/README.md](server/README.md) |
| `ui-src/` | **手写源码** | 否（仅开发期） | TypeScript + CSS 前端源码，详细构建与模块导航见 [ui-src/README.md](ui-src/README.md) |
| `assets/app.html`、`assets/progress.html` | **构建产物** | 是 | 由 `ui-src/build.mjs` 编译生成的单文件工作台与轻量进度卡（**禁止手改**，修改前端后必须重新 `npm run build`） |
| `assets/logo.svg` | 静态资源 | 是 | 插件图标 |

## 修改插件时的硬性检查点

发布 `v1.8.2` 时，README、CHANGELOG、文档、`plugin.json`、服务端版本与 UI 版本必须保持一致，并通过 `node plugin/agy-codex/ui-src/build.mjs --check`。

1. **版本同步**：升级版本时必须同步 `plugin.json`、`server/mcp_server.py`、`server/sidecar_server.py`、`server/runtime_broker.py`、`server/codex_app_server_client.py`、`ui-src/package.json`、`ui-src/version.ts`，并重跑 `npm run build`，同时运行 `node plugin/agy-codex/ui-src/build.mjs --check`。
2. **禁止 `U+00B7`（Unicode 中点字符）**：前端源码、构建产物与工作台文案统一避免 Unicode 中点字符，以兼容 Windows 控制台与渲染契约。
3. **重装生效**：修改完成后在仓库根目录运行 `python install.py` 重装至本机插件目录并确认 `doctor` 为 `ok: true`。
