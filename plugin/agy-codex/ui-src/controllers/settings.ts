// Workbench configuration, model settings, CLI installation, and private OAuth actions.
import {
  activeCatalogModels,
  buildUnifiedManagerModels,
  CATALOG_SYNC_EFFORTS,
  catalogSyncHasGateway,
  catalogSyncProvider,
  isBuiltinPreset,
  managerCanToggle,
  managerCatalogTarget,
  managerCatalogWritable,
  managerPrefix,
} from "../views/models";
import type {
  CatalogModel,
  CatalogSyncAddInput,
  CatalogSyncApplyInput,
  CatalogSyncApplyPayload,
  CatalogSyncEffortPreset,
  CatalogSyncPreviewInput,
  CatalogSyncPreviewPayload,
  CatalogSyncUpdateInput,
  CliInstallStatus,
  CommandPreviewPayload,
  DoctorReport,
  ModelManagerFilter,
  ModelManagerParams,
  ModelManagerUiState,
  ModelProbeState,
  PrivateOAuthState,
  ServerToolName,
  UnifiedModelRow,
  WorkbenchConfig,
  WorkbenchPayload,
} from "../types";

export interface SettingsContext { [key: string]: any; }

type ConfigFlags = Pick<WorkbenchConfig, "enabled" | "intercept_native_subagents" | "exclude_orchestrator_models">;

export function validManagerContextWindow(raw: string | number): number | null {
  const text = typeof raw === "number" ? String(raw) : raw.trim();
  if (!/^\d+$/.test(text)) return null;
  const parsed = Number.parseInt(text, 10);
  return Number.isSafeInteger(parsed) && parsed >= 1024 && parsed <= 10000000 ? parsed : null;
}

export function createModelManagerState(): ModelManagerUiState {
  return {
    open: false,
    provider: "",
    loading: false,
    error: null,
    preview: null,
    target: null,
    filter: "all",
    query: "",
    pendingSlugs: new Set(),
    pendingEnabled: new Map(),
    editing: new Map(),
    manual: { slug: "", contextWindow: "200000", effort: "standard" },
  };
}

function buildAddInputFromRow(row: UnifiedModelRow, overrides?: { contextWindow?: number; effortPreset?: CatalogSyncEffortPreset }): CatalogSyncAddInput {
  const preset = overrides?.effortPreset;
  const supported = preset
    ? [...CATALOG_SYNC_EFFORTS[preset].levels]
    : row.supported_reasoning_levels.length
      ? [...row.supported_reasoning_levels]
      : [...CATALOG_SYNC_EFFORTS.standard.levels];
  const defLevel = preset ? "medium" : (row.default_reasoning_level || (supported.includes("medium") ? "medium" : supported[0]));
  return {
    slug: row.slug,
    display_name: row.display_name || row.slug,
    context_window: overrides?.contextWindow ?? row.context_window ?? 200000,
    default_reasoning_level: defLevel,
    supported_reasoning_levels: supported,
  };
}

