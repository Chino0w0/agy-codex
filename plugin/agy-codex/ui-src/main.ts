import { App, applyDocumentTheme, applyHostStyleVariables } from "@modelcontextprotocol/ext-apps";
import { z } from "zod";
import type {
  ActiveSessionSummary,
  CatalogModel,
  CliInstallStatus,
  DoctorReport,
  CloseRunPayload,
  CommandPreviewPayload,
  HistoryPayload,
  ListRunsPayload,
  AttentionRunItem,
  DiffPreviewPayload,
  PrivateOAuthState,
  RetryRunPayload,
  SteerRunReceipt,
  RunSnapshot,
  RuntimeVersion,
  ServerToolName,
  SendFollowupPayload,
  ModelProbeState,
  StatsPayload,
  ThreadGroupSummary,
  TimelineEvent,
  UpdateCheckPayload,
  UpdateStatusPayload,
  WorkbenchConfig,
  WorkbenchPayload,
} from "./types";
import { buildThreadGroups, createClientRequestId, escapeHtml, formatDuration, getRunShortTitle, groupHead, groupRunning, MAX_RUN_IMAGES, renderCodexToggleButton, runThreadId } from "./utils";
import { renderHistoryView, visibleHistorySessions, type HistoryFilter } from "./views/history";
import { isBuiltinPreset, isUpdateRunning, MCP_REFRESH_GUIDANCE, remoteUpdateLabel, renderModelsView, renderUpdateCard, updateBlockReason, updateComparisonWarning, visibleCatalogModels } from "./views/models";
import { renderMonitorTablist, renderMonitorView, renderNarrowAgentSwitcher, renderScopeSelectOptions } from "./views/monitor";
import { renderAttentionQueue, renderFleetRail } from "./views/fleet";
import { renderStatsView } from "./views/stats";
import { canFollowup, canRetry, renderTraceView, type FollowupDraft, type TraceViewState, type TransitionFeedback } from "./views/trace";
import { UI_VERSION } from "./version";

const AuxPaneResponseSchema = z.object({ isError: z.boolean().optional() }).passthrough();

const isSidecarSurface = document.querySelector('meta[name="agy-codex-surface"]')?.getAttribute("content") === "sidecar";
const app = new App({ name: "Agy Codex", version: UI_VERSION }, {}, { autoResize: false });
const SID_STORAGE_KEY = "agy_codex_sidecar_sid";
const SID_PATTERN = /^[a-f0-9]{64}$/;
const SIDECAR_AUTH_NOTICE = "认证已失效，请关闭并在 Antigravity 中重新点击「打开 Agy Codex」胶囊。";
let sidecarSid: string | null = null;
let sidecarAuthLost = false;
let versionMismatchReason: string | null = null;

type WorkbenchTransport = {
  callTool(name: ServerToolName | "open_codex_panel", args: Record<string, unknown>): ReturnType<App["callServerTool"]>;
};

const transport: WorkbenchTransport = isSidecarSurface ? {
  async callTool(name, args) {
    if (sidecarAuthLost) throw new Error(SIDECAR_AUTH_NOTICE);
    const response = await fetch("/api/tool", {
      method: "POST",
      cache: "no-store",
      credentials: "omit",
      headers: { "Content-Type": "application/json", ...(sidecarSid ? { Authorization: `Bearer ${sidecarSid}` } : {}) },
      body: JSON.stringify({ name, arguments: args }),
    });
    if (response.status === 401) handleSidecarAuthLoss();
    if (sidecarAuthLost) throw new Error(SIDECAR_AUTH_NOTICE);
    if (!response.ok) {
      const detail = (await response.text().catch(() => "")).trim().replace(/\s+/g, " ").slice(0, 100);
      throw new Error(`工作台请求失败（${name}，HTTP ${response.status}${detail ? ` - ${detail}` : ""}）`);
    }
    const result = await response.json();
    if (sidecarAuthLost) throw new Error(SIDECAR_AUTH_NOTICE);
    return result;
  },
} : {
  callTool(name, args) { return app.callServerTool({ name, arguments: args }); },
};

function callTool(name: ServerToolName | "open_codex_panel", args: Record<string, unknown>) {
  return transport.callTool(name, args);
}

function loadSidecarSid(): string | null {
  const fromHash = /^#sid=([a-f0-9]{64})$/.exec(location.hash)?.[1];
  if (fromHash) {
    history.replaceState(null, "", "/");
    try { sessionStorage.setItem(SID_STORAGE_KEY, fromHash); } catch { /* 内存中仍可使用本次凭据。 */ }
    return fromHash;
  }
  try {
    const saved = sessionStorage.getItem(SID_STORAGE_KEY);
    return saved && SID_PATTERN.test(saved) ? saved : sidecarSid;
  } catch {
    return sidecarSid;
  }
}

function handleSidecarAuthLoss(): void {
  if (sidecarAuthLost) return;
  sidecarAuthLost = true;
  sidecarSid = null;
  try { sessionStorage.removeItem(SID_STORAGE_KEY); } catch { /* 受限存储。 */ }
  cleanupUiResources();
  const root = document.getElementById("root");
  if (root) root.innerHTML = `<div class="load-error-card sidecar-auth-notice" role="alert">${SIDECAR_AUTH_NOTICE}</div>`;
}

function openExternalUrl(url: string): Promise<void> {
  if (isSidecarSurface) {
    window.open(url, "_blank", "noopener,noreferrer");
    return Promise.resolve();
  }
  return app.openLink({ url }).then((result) => {
    if (result?.isError) throw new Error("主机未能打开链接");
  });
}

if (typeof HTMLInputElement !== "undefined" && !("switch" in HTMLInputElement.prototype)) {
  document.documentElement.classList.add("no-native-switch");
}

type PanelTab = "subagents" | "history" | "stats" | "models";

let viewMode: "inline" | "panel" = "inline";
let activeTab: PanelTab = "subagents";
let codexEnabled = true;
let interceptNativeSubagents = true;
let excludeOrchestratorModels = true;
let retentionHours = 24;
let activeRunsCount = 0;
let globalActiveRuns = 0;
let totalUnclosedRuns = 0;
let otherSessionsRuns = 0;
let activeSessions: ActiveSessionSummary[] = [];
let latestSessionId: string | null = null;
let latestSessionTitle: string | null = null;
let scopeSessionId: string | null = null;
let scopeSessionTitle: string | null = null;
let scopeMode: "session" | "all" = "all";
let autoFollowScope = true;
let panelScopeInitialized = false;
let attentionRuns: AttentionRunItem[] = [];
const diffPreviewByRunId = new Map<string, { loading: boolean; error: string | null; payload: DiffPreviewPayload | null; expanded: boolean }>();
let closed24hCount = 0;
let newArchiveBadge = false;
let maxConcurrentRuns = 5;

// Monitor / active trace state (strictly isolated from History!)
let panelRuns: RunSnapshot[] = [];
let monitorServerGroups: ThreadGroupSummary[] | undefined;
let narrowPickerOpen = false;
let activeRunId: string | null = null;
let currentRun: RunSnapshot | null = null;
let monitorTimeline: TimelineEvent[] = [];
let monitorItemIndexById = new Map<string, number>();
let monitorExpandedCmdIds = new Set<string>();
let monitorGroupOpenOverrides = new Map<string, boolean>();
let traceExpandedOverrides = new Map<string, boolean>();
let promptExpandedIds = new Set<string>();
let provenanceExpandedIds = new Set<string>();
let controlEventsCollapsedIds = new Set<string>();
let expandedControlPreviewKeys = new Set<string>();
const followupDrafts = new Map<string, FollowupDraft>();
// 响应丢失时复用幂等键，避免服务端重复创建轮次或 Worktree。
const pendingRetryRequestIds = new Map<string, string>();
const pendingFollowupRequestIds = new Map<string, { sig: string; requestId: string }>();
const pendingSteerRequestIds = new Map<string, { sig: string; requestId: string; expectedControlSeq: number }>();
let retrySending = false;
let pendingWriteRetryRunId: string | null = null;
let transitionFeedback: TransitionFeedback | null = null;
let followupSending = false;
let steerSending = false;
let monitorUserPinnedToBottom = true;
let monitorSavedScrollTop = 0;
let latestSeq = 0;
let localStartedMs = Date.now();
let localTimeoutDeadlineMs: number | null = null;
let actionFeedback: string | null = null;
let manualRefreshing = false;
let monitorRunMutationSeq = 0;
let pendingDestroyRunId: string | null = null;
let destroyFromList = false;
let lifecycleBusy = false;

// Timers & strict per-endpoint in-flight guards (zero polling when hidden!)
let pollTimer: number | null = null;
let tickTimer: number | null = null;
let panelRefreshTimer: number | null = null;
let pollInFlight = false;
let listInFlight = false;
let selectRunSeq = 0;
let monitorSelectionPending = false;
let resourcesActive = !isSidecarSurface;
let appConnected = false;
let disconnectSizeObserver: (() => void) | null = null;
let historyDetailSeq = 0;
let historyMutationSeq = 0;
let historyMetricPollInFlight = false;
const monitorRefresh = createRefreshQueue();
const historyRefresh = createRefreshQueue();
const statsRefresh = createRefreshQueue();
const configRefresh = createRefreshQueue();
let lastWakeupMs = 0;

// History tab state (strictly isolated from Monitor!)
let historyQuery = "";
let historyFilter: HistoryFilter = "all";
let historyPayload: HistoryPayload | null = null;
let historyLoading = false;
let historySelectedRunId: string | null = null;
let historySelectedRunDetail: RunSnapshot | null = null;
let historyInspecting = false;
let openSessionIds = new Set<string>();
let historySearchTimer: number | null = null;
let historyTimeline: TimelineEvent[] = [];
let historyTimelineRunId: string | null = null;
let historyExpandedCmdIds = new Set<string>();
let historyGroupOpenOverrides = new Map<string, boolean>();
let historySavedScrollTop = 0;

// Stats tab state
let statsRange: "today" | "7d" | "30d" | "all" = "7d";
let statsPayload: StatsPayload | null = null;
let statsLoading = false;
let statsLoadError: string | null = null;

// History error state
let historyLoadError: string | null = null;

// Models & Config tab state
let workbenchData: WorkbenchPayload | null = null;
let privateOAuthBusy = false;
let privateOAuthRevision = 0;
let workbenchDraft: WorkbenchConfig | null = null;
let previewPayload: CommandPreviewPayload | null = null;
let previewLoading = false;
let previewRequestSeq = 0;
let previewError: string | null = null;
let modelSearchQuery = "";
let modelsLoading = false;
let modelsLoadError: string | null = null;
let cliInstall: CliInstallStatus | null = null;
let cliStarting = false;
let cliConfirmOpen = false;
let doctorBusy = false;
let cliInstallPollTimer: number | null = null;
let cliStatusRequestPending = false;
let cliInstallRevision = 0;
let settingsSession = 0;
let probingModel: string | null = null;
let batchProbeAbort: AbortController | null = null;
let batchProbeProgress: { done: number; total: number; stopping: boolean } | null = null;
let configMutationSeq = 0;
let configWritePending = false;
let savingConfig = false;
let configStatusMsg: string | null = null;
let configErrorMsg: string | null = null;

// 插件更新状态独立于配置草稿与各标签的数据加载。
let updateCheck: UpdateCheckPayload | null = null;
let updateStatus: UpdateStatusPayload | null = null;
let updateChecking = false;
let updateStarting = false;
let updatePollTimer: number | null = null;
let updateStatusRequest: Promise<void> | null = null;
let updateStatusSeq = 0;
let updateCheckSeq = 0;
let updateLifecycleSeq = 0;
let updateInitialized = false;
let updateCheckError: string | null = null;
let updateStatusError: string | null = null;
let updateStartError: string | null = null;

// Toast, Toggletip & Observer cleanup state
let toastTimer: number | null = null;
let popoverHintFallbackBound = false;
let interestPolyfillActiveTip: HTMLElement | null = null;
let interestCloseTimer: number | null = null;
let interestOpenTimer: number | null = null;
const tablistObservers = new Map<string, IntersectionObserver>();

// 后台调用可跳过或复用在途请求；强制刷新排在其后，并等待新请求真正结束。
function createRefreshQueue() {
  type Job = () => Promise<void>;
  let active: Promise<void> | null = null;
  let queued: { job: Job; result: Promise<void> } | null = null;
  function run(job: Job, whenBusy: "skip" | "join" | "queue" = "skip"): Promise<void> {
    if (active) {
      if (whenBusy === "skip") return Promise.resolve();
      if (whenBusy === "join") return active;
      if (queued) {
        queued.job = job;
        return queued.result;
      }
      const next = { job, result: Promise.resolve() };
      const flush = () => {
        if (queued !== next) return;
        queued = null;
        return run(next.job, "queue");
      };
      next.result = active.then(flush, flush);
      queued = next;
      return next.result;
    }
    active = Promise.resolve().then(job).finally(() => { active = null; });
    return active;
  }
  return { run, cancelPending: () => { queued = null; } };
}

function errorText(err: unknown): string {
  return (err instanceof Error ? err.message : String(err)) || "未知错误";
}

function updateVersionBanner(): void {
  const banner = document.getElementById("version-mismatch-banner");
  if (!banner) return;
  const message = versionMismatchReason
    ? `检测到工作台与后端版本不一致（${versionMismatchReason}）。${MCP_REFRESH_GUIDANCE}` : "";
  if (banner.textContent !== message) banner.textContent = message;
  banner.hidden = !message;
}

function checkVersionMismatch(payload: RuntimeVersion): void {
  const { server_version: server, disk_version: disk, server_commit: runningCommit, disk_commit: diskCommit } = payload;
  if (!server) versionMismatchReason = "当前 MCP 服务尚未报告版本，可能仍在运行旧版本";
  else if (server !== UI_VERSION) versionMismatchReason = `服务 ${server}，工作台 ${UI_VERSION}`;
  else if (disk && disk !== server) versionMismatchReason = `服务 ${server}，已安装 ${disk}`;
  else if (diskCommit && runningCommit && diskCommit.toLowerCase() !== runningCommit.toLowerCase()) {
    versionMismatchReason = `服务提交 ${runningCommit.slice(0, 8)}，已安装提交 ${diskCommit.slice(0, 8)}`;
  } else versionMismatchReason = null;
  const broker = payload.broker_version_mismatch;
  if (broker) {
    const running = [broker.running_version, broker.running_commit ? broker.running_commit.slice(0, 8) : null].filter(Boolean).join(" ");
    const expected = [broker.expected_version, broker.expected_commit ? broker.expected_commit.slice(0, 8) : null].filter(Boolean).join(" ");
    const active = typeof broker.active_runs === "number" ? `，存在 ${broker.active_runs} 个活跃任务，结束后将自动切换` : "，活跃任务结束后将自动切换";
    const detail = `${running || "旧版本 Broker"}${expected ? `，预期 ${expected}` : ""}${active}`;
    versionMismatchReason = versionMismatchReason ? `${versionMismatchReason}；后台 Broker 仍为${detail}` : `后台 Broker 仍为${detail}`;
  }
  updateVersionBanner();
}

function canSendMessage(): boolean {
  if (isSidecarSurface) return false;
  const caps = app.getHostCapabilities() as Record<string, unknown> | undefined;
  return Boolean(caps && caps.message);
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
  return Boolean(workbenchDraft && workbenchData &&
    comparableWorkbenchConfig(workbenchDraft) !== comparableWorkbenchConfig(workbenchData.workbench_config));
}

function updateDirtySaveBar(): void {
  const bar = document.querySelector<HTMLElement>(".dirty-save-bar");
  if (bar) bar.hidden = activeTab !== "models" || !isWorkbenchDirty();
}

function showToast(msg: string, actionLabel?: string, actionCb?: () => void): void {
  if (!resourcesActive) return;
  const bar = document.getElementById("toast-bar");
  const msgEl = document.getElementById("toast-msg");
  const actEl = document.getElementById("toast-action") as HTMLButtonElement | null;
  if (!bar || !msgEl || !actEl) return;

  msgEl.textContent = msg;
  if (actionLabel && actionCb) {
    actEl.textContent = actionLabel;
    actEl.classList.remove("is-hidden");
    actEl.onclick = () => {
      bar.classList.add("is-hidden");
      actionCb();
    };
  } else {
    actEl.classList.add("is-hidden");
    actEl.onclick = null;
  }
  bar.classList.remove("is-hidden");
  if (toastTimer !== null) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toastTimer = null;
    bar.classList.add("is-hidden");
  }, 4200);
}

function updateLocalTiming(run: RunSnapshot): void {
  if (typeof run.started_at === "number" && run.started_at > 0) {
    localStartedMs = run.started_at * 1000;
  } else if (typeof run.elapsed_sec === "number" && run.elapsed_sec >= 0) {
    localStartedMs = Date.now() - run.elapsed_sec * 1000;
  } else {
    localStartedMs = Date.now();
  }
  if (run.status === "running" && typeof run.timeout_sec === "number" && run.timeout_sec > 0) {
    if (typeof run.remaining_timeout_sec === "number") {
      localTimeoutDeadlineMs = Date.now() + Math.max(0, run.remaining_timeout_sec) * 1000;
    } else {
      localTimeoutDeadlineMs = localStartedMs + run.timeout_sec * 1000;
    }
  } else {
    localTimeoutDeadlineMs = null;
  }
}

function resetMonitorTimelineState(): void {
  monitorTimeline = [];
  monitorItemIndexById = new Map();
  monitorExpandedCmdIds = new Set();
  monitorGroupOpenOverrides = new Map();
  latestSeq = 0;
  monitorUserPinnedToBottom = true;
  monitorSavedScrollTop = 0;
  localTimeoutDeadlineMs = null;
}

function applyIncomingEvents(events: TimelineEvent[]): void {
  for (const ev of events) {
    if (ev.kind === "session" || ev.kind === "turn_done") continue;
    const itemId = "item_id" in ev && typeof ev.item_id === "string" && ev.item_id ? ev.item_id : null;
    if (itemId && monitorItemIndexById.has(itemId)) {
      const idx = monitorItemIndexById.get(itemId)!;
      monitorTimeline[idx] = ev;
      if (ev.kind === "command" && typeof ev.exit_code === "number" && ev.exit_code !== 0) {
        monitorExpandedCmdIds.add(itemId);
      }
    } else {
      const idx = monitorTimeline.length;
      monitorTimeline.push(ev);
      if (itemId) {
        monitorItemIndexById.set(itemId, idx);
        if (ev.kind === "command" && typeof ev.exit_code === "number" && ev.exit_code !== 0) {
          monitorExpandedCmdIds.add(itemId);
        }
      }
    }
  }
}

// 每次替换监控目标都使上一代请求失效，即使后来又切回同一任务。
function resetMonitorSelection(runId: string | null, summary: RunSnapshot | null): number {
  const token = ++selectRunSeq;
  if (activeRunId !== runId) {
    pendingWriteRetryRunId = null;
    if (activeTab === "subagents") pendingDestroyRunId = null;
  }
  monitorSelectionPending = false;
  activeRunId = runId;
  currentRun = summary;
  actionFeedback = null;
  resetMonitorTimelineState();
  if (summary) updateLocalTiming(summary);
  return token;
}

function resetRunTimeline(run: RunSnapshot): void {
  currentRun = run;
  activeRunId = run.run_id;
  resetMonitorTimelineState();
  updateLocalTiming(run);
  if (Array.isArray(run.events)) {
    applyIncomingEvents(run.events);
    latestSeq = typeof run.latest_seq === "number" ? run.latest_seq : latestSeq;
  }
}

function canPollActiveRun(): boolean {
  return (
    resourcesActive && !document.hidden && !monitorSelectionPending &&
    (viewMode === "inline" || (viewMode === "panel" && activeTab === "subagents")) &&
    Boolean(activeRunId) &&
    currentRun?.status === "running"
  );
}

function canPollMonitorList(): boolean {
  return resourcesActive && !document.hidden && viewMode === "panel" && activeTab === "subagents";
}

function stopPolling(): void {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
  if (tickTimer !== null) {
    window.clearInterval(tickTimer);
    tickTimer = null;
  }
}

function stopPanelRefresh(): void {
  if (panelRefreshTimer !== null) {
    window.clearTimeout(panelRefreshTimer);
    panelRefreshTimer = null;
  }
}

function canPollHistoryRun(): boolean {
  return resourcesActive && !document.hidden && viewMode === "panel" && activeTab === "history" &&
    !historyLoading && historySelectedRunDetail?.status === "running" &&
    historyTimelineRunId === historySelectedRunId;
}

function syncTickTimer(): void {
  if (canPollActiveRun() || canPollHistoryRun()) {
    if (tickTimer === null) {
      tickTimer = window.setInterval(() => {
        if (!resourcesActive || document.hidden) return;
        const metric = document.querySelector<HTMLElement>("#metric-elapsed-timer");
        if (metric) {
          const live = Math.max(0, Date.now() / 1000 - Number(metric.dataset.startedAt));
          metric.textContent = formatDuration(live);
          const total = metric.parentElement?.querySelector<HTMLElement>("[data-metric-duration-base]");
          if (total) total.textContent = `累计 ${formatDuration(Number(total.dataset.metricDurationBase) + live)}`;
        }
        if (!canPollActiveRun()) return;
        const sec = Math.max(0, (Date.now() - localStartedMs) / 1000);
        const durText = formatDuration(sec);
        const footerTimer = document.getElementById("running-footer-elapsed");
        if (footerTimer) footerTimer.textContent = `已运行 ${durText}`;
        const remEl = document.getElementById("timeout-remaining-hint");
        if (remEl && localTimeoutDeadlineMs !== null) {
          const remSec = Math.max(0, (localTimeoutDeadlineMs - Date.now()) / 1000);
          remEl.textContent = `超时剩余 ${formatDuration(remSec)}`;
        }
      }, 1000);
    }
  } else if (tickTimer !== null) {
    window.clearInterval(tickTimer);
    tickTimer = null;
  }
}

