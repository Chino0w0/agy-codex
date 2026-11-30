import type { CommandPreviewPayload, UpdateCheckPayload, UpdateStatusPayload, WorkbenchConfig, WorkbenchPayload } from "../types";
import { escapeHtml, formatNumber, formatTimestamp, renderCodexToggleButton, renderHelpTip, renderSafeReleaseNotesHtml } from "../utils";

const BUILTIN_PRESET_LABELS = {
  explore: "只读探索", coding: "编码实现", frontend: "前端迭代", review: "独立审查",
  "adversarial-review": "反方审查", debug: "深度排障", fast: "轻量批量",
} as const;
export const BUILTIN_PRESET_KEYS = ["explore", "coding", "frontend", "review", "adversarial-review", "debug", "fast"] as const;
export function isBuiltinPreset(name: string): name is (typeof BUILTIN_PRESET_KEYS)[number] {
  return BUILTIN_PRESET_KEYS.some((key) => key === name);
}

export interface PluginUpdateViewState {
  check: UpdateCheckPayload | null;
  status: UpdateStatusPayload | null;
  pluginVersion?: string;
  checking: boolean;
  starting: boolean;
  error: string | null;
}

export function isUpdateRunning(status: UpdateStatusPayload | null): boolean {
  return status?.status === "checking" || status?.status === "downloading" ||
    status?.status === "verifying" || status?.status === "installing";
}

export function updateBlockReason(st: PluginUpdateViewState): string | null {
  if (st.status?.can_self_update === false || st.check?.can_self_update === false) {
    return st.status?.self_update_blocked_reason || st.check?.self_update_blocked_reason || "当前安装方式不支持在线更新";
  }
  if (!st.status && !st.check) return "等待获取在线更新状态";
  if (st.status?.restart_required) return "请先刷新 MCP 服务以应用已安装的更新";
  return null;
}

export function versionLabel(version?: string | null): string {
  return version ? `v${version.replace(/^v/i, "")}` : "";
}

export function remoteUpdateLabel(check: UpdateCheckPayload): string {
  const commit = check.channel === "main" ? (check.remote_short_commit || check.remote_commit?.slice(0, 8)) : null;
  return [versionLabel(check.remote_version), commit].filter(Boolean).join(" / ");
}

export function updateComparisonWarning(check: UpdateCheckPayload | null): string | null {
  return check?.comparable === false ? check.comparison_reason || "无法比较当前版本与远端版本。" : null;
}

export const MCP_REFRESH_GUIDANCE = "请在 Antigravity 设置 -> MCP Servers 中刷新 agy-codex（或重启客户端）生效。";

