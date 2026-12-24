import type { CatalogModel, CatalogSyncEffortPreset, CatalogSyncTarget, ModelManagerFilter, ModelManagerUiState, UnifiedModelRow, WorkbenchConfig, WorkbenchPayload } from "../types";
import { escapeHtml, formatNumber } from "../utils";
import { hasDirtyModelLimits, indexedModelLimits, isInvalidModelLimit, modelLimitStats, renderModelLimitOptions } from "./models";

export function orchestratorLocked(model: Pick<CatalogModel, "slug" | "display_name" | "orchestrator_excluded">, guard: boolean): boolean {
  return guard && Boolean(model.orchestrator_excluded || /orchestrator/i.test(`${model.slug} ${model.display_name}`));
}
export function defaultModel(data: WorkbenchPayload, draft: WorkbenchConfig, slug: string): boolean {
  return slug === data.effective_defaults?.model || slug === data.workbench_config.defaults.model || slug === draft.defaults.model;
}
export const CATALOG_SYNC_EFFORTS = {
  standard: { label: "标准", levels: ["low", "medium", "high"] },
  extended: { label: "扩展 (含 xhigh)", levels: ["low", "medium", "high", "xhigh"] },
  full: { label: "完整 (含 none / max)", levels: ["none", "low", "medium", "high", "xhigh", "max"] },
};

const syncEffortPresets = Object.keys(CATALOG_SYNC_EFFORTS) as CatalogSyncEffortPreset[];
export const NO_SYNC_GATEWAY = "当前 Provider 未配置自定义网关地址";
export const DEFAULT_MODEL_HIDE_HINT = "请先将其他模型设为默认后再隐藏";

export function catalogSyncProvider(data: WorkbenchPayload, draft: WorkbenchConfig | null): string {
  return draft?.defaults.provider || String(data.effective_defaults?.provider || "openai");
}

export function catalogSyncHasGateway(data: WorkbenchPayload, provider: string): boolean {
  return Boolean(data.providers.find((entry) => entry.id === provider)?.base_url?.trim());
}

export function redactedSyncEndpoint(endpoint?: string | null): string {
  if (!endpoint) return "";
  try {
    const url = new URL(endpoint);
    if (url.protocol !== "https:" && url.protocol !== "http:") return "";
    const path = url.pathname.replace(/\/+$/, "");
    return url.origin + (/\/v1\/models$/i.test(path) ? "/v1/models" : /\/models$/i.test(path) ? "/models" : "");
  } catch { return ""; }
}

function managerPreview(data: WorkbenchPayload, draft: WorkbenchConfig, state?: ModelManagerUiState) {
  const provider = catalogSyncProvider(data, draft);
  return state?.provider === provider && state.preview?.provider === provider ? state.preview : null;
}

export function managerCatalogWritable(data: WorkbenchPayload, state?: ModelManagerUiState, draft = data.workbench_config): boolean {
  return data.catalog_writable ?? managerPreview(data, draft, state)?.catalog_writable ?? false;
}

export function managerCatalogTarget(data: WorkbenchPayload, state: ModelManagerUiState, draft = data.workbench_config): CatalogSyncTarget {
  return managerCatalogWritable(data, state, draft) && state.target !== "workbench_only" ? "codex_catalog" : "workbench_only";
}

export function managerPrefix(slug: string): string {
  const slash = slug.indexOf("/");
  return slash > 0 ? slug.slice(0, slash) : "其他";
}