function scheduleNextEventPoll(): void {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
  const monitor = canPollActiveRun();
  if (monitor ? pollInFlight : !canPollHistoryRun() || historyMetricPollInFlight) return;
  pollTimer = window.setTimeout(() => {
    pollTimer = null;
    if (monitor) void fetchIncrementalEvents();
    else void fetchHistoryLiveMetrics();
  }, monitor ? 1000 : 2500);
}

function scheduleNextMonitorListRefresh(): void {
  if (panelRefreshTimer !== null) {
    window.clearTimeout(panelRefreshTimer);
    panelRefreshTimer = null;
  }
  if (!canPollMonitorList() || listInFlight) return;
  const delayMs = activeRunsCount > 0 || globalActiveRuns > 0 ? 2500 : (autoFollowScope && isSidecarSurface ? 3000 : 8000);
  panelRefreshTimer = window.setTimeout(() => {
    panelRefreshTimer = null;
    void refreshMonitorRuns();
  }, delayMs);
}

function syncPollingTimers(): void {
  syncTickTimer();
  scheduleNextEventPoll();
  scheduleNextMonitorListRefresh();
}

function runAlertSignature(run: RunSnapshot | null): string {
  return JSON.stringify([run?.health, run?.health_reason, run?.in_flight_command, run?.recent_errors]);
}

function runMetricSignature(run: RunSnapshot | null): string {
  return JSON.stringify([run?.context_usage_pct, run?.context_tokens, run?.context_window, run?.last_turn_usage, run?.usage, run?.pinned, run?.steer_count, run?.completed_commands, run?.in_flight_command, run?.task_prompt, run?.context_files]);
}

function runRecoverySignature(run: RunSnapshot | null): string {
  return JSON.stringify([run?.can_resume_next_turn, run?.resumable, run?.persist, run?.session_id,
    run?.active_turn_id, run?.can_steer_live, run?.control_seq, run?.control_events, run?.transport_state,
    run?.pending_question, run?.live_diff_preview, run?.live_plan_preview, run?.forked_from_run_id, run?.steer_count, run?.completed_commands, run?.in_flight_command, run?.task_prompt, run?.context_files,
    run?.closed, run?.expired, run?.codex_home_mode, run?.persist_effective, run?.persist_fallback_reason, run?.expires_at]);
}

function runNativeResultSignature(run: RunSnapshot | null): string {
  const result = run?.result;
  return JSON.stringify([run?.reverse_handoff, run?.review_result, typeof result === "object" && result?.kind === "review" ? result : null]);
}

function activeScopeParentSessionId(): string | undefined {
  return scopeMode === "session" && scopeSessionId ? scopeSessionId : undefined;
}

function getMonitorScopeInfo() {
  const matched = scopeSessionId ? activeSessions.find((s) => s.session_id === scopeSessionId) : undefined;
  return {
    sessionId: scopeSessionId,
    sessionTitle: matched?.title || scopeSessionTitle || (scopeSessionId && scopeSessionId === latestSessionId ? latestSessionTitle : null),
    mode: scopeMode,
    otherSessionsRuns,
    totalUnclosedRuns,
    sessions: activeSessions,
    latestSessionId,
  };
}

function getMonitorGroups(): ThreadGroupSummary[] {
  return buildThreadGroups(panelRuns, monitorServerGroups);
}

function computeMonitorSnapshotSig(): string {
  const runsSig = panelRuns
    .map((r) => {
      const seqOrBucket =
        typeof r.latest_seq === "number"
          ? `s${r.latest_seq}`
          : `e${Math.floor((r.duration_sec ?? r.elapsed_sec ?? 0) / 5)}`;
      return `${r.run_id}:${r.status}:${r.closed ? 1 : 0}:${r.tokens_used ?? 0}:${seqOrBucket}:${runAlertSignature(r)}:${runMetricSignature(r)}:${runRecoverySignature(r)}`;
    })
    .join(",");
  const groupSig = getMonitorGroups().map((g) => `${g.thread_group_id}:${g.head_run_id}:${g.turn_count}:${g.pinned}:${g.total_tokens}:${g.total_duration_sec}`).join(",");
  const sessSig = activeSessions.map((s) => `${s.session_id}:${s.group_count}:${s.running_count}:${s.title}`).join(",");
  return `${runsSig}|att=${attentionRuns.map((item) => `${item.run_id}:${item.kind}:${item.updated_at ?? 0}`).join(",")}|g=${groupSig}|sess=${sessSig}|ls=${latestSessionId ?? ""}|a=${activeRunsCount}|ga=${globalActiveRuns}|tu=${totalUnclosedRuns}|os=${otherSessionsRuns}|sm=${scopeMode}|sid=${scopeSessionId ?? ""}|c=${closed24hCount}|m=${maxConcurrentRuns}|en=${codexEnabled ? 1 : 0}|eo=${excludeOrchestratorModels ? 1 : 0}|rh=${retentionHours}|act=${activeRunId ?? ""}`;
}

function preserveControlCursor(data: RunSnapshot, previous: RunSnapshot | null): RunSnapshot {
  if (!previous || previous.run_id !== data.run_id) return data;
  const incomingSeq = data.control_seq ?? 0;
  const previousSeq = previous.control_seq ?? 0;
  if (previous.control_seq != null && incomingSeq < previous.control_seq) {
    return { ...data, control_seq: previous.control_seq, control_events: previous.control_events, steer_count: previous.steer_count };
  }
  if (incomingSeq === previousSeq && (!Array.isArray(data.control_events) || data.control_events.length === 0) && Array.isArray(previous.control_events) && previous.control_events.length > 0) {
    return { ...data, control_events: previous.control_events, steer_count: data.steer_count == null ? previous.steer_count : data.steer_count };
  }
  return data;
}

async function fetchIncrementalEvents(): Promise<void> {
  if (!activeRunId || pollInFlight || !canPollActiveRun()) return;
  const targetRunId = activeRunId;
  const pollToken = selectRunSeq;
  pollInFlight = true;
  try {
    const res = await callTool("get_run_events", { run_id: targetRunId, since_seq: latestSeq });
    const incoming = res?.structuredContent as RunSnapshot | undefined;
    if (pollToken !== selectRunSeq || activeRunId !== targetRunId || incoming?.run_id !== targetRunId) return;
    const data = preserveControlCursor(incoming, currentRun);

    const idx = panelRuns.findIndex((r) => r.run_id === targetRunId);
    if (idx >= 0) {
      panelRuns[idx] = { ...panelRuns[idx], ...data };
    }
    const prevStatus = currentRun?.status;
    const prevTokens = currentRun?.tokens_used ?? null;
    const prevError = currentRun?.error ?? null;
    const prevAlerts = runAlertSignature(currentRun);
    const prevMetrics = runMetricSignature(currentRun);
    const prevRecovery = runRecoverySignature(currentRun);
    const prevNativeResult = runNativeResultSignature(currentRun);
    const prevSeq = latestSeq;
    const incomingEvents = Array.isArray(data.events) ? data.events : [];

    currentRun = { ...currentRun, ...data };
    updateLocalTiming(data);
    if (incomingEvents.length > 0) applyIncomingEvents(incomingEvents);
    if (typeof data.latest_seq === "number") latestSeq = Math.max(latestSeq, data.latest_seq);

    const changed =
      incomingEvents.length > 0 ||
      data.status !== prevStatus ||
      (data.tokens_used ?? null) !== prevTokens ||
      (data.error ?? null) !== prevError ||
      runAlertSignature(data) !== prevAlerts ||
      runMetricSignature(data) !== prevMetrics ||
      runRecoverySignature(currentRun) !== prevRecovery ||
      runNativeResultSignature(currentRun) !== prevNativeResult ||
      latestSeq !== prevSeq;

    if (data.status !== "running" && viewMode === "panel" && prevStatus === "running") {
      void refreshMonitorRuns();
    }
    if (changed && (viewMode === "inline" || activeTab === "subagents")) {
      render();
    }
  } catch {
    // Ignore transient reload errors
  } finally {
    pollInFlight = false;
    syncTickTimer();
    scheduleNextEventPoll();
  }
}

async function fetchHistoryLiveMetrics(): Promise<void> {
  const previous = historySelectedRunDetail;
  if (!canPollHistoryRun() || historyMetricPollInFlight || !previous) return;
  const sequence = historyDetailSeq;
  historyMetricPollInFlight = true;
  try {
    const res = await callTool("get_run_events", { run_id: previous.run_id, since_seq: previous.latest_seq ?? 0 });
    const data = res?.structuredContent as RunSnapshot | undefined;
    if (!canPollHistoryRun() || historyDetailSeq !== sequence || res?.isError || data?.run_id !== previous.run_id) return;
    historySelectedRunDetail = { ...previous, ...data };
    const getItemId = (event: TimelineEvent) => "item_id" in event && typeof event.item_id === "string" ? event.item_id : "";
    const byItem = new Map(historyTimeline.map((event, index) => [getItemId(event), index] as const));
    for (const event of data.events ?? []) {
      if (event.kind === "session" || event.kind === "turn_done") continue;
      const id = getItemId(event);
      const index = id ? byItem.get(id) : undefined;
      if (index === undefined) {
        if (id) byItem.set(id, historyTimeline.length);
        historyTimeline.push(event);
      } else historyTimeline[index] = event;
    }
    if (data.status !== "running") void refreshHistory(historyInspecting ? previous.run_id : undefined, true);
    render();
  } catch {
    // Keep the existing trace visible if a background refresh fails.
  } finally {
    historyMetricPollInFlight = false;
    syncPollingTimers();
  }
}

function clearMonitorForScopeSwitch(): void {
  narrowPickerOpen = false;
  monitorRunMutationSeq++;
  panelRuns = [];
  monitorServerGroups = undefined;
  activeRunsCount = 0;
  otherSessionsRuns = 0;
  resetMonitorSelection(null, null);
}

function applyRunListMetadata(data: ListRunsPayload | CloseRunPayload, configReadSeq?: number): boolean {
  if (Array.isArray(data.active_sessions)) {
    activeSessions = data.active_sessions;
  }
  if ("latest_session_id" in data) {
    latestSessionId = typeof data.latest_session_id === "string" && data.latest_session_id.trim()
      ? data.latest_session_id.trim() : null;
  }
  if ("latest_session_title" in data) {
    latestSessionTitle = typeof data.latest_session_title === "string" && data.latest_session_title.trim()
      ? data.latest_session_title.trim() : null;
  }
  if (typeof data.global_active_runs === "number") {
    globalActiveRuns = data.global_active_runs;
  }
  if (typeof data.total_unclosed_runs === "number") {
    totalUnclosedRuns = data.total_unclosed_runs;
  }
  if (typeof data.closed_24h_count === "number") {
    closed24hCount = data.closed_24h_count;
  }
  if ("max_concurrent_runs" in data && typeof data.max_concurrent_runs === "number") {
    maxConcurrentRuns = data.max_concurrent_runs;
  }
  if (configReadSeq === configMutationSeq && !configWritePending) {
    applyConfigFlags(data as Partial<ConfigFlags>);
  }
  if ("retention_hours" in data && typeof data.retention_hours === "number") {
    retentionHours = data.retention_hours;
  }
  if (isSidecarSurface && autoFollowScope && latestSessionId && latestSessionId !== scopeSessionId) {
    scopeSessionId = latestSessionId;
    scopeSessionTitle = latestSessionTitle ?? activeSessions.find((s) => s.session_id === latestSessionId)?.title ?? null;
    scopeMode = "session";
    // Discard runs belonging to the previous scope before re-fetching for the newly active conversation.
    clearMonitorForScopeSwitch();
    return true;
  }
  if (scopeSessionId) {
    const matched = activeSessions.find((s) => s.session_id === scopeSessionId);
    if (matched?.title) scopeSessionTitle = matched.title;
  }
  if (Array.isArray(data.attention_runs)) attentionRuns = data.attention_runs;
  if (Array.isArray(data.runs)) {
    panelRuns = data.runs;
    monitorServerGroups = data.groups;
  }
  if (typeof data.active_runs === "number") {
    activeRunsCount = data.active_runs;
  } else if (Array.isArray(data.runs)) {
    activeRunsCount = data.runs.filter((r) => r.status === "running").length;
  }
  if (typeof data.global_active_runs !== "number" && scopeMode === "all") {
    globalActiveRuns = activeRunsCount;
  }
  if (typeof data.total_unclosed_runs !== "number" && scopeMode === "all") {
    totalUnclosedRuns = panelRuns.length;
  }
  if (typeof data.other_sessions_runs === "number") {
    otherSessionsRuns = data.other_sessions_runs;
  } else if (scopeMode === "all") {
    otherSessionsRuns = 0;
  }
  return false;
}

function refreshMonitorRuns(force = false): Promise<void> {
  return monitorRefresh.run(() => loadMonitorRuns(force), force ? "queue" : "skip");
}

async function loadMonitorRuns(force: boolean): Promise<void> {
  if (!resourcesActive) return;
  listInFlight = true;
  const configReadSeq = configMutationSeq;
  try {
    const prevSig = computeMonitorSnapshotSig();
    const prevActiveId = activeRunId;
    const listReadSeq = monitorRunMutationSeq;
    const parentSid = activeScopeParentSessionId();
    const res = await callTool("list_runs", {
      status: "all",
      limit: 40,
      include_closed: false,
      ...(parentSid ? { parent_session_id: parentSid } : {}),
    });
    const data = res?.structuredContent as ListRunsPayload | undefined;
    if (!resourcesActive || viewMode !== "panel") return;
    if (res?.isError || !Array.isArray(data?.runs)) {
      throw new Error(extractToolErrorMessage(res, "任务列表接口返回空数据"));
    }
    // 列表请求期间如果发生续接、归档或范围切换，不覆盖较新的本地状态。
    if (listReadSeq !== monitorRunMutationSeq || parentSid !== activeScopeParentSessionId()) return;
    const oldHeadGroup = getMonitorGroups().find((group) => group.head_run_id === activeRunId);
    checkVersionMismatch(data);
    const scopeAutoSwitched = applyRunListMetadata(data, configReadSeq);
    if (scopeAutoSwitched) {
      syncPollingTimers();
      render();
      void refreshMonitorRuns(true);
      return;
    }
    const groups = getMonitorGroups();
    const nextHeadGroup = oldHeadGroup && groups.find((group) => group.thread_group_id === oldHeadGroup.thread_group_id);
    const followedId = nextHeadGroup && oldHeadGroup && nextHeadGroup.head_run_id !== oldHeadGroup.head_run_id
      ? nextHeadGroup.head_run_id : null;

    let focusedChanged = false;
    if (panelRuns.length === 0) {
      if (activeRunId !== null || currentRun !== null || monitorTimeline.length > 0) {
        focusedChanged = true;
      }
      if (focusedChanged) resetMonitorSelection(null, null);
      narrowPickerOpen = false;
    } else if (followedId || !activeRunId || !panelRuns.some((r) => r.run_id === activeRunId)) {
      const nextId = followedId || groupHead(groups[0]).run_id;
      if (force || activeTab === "subagents") {
        await selectRun(nextId, force);
        return;
      }
      resetMonitorSelection(nextId, panelRuns.find((run) => run.run_id === nextId) ?? null);
      focusedChanged = true;
    } else if (force) {
      await selectRun(activeRunId, true);
      return;
    } else if (currentRun && currentRun.run_id === activeRunId) {
      const fresh = panelRuns.find((r) => r.run_id === activeRunId);
      if (
        fresh &&
        !monitorSelectionPending &&
        (fresh.status !== currentRun.status || runRecoverySignature({ ...currentRun, ...fresh }) !== runRecoverySignature(currentRun)) &&
        viewMode === "panel" &&
        activeTab === "subagents"
      ) {
        await selectRun(activeRunId);
        return;
      }
    }

    const nextSig = computeMonitorSnapshotSig();
    const sigChanged = nextSig !== prevSig || activeRunId !== prevActiveId || focusedChanged;
    if ((force || sigChanged) && viewMode === "panel" && activeTab === "subagents") {
      render();
    }
  } catch (err) {
    if (force) throw err;
  } finally {
    listInFlight = false;
    syncTickTimer();
    scheduleNextEventPoll();
    scheduleNextMonitorListRefresh();
  }
}

async function selectRun(runId: string, force = false): Promise<void> {
  if (!resourcesActive) return;
  const listRun = panelRuns.find((r) => r.run_id === runId) ?? null;
  const keepVisibleTrace = force && activeRunId === runId && currentRun?.run_id === runId;
  const token = keepVisibleTrace ? ++selectRunSeq : resetMonitorSelection(runId, listRun);
  monitorSelectionPending = true;
  syncPollingTimers();
  if (viewMode === "inline" || activeTab === "subagents") render();
  try {
    const res = await callTool("get_run_events", { run_id: runId, since_seq: 0 });
    if (force && (res?.isError || (res?.structuredContent as RunSnapshot | undefined)?.run_id !== runId)) {
      throw new Error(extractToolErrorMessage(res, "任务事件接口返回空数据"));
    }
    if (token !== selectRunSeq || activeRunId !== runId) return;
    const data = res?.structuredContent as RunSnapshot | undefined;
    if (!res?.isError && data?.run_id === runId) {
      const previous = keepVisibleTrace ? currentRun : listRun;
      const snapshot = preserveControlCursor(data, previous);
      resetRunTimeline({ ...previous, ...snapshot });
      const idx = panelRuns.findIndex((r) => r.run_id === runId);
      if (idx >= 0) panelRuns[idx] = { ...panelRuns[idx], ...snapshot };
    }
  } catch (err) {
    if (force) throw err;
    // 保留列表摘要；下一次轮询从 0 重新取日志。
  } finally {
    if (token === selectRunSeq && activeRunId === runId) {
      monitorSelectionPending = false;
      syncPollingTimers();
      if (viewMode === "inline" || activeTab === "subagents") render();
    }
  }
}

function applyArchiveResult(data: CloseRunPayload, closedIds: string[]): boolean {
  monitorRunMutationSeq++;
  const closed = new Set(closedIds);
  const switched = applyRunListMetadata({ ...data, runs: (data.runs ?? panelRuns).filter((run) => !closed.has(run.run_id)) });
  if (typeof data.closed_24h_count !== "number") closed24hCount += closed.size;
  newArchiveBadge = true;
  if (panelRuns.length === 0) narrowPickerOpen = false;
  return switched;
}

async function handleCloseRun(runId: string): Promise<void> {
  const closingRun = panelRuns.find((r) => r.run_id === runId);
  const parentSid = activeScopeParentSessionId();
  try {
    const res = await callTool("close_run", { run_id: runId, ...(parentSid ? { parent_session_id: parentSid } : {}) });
    const data = res?.structuredContent as CloseRunPayload | undefined;
    if (res?.isError || !Array.isArray(data?.closed_ids) || !data.closed_ids.includes(runId)) {
      throw new Error(extractToolErrorMessage(res, "服务端未确认关闭任务"));
    }
    if (parentSid !== activeScopeParentSessionId()) {
      if (Array.isArray(data.active_sessions)) activeSessions = data.active_sessions;
      if (typeof data.closed_24h_count === "number") closed24hCount = data.closed_24h_count;
      newArchiveBadge = true;
      void refreshMonitorRuns(true);
    } else if (applyArchiveResult(data, data.closed_ids)) {
      syncPollingTimers();
      render();
      void refreshMonitorRuns(true);
    } else if (!panelRuns.some((r) => r.run_id === activeRunId)) {
      if (panelRuns.length > 0) {
        await selectRun(groupHead(getMonitorGroups()[0]).run_id);
      } else {
        resetMonitorSelection(null, null);
        syncPollingTimers();
        render();
      }
    } else {
      syncPollingTimers();
      render();
    }
    const label = closingRun ? getRunShortTitle(closingRun) : runId;
    showToast(`已关闭「${label}」`, "去历史对话", () => {
      switchTab("history", runId);
    });
  } catch (err) {
    showToast(`关闭标签失败: ${String(err)}`);
  }
}

async function handleCloseAllFinished(): Promise<void> {
  const finishedCount = getMonitorGroups().filter((group) => !groupRunning(group)).length;
  if (finishedCount === 0) {
    showToast("当前没有已完成的子 Agent 需要关闭");
    return;
  }
  const parentSid = activeScopeParentSessionId();
  try {
    const res = await callTool("close_run", { close_all_finished: true, ...(parentSid ? { parent_session_id: parentSid } : {}) });
    const data = res?.structuredContent as CloseRunPayload | undefined;
    if (res?.isError || !Array.isArray(data?.closed_ids) || data.closed_ids.length === 0) {
      throw new Error(extractToolErrorMessage(res, "服务端未确认关闭任何任务"));
    }
    const closedCount = data.closed_ids.length;
    if (parentSid !== activeScopeParentSessionId()) {
      if (Array.isArray(data.active_sessions)) activeSessions = data.active_sessions;
      if (typeof data.closed_24h_count === "number") closed24hCount = data.closed_24h_count;
      newArchiveBadge = true;
      void refreshMonitorRuns(true);
    } else if (applyArchiveResult(data, data.closed_ids)) {
      syncPollingTimers();
      render();
      void refreshMonitorRuns(true);
    } else if (!panelRuns.some((r) => r.run_id === activeRunId)) {
      if (panelRuns.length > 0) {
        await selectRun(groupHead(getMonitorGroups()[0]).run_id);
      } else {
        resetMonitorSelection(null, null);
        syncPollingTimers();
        render();
      }
    } else {
      syncPollingTimers();
      render();
    }
    showToast(`已关闭 ${closedCount} 个已完成任务，仍可查看历史`, "去历史对话", () => {
      switchTab("history");
    });
  } catch (err) {
    showToast(`批量关闭失败: ${String(err)}`);
  }
}

