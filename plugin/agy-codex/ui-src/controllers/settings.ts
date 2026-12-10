// Workbench configuration, model settings, CLI installation, and private OAuth actions.
import { CATALOG_SYNC_EFFORTS, catalogSyncApplyDisabled, catalogSyncCount, catalogSyncHasGateway,
  catalogSyncProvider, catalogSyncSelection, isBuiltinPreset, visibleCatalogModels } from "../views/models";
import type { CatalogSyncApplyInput, CatalogSyncApplyPayload, CatalogSyncEffortPreset, CatalogSyncGroup,
  CatalogSyncPreviewInput, CatalogSyncPreviewPayload, CatalogSyncUiState } from "../types";
import type { CatalogModel, CliInstallStatus, CommandPreviewPayload, DoctorReport, ModelProbeState, PrivateOAuthState, ServerToolName, WorkbenchConfig, WorkbenchPayload } from "../types";

export interface SettingsContext { [key: string]: any; }

type ConfigFlags = Pick<WorkbenchConfig, "enabled" | "intercept_native_subagents" | "exclude_orchestrator_models">;

export function createCatalogSyncState(preview: CatalogSyncPreviewPayload | null = null): CatalogSyncUiState {
  return {
    loading: false, applying: false, error: null, preview,
    target: preview?.catalog_writable ? "codex_catalog" : "workbench_only",
    selectedAdded: new Set(preview?.added.map((item) => item.slug)),
    selectedUnhidden: new Set(preview?.unhidden.map((item) => item.slug)),
    selectedHide: new Set(preview?.missing_upstream.filter((item) => !item.is_active_default).map((item) => item.slug)),
    addedEdits: new Map(preview?.added.map((item) => [item.slug, {
      context_window: item.context_window, effortPreset: "remote",
      default_reasoning_level: item.default_reasoning_level,
      supported_reasoning_levels: [...item.supported_reasoning_levels],
    }])),
  };
}

export function setCatalogSyncEffort(state: CatalogSyncUiState, slug: string, preset: CatalogSyncEffortPreset): void {
  const edit = state.addedEdits.get(slug);
  const item = state.preview?.added.find((row) => row.slug === slug);
  if (!edit || !item) return;
  edit.effortPreset = preset;
  edit.default_reasoning_level = preset === "remote" ? item.default_reasoning_level : "medium";
  edit.supported_reasoning_levels = [...(preset === "remote" ? item.supported_reasoning_levels : CATALOG_SYNC_EFFORTS[preset].levels)];
}

export function setCatalogSyncTarget(state: CatalogSyncUiState, target: string): void {
  if (target === "workbench_only" || (target === "codex_catalog" && state.preview?.catalog_writable)) state.target = target;
}

export function setCatalogSyncGroup(state: CatalogSyncUiState, group: CatalogSyncGroup, selectAll: boolean): void {
  const selection = catalogSyncSelection(state, group);
  selection.clear();
  if (!selectAll || !state.preview) return;
  const { added, unhidden, missing_upstream } = state.preview;
  (group === "added" ? added : group === "unhidden" ? unhidden : missing_upstream)
    .forEach((item) => selection.add(item.slug));
}

