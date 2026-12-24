import type { CatalogModel, CliInstallStatus, CommandPreviewPayload, DoctorReport, ModelManagerUiState, UpdateCheckPayload, UpdateStatusPayload, WorkbenchConfig, WorkbenchPayload } from "../types";
import { SIDECAR_REQUIRED } from "../transport";
import { escapeHtml, formatNumber, formatTimestamp, renderCodexToggleButton, renderHelpTip } from "../utils";
import { DEFAULT_MODEL_HIDE_HINT, defaultModel, orchestratorLocked, renderModelManagerPanel } from "./model_manager";
export { CATALOG_SYNC_EFFORTS, DEFAULT_MODEL_HIDE_HINT, NO_SYNC_GATEWAY, buildUnifiedManagerModels, catalogSyncHasGateway, catalogSyncProvider, managerCanToggle, managerCatalogTarget, managerCatalogWritable, managerEffortChoices, managerPrefix, redactedSyncEndpoint, renderManagerRow, renderModelManagerPanel } from "./model_manager";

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
  pluginCommit?: string | null;
  checking: boolean;
  starting: boolean;
  error: string | null;
}

export function isUpdateRunning(status: UpdateStatusPayload | null): boolean {
  return status?.status === "checking" || status?.status === "downloading" ||
    status?.status === "verifying" || status?.status === "installing";
}

// 状态文件记录的是一次安装，不是永久禁用更新的开关。main 同版本还须匹配提交。
export function updatePresentation(st: PluginUpdateViewState) {
  const { status, check } = st;
  const version = (value?: string | null) => value?.trim().replace(/^v/i, "").split("+")[0];
  const matches = (v?: string | null, c?: string | null, target?: string | null, sha?: string | null) =>
    Boolean(target && version(v) === version(target) && (!sha || c?.toLowerCase() === sha.toLowerCase()));
  const runningVersion = status?.server_version ?? st.pluginVersion ?? check?.current_version ?? status?.current_version;
  const runningCommit = status?.server_version ? status.server_commit : st.pluginCommit ?? check?.current_commit ?? status?.current_commit;
  const diskVersion = status?.disk_version ?? status?.current_version ?? check?.current_version;
  const diskCommit = status?.disk_version ? status.disk_commit : status?.current_commit ?? check?.current_commit;
  const targetInstalled = !diskVersion || matches(diskVersion, diskCommit, status?.target_version, status?.target_commit);
  const applied = matches(runningVersion, runningCommit, status?.target_version, status?.target_commit);
  const restartRequired = Boolean(status?.restart_required && status.target_version && targetInstalled && !applied);
  const latestInstalled = matches(diskVersion, diskCommit, check?.remote_version, check?.remote_commit);
  const pendingLatest = restartRequired && matches(status?.target_version, status?.target_commit, check?.remote_version, check?.remote_commit);
  const available = Boolean(check?.update_available && !latestInstalled && !pendingLatest);
  return { available, restartRequired };
}