async function handleReopenRun(runId: string): Promise<void> {
  try {
    const res = await callTool("reopen_run", { run_id: runId });
    const run = res?.structuredContent as RunSnapshot | undefined;
    if (res?.isError) throw new Error(extractToolErrorMessage(res, "服务端未确认恢复"));
    activeTab = "subagents";
    if (run?.run_id) {
      monitorRunMutationSeq++;
      revealMonitorRunScope(run);
      panelRuns = [run, ...panelRuns.filter((r) => r.run_id !== run.run_id)];
      activeRunsCount = panelRuns.filter((r) => r.status === "running").length;
      await selectRun(run.run_id);
      showToast(`已将「${getRunShortTitle(run)}」恢复到活跃监控标签栏`);
      void refreshMonitorRuns();
    } else {
      await refreshMonitorRuns();
      await selectRun(runId);
    }
  } catch (err) {
    showToast(`恢复失败: ${String(err)}`);
  }
}

type ConfigFlags = Pick<WorkbenchConfig, "enabled" | "intercept_native_subagents" | "exclude_orchestrator_models">;

function currentConfigFlags(): Required<ConfigFlags> {
  return { enabled: codexEnabled, intercept_native_subagents: interceptNativeSubagents, exclude_orchestrator_models: excludeOrchestratorModels };
}

function applyConfigFlags(flags: ConfigFlags): void {
  codexEnabled = flags.enabled ?? codexEnabled;
  interceptNativeSubagents = flags.intercept_native_subagents ?? interceptNativeSubagents;
  excludeOrchestratorModels = flags.exclude_orchestrator_models ?? excludeOrchestratorModels;
  if (workbenchDraft) Object.assign(workbenchDraft, currentConfigFlags());
}

function beginConfigWrite(): boolean {
  if (!resourcesActive || configWritePending) return false;
  configMutationSeq++;
  batchProbeAbort?.abort();
  if (batchProbeProgress) batchProbeProgress.stopping = true;
  configWritePending = true;
  if (activeTab === "models") syncDraftFromDom();
  return true;
}

function endConfigWrite(): void {
  configWritePending = false;
  // 写入过程中启动的读取也可能观察到旧数据。
  configMutationSeq++;
  render();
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
  render();
  try {
    const res = await callTool(tool, { enabled: nextVal });
    const data = res?.structuredContent as (ConfigFlags & { saved?: WorkbenchConfig }) | undefined;
    if (res?.isError || !data) throw new Error(extractToolErrorMessage(res, "开关服务未返回配置"));
    applyConfigFlags({ [key]: data[key] ?? data.saved?.[key] ?? data.enabled ?? nextVal });
    showToast(successMessages[currentConfigFlags()[key] ? 0 : 1]);
  } catch (err) {
    applyConfigFlags({ [key]: previous });
    showToast(`切换失败: ${String(err)}`);
  } finally {
    if (activeTab === "models") syncDraftFromDom();
    endConfigWrite();
  }
}

function populateHistoryTimelineFromRun(run: RunSnapshot | null): void {
  historyTimelineRunId = run?.run_id ?? null;
  historyTimeline = Array.isArray(run?.events)
    ? run.events.filter((e) => e.kind !== "session" && e.kind !== "turn_done")
    : [];
  historyExpandedCmdIds = new Set();
  for (const ev of historyTimeline) {
    if (
      ev.kind === "command" &&
      typeof ev.item_id === "string" &&
      typeof ev.exit_code === "number" &&
      ev.exit_code !== 0
    ) {
      historyExpandedCmdIds.add(ev.item_id);
    }
  }
  historyGroupOpenOverrides = new Map();
  historySavedScrollTop = 0;
}

function extractToolErrorMessage(res: unknown, fallback: string): string {
  const r = res as { structuredContent?: { error?: unknown }; content?: Array<{ text?: string }> } | undefined;
  const detail = r?.structuredContent?.error;
  if (typeof detail === "string" && detail.trim()) return detail.trim();
  return r?.content?.find((item) => typeof item.text === "string" && item.text.trim())?.text?.trim() || fallback;
}

function refreshHistory(focusRunId?: string, queueIfBusy = false): Promise<void> {
  return historyRefresh.run(() => loadHistory(focusRunId), queueIfBusy ? "queue" : "skip");
}

async function loadHistory(focusRunId?: string): Promise<void> {
  if (!resourcesActive) return;
  const mutation = historyMutationSeq;
  historyLoading = true;
  historyLoadError = null;
  if (!historyPayload && activeTab === "history") {
    render();
  }
  try {
    const res = await callTool("get_history", {
      query: historyQuery,
      filter: historyFilter,
      limit: 80,
    });
    if (!resourcesActive || mutation !== historyMutationSeq) return;
    const data = res?.structuredContent as HistoryPayload | undefined;
    if ((res as { isError?: boolean } | undefined)?.isError || !data) {
      historyLoadError = extractToolErrorMessage(res, "历史对话接口返回空数据");
    } else {
      historyPayload = data;
      if (typeof data.retention_hours === "number") {
        retentionHours = data.retention_hours;
      }
      const sessions = visibleHistorySessions(data, historyFilter);
      if (openSessionIds.size === 0 && sessions.length > 0) {
        openSessionIds.add(sessions[0].session_id);
      }
      if (focusRunId) {
        historySelectedRunId = focusRunId;
        historyInspecting = true;
        const owner = sessions.find((s) => (s.runs || []).some((r) => r.run_id === focusRunId));
        if (owner) openSessionIds.add(owner.session_id);
      }
      const flatRuns = sessions.flatMap((s) => s.runs || []);
      if (!historySelectedRunId || !flatRuns.some((r) => r.run_id === historySelectedRunId)) {
        historySelectedRunId = sessions[0]?.groups[0] ? groupHead(sessions[0].groups[0]).run_id : null;
      }
      if (historySelectedRunId) {
        const target = flatRuns.find((r) => r.run_id === historySelectedRunId) || null;
        if (target && !target.expired) {
          await loadHistoryRunDetail(target.run_id);
          return;
        }
        historySelectedRunDetail = target;
        populateHistoryTimelineFromRun(null);
      } else {
        historySelectedRunDetail = null;
        populateHistoryTimelineFromRun(null);
      }
    }
  } catch (err) {
    historyLoadError = err instanceof Error ? err.message : String(err);
  } finally {
    historyLoading = false;
    syncPollingTimers();
    if (activeTab === "history" && viewMode === "panel") {
      render();
    }
  }
}

async function loadHistoryRunDetail(runId: string): Promise<void> {
  const detailToken = ++historyDetailSeq;
  if (historySelectedRunId !== runId) {
    pendingWriteRetryRunId = null;
    pendingDestroyRunId = null;
  }
  historySelectedRunId = runId;
  const flatRuns = visibleHistorySessions(historyPayload, historyFilter).flatMap((s) => s.runs);
  const summaryRun = flatRuns.find((r) => r.run_id === runId) || null;
  if (historyTimelineRunId !== runId) {
    historySelectedRunDetail = summaryRun;
    populateHistoryTimelineFromRun(null);
  }
  if (summaryRun?.expired) {
    historySelectedRunDetail = summaryRun;
    populateHistoryTimelineFromRun(null);
    if (activeTab === "history" && viewMode === "panel") {
      render();
    }
    return;
  }
  if (activeTab === "history" && viewMode === "panel") render();
  try {
    const res = await callTool("get_run_events", { run_id: runId, since_seq: 0 });
    if (detailToken !== historyDetailSeq || historySelectedRunId !== runId) return;
    const detail = res?.structuredContent as RunSnapshot | undefined;
    if (!res?.isError && detail?.run_id === runId) {
      historySelectedRunDetail = { ...summaryRun, ...detail };
      populateHistoryTimelineFromRun(historySelectedRunDetail);
    } else {
      historySelectedRunDetail = summaryRun;
      populateHistoryTimelineFromRun(summaryRun);
    }
  } catch {
    if (detailToken !== historyDetailSeq || historySelectedRunId !== runId) return;
    historySelectedRunDetail = summaryRun;
    populateHistoryTimelineFromRun(summaryRun);
  }
  if (activeTab === "history" && viewMode === "panel") {
    syncPollingTimers();
    render();
  }
}

function refreshStats(queueIfBusy = false): Promise<void> {
  return statsRefresh.run(loadStats, queueIfBusy ? "queue" : "skip");
}

async function loadStats(): Promise<void> {
  if (!resourcesActive) return;
  statsLoading = true;
  statsLoadError = null;
  if (!statsPayload && activeTab === "stats") {
    render();
  }
  try {
    const res = await callTool("get_stats", { scope: "antigravity", range: statsRange });
    const data = res?.structuredContent as StatsPayload | undefined;
    if ((res as { isError?: boolean } | undefined)?.isError || !data) {
      statsLoadError = extractToolErrorMessage(res, "统计接口返回空数据");
    } else {
      statsPayload = data;
    }
  } catch (err) {
    statsLoadError = err instanceof Error ? err.message : String(err);
  } finally {
    statsLoading = false;
    if (activeTab === "stats" && viewMode === "panel") {
      render();
    }
  }
}

function refreshWorkbenchConfig(keepDraft = false): Promise<void> {
  return configRefresh.run(loadWorkbenchConfig, keepDraft ? "queue" : "join");
}

async function loadWorkbenchConfig(): Promise<void> {
  if (!resourcesActive) return;
  const configReadSeq = configMutationSeq;
  const installReadRevision = cliInstallRevision;
  const oauthReadRevision = privateOAuthRevision;
  const previousOnboarding = workbenchData?.doctor?.onboarding;
  modelsLoading = true;
  modelsLoadError = null;
  if (!workbenchData && activeTab === "models" && viewMode === "panel") {
    render();
  }
  try {
    const res = await callTool("get_workbench_config", { include_hidden: false });
    const data = res?.structuredContent as WorkbenchPayload | undefined;
    if ((res as { isError?: boolean } | undefined)?.isError || !data || !data.workbench_config) {
      modelsLoadError = extractToolErrorMessage(res, "配置服务返回空数据");
    } else {
      if (!resourcesActive) return;
      checkVersionMismatch(data);
      const freshConfig = configReadSeq === configMutationSeq && !configWritePending;
      if (freshConfig || !workbenchData) {
        if (activeTab === "models") syncDraftFromDom();
        const keepDraft = isWorkbenchDirty();
        if (installReadRevision !== cliInstallRevision && workbenchData?.doctor) data.doctor = workbenchData.doctor;
        if (installReadRevision === cliInstallRevision && !cliStarting && data.cli_install) cliInstall = data.cli_install;
        data.models = data.models.map((model) => {
          const cached = workbenchData?.models.find((current) => current.slug === model.slug)?.probe;
          return cached && cached.fingerprint === model.probe?.fingerprint && (cached.checked_at ?? 0) > (model.probe.checked_at ?? 0)
            ? { ...model, probe: cached } : model;
        });
        if (oauthReadRevision !== privateOAuthRevision && workbenchData) data.private_oauth = workbenchData.private_oauth;
        workbenchData = data;
        if (!keepDraft) workbenchDraft = cloneConfig(data.workbench_config);
      }
      if (freshConfig) {
        maxConcurrentRuns = data.max_concurrent_runs || maxConcurrentRuns;
        if (typeof data.retention_hours === "number") retentionHours = data.retention_hours;
      }
      applyConfigFlags(freshConfig ? data : {});
    }
  } catch (err) {
    modelsLoadError = err instanceof Error ? err.message : String(err);
  } finally {
    modelsLoading = false;
    scheduleCliInstallPolling();
    if (viewMode === "panel" && (activeTab === "models" || (activeTab === "subagents" &&
        JSON.stringify(previousOnboarding) !== JSON.stringify(workbenchData?.doctor?.onboarding)))) render();
  }
}

function canUseSettings(): boolean {
  return resourcesActive && !document.hidden && navigator.onLine !== false && viewMode === "panel" && activeTab === "models";
}

function stopCliInstallPolling(): void {
  if (cliInstallPollTimer !== null) window.clearTimeout(cliInstallPollTimer);
  cliInstallPollTimer = null;
}

function suspendSettingsWork(): void {
  settingsSession++;
  cliConfirmOpen = false;
  stopCliInstallPolling();
  if (batchProbeProgress) batchProbeProgress.stopping = true;
  batchProbeAbort?.abort();
}

function scheduleCliInstallPolling(): void {
  stopCliInstallPolling();
  if (!canUseSettings() || cliStarting || cliStatusRequestPending || cliInstall?.status !== "running") return;
  cliInstallPollTimer = window.setTimeout(() => {
    cliInstallPollTimer = null;
    void pollCliInstall();
  }, 1100);
}

function acceptCliInstall(status: CliInstallStatus): void {
  cliInstallRevision++;
  cliInstall = status;
  if (workbenchData) {
    workbenchData.cli_install = status;
    if (status.doctor) workbenchData.doctor = status.doctor;
  }
}

async function pollCliInstall(): Promise<void> {
  if (!canUseSettings() || cliStatusRequestPending || cliStarting) return;
  const session = settingsSession;
  cliStatusRequestPending = true;
  let retry = true;
  try {
    const res = await callTool("get_cli_install_status", {});
    if (!canUseSettings() || session !== settingsSession) return;
    const status = res?.structuredContent as CliInstallStatus | undefined;
    if (res?.isError || !status?.status) throw new Error(extractToolErrorMessage(res, "未收到 CLI 安装状态"));
    acceptCliInstall(status);
    if (status.status === "completed") void refreshWorkbenchConfig(true);
  } catch (err) {
    if (session === settingsSession) {
      retry = false;
      suspendSettingsWork();
      showToast(`无法刷新 CLI 安装状态：${errorText(err)}。请手动刷新。`);
    }
  } finally {
    cliStatusRequestPending = false;
    if (retry) scheduleCliInstallPolling();
    if (canUseSettings()) render();
  }
}

async function installCli(): Promise<void> {
  const onboarding = workbenchData?.doctor?.onboarding;
  if (!canUseSettings() || cliStarting || doctorBusy || cliInstall?.status === "running" || !onboarding?.npm_available ||
      (onboarding.status !== "missing_cli" && onboarding.status !== "outdated_cli")) return;
  if (!cliConfirmOpen) return;
  cliConfirmOpen = false;
  cliStarting = true;
  cliInstallRevision++;
  stopCliInstallPolling();
  render();
  try {
    const res = await callTool("start_cli_install", { confirm: true });
    if (!resourcesActive) return;
    const status = res?.structuredContent as CliInstallStatus | undefined;
    if (res?.isError || !status?.status) throw new Error(extractToolErrorMessage(res, "未收到 CLI 安装状态"));
    acceptCliInstall(status);
    if (status.status === "completed") void refreshWorkbenchConfig(true);
  } catch (err) {
    showToast(`启动 CLI 安装失败：${errorText(err)}`);
  } finally {
    cliStarting = false;
    scheduleCliInstallPolling();
    if (canUseSettings() || (resourcesActive && activeTab === "subagents")) render();
  }
}

async function runDoctorCheck(): Promise<void> {
  if (!canUseSettings() || doctorBusy || cliStarting || cliInstall?.status === "running") return;
  doctorBusy = true;
  render();
  try {
    const res = await callTool("run_doctor", {});
    if (!resourcesActive) return;
    const doctor = res?.structuredContent as DoctorReport | undefined;
    if (res?.isError || !doctor?.checks) throw new Error(extractToolErrorMessage(res, "未收到环境体检结果"));
    if (workbenchData) workbenchData.doctor = doctor;
    showToast(doctor.onboarding?.title ?? "已完成环境体检");
    await refreshWorkbenchConfig(true);
  } catch (err) {
    showToast(`环境体检失败：${errorText(err)}`);
  } finally {
    doctorBusy = false;
    if (resourcesActive && (activeTab === "models" || activeTab === "subagents")) render();
  }
}

async function probeModel(model: CatalogModel): Promise<void> {
  const configReadSeq = configMutationSeq;
  probingModel = model.slug;
  render();
  try {
    const res = await callTool("probe_model_connectivity", {
      model: model.slug, timeout: 25,
    });
    const result = res?.structuredContent as ModelProbeState | undefined;
    if (res?.isError || (result?.status !== "verified" && result?.status !== "failed")) {
      throw new Error(extractToolErrorMessage(res, "未收到有效探测结果"));
    }
    if (!resourcesActive || configReadSeq !== configMutationSeq) return;
    const row = workbenchData?.models.find((item) => item.slug === model.slug);
    if (row && (!row.probe || row.probe.fingerprint === result.fingerprint)) row.probe = result;
    else if (row) void refreshWorkbenchConfig(true);
  } catch (err) {
    // An interrupted request must not cause the rest of the queued probes to fire.
    batchProbeAbort?.abort();
    showToast(`${model.slug} 测试失败：${errorText(err)}`);
  } finally {
    probingModel = null;
    if (canUseSettings()) render();
  }
}

async function toggleBatchProbe(): Promise<void> {
  if (batchProbeAbort) {
    batchProbeAbort.abort();
    if (batchProbeProgress) batchProbeProgress.stopping = true;
    render();
    return;
  }
  if (!canUseSettings() || probingModel || configWritePending || !workbenchData || !workbenchDraft) return;
  const queue = visibleCatalogModels(workbenchData.models, modelSearchQuery).filter((model) =>
    !workbenchDraft!.excluded_models.includes(model.slug) && !(excludeOrchestratorModels && model.orchestrator_excluded));
  if (!queue.length) return;
  const batch = new AbortController();
  batchProbeAbort = batch;
  batchProbeProgress = { done: 0, total: queue.length, stopping: false };
  try {
    for (const model of queue) {
      if (batch.signal.aborted || !canUseSettings()) break;
      if (workbenchDraft?.excluded_models.includes(model.slug)) continue;
      await probeModel(model);
      batchProbeProgress.done++;
      if (canUseSettings()) render();
    }
  } finally {
    batchProbeAbort = null;
    batchProbeProgress = null;
    if (canUseSettings()) render();
  }
}

function paintManualRefreshButton(): void {
  const button = document.querySelector<HTMLButtonElement>("#panel-refresh-btn");
  if (!button) return;
  button.disabled = manualRefreshing;
  button.classList.toggle("is-spinning", manualRefreshing);
  button.setAttribute("aria-busy", String(manualRefreshing));
}

async function handleManualRefresh(): Promise<void> {
  if (manualRefreshing || !resourcesActive) return;
  manualRefreshing = true;
  paintManualRefreshButton();
  const minFeedback = new Promise<void>((resolve) => window.setTimeout(resolve, 260));
  const tab = activeTab;
  const failurePrefix = { subagents: "刷新活跃监控失败", history: "刷新历史对话失败", stats: "刷新统计面板失败", models: "刷新配置失败" }[tab];
  let message: string;
  try {
    if (tab === "subagents") {
      await refreshMonitorRuns(true);
      const groups = getMonitorGroups();
      message = `已刷新活跃监控 (${groups.length} 个线程 | ${groups.filter(groupRunning).length} 运行中)`;
    } else if (tab === "history") {
      await refreshHistory(undefined, true);
      if (historyLoadError) throw new Error(historyLoadError);
      message = `已刷新历史对话 (${historyPayload?.total_runs ?? 0} 条记录)`;
    } else if (tab === "stats") {
      await refreshStats(true);
      if (statsLoadError) throw new Error(statsLoadError);
      message = `已刷新统计面板 (${statsPayload?.range ?? statsRange})`;
    } else {
      const [configResult, statusResult] = await Promise.allSettled([refreshWorkbenchConfig(true), refreshUpdateStatus()]);
      if (modelsLoadError) throw new Error(modelsLoadError);
      if (configResult.status === "rejected") throw configResult.reason;
      if (statusResult.status === "rejected") throw statusResult.reason;
      message = `已刷新模型与配置 (${workbenchData?.visible_models_count ?? 0} 个可用模型)`;
    }
  } catch (err) {
    message = `${failurePrefix}: ${errorText(err)}`;
  } finally {
    await minFeedback;
    manualRefreshing = false;
    paintManualRefreshButton();
  }
  showToast(message);
}

function addRunImage(images: string[], value: string): string[] {
  const path = value.trim();
  if (!path || /^(?:https?:|data:|file:)/i.test(path)) throw new Error("请输入本地图片路径，而不是 URL。");
  if (images.length >= MAX_RUN_IMAGES) throw new Error(`最多只能添加 ${MAX_RUN_IMAGES} 张图片。`);
  if (images.includes(path)) throw new Error("此图片路径已添加。");
  return [...images, path];
}