export function createSettingsController(ctx: SettingsContext) {
  let catalogSync = createCatalogSyncState();
  let catalogSyncRequestedProvider: string | null = null;

  function getCatalogSync(): CatalogSyncUiState {
    return catalogSync;
  }

  function cancelCatalogSync(): void {
    if (catalogSync.applying) return;
    catalogSync = createCatalogSyncState();
    catalogSyncRequestedProvider = null;
    ctx.render();
  }

  function cancelStaleCatalogSync(provider: string): boolean {
    if (catalogSyncRequestedProvider && provider !== catalogSyncRequestedProvider && !catalogSync.applying) {
      cancelCatalogSync();
      return true;
    }
    return false;
  }

  async function syncProviderModels(): Promise<void> {
    if (!canUseSettings() || ctx.configWritePending || catalogSync.loading || catalogSync.applying || !ctx.workbenchData) return;
    syncDraftFromDom();
    const provider = catalogSyncProvider(ctx.workbenchData, ctx.workbenchDraft);
    if (!catalogSyncHasGateway(ctx.workbenchData, provider)) return;
    catalogSyncRequestedProvider = provider;
    const pending = catalogSync = createCatalogSyncState();
    pending.loading = true;
    ctx.render();
    try {
      const params: CatalogSyncPreviewInput = { provider };
      const res = await ctx.callTool("sync_provider_models", params);
      if (catalogSync !== pending || !ctx.resourcesActive) return;
      const preview = res?.structuredContent as CatalogSyncPreviewPayload | undefined;
      if (res?.isError || !preview?.ok) throw new Error(preview?.error || ctx.extractToolErrorMessage(res, "未收到网关模型差异"));
      if (!preview.added.length && !preview.unhidden.length && !preview.missing_upstream.length) {
        catalogSyncRequestedProvider = null;
        ctx.showToast(`当前目录与网关可见模型已完全同步（共 ${preview.unchanged_count} 个）`);
      } else {
        catalogSync = createCatalogSyncState(preview);
      }
    } catch (err) {
      if (catalogSync !== pending || !ctx.resourcesActive) return;
      pending.error = ctx.errorText(err);
      ctx.showToast(`同步网关模型失败：${pending.error}`);
    } finally {
      pending.loading = false;
      if (canUseSettings()) ctx.render();
    }
  }

  async function applyCatalogSync(): Promise<void> {
    const state = catalogSync;
    const preview = state.preview;
    if (!canUseSettings() || !preview || !ctx.workbenchData || catalogSyncApplyDisabled(state, ctx.configWritePending)) return;
    if (!beginConfigWrite()) return;
    state.applying = true;
    state.error = null;
    let refreshAfterWrite = false;
    try {
      if (catalogSyncProvider(ctx.workbenchData, ctx.workbenchDraft) !== catalogSyncRequestedProvider) {
        state.preview = null;
        throw new Error("当前 Provider 已更改，请重新预览");
      }
      ctx.render();
      const params: CatalogSyncApplyInput = {
        target: state.target,
        provider: preview.provider,
        add: preview.added.filter((item) => state.selectedAdded.has(item.slug)).map(({ slug, display_name }) => {
          const { context_window, default_reasoning_level, supported_reasoning_levels } = state.addedEdits.get(slug)!;
          return { slug, display_name, context_window, default_reasoning_level, supported_reasoning_levels };
        }),
        unhide: [...state.selectedUnhidden],
        hide: [...state.selectedHide],
      };
      const res = await ctx.callTool("apply_catalog_sync", params);
      if (!ctx.resourcesActive) return;
      const data = res?.structuredContent as CatalogSyncApplyPayload | undefined;
      if (res?.isError || !data?.ok) throw new Error(data?.error || ctx.extractToolErrorMessage(res, "服务端未确认模型同步"));
      if (data.workbench) {
        const keepDraft = isWorkbenchDirty();
        const saved = cloneConfig(data.workbench.workbench_config);
        ctx.workbenchData = data.workbench;
        if (keepDraft && ctx.workbenchDraft) {
          ctx.workbenchDraft.custom_models = saved.custom_models;
          ctx.workbenchDraft.excluded_models = saved.excluded_models;
        } else {
          ctx.workbenchDraft = saved;
        }
        ctx.maxConcurrentRuns = data.workbench.max_concurrent_runs || ctx.maxConcurrentRuns;
        if (typeof data.workbench.retention_hours === "number") ctx.retentionHours = data.workbench.retention_hours;
        applyConfigFlags(data.workbench);
      } else {
        refreshAfterWrite = true;
      }
      catalogSync = createCatalogSyncState();
      catalogSyncRequestedProvider = null;
      ctx.showToast(`已同步：新增 ${data.added_count}、恢复 ${data.unhidden_count}、隐藏 ${data.hidden_count}${data.backup_path ? "（已自动备份）" : ""}`);
    } catch (err) {
      state.error = ctx.errorText(err);
      ctx.showToast(`应用同步失败：${state.error}`);
    } finally {
      state.applying = false;
      endConfigWrite();
      if (refreshAfterWrite) void refreshWorkbenchConfig(true);
    }
  }

  function updateCatalogSyncApplyButton(form: ParentNode): void {
    const button = form.querySelector<HTMLButtonElement>("#apply-catalog-sync-btn");
    if (!button || catalogSync.applying) return;
    button.disabled = catalogSyncApplyDisabled(catalogSync, ctx.configWritePending);
    button.textContent = `应用同步（共 ${catalogSyncCount(catalogSync)} 项）`;
  }

  function cloneConfig(cfg: WorkbenchConfig): WorkbenchConfig {
    return JSON.parse(JSON.stringify(cfg)) as WorkbenchConfig;
  }

  function comparableWorkbenchConfig(config: WorkbenchConfig): string {
    const { defaults, mapping } = config;
    const text = (value?: string | null) => value?.trim() || null;
    const set = (items: string[] = []) => [...new Set(items.map((item) => item.trim()).filter(Boolean))].sort();
    // Immediate toggles are saved separately, not part of the editable draft.
    return JSON.stringify({
      defaults: [text(defaults.model), text(defaults.provider), text(defaults.effort), defaults.config_mode],
      mapping: [
        mapping.catalog_mode, text(mapping.catalog_path_override), mapping.include_models_cache === true,
        mapping.effort_policy, mapping.context_window_policy, set(mapping.extra_whitelist_keys),
        set(mapping.forwarded_mcp_servers), set(mapping.native_passthrough_subagents ?? ["browser", "image-generator"]),
        Boolean(mapping.allow_nested_subagents), mapping.max_concurrent_runs,
        mapping.retention_hours ?? config.retention_hours ?? 24, mapping.worker_timeout_sec ?? 0,
        mapping.idle_timeout_sec ?? 0, mapping.auto_check_updates !== false, mapping.subagent_storage_mode ?? "private",
      ],
      excluded: set(config.excluded_models),
      disabled: set(config.disabled_presets),
      presets: Object.keys(config.presets).sort().map((name) => {
        const p = config.presets[name];
        return [name, text(p.model), text(p.provider), text(p.effort), p.mode, p.label, text(p.when_to_use)];
      }),
      custom: [...config.custom_models].sort((a, b) => a.slug.localeCompare(b.slug)).map((model) => [
        model.slug, model.display_name, text(model.provider), text(model.default_reasoning_level),
        model.supported_reasoning_levels, model.context_window ?? null,
      ]),
    });
  }

  function isWorkbenchDirty(): boolean {
    return Boolean(ctx.workbenchDraft && ctx.workbenchData &&
      comparableWorkbenchConfig(ctx.workbenchDraft) !== comparableWorkbenchConfig(ctx.workbenchData.workbench_config));
  }

  function updateDirtySaveBar(): void {
    const bar = document.querySelector<HTMLElement>(".dirty-save-bar");
    if (bar) bar.hidden = ctx.activeTab !== "models" || !isWorkbenchDirty();
  }


  function currentConfigFlags(): Required<ConfigFlags> {
    return { enabled: ctx.codexEnabled, intercept_native_subagents: ctx.interceptNativeSubagents, exclude_orchestrator_models: ctx.excludeOrchestratorModels };
  }

  function applyConfigFlags(flags: ConfigFlags): void {
    ctx.codexEnabled = flags.enabled ?? ctx.codexEnabled;
    ctx.interceptNativeSubagents = flags.intercept_native_subagents ?? ctx.interceptNativeSubagents;
    ctx.excludeOrchestratorModels = flags.exclude_orchestrator_models ?? ctx.excludeOrchestratorModels;
    if (ctx.workbenchDraft) Object.assign(ctx.workbenchDraft, currentConfigFlags());
  }

  function beginConfigWrite(): boolean {
    if (!ctx.resourcesActive || ctx.configWritePending) return false;
    ctx.configMutationSeq++;
    ctx.batchProbeAbort?.abort();
    if (ctx.batchProbeProgress) ctx.batchProbeProgress.stopping = true;
    ctx.configWritePending = true;
    if (ctx.activeTab === "models") syncDraftFromDom();
    return true;
  }

  function endConfigWrite(): void {
    ctx.configWritePending = false;
    // 写入过程中启动的读取也可能观察到旧数据。
    ctx.configMutationSeq++;
    ctx.render();
  }

  async function toggleConfigFlag(
    key: keyof ConfigFlags,
    nextVal: boolean,
    tool: "toggle_codex_enabled" | "toggle_exclude_orchestrator" | "toggle_intercept_native_subagents",
    successMessages: [string, string],
  ): Promise<void> {
    if (!beginConfigWrite()) return;
    const previous = currentConfigFlags()[key];
    applyConfigFlags({ [key]: nextVal });
    ctx.render();
    try {
      const res = await ctx.callTool(tool, { enabled: nextVal });
      const data = res?.structuredContent as (ConfigFlags & { saved?: WorkbenchConfig }) | undefined;
      if (res?.isError || !data) throw new Error(ctx.extractToolErrorMessage(res, "开关服务未返回配置"));
      applyConfigFlags({ [key]: data[key] ?? data.saved?.[key] ?? data.enabled ?? nextVal });
      ctx.showToast(successMessages[currentConfigFlags()[key] ? 0 : 1]);
    } catch (err) {
      applyConfigFlags({ [key]: previous });
      ctx.showToast(`切换失败: ${String(err)}`);
    } finally {
      if (ctx.activeTab === "models") syncDraftFromDom();
      endConfigWrite();
    }
  }

  function refreshWorkbenchConfig(keepDraft = false): Promise<void> {
    return ctx.configRefresh.run(loadWorkbenchConfig, keepDraft ? "queue" : "join");
  }

  async function loadWorkbenchConfig(): Promise<void> {
    if (!ctx.resourcesActive) return;
    const configReadSeq = ctx.configMutationSeq;
    const installReadRevision = ctx.cliInstallRevision;
    const oauthReadRevision = ctx.privateOAuthRevision;
    const previousOnboarding = ctx.workbenchData?.doctor?.onboarding;
    ctx.modelsLoading = true;
    ctx.modelsLoadError = null;
    if (!ctx.workbenchData && ctx.activeTab === "models" && ctx.viewMode === "panel") {
      ctx.render();
    }
    try {
      const res = await ctx.callTool("get_workbench_config", { include_hidden: false });
      const data = res?.structuredContent as WorkbenchPayload | undefined;
      if ((res as { isError?: boolean } | undefined)?.isError || !data || !data.workbench_config) {
        ctx.modelsLoadError = ctx.extractToolErrorMessage(res, "配置服务返回空数据");
      } else {
        if (!ctx.resourcesActive) return;
        ctx.checkVersionMismatch(data);
        const freshConfig = configReadSeq === ctx.configMutationSeq && !ctx.configWritePending;
        if (freshConfig || !ctx.workbenchData) {
          if (ctx.activeTab === "models") syncDraftFromDom();
          const keepDraft = isWorkbenchDirty();
          if (installReadRevision !== ctx.cliInstallRevision && ctx.workbenchData?.doctor) data.doctor = ctx.workbenchData.doctor;
          if (installReadRevision === ctx.cliInstallRevision && !ctx.cliStarting && data.cli_install) ctx.cliInstall = data.cli_install;
          data.models = data.models.map((model) => {
            const cached = ctx.workbenchData?.models.find((current) => current.slug === model.slug)?.probe;
            return cached && cached.fingerprint === model.probe?.fingerprint && (cached.checked_at ?? 0) > (model.probe.checked_at ?? 0)
              ? { ...model, probe: cached } : model;
          });
          if (oauthReadRevision !== ctx.privateOAuthRevision && ctx.workbenchData) data.private_oauth = ctx.workbenchData.private_oauth;
          ctx.workbenchData = data;
          if (!keepDraft) ctx.workbenchDraft = cloneConfig(data.workbench_config);
        }
        if (freshConfig) {
          ctx.maxConcurrentRuns = data.max_concurrent_runs || ctx.maxConcurrentRuns;
          if (typeof data.retention_hours === "number") ctx.retentionHours = data.retention_hours;
        }
        applyConfigFlags(freshConfig ? data : {});
      }
    } catch (err) {
      ctx.modelsLoadError = err instanceof Error ? err.message : String(err);
    } finally {
      ctx.modelsLoading = false;
      scheduleCliInstallPolling();
      if (ctx.viewMode === "panel" && (ctx.activeTab === "models" || (ctx.activeTab === "subagents" &&
          JSON.stringify(previousOnboarding) !== JSON.stringify(ctx.workbenchData?.doctor?.onboarding)))) ctx.render();
    }
  }

  function canUseSettings(): boolean {
    return ctx.resourcesActive && !document.hidden && navigator.onLine !== false && ctx.viewMode === "panel" && ctx.activeTab === "models";
  }

  function stopCliInstallPolling(): void {
    if (ctx.cliInstallPollTimer !== null) window.clearTimeout(ctx.cliInstallPollTimer);
    ctx.cliInstallPollTimer = null;
  }

  function suspendSettingsWork(): void {
    ctx.settingsSession++;
    ctx.cliConfirmOpen = false;
    stopCliInstallPolling();
    if (ctx.batchProbeProgress) ctx.batchProbeProgress.stopping = true;
    ctx.batchProbeAbort?.abort();
  }

  function scheduleCliInstallPolling(): void {
    stopCliInstallPolling();
    if (!canUseSettings() || ctx.cliStarting || ctx.cliStatusRequestPending || ctx.cliInstall?.status !== "running") return;
    ctx.cliInstallPollTimer = window.setTimeout(() => {
      ctx.cliInstallPollTimer = null;
      void pollCliInstall();
    }, 1100);
  }

  function acceptCliInstall(status: CliInstallStatus): void {
    ctx.cliInstallRevision++;
    ctx.cliInstall = status;
    if (ctx.workbenchData) {
      ctx.workbenchData.cli_install = status;
      if (status.doctor) ctx.workbenchData.doctor = status.doctor;
    }
  }

  async function pollCliInstall(): Promise<void> {
    if (!canUseSettings() || ctx.cliStatusRequestPending || ctx.cliStarting) return;
    const session = ctx.settingsSession;
    ctx.cliStatusRequestPending = true;
    let retry = true;
    try {
      const res = await ctx.callTool("get_cli_install_status", {});
      if (!canUseSettings() || session !== ctx.settingsSession) return;
      const status = res?.structuredContent as CliInstallStatus | undefined;
      if (res?.isError || !status?.status) throw new Error(ctx.extractToolErrorMessage(res, "未收到 CLI 安装状态"));
      acceptCliInstall(status);
      if (status.status === "completed") void refreshWorkbenchConfig(true);
    } catch (err) {
      if (session === ctx.settingsSession) {
        retry = false;
        suspendSettingsWork();
        ctx.showToast(`无法刷新 CLI 安装状态：${ctx.errorText(err)}。请手动刷新。`);
      }
    } finally {
      ctx.cliStatusRequestPending = false;
      if (retry) scheduleCliInstallPolling();
      if (canUseSettings()) ctx.render();
    }
  }

  async function installCli(): Promise<void> {
    const onboarding = ctx.workbenchData?.doctor?.onboarding;
    if (!canUseSettings() || ctx.cliStarting || ctx.doctorBusy || ctx.cliInstall?.status === "running" || !onboarding?.npm_available ||
        (onboarding.status !== "missing_cli" && onboarding.status !== "outdated_cli")) return;
    if (!ctx.cliConfirmOpen) return;
    ctx.cliConfirmOpen = false;
    ctx.cliStarting = true;
    ctx.cliInstallRevision++;
    stopCliInstallPolling();
    ctx.render();
    try {
      const res = await ctx.callTool("start_cli_install", { confirm: true });
      if (!ctx.resourcesActive) return;
      const status = res?.structuredContent as CliInstallStatus | undefined;
      if (res?.isError || !status?.status) throw new Error(ctx.extractToolErrorMessage(res, "未收到 CLI 安装状态"));
      acceptCliInstall(status);
      if (status.status === "completed") void refreshWorkbenchConfig(true);
    } catch (err) {
      ctx.showToast(`启动 CLI 安装失败：${ctx.errorText(err)}`);
    } finally {
      ctx.cliStarting = false;
      scheduleCliInstallPolling();
      if (canUseSettings() || (ctx.resourcesActive && ctx.activeTab === "subagents")) ctx.render();
    }
  }

  async function runDoctorCheck(): Promise<void> {
    if (!canUseSettings() || ctx.doctorBusy || ctx.cliStarting || ctx.cliInstall?.status === "running") return;
    ctx.doctorBusy = true;
    ctx.render();
    try {
      const res = await ctx.callTool("run_doctor", {});
      if (!ctx.resourcesActive) return;
      const doctor = res?.structuredContent as DoctorReport | undefined;
      if (res?.isError || !doctor?.checks) throw new Error(ctx.extractToolErrorMessage(res, "未收到环境体检结果"));
      if (ctx.workbenchData) ctx.workbenchData.doctor = doctor;
      ctx.showToast(doctor.onboarding?.title ?? "已完成环境体检");
      await refreshWorkbenchConfig(true);
    } catch (err) {
      ctx.showToast(`环境体检失败：${ctx.errorText(err)}`);
    } finally {
      ctx.doctorBusy = false;
      if (ctx.resourcesActive && (ctx.activeTab === "models" || ctx.activeTab === "subagents")) ctx.render();
    }
  }

  async function probeModel(model: CatalogModel): Promise<void> {
    const configReadSeq = ctx.configMutationSeq;
    ctx.probingModel = model.slug;
    ctx.render();
    try {
      const res = await ctx.callTool("probe_model_connectivity", {
        model: model.slug, timeout: 25,
      });
      const result = res?.structuredContent as ModelProbeState | undefined;
      if (res?.isError || (result?.status !== "verified" && result?.status !== "failed")) {
        throw new Error(ctx.extractToolErrorMessage(res, "未收到有效探测结果"));
      }
      if (!ctx.resourcesActive || configReadSeq !== ctx.configMutationSeq) return;
      const row = ctx.workbenchData?.models.find((item) => item.slug === model.slug);
      if (row && (!row.probe || row.probe.fingerprint === result.fingerprint)) row.probe = result;
      else if (row) void refreshWorkbenchConfig(true);
    } catch (err) {
      // An interrupted request must not cause the rest of the queued probes to fire.
      ctx.batchProbeAbort?.abort();
      ctx.showToast(`${model.slug} 测试失败：${ctx.errorText(err)}`);
    } finally {
      ctx.probingModel = null;
      if (canUseSettings()) ctx.render();
    }
  }

  async function toggleBatchProbe(): Promise<void> {
    if (ctx.batchProbeAbort) {
      ctx.batchProbeAbort.abort();
      if (ctx.batchProbeProgress) ctx.batchProbeProgress.stopping = true;
      ctx.render();
      return;
    }
    if (!canUseSettings() || ctx.probingModel || ctx.configWritePending || !ctx.workbenchData || !ctx.workbenchDraft) return;
    const queue = visibleCatalogModels(ctx.workbenchData.models, ctx.modelSearchQuery).filter((model) =>
      !ctx.workbenchDraft!.excluded_models.includes(model.slug) && !(ctx.excludeOrchestratorModels && model.orchestrator_excluded));
    if (!queue.length) return;
    const batch = new AbortController();
    ctx.batchProbeAbort = batch;
    ctx.batchProbeProgress = { done: 0, total: queue.length, stopping: false };
    try {
      for (const model of queue) {
        if (batch.signal.aborted || !canUseSettings()) break;
        if (ctx.workbenchDraft?.excluded_models.includes(model.slug)) continue;
        await probeModel(model);
        ctx.batchProbeProgress.done++;
        if (canUseSettings()) ctx.render();
      }
    } finally {
      ctx.batchProbeAbort = null;
      ctx.batchProbeProgress = null;
      if (canUseSettings()) ctx.render();
    }
  }

  function syncDraftFromDom(): void {
    if (!ctx.workbenchDraft) return;
    const val = (id: string) =>
      (document.getElementById(id) as HTMLInputElement | HTMLSelectElement | null)?.value ?? "";
    const checked = (id: string) =>
      Boolean((document.getElementById(id) as HTMLInputElement | null)?.checked);

    if (document.getElementById("cfg-auto-check-updates")) {
      ctx.workbenchDraft.mapping.auto_check_updates = checked("cfg-auto-check-updates");
    }

    if (document.getElementById("cfg-def-model")) {
      ctx.workbenchDraft.defaults.provider = val("cfg-def-provider").trim() || null;
      ctx.workbenchDraft.defaults.model = val("cfg-def-model").trim() || null;
      ctx.workbenchDraft.defaults.effort = val("cfg-def-effort").trim() || null;
      const cm = val("cfg-def-config-mode");
      if (cm === "isolated" || cm === "profile" || cm === "inherit") {
        ctx.workbenchDraft.defaults.config_mode = cm;
      }

      const storageMode = val("cfg-map-storage-mode");
      ctx.workbenchDraft.mapping.subagent_storage_mode = storageMode === "shared" ? "shared" : "private";

      const catMode = val("cfg-map-catalog-mode");
      if (catMode === "auto" || catMode === "custom" || catMode === "off") {
        ctx.workbenchDraft.mapping.catalog_mode = catMode;
      }
      ctx.workbenchDraft.mapping.catalog_path_override = val("cfg-map-catalog-path").trim() || null;
      if (document.getElementById("cfg-map-include-cache")) {
        ctx.workbenchDraft.mapping.include_models_cache = checked("cfg-map-include-cache");
      }
      const ep = val("cfg-map-effort-policy");
      if (ep === "clamp_with_warning" || ep === "passthrough") {
        ctx.workbenchDraft.mapping.effort_policy = ep;
      }
      const cwp = val("cfg-map-cw-policy");
      if (cwp === "same_model_only" || cwp === "always_forward" || cwp === "never_forward") {
        ctx.workbenchDraft.mapping.context_window_policy = cwp;
      }
      ctx.workbenchDraft.mapping.extra_whitelist_keys = val("cfg-map-extra-keys")
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      ctx.workbenchDraft.mapping.native_passthrough_subagents = val("cfg-map-passthrough-subagents")
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);

      const forwarded = new Set(ctx.workbenchDraft.mapping.forwarded_mcp_servers);
      document.querySelectorAll<HTMLInputElement>("[data-forward-mcp]").forEach((cb) => {
        const id = cb.dataset.forwardMcp;
        if (!id) return;
        if (cb.checked) forwarded.add(id);
        else forwarded.delete(id);
      });
      ctx.workbenchDraft.mapping.forwarded_mcp_servers = [...forwarded];

      const mc = parseInt(val("cfg-map-max-conc"), 10);
      if (!Number.isNaN(mc) && mc >= 1 && mc <= 20) {
        ctx.workbenchDraft.mapping.max_concurrent_runs = mc;
      }
      const rh = parseInt(val("cfg-map-retention-hours"), 10);
      if (!Number.isNaN(rh)) {
        ctx.workbenchDraft.mapping.retention_hours = Math.max(1, Math.min(168, rh));
      }
      const timeout = (id: string) => Math.min(86400, Math.max(0, Number.parseInt(val(id), 10) || 0));
      ctx.workbenchDraft.mapping.worker_timeout_sec = timeout("cfg-map-worker-timeout");
      ctx.workbenchDraft.mapping.idle_timeout_sec = timeout("cfg-map-idle-timeout");
      ctx.workbenchDraft.mapping.allow_nested_subagents = checked("cfg-map-allow-nested");
    }

    document.querySelectorAll<HTMLInputElement | HTMLSelectElement>("[data-preset-field]").forEach((el) => {
      const pname = el.getAttribute("data-preset-name");
      const field = el.getAttribute("data-preset-field");
      if (el.disabled || !pname || !field || !ctx.workbenchDraft?.presets[pname]) return;
      const v = el.value.trim();
      if (field === "model") ctx.workbenchDraft.presets[pname].model = v || null;
      else if (field === "provider") ctx.workbenchDraft.presets[pname].provider = v || null;
      else if (field === "effort") ctx.workbenchDraft.presets[pname].effort = v || null;
      else if (field === "mode" && (v === "write" || v === "read-only")) {
        ctx.workbenchDraft.presets[pname].mode = v;
      }
    });
  }

  async function handlePrivateOAuthAction(action: string): Promise<void> {
    if (!canUseSettings() || ctx.privateOAuthBusy || !ctx.workbenchData || !["start_private_oauth_login", "get_private_oauth_status", "cancel_private_oauth_login", "logout_private_oauth"].includes(action)) return;
    ctx.privateOAuthBusy = true;
    ctx.render();
    try {
      const res = await ctx.callTool(action as ServerToolName, {});
      const payload = res?.structuredContent as (PrivateOAuthState & { ok?: boolean; private_oauth?: PrivateOAuthState }) | undefined;
      const state = payload?.private_oauth ?? payload;
      if (!ctx.resourcesActive || !ctx.workbenchData) return;
      if (state?.state && ["idle", "running", "ready", "error", "cancelled"].includes(state.state)) {
        ctx.privateOAuthRevision++;
        ctx.workbenchData = { ...ctx.workbenchData, private_oauth: state };
      } else {
        throw new Error("服务未返回私有登录状态");
      }
      if (res?.isError || payload?.ok === false) ctx.showToast("私有登录操作未完成，请查看登录状态。");
      if (state.state === "ready" || action === "logout_private_oauth") void refreshWorkbenchConfig(true);
    } catch {
      ctx.showToast("私有登录操作失败，请重试。");
    } finally {
      ctx.privateOAuthBusy = false;
      if (canUseSettings()) ctx.render();
    }
  }

  async function saveWorkbenchConfig(): Promise<void> {
    if (!ctx.workbenchDraft || !beginConfigWrite()) return;
    ctx.savingConfig = true;
    ctx.configStatusMsg = null;
    ctx.configErrorMsg = null;
    ctx.render();
    try {
      const res = await ctx.callTool("save_workbench_config", {
        defaults: ctx.workbenchDraft.defaults,
        mapping: ctx.workbenchDraft.mapping,
        custom_models: ctx.workbenchDraft.custom_models,
        excluded_models: ctx.workbenchDraft.excluded_models,
        presets: ctx.workbenchDraft.presets,
        disabled_presets: ctx.workbenchDraft.disabled_presets ?? [],
      });
      const data = res?.structuredContent as (WorkbenchPayload & { saved?: WorkbenchConfig }) | undefined;
      if (res?.isError || !data?.saved) throw new Error(ctx.extractToolErrorMessage(res, "服务端未确认配置已保存"));
      ctx.workbenchData = { ...ctx.workbenchData, ...data, workbench_config: data.workbench_config ?? data.saved };
      ctx.workbenchDraft = cloneConfig(data.saved);
      ctx.maxConcurrentRuns = data.max_concurrent_runs || ctx.maxConcurrentRuns;
      if (typeof data.retention_hours === "number") ctx.retentionHours = data.retention_hours;
      applyConfigFlags({ ...data.saved, ...data });
      ctx.configStatusMsg = "配置已保存并立即生效";
      ctx.showToast(ctx.configStatusMsg);
    } catch (err) {
      ctx.configErrorMsg = ctx.errorText(err);
      ctx.showToast(`保存配置失败: ${ctx.configErrorMsg}`);
    } finally {
      ctx.savingConfig = false;
      endConfigWrite();
    }
  }

  async function previewWorkbenchCommand(): Promise<void> {
    if (ctx.previewLoading || !ctx.workbenchDraft) return;
    syncDraftFromDom();
    const { model, provider, effort, config_mode } = ctx.workbenchDraft.defaults;
    const seq = ++ctx.previewRequestSeq;
    ctx.previewLoading = true;
    ctx.previewPayload = null;
    ctx.previewError = null;
    const button = document.querySelector<HTMLButtonElement>("#preview-cmd-btn");
    if (button) {
      button.disabled = true;
      button.textContent = "生成中...";
      button.setAttribute("aria-busy", "true");
    }
    try {
      const res = await ctx.callTool("preview_resolved_command", {
        model: model || undefined, provider: provider || undefined, effort: effort || undefined, config_mode,
      });
      const preview = res?.structuredContent as CommandPreviewPayload | undefined;
      if (res?.isError || typeof preview?.command_line !== "string") {
        throw new Error(ctx.extractToolErrorMessage(res, "服务端未返回命令预览"));
      }
      if (seq === ctx.previewRequestSeq) ctx.previewPayload = preview;
    } catch (err) {
      if (seq === ctx.previewRequestSeq) ctx.previewError = `生成命令预览失败: ${ctx.errorText(err)}`;
    } finally {
      if (seq === ctx.previewRequestSeq) {
        ctx.previewLoading = false;
        if (ctx.activeTab === "models") ctx.render();
      }
    }
  }
  return { getCatalogSync, syncProviderModels, applyCatalogSync, cancelCatalogSync, cancelStaleCatalogSync, updateCatalogSyncApplyButton, acceptCliInstall, applyConfigFlags, beginConfigWrite, canUseSettings, cloneConfig, comparableWorkbenchConfig, currentConfigFlags, endConfigWrite, handlePrivateOAuthAction, installCli, isWorkbenchDirty, loadWorkbenchConfig, pollCliInstall, previewWorkbenchCommand, probeModel, refreshWorkbenchConfig, runDoctorCheck, saveWorkbenchConfig, scheduleCliInstallPolling, stopCliInstallPolling, suspendSettingsWork, syncDraftFromDom, toggleBatchProbe, toggleConfigFlag, updateDirtySaveBar };
}