export function updateBlockReason(st: PluginUpdateViewState): string | null {
  if (st.status?.can_self_update === false || st.check?.can_self_update === false) {
    return st.status?.self_update_blocked_reason || st.check?.self_update_blocked_reason || "当前安装方式不支持在线更新";
  }
  if (!st.status && !st.check) return "等待获取在线更新状态";
  if (updatePresentation(st).restartRequired) return "请先刷新 MCP 服务以应用已安装的更新";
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
  const busy = starting || isUpdateRunning(status);
  const { available, restartRequired } = updatePresentation(st);
  const checked = check?.ok && check.comparable !== false;
  const blocked = available ? updateBlockReason(st) : null;
  const version = versionLabel(status?.current_version || check?.current_version || st.pluginVersion);
  const commit = (status?.current_commit || check?.current_commit || st.pluginCommit)?.slice(0, 8);
  const repo = (check?.repo || "Chino0w0/agy-codex").replace(/^https:\/\/github\.com\//i, "").replace(/\/$/, "");
  const releaseUrl = githubReleaseUrl(check?.channel === "release" ? check.release_url : null)
    ?? ( /^[\w.-]+\/[\w.-]+$/.test(repo) ? `https://github.com/${repo}/releases` : "https://github.com/Chino0w0/agy-codex/releases");
  const badge = available && check ? `发现新版 ${remoteUpdateLabel(check)}` : restartRequired ? "已安装，待重载" : checked ? "已是最新" : check?.comparable === false ? "版本不可比较" : "未检查更新";
  const problem = st.error || check?.error || (status?.status === "failed" ? status.error || status.phase_label : null) || updateComparisonWarning(check);
  const feedback = busy ? (starting ? "正在启动更新…" : status?.phase_label) : problem || (restartRequired ? MCP_REFRESH_GUIDANCE : null);
  return `<section id="plugin-update-card" class="section-card s-card about-strip" aria-label="关于与更新">
    <div class="about-line">
      <div class="about-identity"><strong>Agy Codex ${escapeHtml(version)}</strong>${commit ? ` <code>${escapeHtml(commit)}</code>` : ""}
        <span class="badge ${available ? "badge-accent" : checked ? "badge-ok" : ""}">${escapeHtml(badge)}</span></div>
      <div class="section-actions">
        <button type="button" class="btn btn-sm" id="check-updates-btn"${busy || checking ? " disabled" : ""}>${checking ? "检查中…" : "检查更新"}</button>
        ${available ? `<button type="button" class="btn btn-primary btn-sm" id="start-update-btn"${busy || checking || blocked ? " disabled" : ""}${blocked ? ` title="${escapeHtml(blocked)}"` : ""}>一键更新</button>` : ""}
        <a class="btn btn-ghost btn-sm" id="plugin-update-release-link" href="${escapeHtml(releaseUrl)}" target="_blank" rel="noopener noreferrer">更新日志 ↗</a>
      </div>
    </div>
    <details id="plugin-update-options"><summary class="trace-muted">${escapeHtml(repo)} | 上次检查 ${escapeHtml(formatTimestamp(check?.checked_at))}</summary>
      <div class="section-actions">
        <button type="button" class="btn btn-sm" id="check-main-updates-btn"${busy || checking ? " disabled" : ""}>检查 main 最新提交</button>
        ${autoCheckUpdates === undefined ? "" : `<label class="checkbox-inline"><input id="cfg-auto-check-updates" type="checkbox" switch${autoCheckUpdates ? " checked" : ""} /> 自动检查更新</label>`}
      </div>
    </details>
    ${feedback ? `<div class="${problem ? "banner-warn" : "trace-muted"}" role="status">${escapeHtml(feedback)}</div>` : ""}
  </section>`;
}

function renderCliCard(doctor: DoctorReport | undefined, install: CliInstallStatus | null, installing: boolean, confirming: boolean, doctorBusy: boolean, mode: string): string {
  const onboarding = doctor?.onboarding;
  const running = installing || install?.status === "running";
  const ready = onboarding?.status === "ready";
  const needsNpm = onboarding?.status === "missing_cli" || onboarding?.status === "outdated_cli";
  const version = doctor?.checks.codex_bin?.version?.replace(/^codex(?:-cli)?\s+/i, "");
  const command = onboarding?.status === "missing_cli" ? onboarding.install_command : onboarding?.status === "outdated_cli" ? onboarding.upgrade_command : onboarding?.status === "missing_auth" ? "codex login" : null;
  const isolation = mode === "inherit" ? "沿用个人配置" : mode === "profile" ? "Worker 配置" : "隔离模式";
  const title = ready ? `Codex CLI${version ? ` ${version}` : ""} 已就绪` : onboarding?.title ?? "Codex CLI 就绪状态未知";
  return `<section class="section-card s-card cli-card ${ready ? "is-ready" : "is-attention"}" aria-label="Codex CLI 就绪状态">
    <div class="cli-head">
      <div class="cli-title"><span class="status-dot ${ready ? "is-done" : "is-blocked"}" aria-hidden="true"></span><strong>${escapeHtml(title)}</strong>${ready ? `<span class="badge badge-accent">${isolation}</span>` : ""}</div>
      <button type="button" id="run-doctor-btn" class="btn btn-sm btn-ghost"${doctorBusy || running ? " disabled" : ""}>${doctorBusy ? "检测中…" : ready ? "体检" : "重新检测"}</button>
    </div>
    ${!ready ? `<div class="cli-guide">
      <div class="trace-muted">${escapeHtml(onboarding?.detail || "运行环境体检以确认 Codex CLI 是否可用。")}</div>
      ${command ? `<div class="cli-command"><code>${escapeHtml(command)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(command)}">复制命令</button></div>` : ""}
      ${needsNpm && !onboarding?.npm_available ? `<div class="trace-muted">未找到 npm。请先安装带 npm 的 Node.js，再运行上述命令。</div>` : ""}
      <div class="section-actions">
        ${needsNpm && onboarding?.npm_available && !confirming ? `<button type="button" id="start-cli-install-btn" class="btn btn-primary btn-sm"${running || doctorBusy ? " disabled" : ""}>${running ? "正在安装…" : "尝试自动安装 Codex CLI"}</button>` : ""}
        ${onboarding?.docs_url ? `<button type="button" class="btn btn-sm btn-ghost" data-cli-docs-url="${escapeHtml(onboarding.docs_url)}">官方文档 ↗</button>` : ""}
      </div>
    </div>` : ""}
    ${confirming && needsNpm && onboarding?.npm_available && !running ? `<div class="cli-guide banner-warn" role="group" aria-label="确认 CLI 安装">
      <div>将使用本机 npm 全局安装或升级 Codex CLI（@openai/codex）。</div>
      <div class="section-actions"><button type="button" id="confirm-cli-install-btn" class="btn btn-primary btn-sm">确认安装</button><button type="button" id="cancel-cli-install-btn" class="btn btn-ghost btn-sm">取消</button></div>
    </div>` : ""}
    ${running || (!ready && install && install.status !== "idle") ? `<div class="cli-log" role="status">
      <div>${running ? "正在安装 Codex CLI…" : install?.status === "completed" ? "CLI 安装完成" : "CLI 安装失败"}${install?.error || install?.doctor_error ? `：${escapeHtml(install.error || install.doctor_error || "")}` : ""}</div>
      ${install?.logs?.length ? `<pre class="code-box custom-scroll" tabindex="0" aria-label="脱敏安装日志">${escapeHtml(install.logs.join("\n"))}</pre>` : ""}
    </div>` : ""}
  </section>`;
}

export interface ModelsViewState {
  isSidecarSurface: boolean;
  configWritePending: boolean;
  data: WorkbenchPayload | null;
  modelManager?: ModelManagerUiState;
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
  cliInstall: CliInstallStatus | null;
  cliStarting: boolean;
  cliConfirmOpen: boolean;
  doctorBusy: boolean;
  privateOAuthBusy: boolean;
  probingModel: string | null;
  batchProgress: { done: number; total: number; stopping: boolean } | null;
}

type SelectChoice = { value: string; label: string };

function selectOptions(current: string | null | undefined, inherit: string, choices: SelectChoice[]): string {
  const option = (value: string, label: string) =>
    `<option value="${escapeHtml(value)}"${(current || "") === value ? " selected" : ""}>${escapeHtml(label)}</option>`;
  return option("", inherit) + choices.map(({ value, label }) => option(value, label)).join("") +
    (current && !choices.some(({ value }) => current === value) ? option(current, `${current}（当前配置）`) : "");
}

export function indexedModelLimits(cfg: WorkbenchConfig) {
  // 按完整 slug 匹配，不改变用户保存的大小写，也不把原型属性当成配置。
  return new Map(Object.entries(cfg.limits?.model_concurrency_limits ?? {}).map(([slug, limit]) =>
    [slug.trim().toLowerCase(), [slug.trim(), limit] as const] as const));
}

export function isInvalidModelLimit(limit: number, max: number): boolean {
  return !Number.isSafeInteger(limit) || limit < 1 || limit > max;
}

export function modelLimitStats(cfg: WorkbenchConfig): { max: number; count: number; overflowCount: number; firstInvalidSlug: string | null } {
  const max = cfg.mapping.max_concurrent_runs ?? 5;
  const limits = indexedModelLimits(cfg);
  let overflowCount = 0;
  let firstInvalidSlug: string | null = null;
  for (const [slug, limit] of limits.values()) {
    if (!isInvalidModelLimit(limit, max)) continue;
    overflowCount++;
    firstInvalidSlug ??= slug;
  }
  return { max, count: limits.size, overflowCount, firstInvalidSlug };
}

export function hasDirtyModelLimits(saved: WorkbenchConfig | null | undefined, draft: WorkbenchConfig | null | undefined): boolean {
  const normalize = (cfg: WorkbenchConfig | null | undefined) => cfg
    ? [...indexedModelLimits(cfg)].map(([key, [, limit]]) => [key, limit] as const)
      .sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0)
    : [];
  const before = normalize(saved);
  const after = normalize(draft);
  return before.length !== after.length || before.some(([key, limit], i) =>
    key !== after[i][0] || !Object.is(limit, after[i][1]));
}