function revealMonitorRunScope(run: RunSnapshot): void {
  if (activeScopeParentSessionId() && activeScopeParentSessionId() !== run.parent_session_id) {
    scopeMode = "all";
  }
}

function focusTransitionRun(run: RunSnapshot): void {
  activeTab = "subagents";
  narrowPickerOpen = false;
  revealMonitorRunScope(run);
  monitorRunMutationSeq++;
  const oldGroup = getMonitorGroups().find((group) => group.thread_group_id === runThreadId(run));
  panelRuns = [run, ...panelRuns.filter((previous) => previous.run_id !== run.run_id)];
  // 本地先合并新 head，保留截断列表中的总轮数，随后从服务端对账。
  if (run.thread_group_id) {
    const group = buildThreadGroups(panelRuns).find((item) => item.thread_group_id === run.thread_group_id)!;
    const replacement = { ...group, turn_count: Math.max(group.turn_count, oldGroup?.turn_count ?? 0, run.turn_index ?? 1) };
    monitorServerGroups = [...(monitorServerGroups ?? []).filter((item) => item.thread_group_id !== group.thread_group_id), replacement];
  }
  activeRunsCount = panelRuns.filter((item) => item.status === "running").length;
  resetMonitorSelection(run.run_id, run);
  resetRunTimeline(run);
  syncPollingTimers();
  void refreshMonitorRuns(true).catch((err) => showToast(`新轮次已启动，刷新失败: ${errorText(err)}`));
}

async function mutateRunLifecycle(runId: string, pinned?: boolean): Promise<void> {
  const destroy = pinned === undefined;
  if (!resourcesActive || lifecycleBusy || (destroy && pendingDestroyRunId !== runId)) return;
  const scopeAtRequest = activeScopeParentSessionId();
  lifecycleBusy = true;
  render();
  try {
    const res = destroy
      ? await callTool("destroy_run", { run_id: runId, ...(scopeAtRequest ? { parent_session_id: scopeAtRequest } : {}) })
      : await callTool("pin_run", { run_id: runId, pinned });
    const result = res?.structuredContent as (CloseRunPayload & {
      ok: boolean;
      destroyed_ids?: string[];
      group?: ThreadGroupSummary | null;
    }) | undefined;
    if (res?.isError || !result?.ok) throw new Error(extractToolErrorMessage(res, "未能更新会话状态"));
    if (!resourcesActive || viewMode !== "panel") return;
    monitorRunMutationSeq++;
    historyMutationSeq++;
    if (destroy) {
      const removed = new Set(result.destroyed_ids ?? [runId]);
      if (scopeAtRequest === activeScopeParentSessionId()) applyRunListMetadata(result);
      panelRuns = panelRuns.filter((run) => !removed.has(run.run_id));
      if (activeRunId && removed.has(activeRunId)) resetMonitorSelection(null, null);
      if (historyPayload) {
        historyPayload = { ...historyPayload, sessions: historyPayload.sessions.map((session) => ({
          ...session, runs: session.runs.filter((run) => !removed.has(run.run_id)),
        })), total_runs: Math.max(0, historyPayload.total_runs - removed.size) };
      }
      if (historySelectedRunId && removed.has(historySelectedRunId)) {
        historyDetailSeq++;
        historySelectedRunId = historySelectedRunDetail = null;
        historyInspecting = false;
        populateHistoryTimelineFromRun(null);
      }
      pendingDestroyRunId = null;
    }
    const historyFocus = historySelectedRunId ?? undefined;
    render();
    const [monitorResult] = await Promise.allSettled([
      refreshMonitorRuns(true), refreshHistory(historyInspecting ? historyFocus : undefined, true),
    ]);
    const message = destroy ? "会话已销毁，统计数据已保留" : pinned ? "会话已归档保留" : "已取消归档，恢复自动销毁";
    showToast(monitorResult.status === "rejected" || historyLoadError ? `${message}；列表刷新失败，请手动刷新。` : message);
  } catch (err) {
    showToast(`${destroy ? "销毁失败" : "更新归档状态失败"}：${errorText(err)}`);
  } finally {
    lifecycleBusy = false;
    if (activeTab === "history" || activeTab === "subagents") render();
  }
}

function bindRunLifecycle(): void {
  document.querySelectorAll<HTMLButtonElement>("[data-pin-run], [data-destroy-run], [data-confirm-destroy-run], [data-cancel-destroy-run]").forEach((button) => {
    button.addEventListener("click", () => {
      const { pinRun, pinNext, destroyRun, confirmDestroyRun, cancelDestroyRun } = button.dataset;
      if (lifecycleBusy) return;
      if (pinRun) void mutateRunLifecycle(pinRun, pinNext === "1");
      else if (confirmDestroyRun) void mutateRunLifecycle(confirmDestroyRun);
      else {
        pendingDestroyRunId = destroyRun ?? null;
        destroyFromList = button.dataset.destroyFromList === "true";
        render();
        const action = destroyRun ? "confirm-destroy-run" : "destroy-run";
        const id = destroyRun ?? cancelDestroyRun;
        const buttons = Array.from(document.querySelectorAll<HTMLButtonElement>(`[data-${action}]`));
        buttons.find((candidate) => candidate.getAttribute(`data-${action}`) === id && candidate.getClientRects().length)?.focus();
      }
    });
  });
}

function findActionRun(runId: string): RunSnapshot | undefined {
  if (activeTab === "history") {
    if (historySelectedRunDetail?.run_id === runId) return historySelectedRunDetail;
    return visibleHistorySessions(historyPayload, historyFilter).flatMap((session) => session.runs)
      .find((run) => run.run_id === runId);
  }
  return currentRun?.run_id === runId ? currentRun : panelRuns.find((run) => run.run_id === runId);
}

async function submitSteer(run: RunSnapshot, draft: FollowupDraft): Promise<void> {
  const prompt = draft.prompt.trim();
  if (steerSending || followupSending || !prompt || activeRunId !== run.run_id || run.status !== "running" || run.can_steer_live !== true || !run.active_turn_id ||
      (transitionFeedback?.runId === run.run_id && transitionFeedback.reasonCode === "turn_already_completed")) return;
  const sig = JSON.stringify([run.active_turn_id, prompt]);
  const pending = pendingSteerRequestIds.get(run.run_id);
  const reuse = pending?.sig === sig ? pending : null;
  const requestId = reuse ? reuse.requestId : createClientRequestId();
  const expectedControlSeq = reuse ? reuse.expectedControlSeq : (run.control_seq ?? 0);
  pendingSteerRequestIds.set(run.run_id, { sig, requestId, expectedControlSeq });
  steerSending = true;
  transitionFeedback = null;
  render();
  try {
    const res = await callTool("steer_run", {
      run_id: run.run_id, expected_turn_id: run.active_turn_id, prompt,
      request_id: requestId, expected_control_seq: expectedControlSeq,
    });
    const result = res?.structuredContent as SteerRunReceipt | undefined;
    const reason = result?.reason_code;
    const updateControl = (snapshot: RunSnapshot): RunSnapshot => {
      const seq = result?.control_seq;
      const nextEvents = Array.isArray(result?.control_events) ? { control_events: result.control_events } : {};
      if (typeof seq !== "number" || seq < (snapshot.control_seq ?? 0)) return { ...snapshot, ...nextEvents };
      return { ...snapshot, control_seq: seq, ...nextEvents };
    };
    if (result) {
      panelRuns = panelRuns.map((snapshot) => snapshot.run_id === run.run_id ? updateControl(snapshot) : snapshot);
      if (currentRun?.run_id === run.run_id) currentRun = updateControl(currentRun);
    }
    if (result?.disposition === "unknown" || reason === "delivery_unknown") {
      transitionFeedback = { runId: run.run_id, error: "投递状态未知", disposition: "unknown" };
    } else if (reason === "turn_already_completed") {
      pendingSteerRequestIds.delete(run.run_id);
      transitionFeedback = { runId: run.run_id, error: "已拒绝 (本轮已结束)", disposition: "rejected", reasonCode: reason };
    } else if (reason === "control_conflict") {
      pendingSteerRequestIds.delete(run.run_id);
      transitionFeedback = { runId: run.run_id, error: "已拒绝：控制序号已更新，请核对最新事件后重试", disposition: "rejected", reasonCode: reason };
    } else if (result?.disposition === "rejected") {
      pendingSteerRequestIds.delete(run.run_id);
      transitionFeedback = { runId: run.run_id, error: result.error ? `已拒绝：${result.error}` : "已拒绝", disposition: "rejected" };
    } else if (!res?.isError && result?.disposition === "accepted" && result.ok !== false) {
      pendingSteerRequestIds.delete(run.run_id);
      const key = runThreadId(run);
      const stored = followupDrafts.get(key);
      if (stored?.images.length || stored?.imageInput) followupDrafts.set(key, { ...stored, prompt: "" });
      else followupDrafts.delete(key);
      transitionFeedback = { runId: run.run_id, error: "已送达", disposition: "accepted" };
    } else {
      transitionFeedback = { runId: run.run_id, error: "投递状态未知", disposition: "unknown" };
    }
  } catch {
    transitionFeedback = { runId: run.run_id, error: "投递状态未知", disposition: "unknown" };
  } finally {
    steerSending = false;
    render();
    if (activeRunId === run.run_id) void selectRun(run.run_id, true).catch(() => { /* 保留本地回执，等待轮询核对。 */ });
  }
}

async function submitFollowup(run: RunSnapshot, draft: FollowupDraft, fromLateSteer = false): Promise<void> {
  const group = getMonitorGroups().find((item) => item.runs.some((turn) => turn.run_id === run.run_id));
  const prompt = draft.prompt.trim();
  const lateReceipt = transitionFeedback?.runId === run.run_id && transitionFeedback.reasonCode === "turn_already_completed";
  if (followupSending || steerSending || !prompt || activeRunId !== run.run_id ||
      (fromLateSteer ? !lateReceipt : !canFollowup(run, group))) return;
  const images = fromLateSteer ? [] : draft.images;
  const sig = JSON.stringify([prompt, images]);
  const pending = pendingFollowupRequestIds.get(run.run_id);
  const requestId = pending?.sig === sig ? pending.requestId : createClientRequestId();
  pendingFollowupRequestIds.set(run.run_id, { sig, requestId });
  followupSending = true;
  if (!fromLateSteer) transitionFeedback = null;
  render();
  try {
    const res = await callTool("send_followup", {
      run_id: run.run_id, prompt, request_id: requestId,
      ...(images.length ? { images } : {}),
    });
    if (fromLateSteer && activeRunId === run.run_id) await selectRun(run.run_id, true).catch(() => { /* The follow-up receipt is authoritative. */ });
    const result = res?.structuredContent as SendFollowupPayload | undefined;
    if (typeof result?.ok === "boolean") pendingFollowupRequestIds.delete(run.run_id);
    if (result?.ok === false && result.reason_code === "idempotency_conflict") {
      throw new Error(`${result.error} 请再次点击「同线程继续」。`);
    }
    if (res?.isError || result?.ok !== true || !result.run_id) {
      throw new Error(extractToolErrorMessage(res, "服务端未返回新轮次"));
    }
    if (!resourcesActive || viewMode !== "panel") return;
    const { ok: _ok, active_runs, max_concurrent_runs, ...snapshot } = result;
    if (typeof active_runs === "number") globalActiveRuns = active_runs;
    if (typeof max_concurrent_runs === "number") maxConcurrentRuns = max_concurrent_runs;
    followupDrafts.delete(runThreadId(run));
    transitionFeedback = null;
    focusTransitionRun({ origin: run.origin, raw: run.raw, ...snapshot });
    showToast("已在原 Codex 线程发起新轮次");
  } catch (err) {
    transitionFeedback = { runId: run.run_id, error: `同线程继续失败: ${errorText(err)}`, reasonCode: fromLateSteer ? "turn_already_completed" : undefined };
  } finally {
    followupSending = false;
    render();
  }
}

async function submitRetry(runId: string, confirmed: boolean): Promise<void> {
  const run = findActionRun(runId);
  if (retrySending || !run) return;
  const groups = activeTab === "history"
    ? visibleHistorySessions(historyPayload, historyFilter).flatMap((session) => session.groups)
    : getMonitorGroups();
  const group = groups.find((item) => item.runs.some((turn) => turn.run_id === runId));
  if (!canRetry(run, group)) return;
  if (run.mode !== "read-only" && (!confirmed || pendingWriteRetryRunId !== runId)) {
    pendingWriteRetryRunId = runId;
    transitionFeedback = null;
    render();
    return;
  }
  const requestId = pendingRetryRequestIds.get(runId) ?? createClientRequestId();
  pendingRetryRequestIds.set(runId, requestId);
  pendingWriteRetryRunId = null;
  transitionFeedback = null;
  retrySending = true;
  render();
  try {
    const res = await callTool("retry_run", { run_id: runId, request_id: requestId });
    const result = res?.structuredContent as RetryRunPayload | undefined;
    if (typeof result?.ok === "boolean") pendingRetryRequestIds.delete(runId);
    if (result?.ok === false && result.reason_code === "idempotency_conflict") {
      throw new Error(`${result.error} 请再次点击「新任务重试」。`);
    }
    if (res?.isError || result?.ok !== true || !result.run_id) throw new Error(extractToolErrorMessage(res, "服务端未返回重试轮次"));
    if (!resourcesActive || viewMode !== "panel") return;
    focusTransitionRun(result);
    showToast("已发起新任务重试");
  } catch (err) {
    transitionFeedback = { runId, error: `新任务重试失败: ${errorText(err)}` };
  } finally {
    retrySending = false;
    render();
  }
}

function bindSteer(): void {
  const form = document.querySelector<HTMLFormElement>("[data-steer-form]");
  const runId = form?.dataset.steerForm;
  const run = runId ? findActionRun(runId) : undefined;
  if (!form || !run) return;
  const key = runThreadId(run);
  const prompt = form.querySelector<HTMLInputElement>("[data-steer-input]");
  if (!prompt) return;
  prompt.addEventListener("input", () => {
    const draft = followupDrafts.get(key) ?? { prompt: "", images: [] };
    followupDrafts.set(key, { ...draft, prompt: prompt.value });
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const draft = followupDrafts.get(key) ?? { prompt: prompt.value, images: [] };
    const next = { ...draft, prompt: prompt.value };
    followupDrafts.set(key, next);
    void submitSteer(run, next);
  });
}

function bindFollowup(): void {
  const form = document.querySelector<HTMLFormElement>("[data-followup-form]");
  const runId = form?.dataset.followupForm;
  const run = runId ? findActionRun(runId) : undefined;
  if (!form || !run) return;
  const key = runThreadId(run);
  const saveDraft = (update: Partial<FollowupDraft>) => {
    const draft = followupDrafts.get(key) ?? { prompt: "", images: [] };
    const next = { ...draft, ...update };
    followupDrafts.set(key, next);
    return next;
  };
  const prompt = form.querySelector<HTMLInputElement>("[data-followup-input]")!;
  prompt.addEventListener("input", () => saveDraft({ prompt: prompt.value }));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    void submitFollowup(run, saveDraft({ prompt: prompt.value }));
  });
  const imageInput = form.querySelector<HTMLInputElement>("#followup-image-input");
  imageInput?.addEventListener("input", () => saveDraft({ imageInput: imageInput.value }));
  document.getElementById("followup-toggle-images")?.addEventListener("click", () => {
    const draft = saveDraft({ imagesOpen: !followupDrafts.get(key)?.imagesOpen });
    render();
    if (draft.imagesOpen) document.getElementById("followup-image-input")?.focus();
  });
  const addImage = () => {
    if (followupSending || !imageInput?.value.trim()) return;
    try {
      saveDraft({ images: addRunImage(followupDrafts.get(key)?.images ?? [], imageInput.value), imageInput: "" });
      transitionFeedback = null;
    } catch (err) {
      transitionFeedback = { runId: run.run_id, error: errorText(err) };
    }
    render();
    document.getElementById("followup-image-input")?.focus();
  };
  document.getElementById("followup-add-image")?.addEventListener("click", addImage);
  imageInput?.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing) return;
    event.preventDefault();
    addImage();
  });
  form.querySelectorAll<HTMLElement>("[data-followup-del-image]").forEach((button) => {
    button.addEventListener("click", () => {
      saveDraft({ images: (followupDrafts.get(key)?.images ?? []).filter((_, index) => index !== Number(button.dataset.followupDelImage)) });
      render();
      document.getElementById("followup-image-input")?.focus();
    });
  });
}

type UpdateCheckArgs = {
  force?: boolean;
  channel?: "auto" | "release" | "main";
  dismiss_version?: string;
};

function getUpdateViewState() {
  return {
    check: updateCheck,
    status: updateStatus,
    pluginVersion: workbenchData?.plugin_version ?? UI_VERSION,
    pluginCommit: workbenchData?.disk_commit,
    checking: updateChecking,
    starting: updateStarting,
    error: updateStartError || updateCheckError || updateStatusError,
  };
}

async function checkForUpdates(args: UpdateCheckArgs, announce = false): Promise<void> {
  if (!resourcesActive || viewMode !== "panel") return;
  const seq = ++updateCheckSeq;
  updateChecking = true;
  updateCheckError = null;
  renderUpdateUi();
  try {
    const res = await callTool("check_for_updates", { ...args, respect_auto_check: args.force === false });
    if (seq !== updateCheckSeq || !resourcesActive || viewMode !== "panel") return;
    const data = res?.structuredContent as UpdateCheckPayload | undefined;
    if (res?.isError || !data?.ok) throw new Error(data?.error || extractToolErrorMessage(res, "更新检查未返回有效结果"));
    updateCheck = data;
    if (announce) {
      const label = remoteUpdateLabel(data);
      showToast(updateComparisonWarning(data) ?? (args.dismiss_version ? "已忽略此版本" : data.update_available
        ? `发现更新${label ? `: ${label}` : ""}` : "当前已是最新版本"));
    }
  } catch (err) {
    if (seq !== updateCheckSeq || !resourcesActive || viewMode !== "panel") return;
    updateCheckError = `${args.dismiss_version ? "忽略版本失败" : "检查更新失败"}: ${errorText(err)}`;
    if (announce) showToast(updateCheckError);
  } finally {
    if (seq === updateCheckSeq) {
      updateChecking = false;
      renderUpdateUi();
    }
  }
}

function stopUpdatePolling(): void {
  if (updatePollTimer !== null) window.clearTimeout(updatePollTimer);
  updatePollTimer = null;
}

function scheduleUpdatePolling(): void {
  if (!resourcesActive || viewMode !== "panel" || document.hidden || !isUpdateRunning(updateStatus)) {
    stopUpdatePolling();
    return;
  }
  if (updatePollTimer !== null || updateStarting || updateStatusRequest) return;
  updatePollTimer = window.setTimeout(() => {
    updatePollTimer = null;
    if (!resourcesActive || viewMode !== "panel" || document.hidden || !isUpdateRunning(updateStatus)) return;
    void refreshUpdateStatus().catch(() => { /* 状态卡显示错误，下一次轮询重试。 */ });
  }, 1500);
}

function applyUpdateStatus(status: UpdateStatusPayload, fromStart = false): void {
  const wasRunning = isUpdateRunning(updateStatus);
  updateStatus = status;
  if (status.check?.ok && (fromStart || !updateCheck)) updateCheck = status.check;
  if (!isUpdateRunning(status)) stopUpdatePolling();
  if ((wasRunning || fromStart) && (status.status === "completed" || status.status === "failed")) {
    showToast(status.status === "completed"
      ? `插件更新完成。${MCP_REFRESH_GUIDANCE}`
      : `插件更新失败: ${status.error || status.message || status.phase_label}`);
    void checkForUpdates({ force: true, channel: status.channel ?? updateCheck?.channel ?? "auto" });
  }
  renderUpdateUi();
}

function refreshUpdateStatus(): Promise<void> {
  if (!resourcesActive || viewMode !== "panel") return Promise.resolve();
  if (updateStatusRequest) return updateStatusRequest;
  const seq = updateStatusSeq;
  const request = Promise.resolve().then(async () => {
    const res = await callTool("get_update_status", {});
    const data = res?.structuredContent as UpdateStatusPayload | undefined;
    if (res?.isError || !data?.status) throw new Error(extractToolErrorMessage(res, "更新状态接口返回空数据"));
    if (seq !== updateStatusSeq || !resourcesActive || viewMode !== "panel" || updateStarting) return;
    checkVersionMismatch(data);
    updateStatusError = null;
    applyUpdateStatus(data);
  }).catch((err) => {
    if (seq === updateStatusSeq && resourcesActive && viewMode === "panel" && !updateStarting) {
      updateStatusError = `获取更新状态失败: ${errorText(err)}`;
      renderUpdateUi();
    }
    throw err;
  }).finally(() => {
    if (updateStatusRequest === request) updateStatusRequest = null;
    scheduleUpdatePolling();
  });
  updateStatusRequest = request;
  return request;
}

