import { buildUnifiedManagerModels, CATALOG_SYNC_EFFORTS, catalogSyncHasGateway, catalogSyncProvider, managerCanToggle, managerCatalogTarget, managerCatalogWritable, managerPrefix } from "../views/model_manager";
import type { CatalogSyncAddInput, CatalogSyncApplyInput, CatalogSyncApplyPayload, CatalogSyncEffortPreset, CatalogSyncPreviewInput, CatalogSyncPreviewPayload, CatalogSyncUpdateInput, ModelManagerFilter, ModelManagerParams, ModelManagerUiState, UnifiedModelRow, WorkbenchPayload } from "../types";

export interface ModelManagerControllerDeps {
  ctx: { [key: string]: any };
  canUseSettings: () => boolean;
  syncDraftFromDom: () => void;
  applyWorkbenchSnapshot: (workbench: WorkbenchPayload) => void;
  refreshWorkbenchConfig: (force?: boolean) => Promise<void>;
}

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
export function createModelManagerController(deps: ModelManagerControllerDeps) {
  const { ctx, canUseSettings, syncDraftFromDom, applyWorkbenchSnapshot, refreshWorkbenchConfig } = deps;
  const modelManager = createModelManagerState();
  let managerWriteQueue: Promise<void> = Promise.resolve();
  let managerSyncSeq = 0;
  let managerOpSeq = 0;
  const slugOpTokens = new Map<string, number>();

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

  return {
    getModelManager: () => modelManager,
    openModelManager, closeModelManager, toggleModelManager, syncModelManagerProvider,
    setModelManagerTarget, setModelManagerFilter, setModelManagerQuery, toggleManagerRowEdit,
    setManagerRowDraft, setManagerManualDraft, syncProviderModels, toggleModelEnabled,
    toggleManagerGroup, saveManagerRowParams, addManualModel,
  };
}
