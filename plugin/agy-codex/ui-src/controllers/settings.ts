// Workbench configuration, model settings, CLI installation, and private OAuth actions.
import { PollBackoff } from "../polling";
import { SidecarHttpError } from "../transport";
import { createModelManagerController } from "./model_manager";
import { renderManagerLimitSummary } from "../views/model_manager";
import { activeCatalogModels, catalogSyncProvider, hasDirtyModelLimits, indexedModelLimits, isInvalidModelLimit, modelLimitStats, renderModelLimitOptions } from "../views/models";
import type { CatalogModel, CliInstallStatus, CommandPreviewPayload, DoctorReport, ModelProbeState, PrivateOAuthState, ServerToolName, WorkbenchConfig, WorkbenchPayload } from "../types";

export interface SettingsContext { [key: string]: any; }
export { createModelManagerState, validManagerContextWindow } from "./model_manager";

export type ConfigFlags = Pick<WorkbenchConfig, "enabled" | "intercept_native_subagents" | "exclude_orchestrator_models">;

export interface WorkbenchRevisions {
  install: number;
  doctor: number;
  oauth: number;
  probe: number;
}

export function createSettingsController(ctx: SettingsContext) {
  const renderBg = () => (typeof ctx.renderBackground === "function" ? ctx.renderBackground() : ctx.render());
  const cliBackoff = new PollBackoff(ctx.updateConnectionBanner);
  const maxRetries = 5;

  let doctorRevision = 0;
  let probeRevision = 0;
  const probeRevisions = new WeakMap<ModelProbeState, number>();
  let refreshAfterWrite = false;

  function readWorkbenchRevisions(): WorkbenchRevisions {
    return { install: ctx.cliInstallRevision, doctor: doctorRevision, oauth: ctx.privateOAuthRevision, probe: probeRevision };
  }

  function applyWorkbenchSnapshot(workbench: WorkbenchPayload, revisions: WorkbenchRevisions): void {
    if (ctx.activeTab === "models") syncDraftFromDom();
    const keepDraft = isWorkbenchDirty();
    mergeWorkbenchPayload(workbench, revisions, keepDraft);
  }

  function mergeWorkbenchPayload(data: WorkbenchPayload, revisions: WorkbenchRevisions, keepDraft: boolean): void {
    const previous = ctx.workbenchData as WorkbenchPayload | null;
    const workbench = { ...data };
    // 配置快照与探测、体检、安装和登录分别返回，不能按整包到达顺序覆盖。
    const staleInstall = revisions.install !== ctx.cliInstallRevision || ctx.cliStarting;
    if (staleInstall) {
      workbench.cli_install = ctx.cliInstall ?? previous?.cli_install;
    } else if (data.cli_install) {
      ctx.cliInstall = data.cli_install;
      cliBackoff.reset();
    }
    if ((staleInstall || revisions.doctor !== doctorRevision) && previous?.doctor) workbench.doctor = previous.doctor;
    if (revisions.oauth !== ctx.privateOAuthRevision && previous) {
      workbench.private_oauth = previous.private_oauth;
      workbench.workbench_config = { ...data.workbench_config, private_oauth: previous.private_oauth };
    }
    if (previous) {
      const probes = new Map<string, ModelProbeState>();
      for (const row of [...(previous.hidden_models ?? []), ...previous.models]) {
        if (row.probe) probes.set(row.slug, row.probe);
      }
      const mergeProbe = (model: CatalogModel) => {
        const cached = probes.get(model.slug);
        if (!cached || cached.fingerprint !== model.probe?.fingerprint) return model;
        const before = cached.checked_at ?? 0;
        const after = model.probe.checked_at ?? 0;
        const newerProbe = (probeRevisions.get(cached) ?? 0) > revisions.probe;
        return before > after || (before === after && newerProbe) ? { ...model, probe: cached } : model;
      };
      workbench.models = data.models.map(mergeProbe);
      if (data.hidden_models) workbench.hidden_models = data.hidden_models.map(mergeProbe);
    }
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
    applyConfigFlags({ ...saved, ...workbench });
    modelManagerController.syncModelManagerProvider(catalogSyncProvider(workbench, ctx.workbenchDraft));
  }

  const modelManagerController = createModelManagerController({
    ctx, canUseSettings, syncDraftFromDom, readWorkbenchRevisions, applyWorkbenchSnapshot, beginConfigWrite, endConfigWrite,
  });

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
      modelLimits: [...indexedModelLimits(config)].map(([key, [, limit]]) => [key, limit] as const)
        .sort(([a], [b]) => a.localeCompare(b)),
      excluded: set(config.excluded_models),
      disabled: set(config.disabled_presets),
      presets: Object.keys(config.presets).sort().map((name) => {
        const p = config.presets[name];
        return [name, text(p.model), text(p.provider), text(p.effort), p.mode, p.label, text(p.when_to_use)];
      }),
      custom: [...config.custom_models].sort((a, b) => a.slug.localeCompare(b.slug)).map((model) => [
        model.slug, model.display_name, text(model.provider), text(model.default_reasoning_level),
        model.supported_reasoning_levels, model.context_window ?? null, model.visibility ?? "list",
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
    syncModelManagerLimitUi();
  }

  function syncModelManagerLimitUi(): void {
    const panel = document.getElementById("model-manager-panel");
    if (!panel || !ctx.workbenchData || !ctx.workbenchDraft) return;
    const stats = modelLimitStats(ctx.workbenchDraft);
    const dirty = hasDirtyModelLimits(ctx.workbenchData.workbench_config, ctx.workbenchDraft);
    const summary = panel.querySelector<HTMLElement>("[data-manager-limit-summary]");
    const summaryHtml = renderManagerLimitSummary(stats);
    if (summary && summary.innerHTML !== summaryHtml) summary.innerHTML = summaryHtml;
    const count = panel.querySelector<HTMLElement>("[data-manager-limited-count]");
    if (count) count.textContent = String(stats.count);
    const save = panel.querySelector<HTMLButtonElement>("#manager-save-done-btn");
    if (save) {
      save.hidden = !dirty;
      save.disabled = Boolean(ctx.savingConfig || ctx.configWritePending);
    }
    const close = panel.querySelector<HTMLButtonElement>("#close-model-manager-btn");
    if (close) close.textContent = dirty ? "仅收起" : "完成";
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

  function endConfigWrite(refresh = false, background = false): void {
    ctx.configWritePending = false;
    ctx.configMutationSeq++;
    const retry = refresh || refreshAfterWrite;
    refreshAfterWrite = false;
    if (!ctx.resourcesActive) return;
    if (background) renderBg();
    else ctx.render();
    if (retry) void refreshWorkbenchConfig(true);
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
      endConfigWrite(false, true);
    }
  }

  function refreshWorkbenchConfig(keepDraft = false): Promise<void> {
    return ctx.configRefresh.run(loadWorkbenchConfig, keepDraft ? "queue" : "join");
  }

  async function loadWorkbenchConfig(): Promise<void> {
    if (!ctx.resourcesActive || ctx.offline) return;
    if (ctx.configWritePending) {
      refreshAfterWrite = true;
      return;
    }
    const epoch = ctx.pollEpoch;
    const configReadSeq = ctx.configMutationSeq;
    const revisions = readWorkbenchRevisions();
    const previousOnboarding = ctx.workbenchData?.doctor?.onboarding;
    ctx.modelsLoading = true;
    ctx.modelsLoadError = null;
    if (!ctx.workbenchData && ctx.activeTab === "models" && ctx.viewMode === "panel") {
      ctx.render();
    }
    try {
      const res = await ctx.callTool("get_workbench_config", { include_hidden: false });
      if (epoch !== ctx.pollEpoch || !ctx.resourcesActive) return;
      const freshConfig = configReadSeq === ctx.configMutationSeq && !ctx.configWritePending;
      if (!freshConfig) {
        // 只补读一次；不能在写队列尚未排空时反复请求旧配置。
        if (ctx.configWritePending) refreshAfterWrite = true;
        else void refreshWorkbenchConfig(true);
        return;
      }
      const data = res?.structuredContent as WorkbenchPayload | undefined;
      if (res?.isError || !data?.workbench_config) {
        ctx.modelsLoadError = ctx.extractToolErrorMessage(res, "配置服务返回空数据");
      } else {
        ctx.checkVersionMismatch(data);
        applyWorkbenchSnapshot(data, revisions);
      }
    } catch (err) {
      if (epoch === ctx.pollEpoch && ctx.resourcesActive && configReadSeq === ctx.configMutationSeq) {
        ctx.modelsLoadError = err instanceof Error ? err.message : String(err);
      }
    } finally {
      ctx.modelsLoading = false;
      scheduleCliInstallPolling();
      if (ctx.resourcesActive && ctx.viewMode === "panel" && (ctx.activeTab === "models" || (ctx.activeTab === "subagents" &&
          JSON.stringify(previousOnboarding) !== JSON.stringify(ctx.workbenchData?.doctor?.onboarding)))) renderBg();
    }
  }

  function canUseSettings(): boolean {
    return ctx.resourcesActive && !ctx.offline && !document.hidden && navigator.onLine !== false && ctx.viewMode === "panel" && ctx.activeTab === "models";
  }

  function stopCliInstallPolling(): void {
    if (ctx.cliInstallPollTimer !== null) window.clearTimeout(ctx.cliInstallPollTimer);
    ctx.cliInstallPollTimer = null;
  }

  function suspendSettingsWork(): void {
    ctx.settingsSession++;
    cliBackoff.reset();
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
    }, cliBackoff.delay(1100));
  }

  function acceptCliInstall(status: CliInstallStatus): void {
    cliBackoff.reset();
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
    stopCliInstallPolling();
    let retry = true;
    try {
      const res = await ctx.callTool("get_cli_install_status", {});
      if (!canUseSettings() || session !== ctx.settingsSession) return;
      const status = res?.structuredContent as CliInstallStatus | undefined;
      if (res?.isError || !status?.status) {
        retry = false;
        throw new Error("未收到 CLI 安装状态");
      }
      acceptCliInstall(status);
      if (status.status === "completed") void refreshWorkbenchConfig(true);
    } catch (err) {
      if (session === ctx.settingsSession && canUseSettings()) {
        if (err instanceof SidecarHttpError && err.status < 500) retry = false;
        if (retry) cliBackoff.fail();
        if (!retry || cliBackoff.failures > maxRetries) {
          retry = false;
          cliBackoff.reset();
          ctx.showToast("无法刷新 CLI 安装状态，已暂停重试。请手动刷新。");
        }
      }
    } finally {
      ctx.cliStatusRequestPending = false;
      if (retry) scheduleCliInstallPolling();
      if (canUseSettings()) renderBg();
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
      if (canUseSettings() || (ctx.resourcesActive && ctx.activeTab === "subagents")) renderBg();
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
      if (ctx.workbenchData) {
        doctorRevision++;
        ctx.workbenchData.doctor = doctor;
      }
      ctx.showToast(doctor.onboarding?.title ?? "已完成环境体检");
      await refreshWorkbenchConfig(true);
    } catch (err) {
      ctx.showToast(`环境体检失败：${ctx.errorText(err)}`);
    } finally {
      ctx.doctorBusy = false;
      if (ctx.resourcesActive && (ctx.activeTab === "models" || ctx.activeTab === "subagents")) renderBg();
    }
  }

  async function probeModel(model: CatalogModel, suppressFinallyRender = false): Promise<void> {
    const configReadSeq = ctx.configMutationSeq;
    ctx.probingModel = model.slug;
    // A batch renders its start once and combines each reply with its progress update.
    if (!suppressFinallyRender) ctx.render();
    try {
      const res = await ctx.callTool("probe_model_connectivity", {
        model: model.slug, timeout: 25,
      });
      const result = res?.structuredContent as ModelProbeState | undefined;
      if (res?.isError || (result?.status !== "verified" && result?.status !== "failed")) {
        throw new Error(ctx.extractToolErrorMessage(res, "未收到有效探测结果"));
      }
      if (!ctx.resourcesActive) return;
      const row = ctx.workbenchData?.models.find((item) => item.slug === model.slug);
      if (row && (row.probe ? row.probe.fingerprint === result.fingerprint : configReadSeq === ctx.configMutationSeq)) {
        if ((row.probe?.checked_at ?? 0) <= (result.checked_at ?? 0)) {
          probeRevisions.set(result, ++probeRevision);
          row.probe = result;
        }
      } else if (row) void refreshWorkbenchConfig(true);
    } catch (err) {
      // An interrupted request must not cause the rest of the queued probes to fire.
      ctx.batchProbeAbort?.abort();
      ctx.showToast(`${model.slug} 测试失败：${ctx.errorText(err)}`);
    } finally {
      ctx.probingModel = null;
      if (!suppressFinallyRender && canUseSettings()) renderBg();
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
    ctx.render();
    try {
      for (const model of queue) {
        if (batch.signal.aborted || !canUseSettings()) break;
        if (ctx.workbenchDraft?.excluded_models.includes(model.slug)) continue;
        await probeModel(model, true);
        ctx.batchProbeProgress.done++;
        if (canUseSettings()) renderBg();
      }
    } finally {
      ctx.batchProbeAbort = null;
      ctx.batchProbeProgress = null;
      if (canUseSettings()) renderBg();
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

      const mc = Number(val("cfg-map-max-conc"));
      if (Number.isInteger(mc) && mc >= 1 && mc <= 20) {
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

    const fields = document.querySelectorAll<HTMLSelectElement>("[data-model-limit]");
    if (fields.length) {
      const draft: WorkbenchConfig = ctx.workbenchDraft;
      const limits = indexedModelLimits(draft);
      const max = draft.mapping.max_concurrent_runs ?? 5;
      // 比较编辑前的值，避免同一 slug 的大小写别名用旧选择覆盖刚编辑的值。
      const edits = new Map<string, readonly [string, number | undefined]>();
      for (const field of fields) {
        const slug = field.dataset.modelLimit?.trim();
        if (!slug) continue;
        const key = slug.toLowerCase();
        const original = limits.get(key);
        if (field.value !== String(original?.[1] ?? "")) {
          edits.set(key, [original?.[0] ?? slug, field.value === "" ? undefined : Number(field.value)]);
        }
      }
      for (const [key, [slug, value]] of edits) {
        if (value === undefined) limits.delete(key);
        else limits.set(key, [slug, value]);
      }
      for (const field of fields) {
        const slug = field.dataset.modelLimit?.trim();
        if (!slug) continue;
        const value = limits.get(slug.toLowerCase())?.[1];
        const invalid = value !== undefined && isInvalidModelLimit(value, max);
        const invalidAttr = String(invalid);
        const wasInvalid = field.getAttribute("aria-invalid") === "true";
        // 只改选项，不重绘整个配置页，避免打断全局槽位的连续输入。
        if (Number(field.dataset.max) !== max || wasInvalid !== invalid || field.value !== String(value ?? "")) {
          field.innerHTML = renderModelLimitOptions(value, max);
          field.dataset.max = String(max);
          field.value = String(value ?? "");
        }
        if (field.getAttribute("aria-invalid") !== invalidAttr) field.setAttribute("aria-invalid", invalidAttr);
        const label = field.parentElement?.querySelector(".manager-limit-label");
        if (label && Boolean(label.querySelector(".badge-warn")) !== invalid) {
          label.innerHTML = invalid ? '并发上限 <span class="badge badge-warn">超限</span>' : "并发上限";
        }
      }
      draft.limits = { ...draft.limits, model_concurrency_limits: Object.fromEntries(limits.values()) };
    }

    document.querySelectorAll<HTMLInputElement | HTMLSelectElement>("[data-preset-field]").forEach((el) => {
      const pname = el.getAttribute("data-preset-name");
      const field = el.getAttribute("data-preset-field");
      if (el.disabled || !pname || !field || !ctx.workbenchDraft?.presets[pname]) return;
      const v = el.value.trim();
      if (field === "model") ctx.workbenchDraft.presets[pname].model = v || null;
      else if (field === "provider") ctx.workbenchDraft.presets[pname].provider = v || null;
      else if (field === "effort") ctx.workbenchDraft.presets[pname].effort = v || null;
      else if (field === "mode" && pname !== "adversarial-review" && (v === "write" || v === "read-only")) {
        ctx.workbenchDraft.presets[pname].mode = v;
      }
    });
  }

  async function handlePrivateOAuthAction(action: string): Promise<void> {
    if (!ctx.isSidecarSurface || !canUseSettings() || ctx.privateOAuthBusy || !ctx.workbenchData || !["start_private_oauth_login", "get_private_oauth_status", "cancel_private_oauth_login", "logout_private_oauth"].includes(action)) return;
    ctx.privateOAuthBusy = true;
    ctx.render();
    try {
      const res = await ctx.callTool(action as ServerToolName, {});
      const payload = res?.structuredContent as (PrivateOAuthState & { ok?: boolean; private_oauth?: PrivateOAuthState }) | undefined;
      const state = payload?.private_oauth ?? payload;
      if (!ctx.resourcesActive || !ctx.workbenchData) return;
      if (state?.state && ["idle", "running", "ready", "error", "cancelled", "verification_required"].includes(state.state)) {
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
      if (canUseSettings()) renderBg();
    }
  }

  async function saveWorkbenchConfig(): Promise<boolean> {
    const globalLimit = document.getElementById("cfg-map-max-conc") as HTMLInputElement | null;
    if (globalLimit && !globalLimit.reportValidity()) return false;
    if (!ctx.workbenchDraft || !beginConfigWrite()) return false;
    const revisions = readWorkbenchRevisions();
    ctx.configStatusMsg = null;
    ctx.configErrorMsg = null;
    try {
      const draft: WorkbenchConfig = ctx.workbenchDraft;
      const limits = draft.limits?.model_concurrency_limits ?? {};
      const max = draft.mapping.max_concurrent_runs ?? 5;
      const entries = Object.entries(limits);
      if (entries.length > 128) throw new Error("最多可为 128 个模型单独设置并发上限");
      for (const [slug, limit] of entries) {
        if (isInvalidModelLimit(limit, max)) {
          throw new Error(`${slug} 的并发上限须为 1 到全局上限 ${max} 之间的整数，或选择跟随全局`);
        }
      }
      ctx.savingConfig = true;
      ctx.render();
      const res = await ctx.callTool("save_workbench_config", {
        defaults: draft.defaults,
        mapping: draft.mapping,
        limits: { model_concurrency_limits: limits },
        custom_models: draft.custom_models,
        excluded_models: draft.excluded_models,
        presets: draft.presets,
        disabled_presets: draft.disabled_presets ?? [],
      });
      const data = res?.structuredContent as (WorkbenchPayload & { saved?: WorkbenchConfig }) | undefined;
      if (res?.isError || !data?.saved) throw new Error(ctx.extractToolErrorMessage(res, "服务端未确认配置已保存"));
      if (!ctx.resourcesActive) return false;
      mergeWorkbenchPayload({ ...ctx.workbenchData, ...data, workbench_config: data.workbench_config ?? data.saved }, revisions, false);
      ctx.configStatusMsg = "配置已保存并立即生效";
      ctx.showToast(ctx.configStatusMsg);
      return true;
    } catch (err) {
      ctx.configErrorMsg = ctx.errorText(err);
      ctx.showToast(`保存配置失败: ${ctx.configErrorMsg}`);
      return false;
    } finally {
      ctx.savingConfig = false;
      endConfigWrite(false, true);
    }
  }

  function focusFirstInvalidModelLimit(): boolean {
    if (!ctx.workbenchDraft) return false;
    const { firstInvalidSlug } = modelLimitStats(ctx.workbenchDraft);
    if (firstInvalidSlug === null) return false;
    const key = firstInvalidSlug.trim().toLowerCase();
    const find = () => Array.from(document.querySelectorAll<HTMLSelectElement>("[data-model-limit]"))
      .find((field) => field.dataset.modelLimit?.trim().toLowerCase() === key);
    let field = find();
    const state = modelManagerController.getModelManager();
    if (!field && state.open) {
      state.query = "";
      state.filter = "limited";
      ctx.render();
      field = find();
    }
    if (!field) return false;
    field.scrollIntoView?.({ block: "center" });
    field.focus?.();
    return true;
  }

  async function saveAndCloseModelManager(): Promise<boolean> {
    if (await saveWorkbenchConfig()) {
      modelManagerController.closeModelManager();
      return true;
    }
    focusFirstInvalidModelLimit();
    return false;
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
        if (ctx.activeTab === "models") renderBg();
      }
    }
  }
  return {
    ...modelManagerController,
    cliBackoff,
    acceptCliInstall,
    applyConfigFlags,
    beginConfigWrite,
    canUseSettings,
    cloneConfig,
    comparableWorkbenchConfig,
    currentConfigFlags,
    endConfigWrite,
    focusFirstInvalidModelLimit,
    handlePrivateOAuthAction,
    installCli,
    isWorkbenchDirty,
    loadWorkbenchConfig,
    pollCliInstall,
    previewWorkbenchCommand,
    probeModel,
    refreshWorkbenchConfig,
    runDoctorCheck,
    saveAndCloseModelManager,
    saveWorkbenchConfig,
    scheduleCliInstallPolling,
    stopCliInstallPolling,
    suspendSettingsWork,
    syncDraftFromDom,
    syncModelManagerLimitUi,
    toggleBatchProbe,
    toggleConfigFlag,
    updateDirtySaveBar,
  };
}