async function startPluginUpdate(): Promise<void> {
  if (!resourcesActive || updateStarting || updateChecking || isUpdateRunning(updateStatus) || updateBlockReason(getUpdateViewState())) return;
  const lifecycle = updateLifecycleSeq;
  updateStarting = true;
  updateStatusSeq++;
  stopUpdatePolling();
  updateStartError = updateStatusError = null;
  renderUpdateUi();
  try {
    const channel = updateCheck?.channel ?? "auto";
    const expectedVersion = updateCheck?.latest_id || updateCheck?.remote_version;
    const res = await callTool("start_plugin_update", { channel, ...(expectedVersion ? { expected_version: expectedVersion } : {}) });
    if (lifecycle !== updateLifecycleSeq || !resourcesActive || viewMode !== "panel") return;
    const data = res?.structuredContent as UpdateStatusPayload | undefined;
    if (res?.isError || !data?.status) throw new Error(data?.error || extractToolErrorMessage(res, "服务端未返回更新阶段"));
    applyUpdateStatus(data, true);
  } catch (err) {
    if (lifecycle !== updateLifecycleSeq || !resourcesActive || viewMode !== "panel") return;
    updateStartError = `启动更新失败: ${errorText(err)}`;
    showToast(updateStartError);
  } finally {
    if (lifecycle === updateLifecycleSeq) {
      updateStarting = false;
      updateStatusSeq++;
      renderUpdateUi();
      scheduleUpdatePolling();
    }
  }
}

function hasUpdateNotice(): boolean {
  return Boolean(updateCheck?.update_available && !updateCheck.is_dismissed && updateStatus?.status !== "completed");
}

function renderUpdateBanner(): string {
  if (!hasUpdateNotice() || !updateCheck) return "";
  const label = remoteUpdateLabel(updateCheck);
  const blocked = updateBlockReason(getUpdateViewState());
  const busy = updateChecking || updateStarting || isUpdateRunning(updateStatus);
  return `<div class="update-banner">
    <span>发现新版本${label ? ` ${escapeHtml(label)}` : ""}</span>
    <div class="update-banner-actions">
      <button type="button" id="banner-update-now-btn" class="btn btn-primary btn-sm"${busy || blocked ? " disabled" : ""}${blocked ? ` title="${escapeHtml(blocked)}"` : ""}>立即更新</button>
      <button type="button" id="banner-update-detail-btn" class="btn btn-sm">查看详情</button>
      <button type="button" id="banner-update-dismiss-btn" class="link-btn"${!updateCheck.latest_id || busy ? " disabled" : ""}>忽略</button>
    </div>
  </div>`;
}

function bindUpdateActions(container: ParentNode): void {
  container.querySelectorAll<HTMLAnchorElement>("#plugin-update-release-link").forEach((link) => {
    link.addEventListener("click", (event) => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
      void openExternalUrl(link.href).catch((err) => showToast(`打开 GitHub 链接失败: ${errorText(err)}`));
    });
  });
  container.querySelector("#check-updates-btn")?.addEventListener("click", () => {
    void checkForUpdates({ force: true, channel: "auto" }, true);
  });
  container.querySelector("#check-main-updates-btn")?.addEventListener("click", () => {
    void checkForUpdates({ force: true, channel: "main" }, true);
  });
  for (const button of container.querySelectorAll("#start-update-btn, #banner-update-now-btn")) {
    button.addEventListener("click", () => void startPluginUpdate());
  }
  container.querySelector("#banner-update-detail-btn")?.addEventListener("click", () => {
    if (activeTab !== "models") switchTab("models");
    document.getElementById("plugin-update-card")?.scrollIntoView({ block: "nearest" });
  });
  container.querySelector("#banner-update-dismiss-btn")?.addEventListener("click", () => {
    const latestId = updateCheck?.latest_id;
    if (latestId) void checkForUpdates({ dismiss_version: latestId }, true);
  });
}

const updateMarkup = new WeakMap<Element, string>();

function renderUpdateUi(): void {
  if (!resourcesActive || viewMode !== "panel") return;
  // 仅替换更新区域，不打断正在编辑的配置或对话草稿。
  const focused = document.activeElement as HTMLElement | null;
  const notice = hasUpdateNotice();
  document.querySelectorAll<HTMLElement>(".badge-dot.is-update").forEach((dot) => { dot.hidden = !notice; });
  const bannerRegion = document.getElementById("panel-update-region");
  if (bannerRegion) {
    const html = renderUpdateBanner();
    if (html !== updateMarkup.get(bannerRegion)) {
      bannerRegion.innerHTML = html;
      updateMarkup.set(bannerRegion, html);
      bindUpdateActions(bannerRegion);
    }
  }
  const card = document.getElementById("plugin-update-card");
  if (card) {
    const autoCheckUpdates = workbenchDraft ? workbenchDraft.mapping.auto_check_updates !== false : undefined;
    const html = renderUpdateCard(getUpdateViewState(), autoCheckUpdates);
    if (html !== updateMarkup.get(card)) {
      const previousOptions = card.querySelector<HTMLDetailsElement>("#plugin-update-options");
      const optionsOpen = Boolean(previousOptions?.open);
      card.outerHTML = html;
      const newCard = document.getElementById("plugin-update-card");
      if (newCard) {
        updateMarkup.set(newCard, html);
        bindUpdateActions(newCard);
        const options = newCard.querySelector<HTMLDetailsElement>("#plugin-update-options");
        if (options) options.open = optionsOpen;
      }
    }
  }
  if (focused?.id && !focused.isConnected) document.getElementById(focused.id)?.focus({ preventScroll: true });
}

function syncDraftFromDom(): void {
  if (!workbenchDraft) return;
  const val = (id: string) =>
    (document.getElementById(id) as HTMLInputElement | HTMLSelectElement | null)?.value ?? "";
  const checked = (id: string) =>
    Boolean((document.getElementById(id) as HTMLInputElement | null)?.checked);

  if (document.getElementById("cfg-auto-check-updates")) {
    workbenchDraft.mapping.auto_check_updates = checked("cfg-auto-check-updates");
  }

  if (document.getElementById("cfg-def-model")) {
    workbenchDraft.defaults.provider = val("cfg-def-provider").trim() || null;
    workbenchDraft.defaults.model = val("cfg-def-model").trim() || null;
    workbenchDraft.defaults.effort = val("cfg-def-effort").trim() || null;
    const cm = val("cfg-def-config-mode");
    if (cm === "isolated" || cm === "profile" || cm === "inherit") {
      workbenchDraft.defaults.config_mode = cm;
    }

    const storageMode = val("cfg-map-storage-mode");
    workbenchDraft.mapping.subagent_storage_mode = storageMode === "shared" ? "shared" : "private";

    const catMode = val("cfg-map-catalog-mode");
    if (catMode === "auto" || catMode === "custom" || catMode === "off") {
      workbenchDraft.mapping.catalog_mode = catMode;
    }
    workbenchDraft.mapping.catalog_path_override = val("cfg-map-catalog-path").trim() || null;
    if (document.getElementById("cfg-map-include-cache")) {
      workbenchDraft.mapping.include_models_cache = checked("cfg-map-include-cache");
    }
    const ep = val("cfg-map-effort-policy");
    if (ep === "clamp_with_warning" || ep === "passthrough") {
      workbenchDraft.mapping.effort_policy = ep;
    }
    const cwp = val("cfg-map-cw-policy");
    if (cwp === "same_model_only" || cwp === "always_forward" || cwp === "never_forward") {
      workbenchDraft.mapping.context_window_policy = cwp;
    }
    workbenchDraft.mapping.extra_whitelist_keys = val("cfg-map-extra-keys")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    workbenchDraft.mapping.native_passthrough_subagents = val("cfg-map-passthrough-subagents")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);

    const forwarded = new Set(workbenchDraft.mapping.forwarded_mcp_servers);
    document.querySelectorAll<HTMLInputElement>("[data-forward-mcp]").forEach((cb) => {
      const id = cb.dataset.forwardMcp;
      if (!id) return;
      if (cb.checked) forwarded.add(id);
      else forwarded.delete(id);
    });
    workbenchDraft.mapping.forwarded_mcp_servers = [...forwarded];

    const mc = parseInt(val("cfg-map-max-conc"), 10);
    if (!Number.isNaN(mc) && mc >= 1 && mc <= 20) {
      workbenchDraft.mapping.max_concurrent_runs = mc;
    }
    const rh = parseInt(val("cfg-map-retention-hours"), 10);
    if (!Number.isNaN(rh)) {
      workbenchDraft.mapping.retention_hours = Math.max(1, Math.min(168, rh));
    }
    const timeout = (id: string) => Math.min(86400, Math.max(0, Number.parseInt(val(id), 10) || 0));
    workbenchDraft.mapping.worker_timeout_sec = timeout("cfg-map-worker-timeout");
    workbenchDraft.mapping.idle_timeout_sec = timeout("cfg-map-idle-timeout");
    workbenchDraft.mapping.allow_nested_subagents = checked("cfg-map-allow-nested");
  }

  document.querySelectorAll<HTMLInputElement | HTMLSelectElement>("[data-preset-field]").forEach((el) => {
    const pname = el.getAttribute("data-preset-name");
    const field = el.getAttribute("data-preset-field");
    if (el.disabled || !pname || !field || !workbenchDraft?.presets[pname]) return;
    const v = el.value.trim();
    if (field === "model") workbenchDraft.presets[pname].model = v || null;
    else if (field === "provider") workbenchDraft.presets[pname].provider = v || null;
    else if (field === "effort") workbenchDraft.presets[pname].effort = v || null;
    else if (field === "mode" && (v === "write" || v === "read-only")) {
      workbenchDraft.presets[pname].mode = v;
    }
  });
}

function buildFileUri(filePath: string, cwd: string): string {
  const normalizeWindows = (path: string) => path.replace(/\\/g, "/")
    .replace(/^\/\/\?\/UNC\//i, "//")
    .replace(/^\/\/\?\/(?=[A-Za-z]:\/)/, "");
  const isPosix = (path: string) => path.startsWith("/") && !path.startsWith("//");
  const absolute = (path: string) => path.startsWith("/") || /^[A-Za-z]:\//.test(path);
  let path = isPosix(filePath) ? filePath : normalizeWindows(filePath);
  if (!absolute(path)) {
    const base = isPosix(cwd) ? cwd : normalizeWindows(cwd);
    const relative = isPosix(cwd) ? filePath : path;
    path = `${base.replace(/\/+$/, "")}/${relative}`;
  }

  // UNC 的服务名是 URI authority；其余路径按段编码，不编码分隔符。
  const encodePath = (part: string) => part.split("/").map(encodeURIComponent).join("/");
  const unc = /^\/\/([^/]+)(\/[^/]+.*)$/.exec(path);
  if (unc) return `file://${encodeURIComponent(unc[1])}${encodePath(unc[2])}`;
  const drive = /^([A-Za-z]:)(\/.*)$/.exec(path);
  if (drive) return `file:///${drive[1]}${encodePath(drive[2])}`;
  return `file://${path.startsWith("/") ? "" : "/"}${encodePath(path)}`;
}

async function openFileInAuxPane(filePath: string): Promise<void> {
  const cwd = (activeTab === "history" ? historySelectedRunDetail?.cwd : currentRun?.cwd) || ".";
  try {
    if (!isSidecarSurface) {
      const uri = buildFileUri(filePath, cwd);
      // Antigravity 的宿主扩展不在 SDK 的标准请求联合类型内。
      const request = { method: "com.google.antigravity/toggle-aux-pane", params: { tabType: "fileView", uri } };
      const result = await app.request(request as unknown as Parameters<typeof app.request>[0], AuxPaneResponseSchema);
      if (!result?.isError) return;
    }
  } catch {
    // 宿主不支持文件面板时，降级为复制原始路径。
  }
  try {
    await navigator.clipboard.writeText(filePath);
    showToast(`已复制路径: ${filePath}`);
  } catch {
    showToast(`复制路径失败: ${filePath}`);
  }
}

function switchTab(tab: PanelTab, focusHistoryRunId?: string): void {
  if (activeTab === "models") {
    syncDraftFromDom();
    if (tab !== "models") suspendSettingsWork();
  }
  const wasMonitoring = activeTab === "subagents";
  pendingWriteRetryRunId = null;
  pendingDestroyRunId = null;
  activeTab = tab;
  if (tab !== "subagents") narrowPickerOpen = false;
  if (tab === "history") {
    newArchiveBadge = false;
    historyInspecting = Boolean(focusHistoryRunId);
  }
  if (tab === "subagents" && !wasMonitoring && activeRunId) {
    void selectRun(activeRunId);
    void refreshMonitorRuns();
    return;
  }
  syncPollingTimers();
  render();
  if (tab === "subagents") void refreshMonitorRuns();
  else if (tab === "history") void refreshHistory(focusHistoryRunId, true);
  else if (tab === "stats") void refreshStats(true);
  else if (tab === "models") void refreshWorkbenchConfig();
}

function getMonitorTraceViewState(): TraceViewState {
  return {
    timelineEntries: monitorTimeline,
    timelineRunId: activeRunId,
    expandedCmdIds: monitorExpandedCmdIds,
    groupOpenOverrides: monitorGroupOpenOverrides,
    traceExpandedOverrides,
    promptExpandedIds,
    provenanceExpandedIds,
    controlEventsCollapsedIds,
    expandedControlPreviewKeys,
    followupDrafts,
    retrySending,
    pendingWriteRetryRunId,
    pendingDestroyRunId,
    destroyFromList,
    lifecycleBusy,
    transitionFeedback,
    followupSending,
    steerSending,
    userPinnedToBottom: monitorUserPinnedToBottom,
    canSendMessage: canSendMessage(),
    retentionHours,
    actionFeedback,
    diffPreviewByRunId,
  };
}

function getHistoryTraceViewState(): TraceViewState {
  return {
    timelineEntries: historyTimeline,
    timelineRunId: historyTimelineRunId,
    expandedCmdIds: historyExpandedCmdIds,
    groupOpenOverrides: historyGroupOpenOverrides,
    traceExpandedOverrides,
    promptExpandedIds,
    provenanceExpandedIds,
    controlEventsCollapsedIds,
    expandedControlPreviewKeys,
    followupDrafts,
    retrySending,
    pendingWriteRetryRunId,
    pendingDestroyRunId,
    destroyFromList,
    lifecycleBusy,
    transitionFeedback,
    followupSending: false,
    steerSending: false,
    userPinnedToBottom: false,
    canSendMessage: false,
    retentionHours,
    actionFeedback: null,
    diffPreviewByRunId,
  };
}

function setupPopoverAndInterestSupport(): void {
  if (popoverHintFallbackBound) return;
  popoverHintFallbackBound = true;
  const probe = document.createElement("div");
  probe.popover = "hint";
  if (probe.popover !== "hint") {
    document.addEventListener(
      "beforetoggle",
      (ev) => {
        const target = ev.target as HTMLElement | null;
        if (!target || !target.getAttribute) return;
        const isToggletip =
          target.getAttribute("popover") === "hint" &&
          document.querySelector(`[popovertarget="${CSS.escape(target.id)}"]`);
        if ((ev as ToggleEvent).newState === "open" && isToggletip) {
          target.popover = "auto";
        }
      },
      true,
    );
  }

  document.addEventListener(
    "toggle",
    (ev) => {
      const pop = ev.target as HTMLElement | null;
      if (!pop || !pop.id) return;
      const triggers = document.querySelectorAll(
        `[interestfor="${CSS.escape(pop.id)}"][popovertarget]`,
      );
      const isOpen = (ev as ToggleEvent).newState === "open";
      triggers.forEach((btn) => {
        btn.setAttribute("aria-expanded", isOpen ? "true" : "false");
      });
    },
    true,
  );
}

function positionTipFallback(trigger: HTMLElement, tip: HTMLElement): void {
  if (typeof CSS !== "undefined" && CSS.supports && CSS.supports("position-area: block-end")) {
    return;
  }
  const rect = trigger.getBoundingClientRect();
  const tipW = Math.min(280, window.innerWidth - 24);
  tip.style.position = "fixed";
  tip.style.margin = "0";
  tip.style.inset = "auto";
  tip.style.maxWidth = `${tipW}px`;
  const left = Math.min(Math.max(12, rect.left - 8), window.innerWidth - tipW - 12);
  let top = rect.bottom + 6;
  if (top + 120 > window.innerHeight) {
    top = Math.max(12, rect.top - 116);
  }
  tip.style.left = `${left}px`;
  tip.style.top = `${top}px`;
}

function wireHelpTips(container: HTMLElement): void {
  const supportsInterest = "interestForElement" in HTMLButtonElement.prototype;
  container.querySelectorAll<HTMLElement>("[interestfor]").forEach((trigger) => {
    const tipId = trigger.getAttribute("interestfor");
    if (!tipId) return;
    const tip = document.getElementById(tipId) as (HTMLElement & {
      showPopover?: () => void;
      hidePopover?: () => void;
      _hoverWired?: boolean;
    }) | null;
    if (!tip) return;
    if (!trigger.hasAttribute("aria-expanded")) {
      trigger.setAttribute("aria-expanded", "false");
    }
    if (supportsInterest) return;

    const openTip = () => {
      if (!resourcesActive) return;
      if (interestCloseTimer !== null) {
        window.clearTimeout(interestCloseTimer);
        interestCloseTimer = null;
      }
      if (interestOpenTimer !== null) window.clearTimeout(interestOpenTimer);
      const delay = interestPolyfillActiveTip ? 0 : 120;
      interestOpenTimer = window.setTimeout(() => {
        if (interestPolyfillActiveTip && interestPolyfillActiveTip !== tip) {
          try {
            (interestPolyfillActiveTip as { hidePopover?: () => void }).hidePopover?.();
          } catch {
            // Ignore
          }
        }
        positionTipFallback(trigger, tip);
        try {
          if (typeof tip.showPopover === "function") tip.showPopover();
          else tip.classList.add(":popover-open");
        } catch {
          // Ignore
        }
        trigger.classList.add("interest-source");
        tip.classList.add("interest-target");
        interestPolyfillActiveTip = tip;
      }, delay);
    };

    const scheduleClose = () => {
      if (!resourcesActive) return;
      if (interestOpenTimer !== null) {
        window.clearTimeout(interestOpenTimer);
        interestOpenTimer = null;
      }
      if (interestCloseTimer !== null) window.clearTimeout(interestCloseTimer);
      interestCloseTimer = window.setTimeout(() => {
        try {
          if (typeof tip.hidePopover === "function") tip.hidePopover();
          else tip.classList.remove(":popover-open");
        } catch {
          // Ignore
        }
        trigger.classList.remove("interest-source");
        tip.classList.remove("interest-target");
        if (interestPolyfillActiveTip === tip) interestPolyfillActiveTip = null;
      }, 160);
    };

    trigger.addEventListener("mouseenter", openTip);
    trigger.addEventListener("focus", openTip);
    trigger.addEventListener("mouseleave", scheduleClose);
    trigger.addEventListener("blur", scheduleClose);
    trigger.addEventListener("click", () => {
      positionTipFallback(trigger, tip);
    });

    if (!tip._hoverWired) {
      tip._hoverWired = true;
      tip.addEventListener("mouseenter", () => {
        if (interestCloseTimer !== null) {
          window.clearTimeout(interestCloseTimer);
          interestCloseTimer = null;
        }
      });
      tip.addEventListener("mouseleave", scheduleClose);
    }
  });
}

function disconnectAllTablistObservers(): void {
  for (const obs of tablistObservers.values()) {
    obs.disconnect();
  }
  tablistObservers.clear();
}

function attachTablistOverflowHints(tablist: HTMLElement | null): void {
  if (!tablist) return;
  const key = tablist.id || "__default__";
  const prev = tablistObservers.get(key);
  if (prev) {
    prev.disconnect();
    tablistObservers.delete(key);
  }
  if (typeof CSS !== "undefined" && CSS.supports && CSS.supports("animation-timeline", "scroll()")) {
    return;
  }
  const first = tablist.firstElementChild;
  const last = tablist.lastElementChild;
  if (!first || !last) {
    tablist.classList.remove("more-start", "more-end");
    return;
  }
  const observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (entry.target === first) {
          tablist.classList.toggle("more-start", entry.intersectionRatio < 1);
        }
        if (entry.target === last) {
          tablist.classList.toggle("more-end", entry.intersectionRatio < 1);
        }
      }
    },
    { root: tablist, threshold: 1, rootMargin: "1px" },
  );
  observer.observe(first);
  observer.observe(last);
  tablistObservers.set(key, observer);
}

function setNarrowPickerOpen(open: boolean, restoreFocus = false): void {
  const picker = document.getElementById("narrow-agent-picker-btn");
  const popover = document.getElementById("narrow-agent-popover");
  if (!picker || !popover) return;
  narrowPickerOpen = open;
  picker.setAttribute("aria-expanded", String(open));
  popover.hidden = !open;
  if (open) {
    popover.querySelector<HTMLElement>('[role="option"][aria-selected="true"]')?.focus();
  } else if (restoreFocus) {
    picker.focus();
  }
}