export function renderModelLimitOptions(limit: number | undefined, max: number): string {
  const options = [`<option value="">跟随全局 (${max})</option>`];
  for (let n = 1; n <= max; n++) {
    options.push(`<option value="${n}"${n === limit ? " selected" : ""}>${n}</option>`);
  }
  // 调低全局上限时保留原选择，不能悄悄把超限的模型重置为跟随全局。
  if (limit !== undefined && isInvalidModelLimit(limit, max)) {
    const value = escapeHtml(String(limit));
    options.push(`<option value="${value}" selected disabled>${value}（超限）</option>`);
  }
  return options.join("");
}

function renderModelLimits(cfg: WorkbenchConfig, models: SelectChoice[]): string {
  const limits = indexedModelLimits(cfg);
  const visible = new Map(models.map(({ value }) => [value.trim().toLowerCase(), value.trim()]));
  // 隐藏或移出目录不等于撤销限制。仍应允许用户修改这些已保存的上限。
  const keys = new Set([...visible.keys(), ...limits.keys()]);
  if (!keys.size) return "";
  const max = cfg.mapping.max_concurrent_runs ?? 5;
  return `<details class="advanced-cfg" id="cfg-model-limits">
    <summary>按模型设置并发上限</summary>
    <div class="advanced-cfg-body">
      <div class="trace-muted">所有模型共用全局槽位。达到上限时，新任务和续聊不会排队。</div>
      ${[...keys].map((key) => {
        const [slug, limit] = limits.get(key) ?? [visible.get(key)!, undefined];
        const label = escapeHtml(visible.get(key) ?? slug);
        return `<label class="model-limit-row">
          <span><code>${label}</code>${visible.has(key) ? "" : ' <small class="trace-muted">不在可用列表</small>'}</span>
          <select id="cfg-model-limit-${escapeHtml(slug)}" data-model-limit="${escapeHtml(slug)}" data-max="${max}"
            aria-label="${label} 并发上限" aria-invalid="${limit !== undefined && isInvalidModelLimit(limit, max)}">${renderModelLimitOptions(limit, max)}</select>
        </label>`;
      }).join("")}
    </div>
  </details>`;
}