export function buildUnifiedManagerModels(data: WorkbenchPayload, draft: WorkbenchConfig, state: ModelManagerUiState, guard = draft.exclude_orchestrator_models ?? data.exclude_orchestrator_models ?? true): UnifiedModelRow[] {
  const rows = new Map<string, UnifiedModelRow>();
  const excluded = new Set(draft.excluded_models);
  const preview = managerPreview(data, draft, state);
  const remote = new Map((preview?.remote_models ?? preview?.added ?? []).map((model) => [model.slug, model]));
  const hiddenCatalogSlugs = new Set(
    (data.hidden_models ?? []).filter((model) => model.source !== "custom").map((model) => model.slug),
  );
  for (const model of [...data.models, ...(data.hidden_models ?? [])]) {
    if (rows.has(model.slug)) continue;
    const hidden = model.visibility === "hide";
    const isExcluded = excluded.has(model.slug);
    const locked = orchestratorLocked(model, guard);
    const upstream = remote.get(model.slug);
    rows.set(model.slug, { ...model, enabled: !locked && (state.pendingEnabled.get(model.slug) ?? (!hidden && !isExcluded)),
      locked, isDefault: defaultModel(data, draft, model.slug),
      inCatalog: model.source === "catalog" || (model.source !== "custom" && hidden) || hiddenCatalogSlugs.has(model.slug),
      inRemote: Boolean(upstream), isNewRemote: false, missingUpstream: Boolean(preview?.remote_models && !upstream),
      origin: isExcluded ? "excluded" : hidden ? "hidden" : "local", owned_by: upstream?.owned_by });
  }
  for (const model of remote.values()) {
    if (rows.has(model.slug)) continue;
    const locked = orchestratorLocked(model, guard);
    rows.set(model.slug, { ...model, source: "gateway", enabled: !locked && (state.pendingEnabled.get(model.slug) ?? false),
      locked, isDefault: defaultModel(data, draft, model.slug), inCatalog: false, inRemote: true, isNewRemote: true,
      missingUpstream: false, origin: "remote" });
  }
  return [...rows.values()].sort((a, b) => {
    const pa = managerPrefix(a.slug);
    const pb = managerPrefix(b.slug);
    if (pa !== pb) {
      if (pa === "其他") return 1;
      if (pb === "其他") return -1;
      return pa.localeCompare(pb);
    }
    return Number(b.isDefault) - Number(a.isDefault) || a.slug.localeCompare(b.slug);
  });
}

export function visibleManagerRows(rows: UnifiedModelRow[], state: ModelManagerUiState, limits?: ReturnType<typeof indexedModelLimits>): UnifiedModelRow[] {
  const query = state.query.trim().toLowerCase();
  return rows.filter((row) => {
    if (state.filter === "limited") {
      if (!limits?.has(row.slug.trim().toLowerCase())) return false;
    } else if (state.filter !== "all" && state.filter !== `prefix:${managerPrefix(row.slug)}` && state.filter !== (row.enabled ? "on" : "off")) return false;
    return !query || [row.slug, row.display_name, row.owned_by].some((field) => field?.toLowerCase().includes(query));
  });
}

export function managerCanToggle(row: UnifiedModelRow, state: ModelManagerUiState, enabled: boolean): boolean {
  return row.enabled !== enabled && !row.locked && !state.pendingSlugs.has(row.slug) && (enabled || !row.isDefault);
}

export function managerEffortChoices(row: UnifiedModelRow): string[] {
  const supported = row.supported_reasoning_levels.length ? row.supported_reasoning_levels : CATALOG_SYNC_EFFORTS.standard.levels;
  return [...new Set(row.default_reasoning_level ? [...supported, row.default_reasoning_level] : supported)];
}

function renderManagerLimitRow(slug: string, limit: number | undefined, max: number): string {
  const name = escapeHtml(slug);
  const overflow = limit !== undefined && isInvalidModelLimit(limit, max);
  return `<label class="manager-limit-row">
    <span class="manager-limit-label">并发上限${overflow ? ' <span class="badge badge-warn">超限</span>' : ""}</span>
    <select class="manager-limit-select" data-model-limit="${name}" data-max="${max}"
      aria-label="${name} 并发上限" aria-invalid="${overflow}">${renderModelLimitOptions(limit, max)}</select>
  </label>`;
}