function render(): void {
  if (!resourcesActive) return;
  const root = document.getElementById("root");
  if (!root) return;

  const wasFocused = document.activeElement as HTMLElement | null;
  const configRoot = root.querySelector<HTMLElement>(".config-view-root");
  const configScroll = configRoot?.scrollTop ?? 0;
  const detailKeys = (pane: HTMLElement | null) => Array.from(pane?.querySelectorAll<HTMLDetailsElement>("details") ?? []);
  const detailKey = (detail: HTMLDetailsElement) => detail.id || detail.dataset.presetEditor || (detail.classList.contains("advanced-cfg") ? "advanced-cfg" : "");
  const openSettingsDetails = new Set(detailKeys(configRoot ?? null).filter((detail) => detail.open).map(detailKey));
  const customInputIds = ["new-cm-slug", "new-cm-provider", "new-cm-efforts"];
  const customInputValues = customInputIds.map((id) => configRoot?.querySelector<HTMLInputElement>(`#${id}`)?.value);
  const sessionListScroll = root.querySelector<HTMLElement>("#session-accordion")?.scrollTop ?? 0;
  const cliLog = configRoot?.querySelector<HTMLElement>(".cli-log pre");
  const cliLogOffset = cliLog ? cliLog.scrollHeight - cliLog.scrollTop - cliLog.clientHeight : 0;
  const settingsPreset = wasFocused?.closest<HTMLDetailsElement>("[data-preset-editor]")?.dataset.presetEditor;
  const settingsPresetField = wasFocused?.dataset.presetField;
  const configFocus = wasFocused && configRoot?.contains(wasFocused) ? wasFocused.id : "";
  const configSelection = configFocus && wasFocused instanceof HTMLInputElement
    ? [wasFocused.selectionStart, wasFocused.selectionEnd] : null;
  const turnStripFocus = wasFocused?.closest(".turn-strip") instanceof HTMLElement;
  const followupFocus = wasFocused?.closest("[data-followup-form], [data-steer-form]") ? wasFocused.id : "";
  const followupSelection = followupFocus && wasFocused instanceof HTMLInputElement
    ? [wasFocused.selectionStart, wasFocused.selectionEnd] : null;
  const switcherFocusId = wasFocused?.closest(".narrow-agent-switcher-bar") ? wasFocused.id : "";
  const wideTabFocusId = wasFocused?.closest("#wide-agent-tablist") ? wasFocused.id : "";
  const pickerScroll = document.getElementById("narrow-agent-popover")?.scrollTop ?? 0;
  const existingBox = document.getElementById("timeline-box");
  const trace = existingBox?.closest<HTMLElement>(".trace-shell");
  const openPreviews = new Set(Array.from(trace?.querySelectorAll<HTMLDetailsElement>("[data-live-preview][open]") ?? [], (detail) => detail.dataset.livePreview));
  const restorePreviews = () => {
    const next = root.querySelector<HTMLElement>(".trace-shell");
    if (!next || next.dataset.traceRun !== trace?.dataset.traceRun || next.dataset.traceMode !== trace?.dataset.traceMode) return;
    next.querySelectorAll<HTMLDetailsElement>("[data-live-preview]").forEach((detail) => { detail.open = openPreviews.has(detail.dataset.livePreview); });
  };
  if (existingBox && trace) {
    if (trace.dataset.traceMode === "history" && trace.dataset.traceRun === historySelectedRunId) {
      historySavedScrollTop = existingBox.scrollTop;
    } else if (trace.dataset.traceMode === "monitor" && trace.dataset.traceRun === activeRunId) {
      monitorSavedScrollTop = existingBox.scrollTop;
      monitorUserPinnedToBottom =
        existingBox.scrollHeight - existingBox.scrollTop - existingBox.clientHeight < 36;
    }
  }

  disconnectAllTablistObservers();

  root.className = viewMode === "panel" ? "app is-panel" : "app is-inline";

  if (viewMode === "inline") {
    if (!currentRun) {
      root.innerHTML = `<div class="empty-hint" style="padding:12px">等待 Codex Worker 启动...</div>`;
      bindInteractions();
      return;
    }
    root.innerHTML = renderTraceView(currentRun, getMonitorTraceViewState(), { inline: true });
    restorePreviews();
    bindInteractions();
    restoreTimelineScroll();
    return;
  }

  const isMonitor = activeTab === "subagents";
  const subTitleMap: Record<PanelTab, string> = {
    subagents: "活跃监控",
    history: "历史对话",
    stats: "统计面板",
    models: "模型与配置",
  };

  const groups = getMonitorGroups();
  const wideTablistHtml = renderMonitorTablist(groups, activeRunId, "wide");

  const scopeInfo = getMonitorScopeInfo();
  const scopeSelectOptionsHtml = renderScopeSelectOptions(scopeInfo);
  const canToggleScope = Boolean(scopeSessionId || latestSessionId || activeSessions.length > 0);
  const narrowScopePillHtml = isMonitor && canToggleScope
    ? (scopeMode === "session" && otherSessionsRuns > 0
      ? `<button type="button" id="narrow-scope-toggle" data-toggle-scope class="scope-pill-btn is-scoped" title="其他并行对话另有 ${otherSessionsRuns} 个活跃任务，点击查看全部">+${otherSessionsRuns} 其他</button>`
      : scopeMode === "all" && (scopeSessionId || latestSessionId)
        ? `<button type="button" id="narrow-scope-toggle" data-toggle-scope class="scope-pill-btn" title="切回仅看当前对话">仅本对话</button>`
        : "")
    : "";
  const wideScopePillHtml = canToggleScope
    ? (scopeMode === "session" && otherSessionsRuns > 0
      ? `<button type="button" id="wide-scope-toggle" data-toggle-scope class="scope-pill-btn is-scoped" title="当前已按对话隔离，点击查看全部并行对话">+${otherSessionsRuns} 其他</button>`
      : scopeMode === "all" && (scopeSessionId || latestSessionId)
        ? `<button type="button" id="wide-scope-toggle" data-toggle-scope class="scope-pill-btn" title="切回仅看当前对话">仅本对话</button>`
        : "")
    : "";
  const followBtn = isMonitor
    ? (autoFollowScope
      ? `<button type="button" class="follow-toggle-btn is-active" data-toggle-auto-follow title="自动跟随活跃 Antigravity 大会话；点击固定当前视图">跟随</button>`
      : `<button type="button" class="follow-toggle-btn" data-toggle-auto-follow title="当前已手动固定视图；点击恢复自动跟随活跃大会话">已固定</button>`)
    : "";
  const narrowScopeBarHtml = isMonitor
    ? `<div id="narrow-scope-bar" class="narrow-only-nav monitor-scope-bar">
        <label class="scope-bar-label" for="monitor-scope-select">会话</label>
        <select id="monitor-scope-select" data-scope-select class="scope-select" aria-label="按 Antigravity 大对话隔离子 Agent">${scopeSelectOptionsHtml}</select>
        ${narrowScopePillHtml}
        ${followBtn}
      </div>`
    : "";
  const slotTooltip = scopeSessionId && scopeMode === "session"
    ? `全局并发槽位 ${globalActiveRuns}/${maxConcurrentRuns} | 当前对话 ${activeRunsCount} 运行中`
    : `当前并发槽位使用情况 ${globalActiveRuns}/${maxConcurrentRuns}`;


  const updateDot = `<span class="badge-dot is-update" role="img" aria-label="有插件更新" title="有插件更新"${hasUpdateNotice() ? "" : " hidden"}></span>`;
  const topbarHtml = `<div class="topbar">
    <div class="narrow-subpage-bar">
      ${isMonitor
        ? `<span class="narrow-monitor-title">${subTitleMap.subagents}</span><span class="tab-count-pill tabular-nums" title="当前视图线程组数量">${groups.length}</span>`
        : `<button type="button" id="narrow-back-btn" class="btn btn-sm">← 返回监控</button><span class="narrow-subpage-title">${subTitleMap[activeTab]}</span>`}
    </div>

    <div class="wide-only-nav wide-top-nav" role="tablist" aria-label="控制中心主视图">
      <button type="button" role="tab" data-nav-tab="subagents" aria-selected="${activeTab === "subagents" ? "true" : "false"}" class="wide-view-tab">活跃监控</button>
      <button type="button" role="tab" data-nav-tab="history" aria-selected="${activeTab === "history" ? "true" : "false"}" class="wide-view-tab">
        <span>历史对话</span>
        ${closed24hCount > 0 ? `<span class="tab-count-pill tabular-nums">${closed24hCount}</span>` : ""}
      </button>
      <button type="button" role="tab" data-nav-tab="stats" aria-selected="${activeTab === "stats" ? "true" : "false"}" class="wide-view-tab">统计面板</button>
      <button type="button" role="tab" data-nav-tab="models" aria-selected="${activeTab === "models" ? "true" : "false"}" class="wide-view-tab">模型与配置${updateDot}</button>
    </div>

    <div class="topbar-right">
      ${renderCodexToggleButton(codexEnabled, "topbar")}

      <span class="slot-pill tabular-nums" title="${escapeHtml(slotTooltip)}">
        <span class="status-dot ${globalActiveRuns > 0 ? "is-running" : "is-done"}" aria-hidden="true"></span>
        <span>${globalActiveRuns}/${maxConcurrentRuns}</span>
      </span>

      <button type="button" data-nav-tab="history" class="narrow-only-nav icon-btn" title="历史对话 (按 Antigravity 大会话分组)" aria-label="打开历史对话">
        <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path d="M2.5 3.5h11a1 1 0 011 1v6a1 1 0 01-1 1H6l-3.5 2V4.5a1 1 0 011-1z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round" />
        </svg>
        ${newArchiveBadge ? `<span class="badge-dot" aria-hidden="true"></span>` : ""}
      </button>

      <button type="button" data-nav-tab="stats" class="narrow-only-nav icon-btn" title="统计面板" aria-label="打开统计面板">
        <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path d="M3 13V9.5M8 13V4M13 13V7" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
        </svg>
      </button>

      <button type="button" data-nav-tab="models" class="narrow-only-nav icon-btn" title="模型与配置" aria-label="打开模型与配置">
        <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path d="M8 10a2 2 0 100-4 2 2 0 000 4z" stroke="currentColor" stroke-width="1.4" />
          <path d="M13.2 8a5.2 5.2 0 00-.08-.9l1.2-.92-1.15-2-1.42.45a5.3 5.3 0 00-1.55-.9L9.9 2.3H7.6l-.3 1.43c-.56.2-1.08.5-1.55.9L4.33 4.18l-1.15 2 1.2.92a5.2 5.2 0 000 1.8l-1.2.92 1.15 2 1.42-.45c.47.4.99.7 1.55.9l.3 1.43h2.3l.3-1.43c.56-.2 1.08-.5 1.55-.9l1.42.45 1.15-2-1.2-.92c.05-.3.08-.6.08-.9z" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round" />
        </svg>
        ${updateDot}
      </button>

      <button type="button" id="btn-archive-all" class="icon-btn" title="关闭所有已完成标签" aria-label="清空已完成标签">
        <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path d="M2.5 4.5h11M5.5 4.5V3h5v1.5M4.5 7l.6 6h5.8l.6-6" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
      </button>

      <button type="button" id="panel-refresh-btn" class="icon-btn" title="手动刷新当前视图" aria-label="刷新">
        <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path d="M13.5 8a5.5 5.5 0 1 1-1.4-3.65M13.5 2.5v2.75h-2.75" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
      </button>
    </div>
  </div>`;

  const pausedBannerHtml = !codexEnabled
    ? `<div id="paused-banner" class="paused-banner">
        <span>Codex 子代理已暂停，新子任务将直接交由 Antigravity 原生子代理执行（现有日志仍可查看）。</span>
      </div>`
    : "";

  const wideStripHtml = isMonitor
    ? `<div id="wide-subagent-strip" class="wide-only-nav wide-subagent-strip">
        <div id="wide-agent-tablist" class="agent-tablist" role="tablist" aria-label="活跃子 Agent 对话标签">${wideTablistHtml}</div>
        <div class="wide-subagent-right">
          <select id="wide-scope-select" data-scope-select class="scope-select" aria-label="按 Antigravity 大对话隔离子 Agent">${scopeSelectOptionsHtml}</select>
          ${wideScopePillHtml}
          ${followBtn}
        </div>
      </div>`
    : "";

  let bodyHtml = "";
  if (activeTab === "subagents") {
    const fleetHtml = renderAttentionQueue(attentionRuns, scopeSessionId, activeRunId) + renderFleetRail(groups, activeRunId);
    bodyHtml = renderMonitorView({
      groups,
      activeRunId,
      currentRun,
      traceState: getMonitorTraceViewState(),
      retentionHours,
      scope: scopeInfo,
      onboarding: workbenchData?.doctor?.onboarding,
    });
    bodyHtml = fleetHtml + bodyHtml;
  } else if (activeTab === "history") {
    bodyHtml = renderHistoryView({
      query: historyQuery,
      filter: historyFilter,
      payload: historyPayload,
      loading: historyLoading,
      loadError: historyLoadError,
      selectedRunId: historySelectedRunId,
      selectedRunDetail: historySelectedRunDetail,
      inspecting: historyInspecting,
      openSessionIds,
      traceState: getHistoryTraceViewState(),
      retentionHours,
    });
  } else if (activeTab === "stats") {
    bodyHtml = renderStatsView({
      range: statsRange,
      stats: statsPayload,
      loading: statsLoading,
      loadError: statsLoadError,
      retentionHours,
    });
  } else {
    bodyHtml = renderModelsView({
      data: workbenchData,
      draft: workbenchDraft,
      preview: previewPayload,
      previewLoading,
      previewError,
      dirty: isWorkbenchDirty(),
      searchQuery: modelSearchQuery,
      loading: modelsLoading,
      loadError: modelsLoadError,
      saving: savingConfig,
      enabled: codexEnabled,
      interceptNativeSubagents,
      excludeOrchestratorModels,
      retentionHours,
      statusMsg: configStatusMsg,
      errorMsg: configErrorMsg,
      update: getUpdateViewState(),
      cliInstall,
      cliStarting,
      cliConfirmOpen,
      doctorBusy,
      privateOAuthBusy,
      probingModel,
      batchProgress: batchProbeProgress,
    });
  }

  const narrowSwitcherHtml = isMonitor ? renderNarrowAgentSwitcher(groups, activeRunId, narrowPickerOpen, scopeInfo, retentionHours) : "";
  root.innerHTML = `${topbarHtml}<div id="version-mismatch-banner" class="version-mismatch-banner" role="status" hidden></div><div id="panel-update-region">${renderUpdateBanner()}</div>${narrowScopeBarHtml}${narrowSwitcherHtml}${pausedBannerHtml}${wideStripHtml}<div class="panel-body">${bodyHtml}</div>`;
  updateVersionBanner();
  restorePreviews();
  bindInteractions();
  const newConfigRoot = root.querySelector<HTMLElement>(".config-view-root");
  if (newConfigRoot) {
    for (const detail of detailKeys(newConfigRoot)) detail.open = openSettingsDetails.has(detailKey(detail));
    for (const [index, id] of customInputIds.entries()) {
      const input = newConfigRoot.querySelector<HTMLInputElement>(`#${id}`);
      const value = customInputValues[index];
      if (input && value !== undefined) input.value = value;
    }
    const newLog = newConfigRoot.querySelector<HTMLElement>(".cli-log pre");
    if (newLog) newLog.scrollTop = Math.max(0, newLog.scrollHeight - newLog.clientHeight - cliLogOffset);
    if (settingsPreset && settingsPresetField) {
      const select = Array.from(newConfigRoot.querySelectorAll<HTMLSelectElement>("[data-preset-field]")).find((item) =>
        item.dataset.presetName === settingsPreset && item.dataset.presetField === settingsPresetField);
      select?.focus({ preventScroll: true });
    }
    newConfigRoot.scrollTop = configScroll;
    const field = configFocus ? document.getElementById(configFocus) : null;
    field?.focus({ preventScroll: true });
    if (field instanceof HTMLInputElement && configSelection?.[0] != null && configSelection[1] != null) {
      field.setSelectionRange(configSelection[0], configSelection[1]);
    }
  }
  const newSessionList = document.getElementById("session-accordion");
  if (newSessionList) newSessionList.scrollTop = sessionListScroll;
  restoreTimelineScroll();
  if (narrowPickerOpen) {
    const popover = document.getElementById("narrow-agent-popover");
    if (popover) popover.scrollTop = pickerScroll;
  }
  if (turnStripFocus) {
    document.querySelector<HTMLElement>(".turn-strip .turn-pill.is-active")?.focus({ preventScroll: true });
  } else if (followupFocus && trace?.dataset.traceRun === activeRunId) {
    const field = document.getElementById(followupFocus);
    field?.focus({ preventScroll: true });
    if (field instanceof HTMLInputElement && followupSelection?.[0] != null && followupSelection[1] != null) {
      field.setSelectionRange(followupSelection[0], followupSelection[1]);
    }
  } else if (switcherFocusId) {
    const button = document.getElementById(switcherFocusId) ??
      (narrowPickerOpen ? document.querySelector<HTMLElement>('#narrow-agent-options [aria-selected="true"]') : null) ??
      document.getElementById("narrow-agent-picker-btn");
    button?.focus({ preventScroll: true });
  } else if (wideTabFocusId) {
    document.getElementById(wideTabFocusId)?.focus({ preventScroll: true });
  }
}

function restoreTimelineScroll(): void {
  const box = document.getElementById("timeline-box");
  if (!box) return;
  if (viewMode === "panel" && activeTab === "history") {
    const displayedRunId = box.closest<HTMLElement>(".trace-shell")?.dataset.traceRun;
    box.scrollTop = displayedRunId === historySelectedRunId ? historySavedScrollTop : 0;
  } else if (monitorUserPinnedToBottom && currentRun?.status === "running" && (viewMode === "inline" || activeTab === "subagents")) {
    box.scrollTop = box.scrollHeight;
    monitorSavedScrollTop = box.scrollTop;
  } else {
    box.scrollTop = monitorSavedScrollTop;
  }
  updateJumpButtonVisibility(box);
}

function updateJumpButtonVisibility(box: HTMLElement): void {
  const jumpBtnEl = document.getElementById("jump-latest-btn");
  if (!jumpBtnEl) return;
  const canScroll = box.scrollHeight - box.clientHeight > 24;
  const pinned = box.scrollHeight - box.scrollTop - box.clientHeight < 36;
  jumpBtnEl.style.display = canScroll && !pinned ? "inline-flex" : "none";
}

async function handlePrivateOAuthAction(action: string): Promise<void> {
  if (!canUseSettings() || privateOAuthBusy || !workbenchData || !["start_private_oauth_login", "get_private_oauth_status", "cancel_private_oauth_login", "logout_private_oauth"].includes(action)) return;
  privateOAuthBusy = true;
  render();
  try {
    const res = await callTool(action as ServerToolName, {});
    const payload = res?.structuredContent as (PrivateOAuthState & { ok?: boolean; private_oauth?: PrivateOAuthState }) | undefined;
    const state = payload?.private_oauth ?? payload;
    if (!resourcesActive || !workbenchData) return;
    if (state?.state && ["idle", "running", "ready", "error", "cancelled"].includes(state.state)) {
      privateOAuthRevision++;
      workbenchData = { ...workbenchData, private_oauth: state };
    } else {
      throw new Error("服务未返回私有登录状态");
    }
    if (res?.isError || payload?.ok === false) showToast("私有登录操作未完成，请查看登录状态。");
    if (state.state === "ready" || action === "logout_private_oauth") void refreshWorkbenchConfig(true);
  } catch {
    showToast("私有登录操作失败，请重试。");
  } finally {
    privateOAuthBusy = false;
    if (canUseSettings()) render();
  }
}