export function activeCatalogModels(models: CatalogModel[], excludedModels: string[], excludeOrchestratorModels: boolean, query: string): CatalogModel[] {
  const excluded = new Set(excludedModels);
  const q = query.trim().toLowerCase();
  return models.filter((model) => model.visibility !== "hide" && !excluded.has(model.slug) &&
    !orchestratorLocked(model, excludeOrchestratorModels) &&
    (!q || [model.slug, model.display_name, model.provider].some((field) => field?.toLowerCase().includes(q))));
}


function probeBadge(model: CatalogModel): string {
  const probe = model.probe;
  if (probe?.status === "verified") {
    const latency = probe.latency_ms == null ? "" : ` ${(probe.latency_ms / 1000).toFixed(1)}s`;
    const tip = `实测模型：${probe.observed_model || "未知"} | 检测时间：${formatTimestamp(probe.checked_at)}`;
    return `<span class="badge badge-ok" title="${escapeHtml(tip)}">已验证${latency}</span>`;
  }
  return probe?.status === "failed" ? `<span class="badge badge-err">不可用</span>` : `<span class="badge">未检测</span>`;
}

function privateOAuthLoginUrl(value?: string | null): string | null {
  if (!value || !/^https:\/\//i.test(value)) return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" && !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

function renderPrivateOAuthCard(data: WorkbenchPayload, busy: boolean): string {
  const oauth = data.private_oauth !== undefined ? data.private_oauth : data.workbench_config.private_oauth;
  const state = oauth?.state === "ready" && oauth?.ready === false ? "verification_required" : oauth?.state;
  const eligible = data.private_eligible ?? data.private_persist_eligible;
  const reason = data.private_persist_reason;
  const personalOnly = eligible === false && (reason ? /oauth|auth\.json/i.test(reason) : data.private_eligible === false);
  const canReset = (oauth && "auth_exists" in oauth && oauth.auth_exists === true) ||
    state === "error" || state === "cancelled" || state === "verification_required";
  if (!personalOnly && state !== "running" && state !== "ready" && !canReset) return "";
  const disabled = busy ? " disabled" : "";
  const action = (tool: string, label: string, primary = false) =>
    `<button type="button" class="btn btn-sm${primary ? " btn-primary" : ""}" data-private-oauth-action="${tool}"${disabled}>${label}</button>`;
  const link = state === "running" ? privateOAuthLoginUrl(oauth?.login_url) : null;
  const message = state === "error"
    ? oauth?.last_error || oauth?.message
    : state === "running" || state === "verification_required"
      ? oauth?.message || (state === "verification_required" ? "私有登录校验已过期，请重新验证或重新登录" : null)
      : null;
  const title = state === "ready"
    ? "私有独立登录已就绪"
    : state === "verification_required"
      ? "私有独立登录需要重新验证"
      : "私有独立登录（解锁实时插话与断线重连）";
  const actionsHtml = state === "ready"
    ? action("logout_private_oauth", "退出私有登录")
    : state === "running"
      ? `${link ? `<a class="btn btn-sm" href="${escapeHtml(link)}" target="_blank" rel="noopener noreferrer">打开登录链接</a>` : ""}${action("get_private_oauth_status", "刷新状态")}${action("cancel_private_oauth_login", "取消登录")}`
      : canReset
        ? `${action("start_private_oauth_login", "重新验证/登录", true)}${action("logout_private_oauth", "退出私有登录")}`
        : action("start_private_oauth_login", "为插件独立登录", true);
  return `<section class="section-card s-card private-oauth-card" aria-label="私有独立登录" aria-busy="${busy}">
    <div class="section-title section-card-head"><span>${title}</span>
      ${state === "running" ? '<span class="badge badge-warn">登录中</span>' : state === "verification_required" ? '<span class="badge badge-warn">校验已过期</span>' : ""}</div>
    ${message ? `<div class="trace-muted" role="status">${escapeHtml(message)}</div>` : ""}
    ${state === "ready" || state === "running" || state === "verification_required" ? "" : '<div class="trace-muted">不会复制个人 auth.json；取消登录不影响默认执行。</div>'}
    <div class="section-actions">${actionsHtml}</div>
  </section>`;
}


export function renderModelsView(st: ModelsViewState): string {
  const updateCard = renderUpdateCard(st.update, st.draft ? st.draft.mapping.auto_check_updates !== false : undefined);
  if (!st.data || !st.draft) {
    return `<div class="scroll-y custom-scroll config-view-root">
      <div class="page-stack">
        ${st.loadError ? `<div class="load-error-card">
          <div>加载模型目录与配置中心失败: ${escapeHtml(st.loadError)}</div>
          <div class="load-error-actions">
            <button type="button" id="retry-models-btn" class="btn btn-primary btn-sm">重试加载</button>
          </div>
        </div>` : `<div class="empty-hint">正在加载模型目录与配置中心...</div>`}
        ${updateCard}
      </div>
    </div>`;
  }

  const d = st.data;
  const cfg = st.draft;
  const doc = d.doctor;
  const cliCard = renderCliCard(doc, st.cliInstall, st.cliStarting, st.cliConfirmOpen, st.doctorBusy, d.workbench_config.defaults.config_mode);
  const effDef = d.effective_defaults || {};
  const retentionHours =
    cfg.mapping.retention_hours ?? cfg.retention_hours ?? st.retentionHours ?? 24;

  const feedbackHtml = st.statusMsg
    ? `<div class="banner-ok">${escapeHtml(st.statusMsg)}</div>`
    : st.errorMsg
      ? `<div class="banner-warn">${escapeHtml(st.errorMsg)}</div>`
      : "";

  // Card 1: Instant Switch & Orchestrator Guard
  const switchCardHtml = `<div class="section-card s-card">
    <div class="section-title section-card-head">
      <span>核心联动与路由</span>
    </div>
    <div class="switch-grid">
      <div class="s-row switch-row">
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

      <div class="s-row switch-row">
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

      <div class="s-row switch-row">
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

  // Defaults and retention
  const modelChoices = activeCatalogModels(d.models, cfg.excluded_models, st.excludeOrchestratorModels, "")
    .map((m) => ({ value: m.slug, label: `${m.slug}${m.display_name && m.display_name !== m.slug ? ` (${m.display_name})` : ""}` }));
  const providerChoices = d.providers.map((p) => ({ value: p.id, label: p.name && p.name !== p.id ? `${p.id} (${p.name})` : p.id }));

  const activeEffModel = String(effDef.model || d.workbench_config.defaults.model || "");
  const matchedModelObj = d.models.find((m) => m.slug === (cfg.defaults.model || activeEffModel));
  const effortChoices = Array.from(
    new Set([...(matchedModelObj?.supported_reasoning_levels || []), ...d.standard_efforts, ...(cfg.defaults.effort ? [cfg.defaults.effort] : [])]),
  );

  const defaultsCardHtml = `<div class="section-card s-card">
    <div class="section-title section-card-head"><span>默认参数与会话留存</span></div>
    <div class="form-stack defaults-grid">
      <div class="field">
        <label for="cfg-def-model">默认派发模型</label>
        <select id="cfg-def-model">${selectOptions(cfg.defaults.model, "继承 config.toml", modelChoices)}</select>
      </div>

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
          <label for="cfg-map-max-conc">全局最大并发槽位</label>
          <input type="number" id="cfg-map-max-conc" min="1" max="20" step="1" required value="${cfg.mapping.max_concurrent_runs ?? 5}" />
        </div>

        <div class="field">
          <label for="cfg-def-provider">默认 Provider</label>
          <select id="cfg-def-provider">${selectOptions(cfg.defaults.provider, "继承默认", providerChoices)}</select>
        </div>

        <div class="field">
          <label for="cfg-map-retention-hours">临时会话自动销毁 (小时)</label>
          <input type="number" id="cfg-map-retention-hours" min="1" max="168" value="${retentionHours}" />
          <small class="trace-muted">未归档会话到期自动销毁，统计数据永久保留。</small>
        </div>

        <div class="field">
          <label for="cfg-map-worker-timeout">任务超时 (秒, 0=不限)</label>
          <input type="number" id="cfg-map-worker-timeout" min="0" max="86400" value="${cfg.mapping.worker_timeout_sec ?? 0}" />
        </div>
        <div class="field">
          <label for="cfg-map-idle-timeout">卡死中止 (秒, 0=仅预警)</label>
          <input type="number" id="cfg-map-idle-timeout" min="0" max="86400" value="${cfg.mapping.idle_timeout_sec ?? 0}" />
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

      ${st.isSidecarSurface ? "" : renderModelLimits(cfg, modelChoices)}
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
  const mcpCardHtml = `<div class="section-card s-card">
    <div class="section-title section-card-head">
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
                return `<label class="mcp-item s-row" title="${escapeHtml(String(hint))}">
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
  const manager = st.isSidecarSurface ? st.modelManager : undefined;
  const draftLimits = indexedModelLimits(cfg);
  const max = cfg.mapping.max_concurrent_runs ?? 5;
  const writeBlocked = st.configWritePending && !manager?.pendingSlugs.size;
  const activeModels = activeCatalogModels(d.models, cfg.excluded_models, st.excludeOrchestratorModels, st.searchQuery)
    .filter((model) => manager?.pendingEnabled.get(model.slug) !== false);
  const excludedSet = new Set(cfg.excluded_models);
  const hiddenSlugs = new Set((d.hidden_models ?? []).map((model) => model.slug));
  for (const model of d.models) {
    if (model.visibility === "hide" || excludedSet.has(model.slug)) hiddenSlugs.add(model.slug);
  }
  const catalogCardHtml = `<div class="section-card s-card">
    <div class="section-title section-card-head">
      <div class="label-with-tip">
        <span>可用模型 (${activeModels.length})</span>
        ${renderHelpTip(
          "direct-mode",
          "模型与工具兼容性",
          "目录不会显示隐藏模型。标记为「工具受限」的模型不使用共享的 MCP 服务或内置搜索。",
        )}
      </div>
      <div class="catalog-tools">
        <input type="search" id="model-search-input" value="${escapeHtml(st.searchQuery)}" placeholder="搜索模型名称…" aria-label="搜索模型" />
        <button type="button" id="batch-probe-btn" class="btn btn-sm"${st.batchProgress?.stopping || (!st.batchProgress && (st.probingModel || !activeModels.length)) ? " disabled" : ""}>${st.batchProgress ? `${st.batchProgress.stopping ? "正在停止" : "停止测试"} (${st.batchProgress.done}/${st.batchProgress.total})` : "批量测试"}</button>
        ${st.isSidecarSurface ? `<button type="button" id="manage-models-btn" class="btn btn-sm${manager?.open ? " btn-primary" : ""}" aria-expanded="${Boolean(manager?.open)}">管理模型</button>` : ""}
      </div>
    </div>
    ${manager ? renderModelManagerPanel(d, cfg, manager, st.excludeOrchestratorModels, {
      savingConfig: st.saving, configWritePending: st.configWritePending,
    }) : ""}
    <div class="catalog-list">
      ${
        activeModels.length === 0
          ? `<div class="empty-hint">没有匹配的可见模型。</div>`
          : activeModels
              .map((m) => {
                const testing = st.probingModel === m.slug;
                const limit = draftLimits.get(m.slug.trim().toLowerCase())?.[1];
                const overflow = limit !== undefined && isInvalidModelLimit(limit, max);
                const isDefault = defaultModel(d, cfg, m.slug);
                const isDirectRestricted =
                  m.tool_mode === "direct" || m.supports_search_tool === false;

                let compatBadge = `<span class="badge badge-ok">MCP 兼容</span>`;
                if (isDirectRestricted) {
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

                return `<div class="catalog-row s-row">
                  <div class="catalog-row-main">
                    <div class="catalog-row-head">
                      <code class="catalog-slug">${escapeHtml(m.slug)}</code>
                      ${isDefault ? `<span class="badge badge-accent">默认</span>` : ""}
                      ${probeBadge(m)}
                      ${compatBadge}
                    </div>
                    <div class="catalog-row-meta">${escapeHtml(metaParts.join(" | "))}
                      ${limit === undefined ? "" : `<span class="badge${overflow ? " badge-warn" : ""}">并发上限 ${escapeHtml(String(limit))}/${max}${overflow ? " 超限" : ""}</span>
                        ${st.isSidecarSurface ? '<button type="button" class="link-btn" data-open-model-manager="limited">调整并发</button>' : ""}`}
                    </div>
                    ${m.probe?.status === "failed" && m.probe.error_summary ? `<div class="probe-error">${escapeHtml(m.probe.error_summary)}</div>` : ""}
                  </div>
                  <div class="catalog-row-actions">
                    <button type="button" class="btn btn-sm" data-probe-model="${escapeHtml(m.slug)}"${st.batchProgress || st.probingModel || st.saving ? " disabled" : ""}${testing ? ' aria-busy="true"' : ""}>${testing ? '<span class="probe-spinner" aria-hidden="true"></span>测试中' : "测试"}</button>
                    <button type="button" class="btn btn-sm" data-pick-default-model="${escapeHtml(m.slug)}"${isDefault ? " disabled" : ""}>${isDefault ? "当前默认" : "设为默认"}</button>
                    ${st.isSidecarSurface ? `<button type="button" class="btn btn-sm" data-hide-model="${escapeHtml(m.slug)}"${isDefault ? ` disabled title="${DEFAULT_MODEL_HIDE_HINT}"` : writeBlocked || manager?.pendingSlugs.has(m.slug) ? " disabled" : ""}>${m.source === "custom" ? "移除" : "隐藏"}</button>` : ""}
                  </div>
                </div>`;
              })
              .join("")
      }
      ${st.isSidecarSurface && hiddenSlugs.size && !manager?.open ? `<div class="catalog-hidden-note trace-muted">另有 ${hiddenSlugs.size} 个模型未启用 <button type="button" class="link-btn" data-open-model-manager="off">在管理模型中查看</button></div>` : ""}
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
    const name = escapeHtml(pname);
    const mode = pname === "adversarial-review" ? "read-only" : p?.mode;
    const sandbox = mode === "read-only" ? "只读沙箱" : mode === "write" ? "可写沙箱" : "内置沙箱";
    const select = (field: string, title: string, options: string, locked = false) => `<label class="field"><span>${title}</span>
      <select data-preset-field="${field}" data-preset-name="${name}"${locked ? " disabled" : fieldDisabled}>${options}</select></label>`;
    return `<div class="preset-row s-row${disabled ? " is-disabled-preset" : ""}">
      <div class="preset-row-head">
        <div class="preset-identity"><code>${name}</code><span>${escapeHtml(label)}</span><span class="badge ${mode === "read-only" ? "badge-accent" : ""}">${sandbox}</span></div>
        <label class="preset-enable"><input type="checkbox" switch data-preset-enabled="${name}"${disabled ? "" : " checked"}${st.saving ? " disabled" : ""} /> 启用</label>
      </div>
      <div class="trace-muted">${escapeHtml(p?.model || "继承默认模型")} | ${escapeHtml(p?.effort || "默认档位")}${p?.provider ? ` | ${escapeHtml(p.provider)}` : ""}</div>
      <details data-preset-editor="${name}">
        <summary class="preset-edit">编辑</summary>
        <div class="preset-form form-row-2">
          ${select("model", "模型", selectOptions(p?.model, "继承默认", modelChoices))}
          ${select("provider", "Provider", selectOptions(p?.provider, "继承默认", providerChoices))}
          ${select("effort", "推理档位", selectOptions(p?.effort, "默认", d.standard_efforts.map((level) => ({ value: level, label: level }))))}
          ${select("mode", "沙箱", `<option value="write"${mode === "write" ? " selected" : ""}>可写</option><option value="read-only"${mode === "read-only" ? " selected" : ""}>只读</option>`, pname === "adversarial-review")}
        </div>
        ${!p ? `<div class="trace-muted">保存后恢复内置默认。</div>` : ""}
        ${builtin ? "" : `<button type="button" class="btn btn-danger btn-sm" data-del-preset="${name}"${st.saving ? " disabled" : ""}>删除预设</button>`}
      </details>
    </div>`;
  }).join("");

  const presetsCardHtml = `<div class="section-card s-card">
    <div class="section-title section-card-head">
      <span>角色预设路由 (Presets)</span>
      <button type="button" class="btn btn-sm" id="add-preset-btn">+ 新增预设</button>
    </div>
    <div>${presetsRows}</div>
  </div>`;

  const docBadges = doc
    ? Object.entries(doc.checks || {})
        .map(([k, v]) => {
          const cls = v.ok ? "badge-ok" : v.required ? "badge-err" : "badge-warn";
          return `<span class="badge ${cls}" title="${escapeHtml(v.error || v.hint || v.version || "")}">${escapeHtml(k)}: ${v.ok ? "OK" : v.required ? "FAIL" : "WARN"}</span>`;
        })
        .join("")
    : "";

  const doctorPreviewCardHtml = `<details id="diagnostics-card" class="section-card s-card">
    <summary class="section-title section-card-head">高级诊断与命令预览</summary>
    <div class="form-stack">
      <div class="section-actions">
        <button type="button" class="btn btn-sm" id="preview-cmd-btn"${st.previewLoading ? ' disabled aria-busy="true"' : ""}>${st.previewLoading ? "生成中..." : "预览命令行参数"}</button>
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
    </div>
  </details>`;

  return `<div class="scroll-y custom-scroll config-view-root"${st.saving ? " inert" : ""}>
    <div class="page-stack">
      ${cliCard}
      ${st.isSidecarSurface ? renderPrivateOAuthCard(d, st.privateOAuthBusy)
        : `<div class="trace-muted" role="note">当前面板不支持管理模型目录或操作私有登录。${SIDECAR_REQUIRED}</div>`}
      ${feedbackHtml}
      ${switchCardHtml}
      ${defaultsCardHtml}
      ${catalogCardHtml}
      ${presetsCardHtml}
      ${mcpCardHtml}
      ${doctorPreviewCardHtml}
      ${updateCard}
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