export function createSettingsController(ctx: SettingsContext) {
  const modelManager = createModelManagerState();
  let managerWriteQueue: Promise<void> = Promise.resolve();
  let managerSyncSeq = 0;
  let managerOpSeq = 0;
  const slugOpTokens = new Map<string, number>();

  function getModelManager(): ModelManagerUiState {
    return modelManager;
  }

  function applyWorkbenchSnapshot(workbench: WorkbenchPayload): void {
    const keepDraft = isWorkbenchDirty();
    const saved = cloneConfig(workbench.workbench_config);
    ctx.workbenchData = workbench;
    if (keepDraft && ctx.workbenchDraft) {
      ctx.workbenchDraft.custom_models = saved.custom_models;
      ctx.workbenchDraft.excluded_models = saved.excluded_models;
    } else {
      ctx.workbenchDraft = saved;
    }
    ctx.maxConcurrentRuns = workbench.max_concurrent_runs || ctx.maxConcurrentRuns;
    if (typeof workbench.retention_hours === "number") ctx.retentionHours = workbench.retention_hours;
    applyConfigFlags(workbench);
  }

  function currentManagerRows(): UnifiedModelRow[] {
    if (!ctx.workbenchData || !ctx.workbenchDraft) return [];
    return buildUnifiedManagerModels(ctx.workbenchData, ctx.workbenchDraft, modelManager, ctx.excludeOrchestratorModels);
  }

  function openModelManager(initialFilter?: ModelManagerFilter): void {
    if (!ctx.workbenchData) return;
    if (ctx.activeTab === "models") syncDraftFromDom();
    modelManager.open = true;
    if (initialFilter) modelManager.filter = initialFilter;
    const provider = catalogSyncProvider(ctx.workbenchData, ctx.workbenchDraft);
    if (modelManager.provider !== provider) {
      modelManager.provider = provider;
      modelManager.preview = null;
      modelManager.error = null;
    }
    ctx.render();
    if (catalogSyncHasGateway(ctx.workbenchData, provider) && !modelManager.preview && !modelManager.loading) {
      void syncProviderModels();
    }
  }

  function closeModelManager(): void {
    if (!modelManager.open) return;
    modelManager.open = false;
    ctx.render();
  }

  function toggleModelManager(): void {
    if (modelManager.open) closeModelManager();
    else openModelManager();
  }

  function syncModelManagerProvider(provider: string): void {
    if (!ctx.workbenchData) return;
    if (modelManager.provider === provider) return;
    modelManager.provider = provider;
    modelManager.preview = null;
    modelManager.error = null;
    modelManager.loading = false;
    managerSyncSeq++;
    if (modelManager.open) {
      if (catalogSyncHasGateway(ctx.workbenchData, provider)) {
        void syncProviderModels();
      } else {
        ctx.render();
      }
    }
  }

  function setModelManagerTarget(target: string): void {
    if (!ctx.workbenchData || modelManager.pendingSlugs.size > 0) return;
    if (target === "workbench_only") {
      modelManager.target = "workbench_only";
      ctx.render();
    } else if (target === "codex_catalog" && managerCatalogWritable(ctx.workbenchData, modelManager)) {
      modelManager.target = "codex_catalog";
      ctx.render();
    }
  }

  function setModelManagerFilter(filter: ModelManagerFilter): void {
    modelManager.filter = filter;
    ctx.render();
  }

  function setModelManagerQuery(query: string): void {
    modelManager.query = query;
  }

  function toggleManagerRowEdit(slug: string): void {
    if (modelManager.editing.has(slug)) {
      modelManager.editing.delete(slug);
    } else {
      const row = currentManagerRows().find((item) => item.slug === slug);
      if (!row || row.locked) return;
      modelManager.editing.set(slug, {
        contextWindow: String(row.context_window ?? 200000),
        effort: "keep",
      });
    }
    ctx.render();
  }

  function setManagerRowDraft(slug: string, patch: Partial<ModelManagerParams>): void {
    const existing = modelManager.editing.get(slug);
    if (existing) Object.assign(existing, patch);
  }

  function setManagerManualDraft(patch: Partial<ModelManagerUiState["manual"]>): void {
    Object.assign(modelManager.manual, patch);
  }

  async function syncProviderModels(): Promise<void> {
    if (!canUseSettings() || !ctx.workbenchData) return;
    syncDraftFromDom();
    const provider = catalogSyncProvider(ctx.workbenchData, ctx.workbenchDraft);
    if (!catalogSyncHasGateway(ctx.workbenchData, provider)) return;
    const seq = ++managerSyncSeq;
    modelManager.provider = provider;
    modelManager.loading = true;
    modelManager.error = null;
    ctx.render();
    try {
      const params: CatalogSyncPreviewInput = { provider };
      const res = await ctx.callTool("sync_provider_models", params);
      if (seq !== managerSyncSeq || !ctx.resourcesActive) return;
      const preview = res?.structuredContent as CatalogSyncPreviewPayload | undefined;
      if (res?.isError || !preview?.ok) {
        throw new Error(preview?.error || ctx.extractToolErrorMessage(res, "未收到网关模型列表"));
      }
      modelManager.preview = preview;
      modelManager.error = null;
    } catch (err) {
      if (seq !== managerSyncSeq || !ctx.resourcesActive) return;
      modelManager.error = ctx.errorText(err);
      ctx.showToast(`拉取网关模型失败：${modelManager.error}`);
    } finally {
      if (seq === managerSyncSeq) {
        modelManager.loading = false;
        if (canUseSettings()) ctx.render();
      }
    }
  }

  function enqueueManagerWrite(
    slugs: string[],
    optimisticEnabled: Map<string, boolean>,
    action: () => Promise<{ payload: CatalogSyncApplyPayload; toast: string }>,
    onSuccess?: () => void,
  ): Promise<void> {
    const token = ++managerOpSeq;
    for (const slug of slugs) {
      modelManager.pendingSlugs.add(slug);
      slugOpTokens.set(slug, token);
      if (optimisticEnabled.has(slug)) {
        modelManager.pendingEnabled.set(slug, optimisticEnabled.get(slug)!);
      }
    }
    if (canUseSettings()) ctx.render();

    const job = managerWriteQueue.then(async () => {
      if (!ctx.resourcesActive) return;
      ctx.configMutationSeq++;
      let refreshAfter = false;
      try {
        const { payload, toast } = await action();
        if (!ctx.resourcesActive) return;
        if (payload.workbench) {
          applyWorkbenchSnapshot(payload.workbench);
        } else {
          refreshAfter = true;
        }
        onSuccess?.();
        ctx.showToast(toast);
      } catch (err) {
        if (ctx.resourcesActive) ctx.showToast(`操作失败：${ctx.errorText(err)}`);
      } finally {
        ctx.configMutationSeq++;
        for (const slug of slugs) {
          if (slugOpTokens.get(slug) === token) {
            slugOpTokens.delete(slug);
            modelManager.pendingSlugs.delete(slug);
            modelManager.pendingEnabled.delete(slug);
          }
        }
        if (canUseSettings()) ctx.render();
        if (refreshAfter) void refreshWorkbenchConfig(true);
      }
    });
    managerWriteQueue = job.catch(() => {});
    return job;
  }

  function runApplySync(params: CatalogSyncApplyInput): Promise<CatalogSyncApplyPayload> {
    return ctx.callTool("apply_catalog_sync", params).then((res: any) => {
      const data = res?.structuredContent as CatalogSyncApplyPayload | undefined;
      if (res?.isError || !data?.ok) {
        throw new Error(data?.error || ctx.extractToolErrorMessage(res, "服务端未确认模型更改"));
      }
      return data;
    });
  }

  function toggleModelEnabled(slug: string, enabled: boolean): Promise<void> {
    if (!ctx.workbenchData || !ctx.workbenchDraft) return Promise.resolve();
    const row = currentManagerRows().find((item) => item.slug === slug);
    if (!row || row.locked || modelManager.pendingSlugs.has(slug)) return Promise.resolve();
    if (!enabled && row.isDefault) {
      ctx.showToast("请先将其他模型设为默认后再隐藏");
      return Promise.resolve();
    }
    if (row.enabled === enabled) return Promise.resolve();

    const target = managerCatalogTarget(ctx.workbenchData, modelManager);
    const provider = catalogSyncProvider(ctx.workbenchData, ctx.workbenchDraft);
    const params: CatalogSyncApplyInput = { target, provider, add: [], unhide: [], hide: [] };
    let toast = "";
    if (enabled) {
      if (row.inCatalog || row.origin === "excluded" || row.origin === "hidden") {
        params.unhide = [slug];
      } else {
        params.add = [buildAddInputFromRow(row)];
      }
      toast = `已启用 ${slug}`;
    } else if (row.source === "custom") {
      if (target === "codex_catalog" || row.inCatalog) {
        params.hide = [slug];
        params.remove_custom = [slug];
        toast = `已移除 ${slug}`;
      } else {
        params.hide = [slug];
        toast = `已隐藏 ${slug}`;
      }
    } else {
      params.hide = [slug];
      toast = `已隐藏 ${slug}`;
    }

    return enqueueManagerWrite([slug], new Map([[slug, enabled]]), async () => {
      const payload = await runApplySync(params);
      return { payload, toast };
    });
  }

  function toggleManagerGroup(prefix: string, enabled: boolean): Promise<void> {
    if (!ctx.workbenchData || !ctx.workbenchDraft) return Promise.resolve();
    const groupRows = currentManagerRows().filter((row) => managerPrefix(row.slug) === prefix);
    const candidates = groupRows.filter((row) => managerCanToggle(row, modelManager, enabled));
    if (!candidates.length) return Promise.resolve();

    const target = managerCatalogTarget(ctx.workbenchData, modelManager);
    const provider = catalogSyncProvider(ctx.workbenchData, ctx.workbenchDraft);
    const add: CatalogSyncAddInput[] = [];
    const unhide: string[] = [];
    const hide: string[] = [];
    const removeCustom: string[] = [];
    const optimistic = new Map<string, boolean>();

    for (const row of candidates) {
      optimistic.set(row.slug, enabled);
      if (enabled) {
        if (row.inCatalog || row.origin === "excluded" || row.origin === "hidden") unhide.push(row.slug);
        else add.push(buildAddInputFromRow(row));
      } else if (row.source === "custom") {
        hide.push(row.slug);
        if (target === "codex_catalog" || row.inCatalog) removeCustom.push(row.slug);
      } else {
        hide.push(row.slug);
      }
    }

    const keptDefault = !enabled && groupRows.some((row) => row.enabled && row.isDefault);
    const params: CatalogSyncApplyInput = { target, provider, add, unhide, hide };
    if (removeCustom.length) params.remove_custom = removeCustom;
    const toast = enabled
      ? `已启用 ${prefix} 组 ${candidates.length} 个模型`
      : `已隐藏 ${prefix} 组 ${candidates.length} 个模型${keptDefault ? "（已保留默认模型）" : ""}`;

    return enqueueManagerWrite(candidates.map((row) => row.slug), optimistic, async () => {
      const payload = await runApplySync(params);
      return { payload, toast };
    });
  }

  function saveManagerRowParams(slug: string): Promise<void> {
    if (!ctx.workbenchData || !ctx.workbenchDraft) return Promise.resolve();
    const draft = modelManager.editing.get(slug);
    const row = currentManagerRows().find((item) => item.slug === slug);
    if (!draft || !row || row.locked || modelManager.pendingSlugs.has(slug)) return Promise.resolve();

    const cw = validManagerContextWindow(draft.contextWindow);
    if (cw === null) {
      ctx.showToast("上下文窗口必须是 1024 到 10000000 之间的整数");
      return Promise.resolve();
    }
    const effortPreset: CatalogSyncEffortPreset | undefined =
      draft.effort === "standard" || draft.effort === "extended" || draft.effort === "full"
        ? draft.effort
        : undefined;
    const target = managerCatalogTarget(ctx.workbenchData, modelManager);
    const provider = catalogSyncProvider(ctx.workbenchData, ctx.workbenchDraft);

    const optimistic = new Map<string, boolean>();
    const params: CatalogSyncApplyInput = { target, provider, add: [], unhide: [], hide: [] };
    if (row.isNewRemote) {
      params.add = [buildAddInputFromRow(row, { contextWindow: cw, effortPreset })];
      optimistic.set(slug, true);
    } else {
      const updateItem: CatalogSyncUpdateInput = { slug, context_window: cw };
      if (effortPreset) {
        updateItem.default_reasoning_level = "medium";
        updateItem.supported_reasoning_levels = [...CATALOG_SYNC_EFFORTS[effortPreset].levels];
      }
      params.update = [updateItem];
    }

    return enqueueManagerWrite(
      [slug],
      optimistic,
      async () => {
        const payload = await runApplySync(params);
        return { payload, toast: row.isNewRemote ? `已启用并保存 ${slug} 参数` : `已保存 ${slug} 参数` };
      },
      () => {
        modelManager.editing.delete(slug);
      },
    );
  }

  function addManualModel(): Promise<void> {
    if (!ctx.workbenchData || !ctx.workbenchDraft) return Promise.resolve();
    const slug = modelManager.manual.slug.trim();
    if (!slug || slug.length > 160 || /[\s\x00-\x1f\x7f]/.test(slug)) {
      ctx.showToast("请输入有效的模型 slug（不含空格）");
      return Promise.resolve();
    }
    const cw = validManagerContextWindow(modelManager.manual.contextWindow);
    if (cw === null) {
      ctx.showToast("上下文窗口必须是 1024 到 10000000 之间的整数");
      return Promise.resolve();
    }
    if (modelManager.pendingSlugs.has(slug)) return Promise.resolve();

    const target = managerCatalogTarget(ctx.workbenchData, modelManager);
    const provider = catalogSyncProvider(ctx.workbenchData, ctx.workbenchDraft);
    const effortPreset = modelManager.manual.effort;
    const params: CatalogSyncApplyInput = {
      target,
      provider,
      add: [{
        slug,
        display_name: slug,
        context_window: cw,
        default_reasoning_level: "medium",
        supported_reasoning_levels: [...CATALOG_SYNC_EFFORTS[effortPreset].levels],
      }],
      unhide: [],
      hide: [],
    };

    return enqueueManagerWrite(
      [slug],
      new Map([[slug, true]]),
      async () => {
        const payload = await runApplySync(params);
        return { payload, toast: `已添加并启用 ${slug}` };
      },
      () => {
        modelManager.manual.slug = "";
      },
    );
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
    const queue = activeCatalogModels(
      ctx.workbenchData.models,
      ctx.workbenchDraft.excluded_models,
      ctx.excludeOrchestratorModels,
      ctx.modelSearchQuery,
    );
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
  return {
    getModelManager,
    openModelManager,
    closeModelManager,
    toggleModelManager,
    syncModelManagerProvider,
    setModelManagerTarget,
    setModelManagerFilter,
    setModelManagerQuery,
    toggleManagerRowEdit,
    setManagerRowDraft,
    setManagerManualDraft,
    syncProviderModels,
    toggleModelEnabled,
    toggleManagerGroup,
    saveManagerRowParams,
    addManualModel,
    acceptCliInstall,
    applyConfigFlags,
    beginConfigWrite,
    canUseSettings,
    cloneConfig,
    comparableWorkbenchConfig,
    currentConfigFlags,
    endConfigWrite,
    handlePrivateOAuthAction,
    installCli,
    isWorkbenchDirty,
    loadWorkbenchConfig,
    pollCliInstall,
    previewWorkbenchCommand,
    probeModel,
    refreshWorkbenchConfig,
    runDoctorCheck,
    saveWorkbenchConfig,
    scheduleCliInstallPolling,
    stopCliInstallPolling,
    suspendSettingsWork,
    syncDraftFromDom,
    toggleBatchProbe,
    toggleConfigFlag,
    updateDirtySaveBar,
  };
}