function bindInteractions(): void {
  document.querySelectorAll<HTMLElement>("[data-private-oauth-action]").forEach((button) => button.addEventListener("click", () => void handlePrivateOAuthAction(button.dataset.privateOauthAction || "")));
  setupPopoverAndInterestSupport();

  // Topbar navigation
  document.querySelectorAll<HTMLElement>("[data-nav-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.getAttribute("data-nav-tab") as PanelTab | null;
      if (!tab || tab === activeTab) return;
      switchTab(tab);
    });
  });

  document.getElementById("narrow-back-btn")?.addEventListener("click", () => {
    switchTab("subagents");
  });

  paintManualRefreshButton();
  document.getElementById("panel-refresh-btn")?.addEventListener("click", () => void handleManualRefresh());
  bindUpdateActions(document);

  document.querySelectorAll<HTMLInputElement | HTMLButtonElement>(
    "[data-toggle-codex-master], #cfg-intercept-switch, #cfg-orch-switch, #save-workbench-btn-sticky, #discard-workbench-btn",
  ).forEach((btn) => { btn.disabled = configWritePending; });

  document.querySelectorAll<HTMLElement>("[data-toggle-codex-master]").forEach((btn) => {
    btn.addEventListener("click", () => {
      void toggleConfigFlag("enabled", !codexEnabled, "toggle_codex_enabled", [
        "已开启 Codex 子代理联动，通用子任务将默认走 Codex",
        "已暂停 Codex 子代理联动，新子任务已全部交由 Antigravity 原生子代理执行",
      ]);
    });
  });

  document.getElementById("retry-models-btn")?.addEventListener("click", () => {
    void refreshWorkbenchConfig();
  });

  document.getElementById("retry-history-btn")?.addEventListener("click", () => {
    void refreshHistory(undefined, true);
  });

  document.getElementById("retry-stats-btn")?.addEventListener("click", () => {
    void refreshStats(true);
  });

  document.getElementById("btn-archive-all")?.addEventListener("click", () => {
    void handleCloseAllFinished();
  });

  document.getElementById("empty-to-history")?.addEventListener("click", () => {
    switchTab("history");
  });

  document.querySelectorAll<HTMLSelectElement>("[data-scope-select]").forEach((select) => {
    select.addEventListener("change", () => {
      const value = select.value;
      if (!value || value === "__current__") return;
      if (value === "__all__") {
        scopeMode = "all";
        autoFollowScope = false;
      } else {
        scopeSessionId = value;
        scopeSessionTitle = activeSessions.find((s) => s.session_id === value)?.title ?? value;
        scopeMode = "session";
        autoFollowScope = false;
      }
      clearMonitorForScopeSwitch();
      syncPollingTimers();
      render();
      void refreshMonitorRuns(true).then(() => {
        const label = scopeMode === "session"
          ? `已固定至对话「${scopeSessionTitle || scopeSessionId}」(${getMonitorGroups().length} 个线程)，点「已固定」可恢复跟随`
          : `已切换为显示全部并行对话 (${getMonitorGroups().length} 个线程)，点「已固定」可恢复跟随`;
        showToast(label);
      }).catch((err) => showToast(`切换会话过滤失败: ${errorText(err)}`));
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-auto-follow]").forEach((btn) => {
    btn.addEventListener("click", () => {
      autoFollowScope = !autoFollowScope;
      if (autoFollowScope && latestSessionId) {
        scopeSessionId = latestSessionId;
        scopeSessionTitle = latestSessionTitle ?? activeSessions.find((s) => s.session_id === latestSessionId)?.title ?? latestSessionId;
        scopeMode = "session";
        clearMonitorForScopeSwitch();
      }
      syncPollingTimers();
      render();
      void refreshMonitorRuns(true).then(() => {
        showToast(autoFollowScope ? "已开启自动跟随活跃 Antigravity 大会话" : "已固定当前会话视图");
      });
    });
  });

  document.querySelectorAll<HTMLElement>("[data-fleet-run]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-fleet-run");
      if (id && id !== activeRunId) void selectRun(id);
    });
  });

  document.querySelectorAll<HTMLElement>("[data-jump-attention-run]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-jump-attention-run");
      const sid = btn.getAttribute("data-jump-attention-session");
      if (sid && (scopeMode !== "session" || sid !== scopeSessionId)) {
        scopeSessionId = sid;
        scopeSessionTitle = activeSessions.find((s) => s.session_id === sid)?.title ?? sid;
        scopeMode = "session";
        autoFollowScope = false;
        clearMonitorForScopeSwitch();
        syncPollingTimers();
        render();
        void refreshMonitorRuns(true).then(() => (id ? selectRun(id) : undefined));
      } else if (id) {
        void selectRun(id).catch(() => refreshMonitorRuns(true));
      }
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-scope]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (scopeMode === "session") {
        scopeMode = "all";
        autoFollowScope = false;
      } else {
        const targetSid = scopeSessionId || latestSessionId || activeSessions[0]?.session_id || null;
        if (!targetSid) return;
        scopeSessionId = targetSid;
        scopeSessionTitle = activeSessions.find((s) => s.session_id === targetSid)?.title
          ?? (targetSid === latestSessionId ? latestSessionTitle : null)
          ?? targetSid;
        scopeMode = "session";
        autoFollowScope = false;
      }
      clearMonitorForScopeSwitch();
      syncPollingTimers();
      render();
      void refreshMonitorRuns(true).then(() => {
        showToast(
          scopeMode === "session"
            ? `已按本对话隔离显示 (${getMonitorGroups().length} 个线程)`
            : `已切换为显示全部并行对话 (${getMonitorGroups().length} 个线程)`,
        );
      }).catch((err) => showToast(`切换会话过滤失败: ${errorText(err)}`));
    });
  });

  const picker = document.getElementById("narrow-agent-picker-btn");
  picker?.addEventListener("click", () => setNarrowPickerOpen(!narrowPickerOpen));
  picker?.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setNarrowPickerOpen(true);
    }
  });
  const stepAgent = (offset: number) => {
    const groups = getMonitorGroups();
    if (groups.length < 2) return;
    const index = Math.max(0, groups.findIndex((group) => group.runs.some((run) => run.run_id === activeRunId)));
    const target = groups[(index + offset + groups.length) % groups.length];
    setNarrowPickerOpen(false);
    void selectRun(groupHead(target).run_id);
  };
  document.getElementById("narrow-agent-prev")?.addEventListener("click", () => stepAgent(-1));
  document.getElementById("narrow-agent-next")?.addEventListener("click", () => stepAgent(1));
  document.getElementById("narrow-archive-finished")?.addEventListener("click", () => void handleCloseAllFinished());
  const options = Array.from(document.querySelectorAll<HTMLElement>("[data-narrow-run]"));
  options.forEach((option, index) => {
    option.addEventListener("click", () => {
      const id = option.getAttribute("data-narrow-run");
      setNarrowPickerOpen(false, true);
      if (id && id !== activeRunId) void selectRun(id);
    });
    option.addEventListener("keydown", (event) => {
      let nextIndex: number;
      if (event.key === "ArrowDown") nextIndex = (index + 1) % options.length;
      else if (event.key === "ArrowUp") nextIndex = (index + options.length - 1) % options.length;
      else if (event.key === "Home") nextIndex = 0;
      else if (event.key === "End") nextIndex = options.length - 1;
      else return;
      event.preventDefault();
      options[nextIndex].focus();
    });
  });

  // Monitor tablist interactions
  document.querySelectorAll<HTMLElement>('[role="tab"].agent-tab-btn').forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-run-id");
      if (id && id !== activeRunId) {
        void selectRun(id);
      }
    });
    btn.addEventListener("keydown", (ev) => {
      const list = btn.closest(".agent-tablist");
      if (!list) return;
      const tabs = Array.from(list.querySelectorAll<HTMLElement>('[role="tab"].agent-tab-btn'));
      const idx = tabs.indexOf(btn);
      if (idx < 0 || tabs.length === 0) return;
      let nextIdx = -1;
      if (ev.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
      else if (ev.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
      else if (ev.key === "Home") nextIdx = 0;
      else if (ev.key === "End") nextIdx = tabs.length - 1;
      if (nextIdx >= 0) {
        ev.preventDefault();
        const next = tabs[nextIdx];
        const nextId = next.getAttribute("data-run-id");
        if (nextId) {
          if (nextId !== activeRunId) void selectRun(nextId);
          const focused = document.getElementById(next.id);
          focused?.focus({ preventScroll: true });
          focused?.scrollIntoView({ block: "nearest", inline: "nearest" });
        }
      }
    });
  });

  attachTablistOverflowHints(document.getElementById("wide-agent-tablist"));

  document.querySelectorAll<HTMLElement>("[data-close-run]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const id = btn.getAttribute("data-close-run");
      if (id) void handleCloseRun(id);
    });
  });

  // Trace interactions (routed cleanly between Monitor & History)
  const timelineBox = document.getElementById("timeline-box");
  timelineBox?.addEventListener("scroll", () => {
    if (viewMode === "panel" && activeTab === "history") {
      historySavedScrollTop = timelineBox.scrollTop;
    } else {
      monitorSavedScrollTop = timelineBox.scrollTop;
      monitorUserPinnedToBottom =
        timelineBox.scrollHeight - timelineBox.scrollTop - timelineBox.clientHeight < 36;
    }
    updateJumpButtonVisibility(timelineBox);
  });

  document.getElementById("jump-latest-btn")?.addEventListener("click", () => {
    monitorUserPinnedToBottom = true;
    const box = document.getElementById("timeline-box");
    if (box) {
      box.scrollTop = box.scrollHeight;
      monitorSavedScrollTop = box.scrollTop;
      updateJumpButtonVisibility(box);
    }
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-prov]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-toggle-prov");
      if (!id) return;
      if (provenanceExpandedIds.has(id)) provenanceExpandedIds.delete(id);
      else provenanceExpandedIds.add(id);
      render();
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-diff-preview]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const runId = btn.getAttribute("data-toggle-diff-preview");
      if (!runId) return;
      const current = diffPreviewByRunId.get(runId) ?? { loading: false, error: null, payload: null, expanded: false };
      if (current.payload) {
        diffPreviewByRunId.set(runId, { ...current, expanded: !current.expanded });
        render();
        return;
      }
      diffPreviewByRunId.set(runId, { ...current, loading: true, error: null, expanded: true });
      render();
      void callTool("get_run_diff_preview", { run_id: runId })
        .then((res) => {
          const payload = res?.structuredContent as DiffPreviewPayload | undefined;
          if (res?.isError || payload?.run_id !== runId) {
            diffPreviewByRunId.set(runId, { loading: false, error: extractToolErrorMessage(res, "Diff 返回数据无效"), payload: null, expanded: true });
          } else {
            diffPreviewByRunId.set(runId, { loading: false, error: null, payload, expanded: true });
          }
          render();
        })
        .catch((err) => {
          diffPreviewByRunId.set(runId, { loading: false, error: errorText(err), payload: null, expanded: true });
          render();
        });
    });
  });

  document.querySelectorAll<HTMLElement>("[data-prefill-decision]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const runId = btn.getAttribute("data-prefill-decision");
      const target = (currentRun?.run_id === runId ? currentRun : panelRuns.find((r) => r.run_id === runId)) ?? null;
      if (!target) return;
      const key = runThreadId(target);
      const existing = followupDrafts.get(key) ?? { prompt: "", images: [], imageInput: "", imagesOpen: false };
      if (!existing.prompt.trim()) {
        followupDrafts.set(key, { ...existing, prompt: "按以下裁决继续执行：\n1. " });
      }
      render();
      const input = document.getElementById("followup-prompt") as HTMLInputElement | null;
      input?.focus();
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-prompt]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-toggle-prompt");
      if (!id) return;
      if (promptExpandedIds.has(id)) promptExpandedIds.delete(id);
      else promptExpandedIds.add(id);
      render();
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-control-events]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-toggle-control-events");
      if (!id) return;
      if (controlEventsCollapsedIds.has(id)) controlEventsCollapsedIds.delete(id);
      else controlEventsCollapsedIds.add(id);
      render();
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-control-preview]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.getAttribute("data-toggle-control-preview");
      if (!key) return;
      if (expandedControlPreviewKeys.has(key)) expandedControlPreviewKeys.delete(key);
      else expandedControlPreviewKeys.add(key);
      render();
    });
  });

  document.querySelectorAll<HTMLElement>("[data-jump-fork-source]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-jump-fork-source");
      if (!id) return;
      const source = panelRuns.find((run) => run.run_id === id);
      if (source) void selectRun(id);
      else switchTab("history", id);
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-trace]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-toggle-trace");
      if (!id) return;
      const targetRun =
        viewMode === "panel" && activeTab === "history" ? historySelectedRunDetail : currentRun;
      const defaultOpen =
        targetRun?.status === "running" ||
        targetRun?.status === "partial" ||
        targetRun?.status === "blocked" ||
        targetRun?.status === "error" ||
        targetRun?.status === "cancelled";
      const curOpen = traceExpandedOverrides.has(id)
        ? traceExpandedOverrides.get(id)!
        : Boolean(defaultOpen);
      traceExpandedOverrides.set(id, !curOpen);
      render();
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-group]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-toggle-group");
      const curOpen = btn.getAttribute("data-current-open") === "1";
      if (!id) return;
      const targetMap =
        viewMode === "panel" && activeTab === "history"
          ? historyGroupOpenOverrides
          : monitorGroupOpenOverrides;
      targetMap.set(id, !curOpen);
      render();
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-cmd]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-toggle-cmd");
      if (!id) return;
      const targetSet =
        viewMode === "panel" && activeTab === "history"
          ? historyExpandedCmdIds
          : monitorExpandedCmdIds;
      if (targetSet.has(id)) targetSet.delete(id);
      else targetSet.add(id);
      render();
    });
  });

  document.querySelectorAll<HTMLElement>("[data-open-file]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const filePath = btn.getAttribute("data-open-file");
      if (filePath) void openFileInAuxPane(filePath);
    });
  });

  const stopBtn = document.getElementById("stop-run-btn");
  stopBtn?.addEventListener("click", async () => {
    const id = stopBtn.getAttribute("data-stop-run") || activeRunId;
    if (!id) return;
    try {
      const res = await callTool("cancel_run", { run_id: id });
      if (res?.isError) throw new Error(extractToolErrorMessage(res, "停止任务失败"));
      if (activeRunId === id) await fetchIncrementalEvents();
      showToast("已发送停止信号");
    } catch {
      showToast("停止任务失败");
    }
  });

  document.getElementById("send-review-msg-btn")?.addEventListener("click", async () => {
    if (!currentRun) return;
    const resObj =
      currentRun.result && typeof currentRun.result === "object" ? currentRun.result : null;
    const files = (resObj?.kind !== "review" && Array.isArray(resObj?.changed_files)
      ? resObj.changed_files.filter((file) => typeof file === "string").join(", ") : "") || "无变更文件";
    const wt = currentRun.worktree?.branch ? `，分支 ${currentRun.worktree.branch}` : "";
    const rawAnswer = typeof currentRun.result === "string" ? currentRun.result : resObj?.summary;
    const reply = rawAnswer ? `Codex 回复${rawAnswer.length > 4000 ? "（节选）" : ""}: ${rawAnswer.slice(0, 4000)}` : "";
    const userPrompt = currentRun.prompt || currentRun.prompt_preview;
    const reviewRunId = currentRun.run_id;
    const msg = currentRun.origin === "user"
      ? [
          `请复核 Codex 直连会话 ${reviewRunId}（工作目录 ${currentRun.cwd}${wt}）。如果涉及代码变更，请检查 diff 并验证测试。`,
          userPrompt ? `用户指令: ${userPrompt.slice(0, 1000)}` : "",
          reply,
        ].filter(Boolean).join("\n")
      : `请复核 Codex 子任务 ${reviewRunId}（模型 ${currentRun.model || "默认"}${wt}，改动: ${files}），检查 diff 并验证测试。`;
    try {
      const result = await app.sendMessage({ role: "user", content: [{ type: "text", text: msg }] });
      if (result?.isError) throw new Error("主 Agent 未接收消息");
      if (currentRun?.run_id !== reviewRunId) return;
      actionFeedback = "已发送复核请求";
      render();
    } catch (err) {
      showToast(`发送复核请求失败: ${errorText(err)}`);
    }
  });

  bindSteer();
  bindFollowup();
  document.querySelectorAll<HTMLButtonElement>("[data-send-next-turn]").forEach((button) => {
    button.addEventListener("click", () => {
      const id = button.dataset.sendNextTurn;
      const run = id ? findActionRun(id) : undefined;
      if (!run) return;
      const draft = followupDrafts.get(runThreadId(run)) ?? { prompt: "", images: [] };
      void submitFollowup(run, draft, true);
    });
  });
  bindRunLifecycle();
  document.querySelectorAll<HTMLElement>("[data-select-turn]").forEach((button) => {
    button.addEventListener("click", () => {
      const id = button.dataset.selectTurn;
      if (id && id !== activeRunId) void selectRun(id);
    });
  });
  document.querySelectorAll<HTMLElement>("[data-retry-run], [data-confirm-retry-run]").forEach((button) => {
    button.addEventListener("click", () => {
      const id = button.dataset.confirmRetryRun ?? button.dataset.retryRun;
      if (id) void submitRetry(id, Boolean(button.dataset.confirmRetryRun));
    });
  });
  document.querySelectorAll<HTMLElement>("[data-cancel-retry-run]").forEach((button) => {
    button.addEventListener("click", () => {
      if (pendingWriteRetryRunId === button.dataset.cancelRetryRun) pendingWriteRetryRunId = null;
      render();
    });
  });
  document.querySelectorAll<HTMLElement>("[data-reopen-run]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-reopen-run");
      if (id) void handleReopenRun(id);
    });
  });

  document.querySelectorAll<HTMLElement>("[data-jump-active]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-jump-active");
      if (id) {
        const run = findActionRun(id);
        if (run) {
          revealMonitorRunScope(run);
          if (!panelRuns.some((item) => item.run_id === id)) {
            monitorRunMutationSeq++;
            panelRuns = [run, ...panelRuns];
          }
        }
        activeTab = "subagents";
        pendingWriteRetryRunId = null;
        void selectRun(id);
        void refreshMonitorRuns();
      }
    });
  });

  // History view interactions
  const histSearch = document.getElementById("history-search-input") as HTMLInputElement | null;
  if (histSearch) {
    histSearch.addEventListener("input", () => {
      if (!resourcesActive) return;
      const pos = histSearch.selectionStart ?? histSearch.value.length;
      historyQuery = histSearch.value;
      if (historySearchTimer !== null) window.clearTimeout(historySearchTimer);
      historySearchTimer = window.setTimeout(() => {
        historySearchTimer = null;
        void refreshHistory(undefined, true).then(() => {
          const again = document.getElementById("history-search-input") as HTMLInputElement | null;
          if (again) {
            again.focus();
            if (again.selectionStart !== null) again.setSelectionRange(pos, pos);
          }
        });
      }, 220);
    });
  }

  document.querySelectorAll<HTMLElement>("[data-hfilter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const f = btn.getAttribute("data-hfilter") as HistoryFilter | null;
      if (!f) return;
      historyFilter = f;
      pendingDestroyRunId = null;
      render();
      pendingWriteRetryRunId = null;
      historyInspecting = false;
      void refreshHistory(undefined, true);
    });
  });

  document.querySelectorAll<HTMLElement>("[data-hselect]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-hselect");
      if (!id) return;
      historyInspecting = true;
      void loadHistoryRunDetail(id);
    });
  });

  document.getElementById("history-back-list")?.addEventListener("click", () => {
    historyInspecting = false;
    pendingDestroyRunId = null;
    render();
  });

  const accRoot = document.getElementById("session-accordion");
  const toggleAllBtn = document.getElementById("acc-toggle-all");
  if (accRoot && toggleAllBtn) {
    accRoot.addEventListener(
      "toggle",
      (ev) => {
        const d = ev.target as HTMLDetailsElement | null;
        if (!d || !d.matches || !d.matches(".session-group")) return;
        const sid = d.getAttribute("data-session-id");
        if (!sid) return;
        if (d.open) openSessionIds.add(sid);
        else openSessionIds.delete(sid);
        const items = Array.from(accRoot.querySelectorAll<HTMLDetailsElement>(":scope > details"));
        const everyOpen = items.length > 0 && items.every((el) => el.open);
        toggleAllBtn.setAttribute("aria-expanded", everyOpen ? "true" : "false");
        toggleAllBtn.textContent = everyOpen ? "全部收起" : "全部展开";
      },
      true,
    );

    toggleAllBtn.addEventListener("click", () => {
      const expand = toggleAllBtn.getAttribute("aria-expanded") !== "true";
      accRoot.querySelectorAll<HTMLDetailsElement>(":scope > details").forEach((d) => {
        d.open = expand;
        const sid = d.getAttribute("data-session-id");
        if (sid) {
          if (expand) openSessionIds.add(sid);
          else openSessionIds.delete(sid);
        }
      });
      toggleAllBtn.setAttribute("aria-expanded", expand ? "true" : "false");
      toggleAllBtn.textContent = expand ? "全部收起" : "全部展开";
    });
  }

  // Stats interactions
  document.querySelectorAll<HTMLElement>("[data-stats-range]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const rg = btn.getAttribute("data-stats-range") as StatsPayload["range"] | null;
      if (rg) {
        statsRange = rg;
        void refreshStats(true);
      }
    });
  });

  // Copy buttons
  document.querySelectorAll<HTMLElement>("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const txt = btn.getAttribute("data-copy") || "";
      try {
        await navigator.clipboard.writeText(txt);
        showToast(`已复制: ${txt.length > 48 ? `${txt.slice(0, 48)}...` : txt}`);
      } catch {
        showToast("无法访问剪贴板，请选中文本手动复制。");
      }
    });
  });

  // Models & Config interactions
  if (activeTab === "models") {
    const configRoot = document.querySelector<HTMLElement>(".config-view-root");
    if (configRoot) {
      wireHelpTips(configRoot);
      const updateDraft = () => {
        syncDraftFromDom();
        updateDirtySaveBar();
      };
      configRoot.addEventListener("input", updateDraft);
      configRoot.addEventListener("change", updateDraft);
    }
  }

  document.getElementById("cfg-intercept-switch")?.addEventListener("change", (ev) => {
    void toggleConfigFlag("intercept_native_subagents", (ev.target as HTMLInputElement).checked,
      "toggle_intercept_native_subagents", ["已启用默认接管原生子代理路由", "已改为仅按需使用 Codex（不自动拦截原生子代理）"]);
  });

  document.getElementById("cfg-orch-switch")?.addEventListener("change", (ev) => {
    void toggleConfigFlag("exclude_orchestrator_models", (ev.target as HTMLInputElement).checked,
      "toggle_exclude_orchestrator", ["已开启 Orchestrator 模型排除保护", "已解除 Orchestrator 模型派发限制"]);
  });

  document.getElementById("run-doctor-btn")?.addEventListener("click", () => void runDoctorCheck());
  document.getElementById("start-cli-install-btn")?.addEventListener("click", () => {
    cliConfirmOpen = true;
    render();
    document.getElementById("confirm-cli-install-btn")?.focus();
  });
  document.getElementById("confirm-cli-install-btn")?.addEventListener("click", () => void installCli());
  document.getElementById("cancel-cli-install-btn")?.addEventListener("click", () => {
    cliConfirmOpen = false;
    render();
    document.getElementById("start-cli-install-btn")?.focus();
  });
  document.querySelectorAll<HTMLButtonElement>("[data-cli-docs-url]").forEach((button) => {
    button.addEventListener("click", () => {
      const url = button.dataset.cliDocsUrl;
      if (url && /^https:\/\/developers\.openai\.com\//i.test(url)) {
        void openExternalUrl(url).catch((err) => showToast(`打开官方文档失败：${errorText(err)}`));
      }
    });
  });
  document.getElementById("batch-probe-btn")?.addEventListener("click", () => void toggleBatchProbe());
  document.querySelectorAll<HTMLButtonElement>("[data-probe-model]").forEach((button) => {
    button.addEventListener("click", () => {
      if (!canUseSettings() || probingModel || batchProbeAbort || configWritePending) return;
      const model = workbenchData?.models.find((row) => row.slug === button.dataset.probeModel);
      if (model) void probeModel(model);
    });
  });

  document.getElementById("save-workbench-btn-sticky")?.addEventListener("click", () => void saveWorkbenchConfig());
  document.getElementById("discard-workbench-btn")?.addEventListener("click", () => {
    if (!workbenchData || configWritePending) return;
    workbenchDraft = cloneConfig(workbenchData.workbench_config);
    Object.assign(workbenchDraft, currentConfigFlags());
    configStatusMsg = configErrorMsg = previewError = null;
    previewRequestSeq++;
    previewLoading = false;
    previewPayload = null;
    render();
  });

  document.getElementById("preview-cmd-btn")?.addEventListener("click", () => void previewWorkbenchCommand());

  document.querySelectorAll<HTMLInputElement>("[data-preset-enabled]").forEach((input) => {
    input.addEventListener("change", () => {
      const key = input.dataset.presetEnabled;
      if (!workbenchDraft || !key || configWritePending ||
          (!isBuiltinPreset(key) && !Object.prototype.hasOwnProperty.call(workbenchDraft.presets, key))) return;
      syncDraftFromDom();
      const disabled = new Set(workbenchDraft.disabled_presets);
      if (input.checked) disabled.delete(key);
      else disabled.add(key);
      workbenchDraft.disabled_presets = [...disabled];
      const row = input.closest(".preset-row");
      row?.classList.toggle("is-disabled-preset", !input.checked);
      if (Object.prototype.hasOwnProperty.call(workbenchDraft.presets, key)) {
        row?.querySelectorAll<HTMLSelectElement>("[data-preset-field]").forEach((field) => { field.disabled = !input.checked; });
      }
      updateDirtySaveBar();
    });
  });
  document.querySelectorAll<HTMLButtonElement>("[data-del-preset]").forEach((button) => {
    button.addEventListener("click", () => {
      const key = button.dataset.delPreset;
      if (!workbenchDraft || !key || isBuiltinPreset(key) || configWritePending) return;
      syncDraftFromDom();
      delete workbenchDraft.presets[key];
      workbenchDraft.disabled_presets = workbenchDraft.disabled_presets?.filter((name) => name !== key);
      render();
    });
  });

  document.getElementById("add-preset-btn")?.addEventListener("click", () => {
    syncDraftFromDom();
    if (!workbenchDraft) return;
    let index = 1;
    while (Object.prototype.hasOwnProperty.call(workbenchDraft.presets, `custom_${index}`)) index++;
    const baseName = `custom_${index}`;
    workbenchDraft.presets[baseName] = {
      label: baseName,
      model: null,
      provider: null,
      effort: "medium",
      mode: "write",
      when_to_use: "自定义任务预设",
    };
    render();
    const editor = Array.from(document.querySelectorAll<HTMLDetailsElement>("[data-preset-editor]")).find((item) => item.dataset.presetEditor === baseName);
    if (editor) { editor.open = true; editor.querySelector("select")?.focus(); }
  });

  document.getElementById("add-custom-model-btn")?.addEventListener("click", () => {
    syncDraftFromDom();
    if (!workbenchDraft) return;
    const slug = (document.getElementById("new-cm-slug") as HTMLInputElement | null)?.value.trim() || "";
    const prov = (document.getElementById("new-cm-provider") as HTMLInputElement | null)?.value.trim() || null;
    const effRaw = (document.getElementById("new-cm-efforts") as HTMLInputElement | null)?.value.trim() || "";
    if (!slug) {
      configErrorMsg = "请输入自定义模型 slug";
      render();
      return;
    }
    const levels = effRaw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    workbenchDraft.custom_models = (workbenchDraft.custom_models || []).filter((m) => m.slug !== slug);
    workbenchDraft.custom_models.push({
      slug,
      display_name: slug,
      provider: prov,
      default_reasoning_level: levels[0] || null,
      supported_reasoning_levels: levels,
      context_window: null,
    });
    for (const field of document.querySelectorAll<HTMLInputElement>("#new-cm-slug, #new-cm-provider, #new-cm-efforts")) field.value = "";
    configStatusMsg = `已添加到草稿：${slug}（点击“保存配置”持久化）`;
    configErrorMsg = null;
    render();
  });

  document.querySelectorAll<HTMLElement>("[data-del-custom]").forEach((btn) => {
    btn.addEventListener("click", () => {
      syncDraftFromDom();
      const slug = btn.getAttribute("data-del-custom");
      if (!slug || !workbenchDraft) return;
      workbenchDraft.custom_models = workbenchDraft.custom_models.filter((m) => m.slug !== slug);
      render();
    });
  });

  document.querySelectorAll<HTMLElement>("[data-pick-default-model]").forEach((btn) => {
    btn.addEventListener("click", () => {
      syncDraftFromDom();
      const slug = btn.getAttribute("data-pick-default-model");
      if (!slug || !workbenchDraft) return;
      workbenchDraft.defaults.model = slug;
      configStatusMsg = `默认模型已选为 ${slug}（点击“保存配置”持久化）`;
      render();
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-exclude]").forEach((btn) => {
    btn.addEventListener("click", () => {
      syncDraftFromDom();
      const slug = btn.getAttribute("data-toggle-exclude");
      if (!slug || !workbenchDraft) return;
      const cur = new Set(workbenchDraft.excluded_models || []);
      if (cur.has(slug)) cur.delete(slug);
      else cur.add(slug);
      workbenchDraft.excluded_models = Array.from(cur);
      render();
    });
  });

  document.getElementById("model-search-input")?.addEventListener("input", (ev) => {
    syncDraftFromDom();
    const inp = ev.target as HTMLInputElement;
    const pos = inp.selectionStart ?? inp.value.length;
    modelSearchQuery = inp.value;
    render();
    const el = document.getElementById("model-search-input") as HTMLInputElement | null;
    if (el) {
      el.focus();
      if (el.selectionStart !== null) el.setSelectionRange(pos, pos);
    }
  });
}