export function renderManagerLimitSummary({ max, count, overflowCount }: ReturnType<typeof modelLimitStats>): string {
  return `全局并发上限 ${max} | 已单独限额 ${count}${overflowCount > 0 ? ` <span class="badge badge-warn">超限 ${overflowCount}</span>` : ""}`;
}

export function renderManagerRow(row: UnifiedModelRow, state: ModelManagerUiState, limit?: number, max = 5): string {
  const slug = escapeHtml(row.slug);
  const pending = state.pendingSlugs.has(row.slug);
  const edit = state.editing.get(row.slug);
  const inputKey = encodeURIComponent(row.slug);
  const protectedDefault = row.enabled && row.isDefault;
  const meta = [row.context_window ? `上下文 ${formatNumber(row.context_window)}` : "",
    row.supported_reasoning_levels.join(" / ")].filter(Boolean).join(" | ");
  return `<div class="manager-row" aria-busy="${pending}">
    <div class="manager-row-info">
      <div class="manager-row-title"><code title="${escapeHtml(row.display_name)}">${slug}</code>
        ${row.isDefault ? '<span class="badge badge-accent">默认</span>' : ""}
        ${row.isNewRemote ? '<span class="badge badge-accent">网关新发现</span>' : ""}
        ${row.missingUpstream ? '<span class="badge badge-warn">网关未返回</span>' : ""}
        ${row.source === "custom" ? '<span class="badge">自定义</span>' : ""}
        ${row.locked ? '<span class="badge">已保护</span>' : ""}
      </div>${meta ? `<div class="trace-muted">${escapeHtml(meta)}</div>` : ""}
    </div>
    <div class="manager-row-actions">
      <button type="button" class="btn btn-sm" data-manager-edit-toggle="${slug}" aria-expanded="${Boolean(edit)}"${row.locked || pending ? " disabled" : ""}>参数</button>
      <input type="checkbox" switch role="switch" class="switch-sm" data-manager-switch="${slug}" aria-label="启用或隐藏 ${slug}"${row.enabled ? " checked" : ""}${row.locked || pending || protectedDefault ? " disabled" : ""}${protectedDefault ? ` title="${DEFAULT_MODEL_HIDE_HINT}"` : ""}>
    </div>
    ${renderManagerLimitRow(row.slug, limit, max)}
    ${edit ? `<div class="manager-fields manager-inline-edit">
      <label>上下文<input id="manager-context-${inputKey}" type="number" min="1024" max="10000000" step="1" required list="catalog-sync-context-suggestions" data-manager-context="${slug}" value="${escapeHtml(edit.contextWindow)}"${pending ? " disabled" : ""}></label>
      <label>推理档位<select id="manager-effort-${inputKey}" data-manager-effort="${slug}"${pending ? " disabled" : ""}>
        <option value="keep"${edit.effort === "keep" ? " selected" : ""}>保持当前</option>
        ${syncEffortPresets.map((key) => `<option value="${key}"${edit.effort === key ? " selected" : ""}>${CATALOG_SYNC_EFFORTS[key].label}</option>`).join("")}
      </select></label>
      <button type="button" class="btn btn-primary btn-sm" data-manager-save-params="${slug}"${pending ? " disabled" : ""}>${row.isNewRemote ? "添加并启用" : "保存参数"}</button>
    </div>` : ""}
  </div>`;
}

