# `plugin/agy-codex/ui-src/` — 前端工作台源码与构建指南

本目录是 Agy Codex 右侧 Sidecar 工作台（`assets/app.html`）与轻量进度卡（`assets/progress.html`）的 TypeScript + CSS 源码目录。

> [!IMPORTANT]
> 终端用户**无需安装 Node.js**：本目录仅在开发与发版时使用，`install.py` 不会将其打入安装包。修改本目录任何文件后，必须运行 `npm run build` 重新生成 `../assets/app.html` 与 `../assets/progress.html` 并一并提交。

---

## 构建与校验命令

```powershell
Set-Location plugin/agy-codex/ui-src
npm run build        # 打包并内联 JS + styles.css -> ../assets/app.html & ../assets/progress.html
node build.mjs --check  # 仅检查构建与 progress.html 体积预算，不落盘
```

- **单文件自包含约束**：`build.mjs` 通过 `esbuild` 打包 TS，并将 `index.html` 中的 `<link rel="stylesheet" href="./styles.css" />` 内联为 `<style>...</style>`，确保 `assets/app.html` 零外部网络/样式请求。
- **进度卡体积预算**：`assets/progress.html` 压缩后必须 `< 380 KiB`、`progress.ts + progress.html` 源码合计 `< 20 KiB`（由 `build.mjs` 强制校验）。

---

## 模块职责清单

### 入口、传输、样式与基础工具
| 文件 | 职责 |
| :--- | :--- |
| `main.ts` | 工作台主编排入口：全局监控/历史/统计状态、事件增量轮询与历史轮次按需缓存、防焦点劫持自动跟随、左侧定位条 Scroll Spy 与悬停延迟控制、Sidecar 一键热重载、`render()` 与 `bindInteractions()` |
| `transport.ts` | Sidecar HTTP（`Bearer` / `sessionStorage` sid）与 MCP App 双传输层适配、外链打开、`createRefreshQueue`、文件 URI 构建 |
| `polling.ts` | 工作台刷新间隔与轮询退避策略常量及调度辅助 |
| `popover.ts` | Popover / Interest 悬停提示降级定位、`wireHelpTips`、标签栏横向溢出提示观察器 |
| `tsconfig.json` | 前端 `tsc --noEmit` 严格静态类型检查配置 |
| `styles.css` | 全部工作台响应式样式表（由 `build.mjs` 自动内联至 `assets/app.html`） |
| `index.html` | 精简 HTML 骨架（含 `styles.css` 与 `bundle.js` 构建占位符） |
| `types.ts` | 后端 API 载荷、运行快照、线程组、控制事件、Diff 预览与配置类型定义 |
| `utils.ts` | HTML 转义（防 XSS）、线程组聚合、时长/Token 格式化、短标题与状态徽标辅助 |
| `version.ts` | 单源前端版本号常量（需与 `package.json`、`plugin.json`、`server/` 保持一致） |
| `progress.ts` / `progress.html` | 独立轻量化内联进度卡入口与模板 |
| `build.mjs` | esbuild 单文件打包 + CSS 内联 + 进度卡体积预算门禁脚本 |

### 业务控制器（`controllers/`）
| 文件 | 职责 |
| :--- | :--- |
| `controllers/run_actions.ts` | 盘中实时插话（`submitSteer`，含迟到拒绝保留草稿与“作为下一轮发送”）、同线程续聊（`submitFollowup`）、新任务重试（`submitRetry`）、归档/重开/Pin/销毁 |
| `controllers/settings.ts` | 工作台配置草稿比对/校验/保存、命令预览、CLI 安装状态轮询、Doctor 体检、连通性探测、隔离私有 OAuth 与模型同步目标操作 |
| `controllers/model_manager.ts` | Magpie 风格模型管理交互：串行写队列、乐观更新、启用/隐藏/移除、参数编辑与稳定排序 |
| `controllers/updater.ts` | 插件在线更新检查、后台轮询、一键更新触发与更新横幅渲染/绑定 |

### 纯视图渲染器（`views/`）
| 文件 | 职责 |
| :--- | :--- |
| `views/fleet.ts` | 并行编队总览条（`>= 2` 线程组）与跨会话待办提醒条（`attention_runs`） |
| `views/handoff_cards.ts` | 模板剥离式智能任务摘要、结构化 `blocked`/`partial` 编号裁决回填卡、只读脱敏 Diff 预览与快捷复制按钮 |
| `views/monitor.ts` | 活跃监控标签页骨架、窄栏下拉切换器、会话作用域选择栏与空态引导 |
| `views/trace.ts` | 同线程连续对话流（Turn 1 -> Turn N）、左侧悬浮 Prompt 定位条与磨砂预览卡、思考阶段心跳、命令/MCP/文件变更步骤流、自由文本末尾去重与空步骤条隐藏、琥珀色 `未附 JSON` 降噪与底部统一自然聊天框 |
| `views/history.ts` | 24h 历史对话按 Antigravity 会话分组视图与筛选 |
| `views/stats.ts` | 统计报表标签页（总览指标、按模型/预设维度成功率与耗时分布） |
| `views/models.ts` | 模型目录容器、隔离白名单预设编辑器、私有 OAuth 登录卡与更新设置卡 |
| `views/model_manager.ts` | 统一 `#model-manager-panel`：前缀筛选胶囊、原生开关、一键隐藏/移除、行内参数编辑与 `workbench_only` 状态 |

---

## 前端红线

1. **禁止 `U+00B7`（Unicode 中点字符）**：本目录所有 `.ts` / `.css` / `.html` 与构建产物绝不可出现中点符 `U+00B7`（由 `tests/test_sidecar.py::TestWorkbenchUiContract::test_no_unicode_middle_dot_in_workbench` 强制检查）。
2. **禁止未转义拼接**：一切来自后端/用户输入/Diff 的字符串拼入 HTML 模板前必须经过 `escapeHtml()`。
3. **手动切会话与输入中不可被轮询抢焦点**：用户手动切换至其他会话或「全部并行对话」（`manualScopeOverride = true`），或在输入框聚焦/留有未发送草稿期间，任何后台 `latestSessionSeq` 变动与刷新都不得抢走当前会话或清屏。
4. **Windows 沙箱不启无头浏览器**：涉及页面真实渲染截图验收一律交由宿主 `browser` 子代理完成，禁止在 Codex 受限沙箱内拉起 `msedge.exe` / `chrome.exe`。