async function saveWorkbenchConfig(): Promise<void> {
  if (!workbenchDraft || !beginConfigWrite()) return;
  savingConfig = true;
  configStatusMsg = null;
  configErrorMsg = null;
  render();
  try {
    const res = await callTool("save_workbench_config", {
      defaults: workbenchDraft.defaults,
      mapping: workbenchDraft.mapping,
      custom_models: workbenchDraft.custom_models,
      excluded_models: workbenchDraft.excluded_models,
      presets: workbenchDraft.presets,
      disabled_presets: workbenchDraft.disabled_presets ?? [],
    });
    const data = res?.structuredContent as (WorkbenchPayload & { saved?: WorkbenchConfig }) | undefined;
    if (res?.isError || !data?.saved) throw new Error(extractToolErrorMessage(res, "服务端未确认配置已保存"));
    workbenchData = { ...workbenchData, ...data, workbench_config: data.workbench_config ?? data.saved };
    workbenchDraft = cloneConfig(data.saved);
    maxConcurrentRuns = data.max_concurrent_runs || maxConcurrentRuns;
    if (typeof data.retention_hours === "number") retentionHours = data.retention_hours;
    applyConfigFlags({ ...data.saved, ...data });
    configStatusMsg = "配置已保存并立即生效";
    showToast(configStatusMsg);
  } catch (err) {
    configErrorMsg = errorText(err);
    showToast(`保存配置失败: ${configErrorMsg}`);
  } finally {
    savingConfig = false;
    endConfigWrite();
  }
}

async function previewWorkbenchCommand(): Promise<void> {
  if (previewLoading || !workbenchDraft) return;
  syncDraftFromDom();
  const { model, provider, effort, config_mode } = workbenchDraft.defaults;
  const seq = ++previewRequestSeq;
  previewLoading = true;
  previewPayload = null;
  previewError = null;
  const button = document.querySelector<HTMLButtonElement>("#preview-cmd-btn");
  if (button) {
    button.disabled = true;
    button.textContent = "生成中...";
    button.setAttribute("aria-busy", "true");
  }
  try {
    const res = await callTool("preview_resolved_command", {
      model: model || undefined, provider: provider || undefined, effort: effort || undefined, config_mode,
    });
    const preview = res?.structuredContent as CommandPreviewPayload | undefined;
    if (res?.isError || typeof preview?.command_line !== "string") {
      throw new Error(extractToolErrorMessage(res, "服务端未返回命令预览"));
    }
    if (seq === previewRequestSeq) previewPayload = preview;
  } catch (err) {
    if (seq === previewRequestSeq) previewError = `生成命令预览失败: ${errorText(err)}`;
  } finally {
    if (seq === previewRequestSeq) {
      previewLoading = false;
      if (activeTab === "models") render();
    }
  }
}

function activateUiResources(): void {
  resourcesActive = true;
  if (appConnected && !disconnectSizeObserver) disconnectSizeObserver = app.setupSizeChangedNotifications();
}

// Register handlers BEFORE connect()
app.ontoolinput = ({ arguments: args }) => {
  const a = (args || {}) as Record<string, unknown>;
  if (typeof a.prompt === "string") {
    activateUiResources();
    viewMode = "inline";
    suspendSettingsWork();
    stopUpdatePolling();
    narrowPickerOpen = false;
    const pendingRun: RunSnapshot = {
      run_id: "pending",
      status: "running",
      cwd: String(a.cwd || "."),
      mode: String(a.mode || "write"),
      config_mode: String(a.config_mode || "isolated"),
      model: typeof a.model === "string" ? a.model : null,
      provider: typeof a.provider === "string" ? a.provider : null,
      effort: typeof a.effort === "string" ? a.effort : null,
      preset: typeof a.preset === "string" ? a.preset : null,
      prompt: a.prompt,
      prompt_preview: a.prompt.slice(0, 180),
      elapsed_sec: 0,
    };
    resetMonitorSelection(null, pendingRun);
    syncPollingTimers();
    render();
  }
};

function applyPanelPayload(sc: Record<string, unknown> & RuntimeVersion): void {
  activateUiResources();
  suspendSettingsWork();
  checkVersionMismatch(sc);
  viewMode = "panel";
  narrowPickerOpen = false;
  activeTab =
    sc.tab === "history" || sc.tab === "stats" || sc.tab === "models" || sc.tab === "subagents"
      ? sc.tab
      : "subagents";
  monitorRunMutationSeq++;
  activeSessions = Array.isArray(sc.active_sessions) ? (sc.active_sessions as ActiveSessionSummary[]) : [];
  latestSessionId = typeof sc.latest_session_id === "string" && sc.latest_session_id.trim()
    ? sc.latest_session_id.trim() : null;
  latestSessionTitle = typeof sc.latest_session_title === "string" && sc.latest_session_title.trim()
    ? sc.latest_session_title.trim() : null;
  const rawRuns = Array.isArray(sc.runs) ? (sc.runs as RunSnapshot[]) : [];
  const incomingScopeId = typeof sc.scope_session_id === "string" && sc.scope_session_id.trim()
    ? sc.scope_session_id.trim() : null;
  const incomingScopeTitle = typeof sc.scope_session_title === "string" && sc.scope_session_title.trim()
    ? sc.scope_session_title.trim() : null;
  if (Array.isArray(sc.attention_runs)) {
    attentionRuns = sc.attention_runs as AttentionRunItem[];
  }
  const preserveManualScope = panelScopeInitialized && !autoFollowScope;
  panelScopeInitialized = true;
  const sidecarAutoScoped = Boolean(!preserveManualScope && isSidecarSurface && !incomingScopeId && latestSessionId);
  if (preserveManualScope) {
    if (scopeMode === "session" && scopeSessionId) {
      scopeSessionTitle = activeSessions.find((s) => s.session_id === scopeSessionId)?.title
        ?? (scopeSessionId === latestSessionId ? latestSessionTitle : null)
        ?? scopeSessionTitle;
      panelRuns = rawRuns.filter((r) => String(r.parent_session_id || "") === scopeSessionId);
      monitorServerGroups = undefined;
    } else {
      scopeMode = "all";
      panelRuns = rawRuns;
      monitorServerGroups = Array.isArray(sc.groups) ? sc.groups as ThreadGroupSummary[] : undefined;
    }
  } else if (incomingScopeId) {
    scopeSessionId = incomingScopeId;
    scopeSessionTitle = incomingScopeTitle ?? activeSessions.find((s) => s.session_id === incomingScopeId)?.title ?? null;
    scopeMode = sc.scope_mode !== "all" ? "session" : "all";
    autoFollowScope = true;
    panelRuns = rawRuns;
    monitorServerGroups = Array.isArray(sc.groups) ? sc.groups as ThreadGroupSummary[] : undefined;
  } else if (sidecarAutoScoped) {
    scopeSessionId = latestSessionId;
    scopeSessionTitle = latestSessionTitle ?? activeSessions.find((s) => s.session_id === latestSessionId)?.title ?? null;
    scopeMode = "session";
    autoFollowScope = true;
    panelRuns = rawRuns.filter((r) => String(r.parent_session_id || "") === latestSessionId);
    monitorServerGroups = undefined;
  } else {
    scopeSessionId = null;
    scopeSessionTitle = null;
    scopeMode = "all";
    autoFollowScope = true;
    panelRuns = rawRuns;
    monitorServerGroups = Array.isArray(sc.groups) ? sc.groups as ThreadGroupSummary[] : undefined;
  }
  const locallyFiltered = preserveManualScope && scopeMode === "session" && Boolean(scopeSessionId);
  totalUnclosedRuns = Number(sc.total_unclosed_runs ?? rawRuns.length);
  activeRunsCount = sidecarAutoScoped || locallyFiltered
    ? panelRuns.filter((r) => r.status === "running").length
    : Number(sc.active_runs ?? panelRuns.filter((r) => r.status === "running").length);
  globalActiveRuns = Number(sc.global_active_runs ?? activeRunsCount);
  otherSessionsRuns = sidecarAutoScoped || locallyFiltered
    ? Math.max(0, totalUnclosedRuns - panelRuns.length)
    : Number(sc.other_sessions_runs ?? 0);
  closed24hCount = Number(sc.closed_24h_count ?? closed24hCount);
  maxConcurrentRuns = Number(sc.max_concurrent_runs ?? 5);
  if (!configWritePending) applyConfigFlags(sc as ConfigFlags);
  if (typeof sc.retention_hours === "number") retentionHours = sc.retention_hours;

  const preservedRunId =
    preserveManualScope && activeRunId && panelRuns.some((r) => r.run_id === activeRunId)
      ? activeRunId
      : null;
  const targetId =
    preservedRunId
    ?? (!(sidecarAutoScoped || locallyFiltered) && typeof sc.selected_run_id === "string" && sc.selected_run_id
      ? sc.selected_run_id
      : getMonitorGroups()[0]?.head_run_id ?? null);

  resetMonitorSelection(targetId, panelRuns.find((r) => r.run_id === targetId) ?? null);
  if (activeTab === "history") {
    newArchiveBadge = false;
    syncPollingTimers();
    render();
    void refreshHistory(undefined, true);
  } else if (activeTab === "stats") {
    syncPollingTimers();
    render();
    void refreshStats(true);
  } else if (activeTab === "models") {
    syncPollingTimers();
    render();
    void refreshWorkbenchConfig();
  } else {
    if (targetId) {
      void selectRun(targetId);
    } else {
      syncPollingTimers();
      render();
    }
    if (sidecarAutoScoped || locallyFiltered) {
      void refreshMonitorRuns(true);
    }
  }
  if (!updateInitialized) {
    updateInitialized = true;
    const lifecycle = updateLifecycleSeq;
    void (async () => {
      if (!workbenchData) await refreshWorkbenchConfig();
      if (lifecycle !== updateLifecycleSeq || !resourcesActive || viewMode !== "panel") return;
      const config = workbenchData?.workbench_config;
      if (config && config.mapping.auto_check_updates !== false) {
        await checkForUpdates({ force: false });
      }
    })();
    void refreshUpdateStatus().catch(() => { /* 更新卡展示错误；不阻塞首屏。 */ });
  }
  scheduleUpdatePolling();
}

app.ontoolresult = (result) => {
  const sc = (result?.structuredContent || {}) as Record<string, unknown>;
  if (sc.view === "panel") {
    applyPanelPayload(sc);
    return;
  }

  if (typeof sc.run_id === "string") {
    activateUiResources();
    viewMode = "inline";
    suspendSettingsWork();
    stopUpdatePolling();
    narrowPickerOpen = false;
    stopPanelRefresh();
    const run = sc as unknown as RunSnapshot;
    resetMonitorSelection(run.run_id, run);
    resetRunTimeline(run);
    syncPollingTimers();
    render();
  }
};

function cleanupUiResources(): void {
  resourcesActive = false;
  suspendSettingsWork();
  stopUpdatePolling();
  updateLifecycleSeq++;
  updateStatusSeq++;
  updateCheckSeq++;
  updateStatusRequest = null;
  updateInitialized = updateChecking = updateStarting = false;
  panelScopeInitialized = false;
  selectRunSeq++;
  historyDetailSeq++;
  historyMutationSeq++;
  pendingDestroyRunId = null;
  for (const queue of [monitorRefresh, historyRefresh, statsRefresh, configRefresh]) queue.cancelPending();
  stopPolling();
  stopPanelRefresh();
  for (const timer of [historySearchTimer, toastTimer, interestOpenTimer, interestCloseTimer]) {
    if (timer !== null) window.clearTimeout(timer);
  }
  historySearchTimer = toastTimer = interestOpenTimer = interestCloseTimer = null;
  try {
    interestPolyfillActiveTip?.hidePopover?.();
  } catch {
    // 提示节点可能已经被重绘移除。
  }
  interestPolyfillActiveTip = null;
  disconnectSizeObserver?.();
  disconnectSizeObserver = null;
  document.getElementById("toast-bar")?.classList.add("is-hidden");
  setNarrowPickerOpen(false);
  disconnectAllTablistObservers();
}

app.onclose = cleanupUiResources;
app.ontoolcancelled = cleanupUiResources;
app.onteardown = () => {
  cleanupUiResources();
  return {};
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

function handlePageWakeup(): void {
  if (!resourcesActive || document.hidden) return;
  const now = Date.now();
  if (now - lastWakeupMs < 250) return;
  lastWakeupMs = now;

  syncPollingTimers();
  if (viewMode === "inline") {
    if (activeRunId && currentRun?.status === "running") {
      void fetchIncrementalEvents();
    }
    return;
  }

  if (activeTab === "subagents") {
    if (activeRunId && currentRun?.status === "running") {
      void fetchIncrementalEvents();
    }
    void refreshMonitorRuns();
  } else if (activeTab === "history") {
    void refreshHistory();
  } else if (activeTab === "stats") {
    void refreshStats();
  } else if (activeTab === "models") {
    void refreshWorkbenchConfig(true);
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    suspendSettingsWork();
    stopPolling();
    stopPanelRefresh();
    stopUpdatePolling();
  } else {
    scheduleUpdatePolling();
    scheduleCliInstallPolling();
    handlePageWakeup();
  }
});

window.addEventListener("offline", suspendSettingsWork);
window.addEventListener("online", handlePageWakeup);
window.addEventListener("pagehide", suspendSettingsWork);

window.addEventListener("focus", () => {
  if (!document.hidden) {
    handlePageWakeup();
  }
});

document.addEventListener("pointerdown", (event) => {
  if (narrowPickerOpen && !(event.target as Element | null)?.closest?.(".narrow-agent-switcher-bar")) {
    setNarrowPickerOpen(false);
  }
});
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || event.isComposing || event.defaultPrevented) return;
  if (narrowPickerOpen) {
    event.preventDefault();
    setNarrowPickerOpen(false, true);
  }
});

async function init(): Promise<void> {
  try {
    if (isSidecarSurface) {
      sidecarSid = loadSidecarSid();
      applyDocumentTheme("dark");
      const result = await callTool("open_codex_panel", { tab: "subagents" });
      const payload = result?.structuredContent;
      if (result?.isError || payload?.view !== "panel") {
        throw new Error(extractToolErrorMessage(result, "工作台服务未返回面板数据"));
      }
      applyPanelPayload(payload);
      return;
    }
    await app.connect();
    appConnected = true;
    if (resourcesActive) activateUiResources();
    const ctx = app.getHostContext();
    if (ctx?.theme) applyDocumentTheme(ctx.theme);
    if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  } catch (err) {
    if (sidecarAuthLost) return;
    const root = document.getElementById("root");
    if (!root) return;
    const target = isSidecarSurface ? "Agy Codex 工作台" : "Agy Codex MCP 主机";
    root.innerHTML = `<div class="load-error-card" role="alert">
      <div>连接 ${target} 失败: ${escapeHtml(errorText(err))}</div>
      <div class="load-error-actions"><button type="button" id="retry-connect-btn" class="btn btn-primary btn-sm">重试连接</button></div>
    </div>`;
    document.getElementById("retry-connect-btn")?.addEventListener("click", () => {
      root.innerHTML = `<div class="empty-hint" role="status">正在重新连接 ${target}...</div>`;
      void init();
    });
  }
}

void init();