export function renderModelManagerPanel(
  data: WorkbenchPayload,
  draft: WorkbenchConfig,
  state: ModelManagerUiState,
  excludeOrchestratorModels: boolean,
  options?: { savingConfig?: boolean; configWritePending?: boolean },
): string {
  if (!state.open) return "";
  const rows = buildUnifiedManagerModels(data, draft, state, excludeOrchestratorModels);
  const stats = modelLimitStats(draft);
  const limitsDirty = hasDirtyModelLimits(data.workbench_config, draft);
  const draftLimits = indexedModelLimits(draft);
  const knownKeys = new Set(rows.map((row) => row.slug.trim().toLowerCase()));
  const query = state.query.trim().toLowerCase();
  const orphanLimits = state.filter === "all" || state.filter === "limited"
    ? [...draftLimits].filter(([key]) => !knownKeys.has(key) && key.includes(query)) : [];
  const groups = new Map<string, UnifiedModelRow[]>();
  const displayed = new Map<string, UnifiedModelRow[]>();
  for (const row of rows) {
    const prefix = managerPrefix(row.slug);
    if (!groups.has(prefix)) groups.set(prefix, []);
    groups.get(prefix)?.push(row);
  }
  for (const row of visibleManagerRows(rows, state, draftLimits)) {
    const prefix = managerPrefix(row.slug);
    if (!displayed.has(prefix)) displayed.set(prefix, []);
    displayed.get(prefix)?.push(row);
  }
  const pills: Array<[ModelManagerFilter, string, number]> = [["all", "全部", rows.length],
    ["on", "已启用", rows.filter((row) => row.enabled).length], ["off", "未启用", rows.filter((row) => !row.enabled).length],
    ["limited", "已设限", stats.count]];
  if (groups.size >= 2) for (const [prefix, group] of groups) pills.push([`prefix:${prefix}`, prefix, group.length]);
  const provider = catalogSyncProvider(data, draft);
  const preview = managerPreview(data, draft, state);
  const canRefresh = catalogSyncHasGateway(data, provider);
  const loading = canRefresh && state.provider === provider && state.loading;
  const endpoint = redactedSyncEndpoint(preview?.endpoint);
  const writable = managerCatalogWritable(data, state, draft);
  const target = managerCatalogTarget(data, state, draft);
  const filename = data.catalog_filename ?? preview?.catalog_filename;
  const reason = data.catalog_writable_reason ?? preview?.catalog_writable_reason ?? "当前目录不可写";
  const manualPending = state.pendingSlugs.has(state.manual.slug.trim());
  const managerPending = state.pendingSlugs.size > 0;
  const writeBlocked = options?.configWritePending && !managerPending;
  return `<section id="model-manager-panel" aria-labelledby="model-manager-title"${writeBlocked ? " inert" : ""}>
    <div class="manager-header">
      <div><h3 id="model-manager-title">管理模型</h3>
        <div class="trace-muted" role="status">${loading ? "正在拉取网关..." : canRefresh && preview ? `网关已同步 (${preview.remote_count})${endpoint ? ` | <code>${escapeHtml(endpoint)}</code>` : ""}` : "仅本地目录"}</div>
        <span class="manager-limit-summary" data-manager-limit-summary>${renderManagerLimitSummary(stats)}</span>
      </div>
      <div class="section-actions">
        <button type="button" class="btn btn-sm" id="sync-provider-models-btn"${!canRefresh || loading ? " disabled" : ""}${!canRefresh ? ` title="${NO_SYNC_GATEWAY}"` : ""}${loading ? ' aria-busy="true"' : ""}>刷新网关</button>
        <button type="button" id="manager-save-done-btn" class="btn btn-primary btn-sm"${limitsDirty ? "" : " hidden"}${options?.savingConfig || options?.configWritePending ? " disabled" : ""}>保存配置并完成</button>
        <button type="button" id="close-model-manager-btn" class="btn btn-ghost btn-sm">${limitsDirty ? "仅收起" : "完成"}</button>
      </div>
    </div>
    ${canRefresh && state.provider === provider && state.error ? `<div class="banner-warn" role="alert">${escapeHtml(state.error)}</div>` : ""}
    <fieldset class="model-manager-targets">
      <legend>同步目标</legend>
      <label><input type="radio" name="catalog-sync-target" value="codex_catalog"${target === "codex_catalog" ? " checked" : ""}${writable && !managerPending ? "" : " disabled"} aria-describedby="model-manager-target-note"><span>同步到 Codex 目录（推荐）
        <small id="model-manager-target-note">${writable ? `${filename ? `${escapeHtml(filename)}；` : ""}自动生成 <code>.agy-sync.bak</code> 备份` : escapeHtml(reason)}</small></span></label>
      <label><input type="radio" name="catalog-sync-target" value="workbench_only"${target === "workbench_only" ? " checked" : ""}${managerPending ? " disabled" : ""}><span>仅插件工作台（不改 ~/.codex）</span></label>
    </fieldset>
    <input type="search" id="manager-search-input" aria-label="搜索管理模型" placeholder="搜索 slug、名称或归属" value="${escapeHtml(state.query)}">
    <div class="manager-filter-pills" role="group" aria-label="筛选模型">${pills.map(([key, label, count]) =>
      `<button type="button" class="btn btn-sm" data-manager-filter="${escapeHtml(key)}" aria-pressed="${state.filter === key}"${key.startsWith("prefix:") ? ` title="${escapeHtml(label)}"` : ""}>${escapeHtml(label)} <span${key === "limited" ? " data-manager-limited-count" : ""}>${count}</span></button>`).join("")}</div>
    <details class="manager-add-box" id="manager-add-box">
      <summary>+ 手动添加自定义模型</summary>
      <div class="manager-fields manager-add-fields">
        <label>模型 slug<input type="text" id="manager-add-slug" value="${escapeHtml(state.manual.slug)}" placeholder="my-gateway/model" required${manualPending ? " disabled" : ""}></label>
        <label>上下文<input type="number" id="manager-add-cw" min="1024" max="10000000" value="${escapeHtml(state.manual.contextWindow)}" list="catalog-sync-context-suggestions" required${manualPending ? " disabled" : ""}></label>
        <label>推理档位<select id="manager-add-effort"${manualPending ? " disabled" : ""}>${syncEffortPresets.map((key) =>
          `<option value="${key}"${state.manual.effort === key ? " selected" : ""}>${CATALOG_SYNC_EFFORTS[key].label}</option>`).join("")}</select></label>
        <button type="button" class="btn btn-sm" id="manager-add-submit"${manualPending ? " disabled" : ""}>添加并启用</button>
      </div>
    </details>
    <datalist id="catalog-sync-context-suggestions"><option value="128000"><option value="200000"><option value="272000"><option value="400000"><option value="1000000"></datalist>
    <div class="manager-groups">${[...displayed].map(([prefix, visible]) => {
      const group = groups.get(prefix) ?? [];
      return `<section class="manager-group">
        <div class="manager-group-head"><strong>${escapeHtml(prefix)} <span class="trace-muted">${group.filter((row) => row.enabled).length}/${group.length}</span></strong>
          <div class="section-actions">${(["on", "off"] as const).map((action) => {
            const count = visible.filter((row) => managerCanToggle(row, state, action === "on")).length;
            const label = action === "on" ? `全开可见 ${count} 项` : `全关可见 ${count} 项`;
            return `<button type="button" class="btn btn-sm" data-manager-group-toggle="${escapeHtml(prefix)}" data-manager-group-action="${action}"${count ? "" : " disabled"}>${label}</button>`;
          }).join("")}</div>
        </div>${visible.map((row) => renderManagerRow(row, state, draftLimits.get(row.slug.trim().toLowerCase())?.[1], stats.max)).join("")}
      </section>`;
    }).join("")}${orphanLimits.length ? `<div class="manager-group manager-orphan-group" data-manager-orphan-group>
      <div class="manager-group-head"><strong>仅保留限额记录</strong></div>
      <div class="trace-muted">不在当前本地或网关目录中，可调整或改回跟随全局清除</div>
      ${orphanLimits.map(([, [slug, limit]]) => `<div class="manager-row">
        <div class="manager-row-info"><div class="manager-row-title"><code>${escapeHtml(slug)}</code> <span class="badge">已移出目录</span></div></div>
        ${renderManagerLimitRow(slug, limit, stats.max)}
      </div>`).join("")}
    </div>` : ""}${displayed.size || orphanLimits.length ? "" : '<div class="empty-hint">没有匹配的模型。</div>'}</div>
  </section>`;
}