function githubReleaseUrl(value?: string | null): string | null {
  if (!value || !/^https:\/\/github\.com\//i.test(value)) return null;
  try {
    const url = new URL(value);
    return url.origin === "https://github.com" && !url.username && !url.password && url.pathname !== "/" ? url.href : null;
  } catch {
    return null;
  }
}

export function renderUpdateCard(st: PluginUpdateViewState, autoCheckUpdates?: boolean): string {
  const { check, status, checking, starting } = st;
  const running = isUpdateRunning(status);
  const blocked = updateBlockReason(st);
  const busy = starting || running;
  const currentVersion = versionLabel(status?.current_version || check?.current_version || st.pluginVersion);
  const currentCommit = (status?.current_commit || check?.current_commit)?.slice(0, 8);
  const channel = check?.channel || status?.channel;
  const repo = check?.repo.replace(/^https:\/\/github\.com\//i, "").replace(/\/$/, "") || "";
  const repoLink = /^[\w.-]+\/[\w.-]+$/.test(repo)
    ? `<a id="plugin-update-repo-link" href="https://github.com/${escapeHtml(repo)}" target="_blank" rel="noopener noreferrer">${escapeHtml(repo)}</a>` : "—";
  const releaseUrl = githubReleaseUrl(check?.release_url);
  const target = versionLabel(status?.target_version) || status?.target_commit?.slice(0, 8);
  const completedText = status?.message
    ? (status.message.includes("MCP Servers") ? status.message : `${status.message} ${MCP_REFRESH_GUIDANCE}`)
    : `${target ? `已同步至 ${target}。` : "插件已更新。"} ${MCP_REFRESH_GUIDANCE}`;
  const completion = status?.status === "completed"
    ? `<div class="banner-ok">${escapeHtml(completedText)}</div>` : "";
  const failure = status?.status === "failed"
    ? `<div class="banner-warn">更新失败: ${escapeHtml(status.error || status.message || status.phase_label)}</div>` : "";
  const error = st.error || check?.error;
  const comparisonWarning = updateComparisonWarning(check);
  return `<section id="plugin-update-card" class="section-card plugin-update-card" aria-labelledby="plugin-update-title">
    <div class="section-title"><span id="plugin-update-title">插件版本与在线更新同步</span></div>
    <dl class="update-version-grid">
      <div><dt>当前版本</dt><dd>${escapeHtml(currentVersion)}${currentCommit ? ` / <code>${escapeHtml(currentCommit)}</code>` : ""}</dd></div>
      <div><dt>远端最新</dt><dd>${escapeHtml(check ? remoteUpdateLabel(check) || "—" : "—")}</dd></div>
      <div><dt>检测渠道</dt><dd>${channel === "release" ? "GitHub Release" : channel === "main" ? "main 分支" : "自动"}</dd></div>
      <div><dt>上次检查</dt><dd>${escapeHtml(formatTimestamp(check?.checked_at))}${check?.from_cache ? "（缓存）" : ""}</dd></div>
      <div><dt>GitHub 仓库</dt><dd>${repoLink}</dd></div>
    </dl>
    ${autoCheckUpdates === undefined ? "" : `<label>
      <input id="cfg-auto-check-updates" type="checkbox"${autoCheckUpdates ? " checked" : ""} /> 自动检查在线更新
    </label>`}
    <div class="section-actions update-actions">
      <button type="button" class="btn btn-sm" id="check-updates-btn"${busy || checking ? " disabled" : ""}>${checking ? "检查中…" : "检查更新"}</button>
      <button type="button" class="btn btn-sm" id="check-main-updates-btn"${busy || checking ? " disabled" : ""}>检查 main 最新提交</button>
      <button type="button" class="btn btn-primary btn-sm" id="start-update-btn"${busy || checking || blocked ? " disabled" : ""}>一键在线更新同步</button>
      ${releaseUrl ? `<a id="plugin-update-release-link" href="${escapeHtml(releaseUrl)}" target="_blank" rel="noopener noreferrer">在 GitHub 查看完整日志</a>` : ""}
    </div>
    <div class="plugin-update-feedback" role="status"${busy || completion || failure || blocked || error || comparisonWarning ? "" : " hidden"}>
      ${busy ? `<div class="update-progress"><span class="status-dot is-running" aria-hidden="true"></span>${escapeHtml(starting ? "正在启动更新…" : (status?.phase_label || "正在更新…"))}</div>` : ""}
      ${completion}${failure}
      ${blocked ? `<div class="banner-warn">${escapeHtml(blocked)}</div>` : ""}
      ${error ? `<div class="banner-warn">${escapeHtml(error)}</div>` : ""}
      ${comparisonWarning ? `<div class="banner-warn">${escapeHtml(comparisonWarning)}</div>` : ""}
    </div>
    ${check?.notes?.trim() ? `<details id="plugin-update-notes" class="update-notes"><summary>查看更新说明</summary><div class="release-notes-body">${renderSafeReleaseNotesHtml(check.notes)}</div></details>` : ""}
  </section>`;
}

export interface ModelsViewState {
  data: WorkbenchPayload | null;
  draft: WorkbenchConfig | null;
  preview: CommandPreviewPayload | null;
  previewLoading: boolean;
  previewError: string | null;
  dirty: boolean;
  searchQuery: string;
  loading?: boolean;
  loadError?: string | null;
  saving: boolean;
  enabled: boolean;
  interceptNativeSubagents: boolean;
  excludeOrchestratorModels: boolean;
  retentionHours: number;
  statusMsg: string | null;
  errorMsg: string | null;
  update: PluginUpdateViewState;
}

type SelectChoice = { value: string; label: string };

function selectOptions(current: string | null | undefined, inherit: string, choices: SelectChoice[]): string {
  const option = (value: string, label: string) =>
    `<option value="${escapeHtml(value)}"${(current || "") === value ? " selected" : ""}>${escapeHtml(label)}</option>`;
  return option("", inherit) + choices.map(({ value, label }) => option(value, label)).join("") +
    (current && !choices.some(({ value }) => current === value) ? option(current, `${current}（当前配置）`) : "");
}

export function renderModelsView(st: ModelsViewState): string {
  const updateCard = renderUpdateCard(st.update, st.draft ? st.draft.mapping.auto_check_updates !== false : undefined);
  if (!st.data || !st.draft) {
    return `<div class="scroll-y custom-scroll config-view-root">
      <div class="page-stack">
        ${updateCard}
        ${st.loadError ? `<div class="load-error-card">
          <div>加载模型目录与配置中心失败: ${escapeHtml(st.loadError)}</div>
          <div class="load-error-actions">
            <button type="button" id="retry-models-btn" class="btn btn-primary btn-sm">重试加载</button>
          </div>
        </div>` : `<div class="empty-hint">正在加载模型目录与配置中心...</div>`}
      </div>
    </div>`;
  }

  const d = st.data;
  const cfg = st.draft;
  const doc = d.doctor;
  const effDef = d.effective_defaults || {};
  const retentionHours =
    cfg.mapping.retention_hours ?? cfg.retention_hours ?? st.retentionHours ?? 24;

  const feedbackHtml = st.statusMsg
    ? `<div class="banner-ok">${escapeHtml(st.statusMsg)}</div>`
    : st.errorMsg
      ? `<div class="banner-warn">${escapeHtml(st.errorMsg)}</div>`
      : "";

  // Card 1: Instant Switch & Orchestrator Guard
  const switchCardHtml = `<div class="section-card">
    <div class="section-title">
      <span>运行开关与保护</span>
      <div class="section-actions">
        <button type="button" class="btn btn-primary btn-sm" id="save-workbench-btn" ${st.saving ? "disabled" : ""}>${st.saving ? "保存中..." : "保存配置"}</button>
      </div>
    </div>
    <div class="switch-grid">
      <div class="switch-row-card ${st.enabled ? "is-on" : "is-off"}">
        <div class="switch-row-info">
          <div class="label-with-tip">
            <span class="switch-row-label">启用 Codex 子代理联动</span>
            ${renderHelpTip(
              "master-switch",
              "Codex 子代理联动开关",
              "关闭后立即暂停新的 Codex 子代理派发，所有子任务将直接交由 Antigravity 原生子 Agent 处理；需要调用 Codex 特定模型或隔离 Worktree 时可随时重新开启。",
            )}
          </div>
          <div class="switch-row-desc">${st.enabled ? "当前已开启：允许向 Codex 派发子任务" : "当前已暂停：由 Antigravity 原生子 Agent 接管"}</div>
        </div>
        ${renderCodexToggleButton(st.enabled, "card")}
      </div>

      <div class="switch-row-card">
        <div class="switch-row-info">
          <div class="label-with-tip">
            <label for="cfg-intercept-switch" class="switch-row-label">默认接管原生子代理路由</label>
            ${renderHelpTip(
              "intercept-native",
              "默认接管原生子代理路由",
              "通用子任务会自动交给 Codex，浏览器和图片生成等专有能力仍由 Antigravity 处理。Codex 未就绪时会自动使用原生子代理。",
            )}
          </div>
          <div class="switch-row-desc">${st.interceptNativeSubagents ? "已激活：通用子任务默认自动走 Codex" : "仅按需：需在对话中显式指定或通过规则触发 Codex"}</div>
        </div>
        <input id="cfg-intercept-switch" type="checkbox" switch ${st.interceptNativeSubagents ? "checked" : ""} aria-label="默认接管原生子代理路由" />
      </div>

      <div class="switch-row-card">
        <div class="switch-row-info">
          <div class="label-with-tip">
            <label for="cfg-orch-switch" class="switch-row-label">排除 Orchestrator 模型派发</label>
            ${renderHelpTip(
              "orch-guard",
              "排除 Orchestrator 模型派发",
              "开启后提供双重防套娃保护：1) 自动从可选 Codex 子代理列表中排除 Orchestrator 编排类模型；2) 当 Antigravity 主会话处于编排模式时阻止嵌套派发。",
            )}
          </div>
          <div class="switch-row-desc">${st.excludeOrchestratorModels ? "已启用防嵌套派发保护" : "未限制 Orchestrator 派发"}</div>
        </div>
        <input id="cfg-orch-switch" type="checkbox" switch ${st.excludeOrchestratorModels ? "checked" : ""} aria-label="排除 Orchestrator 模型派发" />
      </div>
    </div>
  </div>`;

  // Card 2 & 3 Grid: Defaults/Retention + Forwarded MCP
  const modelChoices = d.models
    .filter((m) => !(m.orchestrator_excluded && st.excludeOrchestratorModels))
    .map((m) => ({ value: m.slug, label: `${m.slug}${m.display_name && m.display_name !== m.slug ? ` (${m.display_name})` : ""}` }));
  const providerChoices = d.providers.map((p) => ({ value: p.id, label: p.name && p.name !== p.id ? `${p.id} (${p.name})` : p.id }));

  const activeEffModel = cfg.defaults.model || String(effDef.model || "");
  const matchedModelObj = d.models.find((m) => m.slug === activeEffModel);
  const effortChoices = Array.from(
    new Set([...(matchedModelObj?.supported_reasoning_levels || []), ...d.standard_efforts, ...(cfg.defaults.effort ? [cfg.defaults.effort] : [])]),
  );

  const defaultsCardHtml = `<div class="section-card">
    <div class="section-title"><span>默认配置</span></div>
    <div class="form-stack">
      <div class="field">
        <label for="cfg-def-model">默认派发模型</label>
        <select id="cfg-def-model">${selectOptions(cfg.defaults.model, "继承 config.toml 默认模型", modelChoices)}</select>
      </div>

      <div class="form-row-2">
        <div class="field">
          <div class="label-with-tip">
            <label for="cfg-def-effort">推理档位 (effort)</label>
            ${renderHelpTip(
              "effort",
              "推理档位 effort",
              "控制 Codex 子代理思考深度：low 适合只读核查与简单脚本，medium 适合常规代码修改，high / xhigh 适合复杂根因排障；超出模型上限时会自动钳位并提示。",
            )}
          </div>
          <select id="cfg-def-effort">
            <option value="">(继承 config.toml)</option>
            ${effortChoices
              .map(
                (lv) =>
                  `<option value="${escapeHtml(lv)}"${cfg.defaults.effort === lv ? " selected" : ""}>${escapeHtml(lv)}</option>`,
              )
              .join("")}
          </select>
        </div>

        <div class="field">
          <label for="cfg-map-max-conc">最大并发槽位</label>
          <input type="number" id="cfg-map-max-conc" min="1" max="20" value="${cfg.mapping.max_concurrent_runs}" />
        </div>
      </div>

      <div class="form-row-2">
        <div class="field">
          <label for="cfg-def-provider">默认 Provider</label>
          <select id="cfg-def-provider">${selectOptions(cfg.defaults.provider, "继承默认", providerChoices)}</select>
        </div>

        <div class="field">
          <label for="cfg-map-retention-hours">归档日志留存 (小时)</label>
          <input type="number" id="cfg-map-retention-hours" min="1" max="168" value="${retentionHours}" />
        </div>
      </div>

      <div class="form-row-2">
        <div class="field">
          <label for="cfg-map-worker-timeout">单任务执行超时上限 (秒, 0=不限制)</label>
          <input type="number" id="cfg-map-worker-timeout" min="0" max="86400" value="${cfg.mapping.worker_timeout_sec ?? 0}" />
        </div>
        <div class="field">
          <label for="cfg-map-idle-timeout">无输出卡死自动中止 (秒, 0=仅预警不中止)</label>
          <input type="number" id="cfg-map-idle-timeout" min="0" max="86400" value="${cfg.mapping.idle_timeout_sec ?? 0}" />
        </div>
      </div>

      <div class="field">
        <div class="label-with-tip">
          <label for="cfg-map-storage-mode">Codex 会话存储</label>
          ${renderHelpTip("storage-mode", "Codex 会话存储", "私有目录与个人 Codex 历史分开。仅使用 ChatGPT 账号登录时，私有目录会运行临时会话；选择共享个人目录后可保留会话以便续聊。")}
        </div>
        <select id="cfg-map-storage-mode">
          <option value="private"${cfg.mapping.subagent_storage_mode !== "shared" ? " selected" : ""}>插件独立目录（推荐）</option>
          <option value="shared"${cfg.mapping.subagent_storage_mode === "shared" ? " selected" : ""}>共享个人目录</option>
        </select>
        <div class="trace-muted">默认保存在插件独立目录，不污染个人 Codex Desktop；详细说明见右侧问号。</div>
      </div>

      <details class="advanced-cfg">
        <summary>高级映射与隔离策略</summary>
        <div class="advanced-cfg-body">
          <div class="form-row-2">
            <div class="field">
              <label for="cfg-def-config-mode">配置隔离模式</label>
              <select id="cfg-def-config-mode">
                <option value="isolated"${cfg.defaults.config_mode === "isolated" ? " selected" : ""}>仅使用所需配置（推荐）</option>
                <option value="profile"${cfg.defaults.config_mode === "profile" ? " selected" : ""}>使用 Worker 配置</option>
                <option value="inherit"${cfg.defaults.config_mode === "inherit" ? " selected" : ""}>沿用全部个人配置</option>
              </select>
            </div>
            <div class="field">
              <label for="cfg-map-catalog-mode">模型目录来源</label>
              <select id="cfg-map-catalog-mode">
                <option value="auto"${cfg.mapping.catalog_mode === "auto" ? " selected" : ""}>自动发现</option>
                <option value="custom"${cfg.mapping.catalog_mode === "custom" ? " selected" : ""}>使用自定义目录</option>
                <option value="off"${cfg.mapping.catalog_mode === "off" ? " selected" : ""}>不加载额外目录</option>
              </select>
            </div>
            <div class="field">
              <label for="cfg-map-effort-policy">推理档位策略</label>
              <select id="cfg-map-effort-policy">
                <option value="clamp_with_warning"${cfg.mapping.effort_policy === "clamp_with_warning" ? " selected" : ""}>超出模型上限时调整并提醒</option>
                <option value="passthrough"${cfg.mapping.effort_policy === "passthrough" ? " selected" : ""}>使用所选档位</option>
              </select>
            </div>
            <div class="field">
              <label for="cfg-map-cw-policy">上下文窗口透传</label>
              <select id="cfg-map-cw-policy">
                <option value="same_model_only"${cfg.mapping.context_window_policy === "same_model_only" ? " selected" : ""}>仅相同模型</option>
                <option value="always_forward"${cfg.mapping.context_window_policy === "always_forward" ? " selected" : ""}>总是沿用</option>
                <option value="never_forward"${cfg.mapping.context_window_policy === "never_forward" ? " selected" : ""}>不沿用</option>
              </select>
            </div>
          </div>
          <div class="field">
            <label for="cfg-map-catalog-path">自定义模型目录路径</label>
            <input type="text" id="cfg-map-catalog-path" value="${escapeHtml(cfg.mapping.catalog_path_override || "")}" placeholder="相对 CODEX_HOME 或绝对路径" />
          </div>
          ${d.catalog_loaded ? `<label class="checkbox-inline">
            <input type="checkbox" id="cfg-map-include-cache"${cfg.mapping.include_models_cache ? " checked" : ""} />
            <span>包含 models_cache.json 缓存模型（仅自定义目录生效时可选开启）</span>
          </label>` : ""}
          <div class="field">
            <label for="cfg-map-extra-keys">额外白名单键 (逗号分隔)</label>
            <input type="text" id="cfg-map-extra-keys" value="${escapeHtml((cfg.mapping.extra_whitelist_keys || []).join(", "))}" placeholder="如 web_search, allow_login_shell" />
          </div>
          <div class="field">
            <label for="cfg-map-passthrough-subagents">原生放行子代理白名单 (逗号分隔)</label>
            <input type="text" id="cfg-map-passthrough-subagents" value="${escapeHtml((cfg.mapping.native_passthrough_subagents || ["browser", "image-generator"]).join(", "))}" placeholder="如 browser, image-generator" />
          </div>
          <label class="checkbox-inline">
            <input type="checkbox" id="cfg-map-allow-nested" ${cfg.mapping.allow_nested_subagents ? "checked" : ""} />
            <span>允许 Codex 派生子线程</span>
          </label>
        </div>
      </details>
    </div>
  </div>`;

  const fwdSet = new Set(cfg.mapping.forwarded_mcp_servers || []);
  const mcpList = d.mcp_servers || [];
  const mcpCardHtml = `<div class="section-card">
    <div class="section-title">
      <div class="label-with-tip">
        <span>按需透传 MCP 工具</span>
        ${renderHelpTip(
          "direct-ns",
          "选择可用的 MCP 工具",
          "只勾选任务需要的 MCP 服务。默认不共享任何服务，以免无关工具拖慢任务。",
        )}
      </div>
      <span class="trace-muted">按需勾选</span>
    </div>
    ${
      mcpList.length === 0
        ? `<div class="empty-hint">未检测到本地可透传的 Codex MCP 服务配置。</div>`
        : `<div class="mcp-list">
            ${mcpList
              .map((m) => {
                const isChecked = fwdSet.has(m.id);
                const hint = m.command || m.url || m.type;
                return `<label class="mcp-item" title="${escapeHtml(String(hint))}">
                  <input type="checkbox" data-forward-mcp="${escapeHtml(m.id)}" ${isChecked ? "checked" : ""} />
                  <div class="mcp-item-body">
                    <div class="mcp-item-head">
                      <code>${escapeHtml(m.id)}</code>
                      <span class="badge">${escapeHtml(m.type)}${m.enabled ? "" : " | disabled"}</span>
                    </div>
                    <div class="mcp-item-sub">${escapeHtml(String(hint || ""))}</div>
                  </div>
                </label>`;
              })
              .join("")}
          </div>`
    }
  </div>`;

  // Models Catalog Card
  const q = st.searchQuery.trim().toLowerCase();
  const visibleModels = d.models.filter((m) => {
    if (!q) return true;
    return (
      m.slug.toLowerCase().includes(q) ||
      (m.display_name || "").toLowerCase().includes(q) ||
      (m.provider || "").toLowerCase().includes(q)
    );
  });
  const excludedSet = new Set(cfg.excluded_models || []);

  const catalogCardHtml = `<div class="section-card">
    <div class="section-title">
      <div class="label-with-tip">
        <span>可用模型 (${visibleModels.length})</span>
        ${renderHelpTip(
          "direct-mode",
          "模型与工具兼容性",
          "目录不会显示隐藏模型。标记为「工具受限」的模型不使用共享的 MCP 服务或内置搜索。",
        )}
      </div>
      <input type="search" id="model-search-input" class="compact-search" value="${escapeHtml(st.searchQuery)}" placeholder="搜索模型 slug / 名称..." />
    </div>
    <div class="catalog-list">
      ${
        visibleModels.length === 0
          ? `<div class="empty-hint">没有匹配的可见模型。</div>`
          : visibleModels
              .map((m) => {
                const isExcl = excludedSet.has(m.slug);
                const isOrchGuarded = Boolean(m.orchestrator_excluded) && st.excludeOrchestratorModels;
                const isDirectRestricted =
                  m.tool_mode === "direct" || m.supports_search_tool === false;

                let compatBadge = `<span class="badge badge-ok">MCP 兼容</span>`;
                if (isOrchGuarded) {
                  compatBadge = `<span class="badge badge-err">已排除 (Orchestrator 保护)</span>`;
                } else if (isDirectRestricted) {
                  compatBadge = `<span class="badge badge-warn">工具受限</span>`;
                }

                const levels =
                  (m.supported_reasoning_levels || []).length > 0
                    ? m.supported_reasoning_levels.join(" / ")
                    : "任意";
                const metaParts = [
                  m.provider ? `Provider: ${m.provider}` : "",
                  `档位: ${levels}`,
                  m.context_window ? `上下文 ${formatNumber(m.context_window)}` : "",
                  `来源: ${m.source}`,
                ].filter(Boolean);

                return `<div class="catalog-row">
                  <div class="catalog-row-main">
                    <div class="catalog-row-head">
                      <code class="catalog-slug">${escapeHtml(m.slug)}</code>
                      ${compatBadge}
                      ${isExcl && !isOrchGuarded ? `<span class="badge badge-warn">已排除</span>` : ""}
                    </div>
                    <div class="catalog-row-meta">${escapeHtml(metaParts.join(" | "))}</div>
                  </div>
                  <div class="catalog-row-actions">
                    ${
                      isOrchGuarded
                        ? `<span class="badge">保护开关已锁定</span>`
                        : `<button type="button" class="btn btn-sm" data-pick-default-model="${escapeHtml(m.slug)}">设为默认</button>
                           <button type="button" class="btn btn-sm" data-toggle-exclude="${escapeHtml(m.slug)}">${isExcl ? "取消排除" : "排除"}</button>`
                    }
                  </div>
                </div>`;
              })
              .join("")
      }
    </div>
  </div>`;

  // Presets Card
  const disabledPresets = new Set(cfg.disabled_presets);
  const presetNames = new Set([...Object.keys(cfg.presets || {}), ...BUILTIN_PRESET_KEYS]);
  const presetsRows = Array.from(presetNames, (pname) => {
    const p = Object.prototype.hasOwnProperty.call(cfg.presets, pname) ? cfg.presets[pname] : undefined;
    const builtin = isBuiltinPreset(pname);
    const disabled = disabledPresets.has(pname);
    const fieldDisabled = disabled || !p || st.saving ? " disabled" : "";
    const label = p?.label || (builtin ? BUILTIN_PRESET_LABELS[pname] : pname);
    const efforts = new Set(d.standard_efforts);
    if (p?.effort) efforts.add(p.effort);
    return `<tr${disabled ? ' class="is-disabled-preset"' : ""}>
        <td><code>${escapeHtml(pname)}</code> <span class="trace-muted">${escapeHtml(label)}</span>${!p ? `<div class="trace-muted">保存后恢复内置默认</div>` : ""}</td>
        <td><select aria-label="${escapeHtml(pname)} 模型" data-preset-field="model" data-preset-name="${escapeHtml(pname)}"${fieldDisabled}>${selectOptions(p?.model, "继承默认", modelChoices)}</select></td>
        <td><select aria-label="${escapeHtml(pname)} Provider" data-preset-field="provider" data-preset-name="${escapeHtml(pname)}"${fieldDisabled}>${selectOptions(p?.provider, "继承默认", providerChoices)}</select></td>
        <td>
          <select data-preset-field="effort" data-preset-name="${escapeHtml(pname)}"${fieldDisabled}>
            <option value="">默认</option>
            ${Array.from(efforts)
              .map(
                (lv) =>
                  `<option value="${escapeHtml(lv)}"${p?.effort === lv ? " selected" : ""}>${escapeHtml(lv)}</option>`,
              )
              .join("")}
          </select>
        </td>
        <td>
          <select data-preset-field="mode" data-preset-name="${escapeHtml(pname)}"${fieldDisabled}>
            ${!p ? `<option value="">内置默认</option>` : ""}
            <option value="write"${p?.mode === "write" ? " selected" : ""}>write</option>
            <option value="read-only"${p?.mode === "read-only" ? " selected" : ""}>read-only</option>
          </select>
        </td>
        <td><label class="preset-enable"><input type="checkbox" data-preset-enabled="${escapeHtml(pname)}"${disabled ? "" : " checked"}${st.saving ? " disabled" : ""} /> 启用</label>${builtin ? "" : ` <button type="button" class="btn btn-sm" data-del-preset="${escapeHtml(pname)}"${st.saving ? " disabled" : ""}>删除</button>`}</td>
      </tr>`;
  }).join("");

  const presetsCardHtml = `<div class="section-card">
    <div class="section-title">
      <span>角色预设路由 (Presets)</span>
      <button type="button" class="btn btn-sm" id="add-preset-btn">+ 新增预设</button>
    </div>
    <div class="table-scroll">
      <table class="data-table">
        <thead><tr><th>Preset</th><th>模型</th><th>Provider</th><th>Effort</th><th>沙箱</th><th>操作</th></tr></thead>
        <tbody>${presetsRows}</tbody>
      </table>
    </div>
  </div>`;

  // Custom Models + Doctor & Preview
  const customModelsHtml = `<div class="section-card">
    <div class="section-title">
      <span>自定义模型映射 (${(cfg.custom_models || []).length})</span>
      <span class="trace-muted">适用于自定义网关模型</span>
    </div>
    <div class="custom-model-form">
      <input type="text" id="new-cm-slug" placeholder="模型 slug (如 my-gateway/gpt-5)" />
      <input type="text" id="new-cm-provider" placeholder="Provider (可选)" />
      <input type="text" id="new-cm-efforts" placeholder="支持档位 (如 low,medium,high)" />
      <button type="button" class="btn btn-sm" id="add-custom-model-btn">+ 添加</button>
    </div>
    ${
      (cfg.custom_models || []).length > 0
        ? `<div class="chip-row" style="margin-top:8px">
            ${cfg.custom_models
              .map(
                (cm) => `<span class="badge">${escapeHtml(cm.slug)}${cm.provider ? ` (${escapeHtml(cm.provider)})` : ""}
                  <button type="button" class="chip-del-btn" data-del-custom="${escapeHtml(cm.slug)}" aria-label="删除 ${escapeHtml(cm.slug)}">×</button>
                </span>`,
              )
              .join("")}
          </div>`
        : ""
    }
  </div>`;

  const docBadges = doc
    ? Object.entries(doc.checks || {})
        .map(([k, v]) => {
          const cls = v.ok ? "badge-ok" : v.required ? "badge-err" : "badge-warn";
          return `<span class="badge ${cls}" title="${escapeHtml(v.error || v.hint || v.version || "")}">${escapeHtml(k)}: ${v.ok ? "OK" : v.required ? "FAIL" : "WARN"}</span>`;
        })
        .join("")
    : "";

  const doctorPreviewCardHtml = `<div class="section-card">
    <div class="section-title">
      <span>环境自检与命令行预览</span>
      <div class="section-actions">
        <button type="button" class="btn btn-sm" id="run-doctor-btn">重新体检</button>
        <button type="button" class="btn btn-sm" id="preview-cmd-btn"${st.previewLoading ? ' disabled aria-busy="true"' : ""}>${st.previewLoading ? "生成中..." : "预览命令行参数"}</button>
      </div>
    </div>
    <div class="chip-row" style="margin-bottom:6px">${docBadges || `<span class="trace-muted">点击重新体检查看环境检查结果</span>`}</div>
    <div class="trace-muted">
      生效默认: <code>${escapeHtml(String(effDef.model || "未指定"))}</code> |
      Provider: <code>${escapeHtml(String(effDef.provider || "默认"))}</code> |
      Effort: <code>${escapeHtml(String(effDef.effort || "默认"))}</code> |
      目录模式: <code>${escapeHtml(d.catalog_mode)}</code>
    </div>
    ${st.previewError ? `<div class="banner-warn" role="alert">${escapeHtml(st.previewError)}</div>` : ""}
    ${
      st.preview
        ? `<div style="margin-top:8px">
            <div class="section-actions preview-copy-row">
              <span class="trace-muted">命令预览（已隐藏敏感信息）</span>
              <button type="button" class="btn btn-sm" data-copy="${escapeHtml(st.preview.command_line)}">复制命令</button>
            </div>
            <pre class="code-box">${escapeHtml(st.preview.command_line)}</pre>
            ${
              st.preview.warnings && st.preview.warnings.length > 0
                ? `<div class="banner-warn" style="margin-top:6px">${st.preview.warnings.map((w) => escapeHtml(w)).join("<br/>")}</div>`
                : ""
            }
          </div>`
        : ""
    }
  </div>`;

  return `<div class="scroll-y custom-scroll config-view-root"${st.saving ? " inert" : ""}>
    <div class="page-stack">
      ${updateCard}
      ${feedbackHtml}
      ${switchCardHtml}
      <div class="config-grid">
        ${defaultsCardHtml}
        ${mcpCardHtml}
      </div>
      ${catalogCardHtml}
      ${presetsCardHtml}
      ${customModelsHtml}
      ${doctorPreviewCardHtml}
    </div>
  </div>
  <div class="dirty-save-bar"${st.dirty ? "" : " hidden"}>
    <span role="status">有未保存的配置更改</span>
    <div class="section-actions">
      <button type="button" id="discard-workbench-btn" class="btn btn-sm"${st.saving ? " disabled" : ""}>放弃更改</button>
      <button type="button" id="save-workbench-btn-sticky" class="btn btn-primary btn-sm"${st.saving ? " disabled" : ""}>${st.saving ? "保存中..." : "保存配置"}</button>
    </div>
  </div>`;
}
