import type { CatalogSyncEffortPreset, ModelManagerFilter } from "./types";
import { App, applyDocumentTheme, applyHostStyleVariables } from "@modelcontextprotocol/ext-apps";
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
import { catalogSyncProvider, isBuiltinPreset, isUpdateRunning, MCP_REFRESH_GUIDANCE, remoteUpdateLabel, renderModelsView, renderUpdateCard, updateBlockReason, updateComparisonWarning } from "./views/models";
import { renderMonitorTablist, renderMonitorView, renderNarrowAgentSwitcher, renderOverviewSessionBar, renderScopeSelectOptions } from "./views/monitor";
import { renderAttentionQueue, renderFleetRail } from "./views/fleet";
import { renderStatsView } from "./views/stats";
import { buildMainAgentCopyPrompt } from "./views/handoff_cards";
import { belongsToTraceGroup, orderedThreadTurns, canFollowup, canRetry, renderTraceSlots, renderTraceView, type FollowupDraft, type TraceSlots, type TraceViewState, type TransitionFeedback } from "./views/trace";
import { UI_VERSION } from "./version";
import { PollBackoff } from "./polling";
import { createWorkbenchTransport, createRefreshQueue } from "./transport";
import { createPopoverController, cleanupPopoverResources } from "./popover";
import { createUpdaterController } from "./controllers/updater";
import { createRunActionsController, modelCapacityMessage } from "./controllers/run_actions";
import { createSettingsController, type ConfigFlags } from "./controllers/settings";

const isSidecarSurface = document.querySelector('meta[name="agy-codex-surface"]')?.getAttribute("content") === "sidecar";
const app = new App({ name: "Agy Codex", version: UI_VERSION }, {}, { autoResize: false });
if (typeof HTMLInputElement !== "undefined" && !("switch" in HTMLInputElement.prototype)) {
  document.documentElement.classList.add("no-native-switch");
}

type PanelTab = "subagents" | "history" | "stats" | "models";

let versionMismatchReason: string | null = null;
let sidecarProcessOutdated = false;
let brokerOnlyMismatch = false;
let mcpOutdated = false;
let sidecarReload: AbortController | null = null;
let sidecarReloadMessage: string | null = null;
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
let latestSessionProject: string | null = null;
let latestSessionSeq: number | null = null;
let scopeSessionId: string | null = null;
let scopeSessionTitle: string | null = null;
let scopeSessionProject: string | null = null;
let scopeMode: "session" | "all" = "all";
let manualScopeOverride = false;
let deferredAutoFollowSessionId: string | null = null;
// 只淘汰可重新读取的数据，不淘汰未发送的草稿或写请求幂等键。
class BoundedMap<K, V> extends Map<K, V> {
  constructor(private readonly limit: number) { super(); }
  override set(key: K, value: V): this {
    this.delete(key);
    super.set(key, value);
    if (this.size > this.limit) this.delete(this.keys().next().value!);
    return this;
  }
}
const runsCacheByScope = new BoundedMap<string, { runs: RunSnapshot[]; groups?: ThreadGroupSummary[] }>(12);
const turnEndedWhileComposing = new BoundedMap<string, number>(120);
let pendingSteerToFollowupFocus = false;
let panelScopeInitialized = false;
let attentionRuns: AttentionRunItem[] = [];
const diffPreviewByRunId = new BoundedMap<string, { loading: boolean; error: string | null; payload: DiffPreviewPayload | null; expanded: boolean }>(24);
let closed24hCount = 0;
let newArchiveBadge = false;
let maxConcurrentRuns = 5;

// Monitor / active trace state (strictly isolated from History!)
let panelRuns: RunSnapshot[] = [];
let monitorServerGroups: ThreadGroupSummary[] | undefined;
let narrowPickerOpen = false;
let activeRunId: string | null = null;
let monitorView: "overview" | "detail" = "overview";
let activeDetailTab: "activity" | "prompt" | "diff" | "control" = "activity";
let scopeSwitching = false;
let scopeLoadError: string | null = null;
let pendingScopeAutoEnterMutationSeq: number | null = null;
let pendingFooterForceRefresh = false;
let pendingFooterFocusSelector: string | null = null;
let currentRun: RunSnapshot | null = null;
let inlineStartError: string | null = null;
let monitorTimeline: TimelineEvent[] = [];
let monitorTimelineLoadedRunId: string | null = null;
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
const retrySending = new Set<string>();
let pendingWriteRetryRunId: string | null = null;
let transitionFeedback: TransitionFeedback | null = null;
const followupSending = new Set<string>();
const steerSending = new Set<string>();
let monitorUserPinnedToBottom = true;
let monitorSavedScrollTop = 0;
let latestSeq = 0;
let localStartedMs = Date.now();
let localTimeoutDeadlineMs: number | null = null;
let actionFeedback: string | null = null;
let manualRefreshing = false;
let monitorRunMutationSeq = 0;
let panelShellMounted = false;
const slotHtmlCache = new Map<string, string>();
const traceSlotHtmlCache = new Map<string, string>();
let mountedTraceRunId: string | null = null;
let mountedTraceGroupId: string | null = null;
let mountedCliHintHtml = "";
let chatPreviewObserver: ResizeObserver | null = null;
let observedChatBox: HTMLElement | null = null;
const MAX_CACHED_TURNS = 120;
const turnEventsCache = new BoundedMap<string, TimelineEvent[]>(MAX_CACHED_TURNS);
const turnDetailCache = new BoundedMap<string, RunSnapshot>(MAX_CACHED_TURNS);
const turnEventsLoading = new Set<string>();
const detailInspectTurnIdByGroup = new BoundedMap<string, string>(MAX_CACHED_TURNS);
const activeJumpAnchorByGroup = new BoundedMap<string, string>(MAX_CACHED_TURNS);
const promptRailDismissCancelers = new WeakMap<HTMLElement, () => void>();
let historyActiveDetailTab: "activity" | "prompt" | "diff" | "control" = "activity";
let scrollSpyRafId: number | null = null;
let jumpHighlightTimer: number | null = null;
let jumpScrollSeq = 0;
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
let lastWakeupMs = -Infinity;
let offline = navigator.onLine === false;
let pollEpoch = 0;
const listBackoff = new PollBackoff(updateConnectionBanner);
const eventBackoff = new PollBackoff(updateConnectionBanner);
const historyBackoff = new PollBackoff(updateConnectionBanner);
const composingInputs = new Set<HTMLInputElement>();
const draftSelector = "[data-steer-input], [data-followup-input], [data-followup-image-input], [data-question-input]";
let interactionListeners: AbortController | null = null;
let pointerPressed = false;
let pointerTimer: number | null = null;
let deferredRender = false;
let deferredTimer: number | null = null;
let deferredSlot = false;
let jumpBox: HTMLElement | null = null;
let stopJump: (() => void) | null = null;

// History tab state (strictly isolated from Monitor!)
let historyQuery = "";
let historyFilter: HistoryFilter = "all";
let historyPayload: HistoryPayload | null = null;
let historyLoading = false;
let historySelectedRunId: string | null = null;
let historySelectedRunDetail: RunSnapshot | null = null;
let historyInspecting = false;
let historyMissingRunId: string | null = null;
let historyFilterRelaxedNotice: string | null = null;
let openSessionIds = new Set<string>();
const searchTimers = new Map<string, number>();
let historyTimeline: TimelineEvent[] = [];
let historyTimelineRunId: string | null = null;
let historyExpandedCmdIds = new Set<string>();
let historyGroupOpenOverrides = new Map<string, boolean>();
let historySavedScrollTop = 0;

// Stats tab state
let statsRange: "today" | "7d" | "30d" | "all" = "7d";
let statsPayload: StatsPayload | null = null;
let statsLoading = false;
let statsLoadingRange: StatsPayload["range"] | null = null;
let statsRequestSeq = 0;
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
type HostMcpStatus = NonNullable<RuntimeVersion["host_mcp_status"]>;
let hostMcpStatus: HostMcpStatus | null = null;
let hostStatusTimer: number | null = null;

// 心跳仍新鲜不代表宿主采样仍有效。仅取四个契约字段，不保留原始诊断文本。
function readHostStatus(sample: RuntimeVersion["host_mcp_status"]): HostMcpStatus | null {
  if (sample?.server_name !== "agy-codex_codex") return null;
  const { server_name, checked_at, status, ready } = sample;
  const age = Date.now() / 1000 - checked_at;
  if (!Number.isFinite(checked_at) || age < 0 || age >= 30 || typeof status !== "string") return null;
  const knownReady = /^MCP_SERVER_STATUS_(READY|CONNECTED|RUNNING)$/.test(status);
  const knownFailure = /^MCP_SERVER_STATUS_(DISABLED_BY_ADMIN|DISABLED|ERROR|FAILED|BLOCKED|DISCONNECTED|NOT_REGISTERED)$/.test(status);
  if (knownReady && ready === true || knownFailure && ready === false) return { server_name, checked_at, status, ready };
  return { server_name, checked_at, status: "MCP_SERVER_STATUS_UNKNOWN", ready: null };
}

function setHostStatus(sample: RuntimeVersion["host_mcp_status"]): void {
  const next = readHostStatus(sample);
  if (next && hostMcpStatus && next.checked_at < hostMcpStatus.checked_at) return;
  if (hostStatusTimer !== null) window.clearTimeout(hostStatusTimer);
  hostStatusTimer = null;
  hostMcpStatus = next;
  if (next?.ready === false) {
    // 统计或设置页未必有列表轮询，过期时主动撤掉故障提示。
    hostStatusTimer = window.setTimeout(() => {
      hostStatusTimer = null;
      hostMcpStatus = null;
      updateVersionBanner();
    }, Math.ceil(next.checked_at * 1000 + 30_000 - Date.now()));
  }
}

// Toast, Toggletip & Observer cleanup state
let toastTimer: number | null = null;
// 后台调用可跳过或复用在途请求；强制刷新排在其后，并等待新请求真正结束。
function updateVersionBanner(): void {
  const banner = document.getElementById("version-mismatch-banner");
  if (!banner) return;
  const sidecarReloadBusy = sidecarReload !== null;
  const versionMessage = sidecarReloadMessage
    ? sidecarReloadMessage
    : isSidecarSurface && sidecarProcessOutdated
      ? `当前侧边栏工作台进程仍是旧版（${versionMismatchReason || "版本信息不一致"}），刷新 MCP 不会重启侧边栏。`
      : brokerOnlyMismatch
        ? `后台 Broker 仍为旧版（${versionMismatchReason || "版本信息不一致"}），当前活跃任务结束后将自动切换，无需手动刷新。`
        : mcpOutdated
          ? `检测到工作台与后端版本不一致（${versionMismatchReason || "版本信息不一致"}）。${MCP_REFRESH_GUIDANCE}`
          : "";
  let hostMessage = "";
  const host = readHostStatus(hostMcpStatus);
  if (isSidecarSurface && host?.ready === false) {
    const status = host.status;
    if (status === "MCP_SERVER_STATUS_DISABLED_BY_ADMIN") {
      hostMessage = `agy-codex MCP 未成功拉起或当前已被禁用（${status}），自动派发暂不可用。若未主动禁用该 MCP，请重启 Antigravity 重新加载；当前仍可在工作台查看历史与直连对话。`;
    } else {
      hostMessage = `agy-codex MCP 当前未连接（${status}），自动派发暂不可用；请刷新 MCP 或重启 Antigravity，当前仍可在工作台查看历史与直连对话。`;
    }
  }
  const messages = [hostMessage, versionMessage].filter(Boolean);
  const message = messages.join(" ");
  banner.hidden = !message;
  const showReloadBtn = Boolean(isSidecarSurface && (sidecarProcessOutdated || sidecarReloadMessage));
  const nextHtml = message
    ? `<span class="version-mismatch-copy">${escapeHtml(message)}</span>${showReloadBtn ? `<button type="button" id="reload-sidecar-btn" class="btn btn-sm btn-primary"${sidecarReloadBusy ? " disabled" : ""}>${sidecarReloadBusy ? "正在重载工作台..." : "立即重载工作台"}</button>` : ""}`
    : "";
  if (banner.innerHTML !== nextHtml) {
    banner.innerHTML = nextHtml;
    if (showReloadBtn) {
      banner.querySelector<HTMLButtonElement>("#reload-sidecar-btn")?.addEventListener("click", () => void reloadSidecar());
    }
  }
}

async function reloadSidecar(): Promise<void> {
  if (!isSidecarSurface || !resourcesActive || offline || sidecarReload) return;
  const reload = sidecarReload = new AbortController();
  const active = () => resourcesActive && !offline && !reload.signal.aborted;
  sidecarReloadMessage = null;
  updateVersionBanner();
  try {
    const previous = await transportController.readSidecarInstance(2000, reload.signal);
    if (!active()) return;
    if (!previous) {
      sidecarReloadMessage = "无法确认当前工作台实例，请重试或重新打开工作台。";
      return;
    }
    const result = await callTool("restart_sidecar", {});
    if (!active()) return;
    if (result?.isError || result?.structuredContent?.ok !== true) {
      sidecarReloadMessage = "工作台未接受重启请求，请重新打开 Agy Codex 面板。";
      return;
    }
    await new Promise((resolve) => window.setTimeout(resolve, 1200));
    const deadline = Date.now() + 8000;
    while (active() && Date.now() < deadline) {
      const healthy = await transportController.probeSidecarHealth(Math.min(2000, deadline - Date.now()), reload.signal, previous);
      // 401 已由传输层清理资源并显示重新打开提示，不能继续探测或覆盖提示。
      if (!active() || transportController.isAuthLost()) return;
      if (healthy) { window.location.reload(); return; }
      await new Promise((resolve) => window.setTimeout(resolve, 350));
    }
    if (active()) sidecarReloadMessage = "工作台已触发重启，请重新打开 Agy Codex 面板（或刷新页面）";
  } catch {
    if (active()) sidecarReloadMessage = "未能确认工作台重启，请重新打开 Agy Codex 面板。";
  } finally {
    if (sidecarReload === reload) {
      sidecarReload = null;
      if (resourcesActive) updateVersionBanner();
    }
  }
}

function checkVersionMismatch(payload: RuntimeVersion): void {
  if (Object.prototype.hasOwnProperty.call(payload, "host_mcp_status")) {
    setHostStatus(payload.host_mcp_status);
  }
  const { server_version: server, disk_version: disk, server_commit: runningCommit, disk_commit: diskCommit } = payload;
  const reasons: string[] = [];
  if (!server) reasons.push("当前服务尚未报告版本，可能仍在运行旧版本");
  else if (server !== UI_VERSION) reasons.push(`服务 ${server}，工作台 ${UI_VERSION}`);
  if (disk && server && disk !== server) reasons.push(`服务 ${server}，已安装 ${disk}`);
  if (diskCommit && runningCommit && diskCommit.toLowerCase() !== runningCommit.toLowerCase()) reasons.push(`服务提交 ${runningCommit.slice(0, 8)}，已安装提交 ${diskCommit.slice(0, 8)}`);
  versionMismatchReason = reasons.join("；") || null;
  sidecarProcessOutdated = isSidecarSurface && reasons.length > 0;
  mcpOutdated = !isSidecarSurface && reasons.length > 0;
  const broker = payload.broker_version_mismatch;
  brokerOnlyMismatch = Boolean(broker) && !sidecarProcessOutdated && !mcpOutdated;
  if (broker) {
    const running = [broker.running_version, broker.running_commit ? broker.running_commit.slice(0, 8) : null].filter(Boolean).join(" ");
    const expected = [broker.expected_version, broker.expected_commit ? broker.expected_commit.slice(0, 8) : null].filter(Boolean).join(" ");
    const active = typeof broker.active_runs === "number" ? `，存在 ${broker.active_runs} 个活跃任务，结束后将自动切换` : "，活跃任务结束后将自动切换";
    const brokerDetail = `${running || "旧版本 Broker"}${expected ? `，预期 ${expected}` : ""}${active}`;
    if (brokerOnlyMismatch) versionMismatchReason = brokerDetail;
  }
  updateVersionBanner();
}
function canSendMessage(): boolean {
  if (isSidecarSurface) return false;
  const caps = app.getHostCapabilities() as Record<string, unknown> | undefined;
  return Boolean(caps && caps.message);
}
function updateToastBottomOffset(): void {
  const bar = document.getElementById("toast-bar");
  if (!bar) return;
  let blockerHeight = 0;
  for (const blocker of document.querySelectorAll<HTMLElement>(".trace-footer, .dirty-save-bar:not([hidden])")) {
    if (!blocker.getClientRects().length || getComputedStyle(blocker).visibility === "hidden") continue;
    blockerHeight = Math.max(blockerHeight, blocker.getBoundingClientRect().height);
  }
  if (blockerHeight > 0) bar.style.setProperty("--toast-bottom", `${Math.max(14, Math.ceil(blockerHeight) + 12)}px`);
  else bar.style.removeProperty("--toast-bottom");
}

function showToast(msg: string, actionLabel?: string, actionCb?: () => void): void {
  if (!resourcesActive) return;
  const bar = document.getElementById("toast-bar");
  const msgEl = document.getElementById("toast-msg");
  const actEl = document.getElementById("toast-action") as HTMLButtonElement | null;
  if (!bar || !msgEl || !actEl) return;

  const pause = () => {
    if (toastTimer !== null) window.clearTimeout(toastTimer);
    toastTimer = null;
  };
  const hide = () => {
    pause();
    bar.classList.add("is-hidden");
  };
  const resume = () => {
    pause();
    if (!resourcesActive || bar.classList.contains("is-hidden")) return;
    if (actionLabel && actionCb && (document.activeElement === actEl || actEl.matches(":hover"))) return;
    toastTimer = window.setTimeout(hide, 4200);
  };
  msgEl.textContent = msg;
  actEl.onfocus = actEl.onmouseenter = pause;
  actEl.onblur = actEl.onmouseleave = resume;
  if (actionLabel && actionCb) {
    actEl.textContent = actionLabel;
    actEl.classList.remove("is-hidden");
    actEl.onclick = () => {
      hide();
      actionCb();
    };
  } else {
    actEl.classList.add("is-hidden");
    actEl.onclick = null;
  }
  bar.classList.remove("is-hidden");
  updateToastBottomOffset();
  resume();
}

// 每次替换监控目标都使上一代请求失效，即使后来又切回同一任务。

function resolveSessionMeta(sid: string | null): { title: string | null; project: string | null } {
  if (!sid) return { title: null, project: null };
  const matched = activeSessions.find((s) => s.session_id === sid);
  const title = matched?.title
    ?? (sid === latestSessionId ? latestSessionTitle : null)
    ?? (sid === scopeSessionId ? scopeSessionTitle : null)
    ?? null;
  const project = matched?.project_name
    ?? (sid === latestSessionId ? latestSessionProject : null)
    ?? (sid === scopeSessionId ? scopeSessionProject : null)
    ?? null;
  return { title, project };
}

function withoutEvents(run: RunSnapshot): RunSnapshot {
  const { events, ...snapshot } = run;
  return snapshot;
}

function cacheTurnSnapshot(run: RunSnapshot | null | undefined, events?: TimelineEvent[] | null): void {
  if (!run?.run_id) return;
  turnDetailCache.set(run.run_id, withoutEvents(run));
  const rawEvents = events ?? run.events;
  if (Array.isArray(rawEvents)) {
    turnEventsCache.set(run.run_id, rawEvents.filter((ev) => ev.kind !== "session" && ev.kind !== "turn_done"));
  }
}

// 新选择取代未发出的预取；所有历史/监控补载共享两个连接，显式展开优先。
let olderTurnQueue: string[] = [];
let olderTurnQueueMutation = 0;
function pumpOlderTurns(): void {
  if (!resourcesActive || olderTurnQueueMutation !== monitorRunMutationSeq) return;
  while (olderTurnQueue.length && turnEventsLoading.size < 2) {
    void ensureTurnEventsLoaded(olderTurnQueue.shift()!);
  }
}

async function ensureTurnEventsLoaded(runId: string): Promise<void> {
  if (!resourcesActive || !runId || turnEventsCache.has(runId) || turnEventsLoading.has(runId)) return;
  const mutation = monitorRunMutationSeq;
  const epoch = pollEpoch;
  const current = () => resourcesActive && epoch === pollEpoch && mutation === monitorRunMutationSeq;
  if (turnEventsLoading.size >= 2) {
    if (olderTurnQueueMutation !== mutation) olderTurnQueue = [];
    olderTurnQueueMutation = mutation;
    if (!olderTurnQueue.includes(runId)) olderTurnQueue.unshift(runId);
    return;
  }
  turnEventsLoading.add(runId);
  try {
    const res = await callTool("get_run_events", { run_id: runId, since_seq: 0 });
    const data = res?.structuredContent as RunSnapshot | undefined;
    if (!current() || res?.isError || data?.run_id !== runId || !Array.isArray(data.events)) return;
    const idx = panelRuns.findIndex((r) => r.run_id === runId);
    if (idx >= 0 && !matchesMonitorOwner(data, panelRuns[idx])) return;
    const events: TimelineEvent[] = [];
    mergeTimelineEvents(events, new Map(), data.events);
    const summary = mergeRunSummary(data, panelRuns[idx]);
    if (data.status !== "running") cacheTurnSnapshot(summary, events);
    else turnDetailCache.set(runId, summary);
    if (idx >= 0) panelRuns[idx] = summary;
  } catch {
    // 失败或返回其他轮次都不写空缓存，允许下次展开重试。
  } finally {
    turnEventsLoading.delete(runId);
    pumpOlderTurns();
    if (current() && (viewMode === "inline" || activeTab === "subagents" || activeTab === "history")) {
      renderBackground();
    }
  }
}

function ensureGroupOlderTurnsLoaded(group: ThreadGroupSummary | null | undefined, excludeRunId: string | null): void {
  olderTurnQueueMutation = monitorRunMutationSeq;
  olderTurnQueue = (group?.runs ?? [])
    .filter((r) => r.run_id !== excludeRunId && !r.expired && r.status !== "running" &&
      !turnEventsCache.has(r.run_id) && !turnEventsLoading.has(r.run_id))
    .sort((a, b) => (b.turn_index ?? 0) - (a.turn_index ?? 0))
    .slice(0, 8).map((r) => r.run_id);
  pumpOlderTurns();
}

function applyActiveJumpAnchorDom(shell: HTMLElement | null, anchorId: string | null): void {
  if (!shell || !anchorId) return;
  const groupId = shell.dataset.traceGroup;
  if (groupId) activeJumpAnchorByGroup.set(groupId, anchorId);
  const rail = shell.querySelector<HTMLElement>(".prompt-jump-rail");
  if (!rail) return;
  rail.querySelectorAll<HTMLElement>("[data-jump-anchor]").forEach((btn) => {
    const active = btn.dataset.jumpAnchor === anchorId;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-current", active ? "true" : "false");
  });
}

function syncPromptRailScrollSpy(box: HTMLElement): void {
  if (!isTimelineVisible(box)) return;
  const shell = box.closest<HTMLElement>(".trace-shell");
  if (!shell || !shell.querySelector(".prompt-jump-rail")) return;
  const anchors = Array.from(box.querySelectorAll<HTMLElement>("[data-prompt-anchor]"));
  if (anchors.length < 2) return;
  const boxRect = box.getBoundingClientRect();
  const threshold = boxRect.top + Math.min(84, boxRect.height * 0.28);
  let currentId = anchors[0].dataset.promptAnchor || anchors[0].id;
  if (box.scrollHeight - box.scrollTop - box.clientHeight < 12) {
    const last = anchors[anchors.length - 1];
    currentId = last.dataset.promptAnchor || last.id;
  } else {
    for (const el of anchors) {
      if (el.getBoundingClientRect().top <= threshold) {
        currentId = el.dataset.promptAnchor || el.id;
      } else {
        break;
      }
    }
  }
  applyActiveJumpAnchorDom(shell, currentId);
}

function schedulePromptRailScrollSpy(box: HTMLElement): void {
  if (scrollSpyRafId !== null) return;
  scrollSpyRafId = window.requestAnimationFrame(() => {
    scrollSpyRafId = null;
    syncPromptRailScrollSpy(box);
  });
}

function activeScopeCacheKey(): string {
  return scopeMode === "session" && scopeSessionId ? scopeSessionId : "__all__";
}

function hasActiveComposerInputOrDraft(): boolean {
  if (isEditingDraft()) return true;
  const activeRun = currentRun ?? panelRuns.find((run) => run.run_id === activeRunId);
  const draft = activeRun && followupDrafts.get(runThreadId(activeRun));
  return Boolean(draft && (draft.prompt.trim() || draft.images.length || draft.imageInput?.trim()));
}

let deferredHeadFromId: string | null = null;
function followedGroupId(): string | undefined {
  if (!activeRunId || monitorView !== "detail") return;
  return getMonitorGroups().find((group) => group.head_run_id === activeRunId ||
    (deferredHeadFromId === activeRunId && group.runs.some((r) => r.run_id === activeRunId)))?.thread_group_id;
}

function nextFollowedHead(groups: ThreadGroupSummary[], groupId: string | undefined, editing: boolean): string | null {
  const group = groupId && groups.find((g) => g.thread_group_id === groupId);
  const head = group ? groupHead(group).run_id : null;
  const changed = head && head !== activeRunId ? head : null;
  deferredHeadFromId = changed && editing ? activeRunId : null;
  return editing ? null : changed;
}

function flushDeferredAutoFollow(): void {
  if (!resourcesActive || viewMode !== "panel" || hasActiveComposerInputOrDraft()) return;
  const target = deferredAutoFollowSessionId;
  deferredAutoFollowSessionId = null;
  if (!manualScopeOverride && target && target === latestSessionId && target !== activeScopeParentSessionId()) {
    const meta = resolveSessionMeta(target);
    scopeSessionId = target;
    scopeSessionTitle = meta.title;
    scopeSessionProject = meta.project;
    scopeMode = "session";
    clearMonitorForScopeSwitch();
    syncPollingTimers();
    renderBackground();
    queueMonitorRefresh();
  } else if (deferredHeadFromId && activeRunId === deferredHeadFromId && activeTab === "subagents") {
    const group = getMonitorGroups().find((g) => g.runs.some((r) => r.run_id === activeRunId));
    deferredHeadFromId = null;
    if (group && monitorView === "detail" && groupHead(group).run_id !== activeRunId) {
      void selectRun(groupHead(group).run_id, false, true);
    }
  }
}

function clearTurnEndedNotice(key: string): void { turnEndedWhileComposing.delete(key); }

function noteTurnEnded(previous: RunSnapshot | null | undefined, next: RunSnapshot): void {
  const terminal = next.status === "done" || next.status === "partial" || next.status === "blocked" || next.status === "error" || next.status === "cancelled";
  if (previous?.status !== "running" || !terminal || !activeRunId || next.run_id !== activeRunId) return;
  const key = runThreadId(next);
  const draft = followupDrafts.get(key);
  const focused = document.activeElement instanceof HTMLElement && Boolean(document.activeElement.closest("[data-steer-input]"));
  if (focused || Boolean(draft?.prompt.trim())) {
    turnEndedWhileComposing.set(key, previous.turn_index ?? 1);
    if (focused && (document.activeElement as HTMLElement).id === "steer-prompt") pendingSteerToFollowupFocus = true;
  }
}

function matchesMonitorScope(run: RunSnapshot): boolean {
  const sid = activeScopeParentSessionId();
  return !sid || (run.parent_session_id?.trim() || "default") === sid;
}

function matchesMonitorOwner(run: RunSnapshot, row: RunSnapshot | null): boolean {
  // “全部会话”也要核实详情来源，避免同一条目被冲突的会话或线程元数据重新归组。
  return matchesMonitorScope(run) && Boolean(row && run.run_id === row.run_id &&
    (!row.parent_session_id || !run.parent_session_id || row.parent_session_id === run.parent_session_id) &&
    (!row.thread_group_id || !run.thread_group_id || row.thread_group_id === run.thread_group_id));
}

function mergeRunSummary(fresh: RunSnapshot, previous?: RunSnapshot | null): RunSnapshot {
  const summary = withoutEvents(fresh);
  if (!previous || previous.run_id !== fresh.run_id) return summary;
  // 在途列表可能早于终态增量；列表摘要也不一定携带事件和控制游标。
  if (previous.status !== "running" && summary.status === "running") return withoutEvents(previous);
  if (Number.isFinite(previous.latest_seq)) {
    summary.latest_seq = Math.max(previous.latest_seq!, Number.isFinite(summary.latest_seq) ? summary.latest_seq! : 0);
  }
  return preserveControlCursor(summary, previous);
}

function storeMonitorRuns(runs: RunSnapshot[], groups?: ThreadGroupSummary[]): void {
  const previous = new Map(panelRuns.map((r) => [r.run_id, r]));
  if (currentRun && currentRun.run_id === activeRunId) {
    previous.set(currentRun.run_id, mergeRunSummary(currentRun, previous.get(currentRun.run_id)));
  }
  panelRuns = runs.filter(matchesMonitorScope).map((r) => mergeRunSummary(r, previous.get(r.run_id)));
  const heads = new Map(panelRuns.map((r) => [r.run_id, r]));
  monitorServerGroups = groups?.map((group) => {
    const head = heads.get(group.head_run_id);
    return head && group.status === "running" && head.status !== "running" ? { ...group, status: head.status } : group;
  });
  runsCacheByScope.set(activeScopeCacheKey(), { runs: panelRuns, groups: monitorServerGroups });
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
  if ("latest_session_project" in data) {
    latestSessionProject = typeof data.latest_session_project === "string" && data.latest_session_project.trim()
      ? data.latest_session_project.trim() : null;
  }
  if ("latest_session_seq" in data) {
    latestSessionSeq = typeof data.latest_session_seq === "number" && Number.isFinite(data.latest_session_seq)
      ? data.latest_session_seq : null;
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
  if (latestSessionId && !manualScopeOverride && (scopeMode !== "session" || scopeSessionId !== latestSessionId)) {
    if (hasActiveComposerInputOrDraft()) {
      deferredAutoFollowSessionId = latestSessionId;
    } else {
      deferredAutoFollowSessionId = null;
      scopeSessionId = latestSessionId;
      const meta = resolveSessionMeta(latestSessionId);
      scopeSessionTitle = meta.title;
      scopeSessionProject = meta.project;
      scopeMode = "session";
      // Discard runs belonging to the previous scope before re-fetching for the newly active conversation.
      clearMonitorForScopeSwitch();
      return true;
    }
  }
  if (scopeSessionId) {
    const meta = resolveSessionMeta(scopeSessionId);
    if (meta.title) scopeSessionTitle = meta.title;
    scopeSessionProject = meta.project;
  }
  if ("attention_runs" in data && Array.isArray(data.attention_runs)) attentionRuns = data.attention_runs;
  if (Array.isArray(data.runs)) {
    storeMonitorRuns(data.runs, data.groups);
  }
  if (Array.isArray(data.runs)) {
    activeRunsCount = panelRuns.filter((r) => r.status === "running").length;
  } else if (typeof data.active_runs === "number") {
    activeRunsCount = data.active_runs;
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

function queueMonitorRefresh(): void {
  // 终态或切范围后不能丢掉最后一次对账；后台刷新不强制重载当前详情。
  void monitorRefresh.run(() => loadMonitorRuns(false), "queue").catch((err) => {
    if (resourcesActive) showToast(`刷新活跃监控失败: ${errorText(err)}`);
  });
}

function refreshMonitorRuns(force = false): Promise<void> {
  return monitorRefresh.run(() => loadMonitorRuns(force), force ? "queue" : "skip");
}

async function loadMonitorRuns(force: boolean): Promise<void> {
  if (!resourcesActive || offline) return;
  const epoch = pollEpoch;
  stopPanelRefresh();
  listInFlight = true;
  const configReadSeq = configMutationSeq;
  const listReadSeq = monitorRunMutationSeq;
  const parentSid = activeScopeParentSessionId();
  const current = () => resourcesActive && epoch === pollEpoch && viewMode === "panel" &&
    listReadSeq === monitorRunMutationSeq && parentSid === activeScopeParentSessionId();
  try {
    const res = await callTool("list_runs", {
      status: "all",
      limit: 40,
      include_closed: false,
      ...(parentSid ? { parent_session_id: parentSid } : {}),
    });
    const data = res?.structuredContent as ListRunsPayload | undefined;
    if (!current()) return;
    if (res?.isError || !Array.isArray(data?.runs)) {
      throw new Error(extractToolErrorMessage(res, "任务列表接口返回空数据"));
    }
    if (("scope_session_id" in data && (data.scope_session_id || undefined) !== parentSid) ||
        !data.runs.every(matchesMonitorScope)) throw new Error("任务列表与当前会话不匹配");
    const prevSig = computeMonitorSnapshotSig();
    const prevActiveId = activeRunId;
    listBackoff.reset();
    scopeSwitching = false;
    scopeLoadError = null;
    const oldGroupId = followedGroupId();
    checkVersionMismatch(data);
    const scopeAutoSwitched = applyRunListMetadata(data, configReadSeq);
    if (scopeAutoSwitched) {
      syncPollingTimers();
      renderBackground();
      queueMonitorRefresh();
      return;
    }
    const groups = getMonitorGroups();
    if (pendingScopeAutoEnterMutationSeq === listReadSeq) {
      const shouldAutoEnter = scopeMode === "session" && monitorView === "overview" &&
        activeTab === "subagents" && viewMode === "panel";
      pendingScopeAutoEnterMutationSeq = null;
      if (shouldAutoEnter && groups.length === 1 && groupRunning(groups[0])) {
        await selectRun(groupHead(groups[0]).run_id, false, true);
        return;
      }
    }
    const editing = monitorView === "detail" && hasActiveComposerInputOrDraft();
    const followedId = nextFollowedHead(groups, oldGroupId, editing);

    let focusedChanged = false;
    if (panelRuns.length === 0 || (editing && !panelRuns.some((r) => r.run_id === activeRunId))) {
      // 所选任务已离开列表时不把未完成的输入转给另一项任务。
      monitorView = "overview";
      if (activeRunId !== null || currentRun !== null || monitorTimeline.length > 0) {
        focusedChanged = true;
      }
      if (focusedChanged) resetMonitorSelection(null, null);
      narrowPickerOpen = false;
    } else if (monitorView === "detail" && (followedId || !activeRunId || !panelRuns.some((r) => r.run_id === activeRunId))) {
      const nextId = followedId || groupHead(groups[0]).run_id;
      if (force || activeTab === "subagents") {
        await selectRun(nextId, force, true);
        return;
      }
      resetMonitorSelection(nextId, panelRuns.find((run) => run.run_id === nextId) ?? null);
      focusedChanged = true;
    } else if (monitorView === "detail" && force && activeRunId) {
      await selectRun(activeRunId, true, true);
      return;
    } else if (monitorView === "detail" && activeRunId && currentRun?.run_id === activeRunId && !monitorSelectionPending && activeTab === "subagents") {
      const fresh = panelRuns.find((r) => r.run_id === activeRunId);
      if (fresh) {
        const previous = currentRun;
        const merged = { ...previous, ...preserveControlCursor(fresh, previous), prompt: previous.prompt ?? fresh.prompt };
        if (fresh.status === "running" && previous.status === "running") {
          currentRun = merged;
          focusedChanged = runAlertSignature(merged) !== runAlertSignature(previous) ||
            runMetricSignature(merged) !== runMetricSignature(previous) ||
            runRecoverySignature(merged) !== runRecoverySignature(previous);
        } else if (fresh.status !== previous.status || runRecoverySignature(merged) !== runRecoverySignature(previous)) {
          noteTurnEnded(previous, fresh);
          await selectRun(activeRunId, true, true);
          return;
        }
      }
    }

    const nextSig = computeMonitorSnapshotSig();
    const sigChanged = nextSig !== prevSig || activeRunId !== prevActiveId || focusedChanged;
    if ((force || sigChanged) && viewMode === "panel" && activeTab === "subagents") {
      renderBackground();
    }
  } catch (err) {
    if (!current()) return;
    if (canPollMonitorList()) listBackoff.fail();
    if (pendingScopeAutoEnterMutationSeq === listReadSeq) pendingScopeAutoEnterMutationSeq = null;
    if (scopeSwitching) {
      scopeSwitching = false;
      scopeLoadError = errorText(err);
      renderBackground();
    }
    if (force) throw err;
  } finally {
    listInFlight = false;
    syncTickTimer();
    // 列表刷新不抢跑、不推迟已有的增量请求。
    if (pollTimer === null) scheduleNextEventPoll();
    scheduleNextMonitorListRefresh();
  }
}

async function selectRun(runId: string, force = false, background = false): Promise<void> {
  pendingScopeAutoEnterMutationSeq = null;
  if (!resourcesActive || !runId) return;
  const listRun = panelRuns.find((r) => r.run_id === runId) ?? null;
  if (viewMode === "panel" && (!listRun || !matchesMonitorScope(listRun))) return;
  if (viewMode === "panel" && activeTab === "subagents") {
    const prevThread = currentRun ? runThreadId(currentRun) : null;
    const nextThread = listRun ? runThreadId(listRun) : null;
    const enteringNewThread = monitorView !== "detail" || (!force && prevThread !== nextThread && activeRunId !== runId);
    monitorView = "detail";
    if (enteringNewThread) activeDetailTab = "activity";
  }
  const keepVisibleTrace = activeRunId === runId && currentRun?.run_id === runId;
  const token = keepVisibleTrace ? ++selectRunSeq : resetMonitorSelection(runId, listRun);
  try {
    monitorSelectionPending = true;
    syncPollingTimers();
    if ((!background || !keepVisibleTrace) && (viewMode === "inline" || activeTab === "subagents")) {
      if (background) renderBackground();
      else render();
    }
    const res = await callTool("get_run_events", { run_id: runId, since_seq: 0 });
    if (!resourcesActive || token !== selectRunSeq || activeRunId !== runId) return;
    const data = res?.structuredContent as RunSnapshot | undefined;
    if (res?.isError || data?.run_id !== runId || (viewMode === "panel" && !matchesMonitorOwner(data, listRun))) {
      throw new Error(extractToolErrorMessage(res, "任务事件接口返回空数据"));
    }
    if (data.status !== "running" || currentRun?.status === "running") {
      eventBackoff.reset();
      const previous = keepVisibleTrace ? currentRun : listRun;
      const snapshot = preserveControlCursor(data, previous);
      noteTurnEnded(previous, snapshot);
      const mergedRun = { ...previous, ...snapshot, latest_seq: eventCursor(snapshot) };
      resetRunTimeline(mergedRun, keepVisibleTrace);
      if (mergedRun.status !== "running") {
        cacheTurnSnapshot(mergedRun, monitorTimeline);
      } else {
        turnDetailCache.set(runId, withoutEvents(mergedRun));
      }
      const idx = panelRuns.findIndex((r) => r.run_id === runId);
      if (idx >= 0) panelRuns[idx] = mergeRunSummary({ ...panelRuns[idx], ...currentRun! }, panelRuns[idx]);
      const ownerGroup = getMonitorGroups().find((g) => g.runs.some((r) => r.run_id === runId));
      ensureGroupOlderTurnsLoaded(ownerGroup, runId);
    }
  } catch (err) {
    if (force && resourcesActive && token === selectRunSeq && activeRunId === runId) throw err;
    // 保留列表摘要；下一次轮询从 0 重新取日志。
  } finally {
    if (token === selectRunSeq && activeRunId === runId) {
      monitorSelectionPending = false;
      syncPollingTimers();
      if (viewMode === "inline" || activeTab === "subagents") renderBackground();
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

const historyItemIndexById = new Map<string, number>();
function populateHistoryTimelineFromRun(run: RunSnapshot | null): void {
  const sameRun = run && historyTimelineRunId === run.run_id;
  if (!sameRun) {
    historyTimelineRunId = run?.run_id ?? null;
    historyTimeline = [];
    historyItemIndexById.clear();
    historyExpandedCmdIds = new Set();
    historyGroupOpenOverrides = new Map();
    historySavedScrollTop = 0;
  }
  if (Array.isArray(run?.events) && (!sameRun || eventCursor(run) > 0)) {
    mergeTimelineEvents(historyTimeline, historyItemIndexById, run.events, sameRun ? undefined : historyExpandedCmdIds);
  }
}

function refreshHistory(focusRunId?: string, queueIfBusy = false): Promise<void> {
  return historyRefresh.run(() => loadHistory(focusRunId), queueIfBusy ? "queue" : "skip");
}

function historyReadGuard(reqQuery: string, reqFilter: HistoryFilter, mutation: number) {
  return () => resourcesActive && reqQuery === historyQuery && reqFilter === historyFilter && mutation === historyMutationSeq;
}

function clearHistoryFocusNotice(): void {
  historyMissingRunId = null;
  historyFilterRelaxedNotice = null;
}

async function loadHistory(focusRunId?: string): Promise<void> {
  if (!resourcesActive) return;
  let reqQuery = historyQuery;
  let reqFilter = historyFilter;
  const mutation = historyMutationSeq;
  let current = historyReadGuard(reqQuery, reqFilter, mutation);
  const detailAtStart = historyDetailSeq;
  const locate = (sessions: ReturnType<typeof visibleHistorySessions>, id: string | null | undefined) =>
    id ? sessions.find((session) => session.runs.some((run) => run.run_id === id)) : undefined;
  const fetchHistory = async () => {
    const res = await callTool("get_history", { query: reqQuery, filter: reqFilter, limit: 80 });
    const data = res?.structuredContent as HistoryPayload | undefined;
    if (res?.isError || !Array.isArray(data?.sessions)) {
      throw new Error(extractToolErrorMessage(res, "历史对话接口返回空数据"));
    }
    return data;
  };
  let locatingAgain = false;
  historyLoading = true;
  historyLoadError = null;
  if (focusRunId) clearHistoryFocusNotice();
  if (!historyPayload && activeTab === "history") renderBackground();
  try {
    let data = await fetchHistory();
    if (!current()) return;
    let sessions = visibleHistorySessions(data, reqFilter);
    // 列表请求在途时，用户随后点选的轮次优先于请求携带的焦点。
    const focus = detailAtStart === historyDetailSeq ? focusRunId : undefined;
    if (focus && !locate(sessions, focus) && (reqQuery.trim() !== "" || reqFilter !== "all")) {
      historyQuery = reqQuery = "";
      historyFilter = reqFilter = "all";
      current = historyReadGuard(reqQuery, reqFilter, mutation);
      locatingAgain = true;
      historyFilterRelaxedNotice = "已自动放宽历史筛选条件以定位目标任务。";
      data = await fetchHistory();
      if (!current() || detailAtStart !== historyDetailSeq) return;
      sessions = visibleHistorySessions(data, reqFilter);
    }
    historyPayload = data;
    if (typeof data.retention_hours === "number") retentionHours = data.retention_hours;
    if (openSessionIds.size === 0 && sessions.length > 0) openSessionIds.add(sessions[0].session_id);
    const owner = focus ? locate(sessions, focus) : undefined;
    if (focus) {
      historyMissingRunId = owner ? null : focus;
      historyInspecting = Boolean(owner);
      if (owner) openSessionIds.add(owner.session_id);
    }
    const target = focus ? owner?.runs.find((r) => r.run_id === focus) : historyMissingRunId ? null :
      locate(sessions, historySelectedRunId)?.runs.find((r) => r.run_id === historySelectedRunId)
      ?? (sessions[0]?.groups[0] ? groupHead(sessions[0].groups[0]) : null);
    if (target) await loadHistoryRunDetail(target.run_id, true);
    else {
      historyDetailSeq++;
      historySelectedRunId = null;
      historySelectedRunDetail = null;
      populateHistoryTimelineFromRun(null);
    }
  } catch (err) {
    if (current() && (!locatingAgain || detailAtStart === historyDetailSeq)) historyLoadError = errorText(err);
  } finally {
    historyLoading = false;
    if (current()) {
      if (activeTab === "history" && viewMode === "panel") renderBackground();
      syncPollingTimers();
    }
  }
}

async function loadHistoryRunDetail(runId: string, background = false): Promise<void> {
  if (!resourcesActive) return;
  const detailToken = ++historyDetailSeq;
  const valid = historyReadGuard(historyQuery, historyFilter, historyMutationSeq);
  const current = () => valid() && detailToken === historyDetailSeq && historySelectedRunId === runId;
  const sessions = visibleHistorySessions(historyPayload, historyFilter);
  const summaryRun = sessions.flatMap((s) => s.runs).find((r) => r.run_id === runId) ?? null;
  if (historySelectedRunId !== runId) {
    pendingWriteRetryRunId = null;
    pendingDestroyRunId = null;
    if (summaryRun && historySelectedRunDetail && runThreadId(summaryRun) !== runThreadId(historySelectedRunDetail)) {
      historyActiveDetailTab = "activity";
    }
  }
  historySelectedRunId = runId;
  if (historyTimelineRunId !== runId || summaryRun?.expired) {
    historySelectedRunDetail = summaryRun;
    populateHistoryTimelineFromRun(null);
  }
  if (!background && activeTab === "history" && viewMode === "panel") render();
  if (summaryRun?.expired) return;
  try {
    const res = await callTool("get_run_events", { run_id: runId, since_seq: 0 });
    if (!current()) return;
    const data = res?.structuredContent as RunSnapshot | undefined;
    if (res?.isError || data?.run_id !== runId || !Array.isArray(data.events)) {
      throw new Error(extractToolErrorMessage(res, "历史事件接口返回无效数据"));
    }
    historyBackoff.reset();
    historyLoadError = null;
    const previous = historySelectedRunDetail;
    const detail = mergeRunSummary({ ...summaryRun, ...data, latest_seq: eventCursor(data) }, previous);
    historySelectedRunDetail = { ...previous, ...detail };
    populateHistoryTimelineFromRun(data);
    if (detail.status !== "running") cacheTurnSnapshot(historySelectedRunDetail, historyTimeline);
    const group = sessions.flatMap((s) => s.groups).find((g) => g.runs.some((r) => r.run_id === runId));
    ensureGroupOlderTurnsLoaded(group, runId);
  } catch (err) {
    if (current()) historyLoadError = errorText(err);
  } finally {
    if (!background && current() && activeTab === "history" && viewMode === "panel") {
      renderBackground();
      syncPollingTimers();
    }
  }
}

function refreshStats(queueIfBusy = false): Promise<void> {
  return statsRefresh.run(loadStats, queueIfBusy ? "queue" : "skip");
}

async function loadStats(): Promise<void> {
  if (!resourcesActive) return;
  const reqSeq = ++statsRequestSeq;
  const reqRange = statsRange;
  const epoch = pollEpoch;
  const current = () => resourcesActive && epoch === pollEpoch && reqSeq === statsRequestSeq && reqRange === statsRange;
  statsLoadingRange = reqRange;
  statsLoading = true;
  statsLoadError = null;
  if (statsPayload?.range !== reqRange && activeTab === "stats") renderBackground();
  try {
    const res = await callTool("get_stats", { scope: "antigravity", range: reqRange });
    if (!current()) return;
    const data = res?.structuredContent as StatsPayload | undefined;
    if (res?.isError || !data || data.range !== reqRange) {
      throw new Error(extractToolErrorMessage(res, "统计接口返回空数据或周期不匹配"));
    }
    statsPayload = data;
  } catch (err) {
    if (current()) statsLoadError = errorText(err);
  } finally {
    if (current()) {
      statsLoading = false;
      statsLoadingRange = null;
      if (activeTab === "stats" && viewMode === "panel") renderBackground();
    }
  }
}

function changeStatsRange(range: StatsPayload["range"]): void {
  if (range === statsRange) return;
  statsRequestSeq++;
  statsRange = range;
  statsLoadError = null;
  statsLoading = true;
  statsLoadingRange = range;
  render();
  void refreshStats(true);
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
  let message: string | null = null;
  try {
    if (tab === "subagents") {
      await refreshMonitorRuns(true);
    } else if (tab === "history") {
      await refreshHistory(undefined, true);
      if (historyLoadError) throw new Error(historyLoadError);
    } else if (tab === "stats") {
      await refreshStats(true);
      if (statsLoadError) throw new Error(statsLoadError);
    } else {
      const [configResult, statusResult] = await Promise.allSettled([refreshWorkbenchConfig(true), refreshUpdateStatus()]);
      if (modelsLoadError) throw new Error(modelsLoadError);
      if (configResult.status === "rejected") throw configResult.reason;
      if (statusResult.status === "rejected") throw statusResult.reason;
    }
  } catch (err) {
    message = `${failurePrefix}: ${errorText(err)}`;
  } finally {
    await minFeedback;
    manualRefreshing = false;
    paintManualRefreshButton();
  }
  if (message) showToast(message);
}
function revealMonitorRunScope(run: RunSnapshot): void {
  if (!matchesMonitorScope(run)) {
    scopeMode = "all";
    manualScopeOverride = true;
    deferredAutoFollowSessionId = null;
  }
}

function focusTransitionRun(run: RunSnapshot): void {
  const previousRun = currentRun;
  const targetGroupId = runThreadId(run);
  const sameThread = Boolean(previousRun && runThreadId(previousRun) === targetGroupId);
  if (previousRun && monitorTimelineLoadedRunId === previousRun.run_id) {
    cacheTurnSnapshot(previousRun, monitorTimeline);
  }
  activeTab = "subagents";
  monitorView = "detail";
  if (!sameThread) activeDetailTab = "activity";
  detailInspectTurnIdByGroup.delete(targetGroupId);
  narrowPickerOpen = false;
  revealMonitorRunScope(run);
  monitorRunMutationSeq++;
  const oldGroup = getMonitorGroups().find((group) => group.thread_group_id === targetGroupId);
  panelRuns = [run, ...panelRuns.filter((previous) => previous.run_id !== run.run_id)];
  // 本地先合并新 head，保留截断列表中的总轮数，随后从服务端对账。
  if (run.thread_group_id) {
    const group = buildThreadGroups(panelRuns).find((item) => item.thread_group_id === run.thread_group_id)!;
    const replacement = { ...group, turn_count: Math.max(group.turn_count, oldGroup?.turn_count ?? 0, run.turn_index ?? 1) };
    monitorServerGroups = [...(monitorServerGroups ?? []).filter((item) => item.thread_group_id !== group.thread_group_id), replacement];
  }
  activeRunsCount = panelRuns.filter((item) => item.status === "running").length;
  resetMonitorSelection(run.run_id, run);
  monitorUserPinnedToBottom = true;
  if (Array.isArray(run.events)) resetRunTimeline(run);
  syncPollingTimers();
  void refreshMonitorRuns(true).catch((err) => showToast(`新轮次已启动，刷新失败: ${errorText(err)}`));
}
function findActionRun(runId: string): RunSnapshot | undefined {
  if (viewMode === "panel" && activeTab === "history") {
    if (historySelectedRunDetail?.run_id === runId) return historySelectedRunDetail;
    return visibleHistorySessions(historyPayload, historyFilter).flatMap((session) => session.runs)
      .find((run) => run.run_id === runId);
  }
  return currentRun?.run_id === runId ? currentRun : panelRuns.find((run) => run.run_id === runId);
}
const updateMarkup = new WeakMap<Element, string>();
function switchTab(tab: PanelTab, focusHistoryRunId?: string): void {
  pendingScopeAutoEnterMutationSeq = null;
  cancelStopConfirmation(false);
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

function getMonitorTraceViewState(groupId?: string | null): TraceViewState {
  const effectiveGroupId = groupId ?? (currentRun ? runThreadId(currentRun) : null);
  return {
    timelineEntries: monitorTimeline,
    timelineRunId: monitorTimelineLoadedRunId,
    expandedCmdIds: monitorExpandedCmdIds,
    groupOpenOverrides: monitorGroupOpenOverrides,
    traceExpandedOverrides,
    promptExpandedIds,
    provenanceExpandedIds,
    controlEventsCollapsedIds,
    expandedControlPreviewKeys,
    followupDrafts,
    isSidecarSurface,
    ...getStopState(activeRunId),
    retrySending: retrySending.has(activeRunId ?? ""),
    pendingWriteRetryRunId,
    pendingDestroyRunId,
    destroyFromList,
    lifecycleBusy,
    getTransitionFeedback,
    transitionFeedback: getTransitionFeedback(activeRunId),
    followupSending: followupSending.has(activeRunId ?? ""),
    steerSending: steerSending.has(activeRunId ?? ""),
    userPinnedToBottom: monitorUserPinnedToBottom,
    canSendMessage: canSendMessage(),
    retentionHours,
    actionFeedback,
    turnEndedNoticeTurnIndex: currentRun ? turnEndedWhileComposing.get(runThreadId(currentRun)) ?? null : null,
    diffPreviewByRunId,
    turnEventsByRunId: turnEventsCache,
    turnDetailsByRunId: turnDetailCache,
    turnLoadingIds: turnEventsLoading,
    detailInspectTurnId: effectiveGroupId ? detailInspectTurnIdByGroup.get(effectiveGroupId) ?? null : null,
    activeJumpAnchor: null,
  };
}

function getHistoryTraceViewState(groupId?: string | null): TraceViewState {
  const effectiveGroupId = groupId ?? (historySelectedRunDetail ? runThreadId(historySelectedRunDetail) : null);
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
    isSidecarSurface,
    ...getStopState(historySelectedRunId),
    retrySending: retrySending.has(historySelectedRunId ?? ""),
    pendingWriteRetryRunId,
    pendingDestroyRunId,
    destroyFromList,
    lifecycleBusy,
    transitionFeedback: getTransitionFeedback(historySelectedRunId),
    followupSending: false,
    steerSending: false,
    userPinnedToBottom: false,
    canSendMessage: false,
    retentionHours,
    actionFeedback: null,
    diffPreviewByRunId,
    turnEventsByRunId: turnEventsCache,
    turnDetailsByRunId: turnDetailCache,
    turnLoadingIds: turnEventsLoading,
    detailInspectTurnId: effectiveGroupId ? detailInspectTurnIdByGroup.get(effectiveGroupId) ?? null : null,
    activeJumpAnchor: null,
  };
}
function setNarrowPickerOpen(open: boolean, restoreFocus = false): void {
  const picker = document.getElementById("narrow-agent-picker-btn");
  const popover = document.getElementById("narrow-agent-popover");
  narrowPickerOpen = open;
  if (!picker || !popover) return;
  picker.setAttribute("aria-expanded", String(open));
  popover.hidden = !open;
  if (open) {
    popover.querySelector<HTMLElement>('[role="option"][aria-selected="true"]')?.focus();
  } else if (restoreFocus) {
    picker.focus();
  }
}

function pruneComposingInputs(): void {
  for (const input of composingInputs) {
    if (input.isConnected === false) composingInputs.delete(input);
  }
}

function isComposingInput(input: HTMLInputElement): boolean {
  pruneComposingInputs();
  return composingInputs.has(input);
}

function isEditingDraft(): boolean {
  pruneComposingInputs();
  return Boolean(document.activeElement?.matches?.(draftSelector)) ||
    Array.from(composingInputs).some((el) => el.matches(draftSelector));
}

function renderBackground(): void {
  pruneComposingInputs();
  if (!resourcesActive) return;
  if (pointerPressed || composingInputs.size) {
    deferredRender = true;
    return;
  }
  render();
}

function flushAfterInteraction(): void {
  pruneComposingInputs();
  if (deferredTimer !== null) return;
  // pointerup 之后先让浏览器把 click 派发给原节点，再合并重绘。
  deferredTimer = window.setTimeout(() => {
    deferredTimer = null;
    pruneComposingInputs();
    if (!resourcesActive || pointerPressed || composingInputs.size) return;
    flushDeferredAutoFollow();
    if (deferredRender || deferredSlot) renderBackground();
  }, 0);
}

function cacheMountedTraceSlots(shell: HTMLElement, slots?: TraceSlots): void {
  traceSlotHtmlCache.clear();
  mountedTraceRunId = shell.dataset.traceRun ?? null;
  mountedTraceGroupId = shell.dataset.traceGroup ?? null;
  if (slots) for (const [key, value] of Object.entries(slots)) traceSlotHtmlCache.set(key, value);
}

// 焦点所在输入不要重建。发送锁及失败回执独立于草稿，在原节点应用。
function syncFocusedFooter(el: HTMLElement, nextHtml: string): void {
  const template = document.createElement("template");
  template.innerHTML = nextHtml;
  for (const node of el.querySelectorAll<HTMLInputElement | HTMLButtonElement>("input[id], button[id]")) {
    const next = template.content.getElementById(node.id);
    if (node instanceof HTMLInputElement) {
      if (composingInputs.has(node)) continue;
      node.readOnly = !(next instanceof HTMLInputElement) || next.readOnly;
    } else {
      node.disabled = !(next instanceof HTMLButtonElement) || next.disabled;
      if (next && !next.childElementCount) node.textContent = next.textContent;
    }
  }
}

function requestFooterRefresh(focusSelector?: string): void {
  pendingFooterForceRefresh = true;
  pendingFooterFocusSelector = focusSelector ?? null;
  render();
}

function footerStructureSig(container: ParentNode): string {
  return ["[data-steer-form]", "[data-followup-form]", "[data-pending-question-form]", "#followup-image-input",
    ".trace-turn-ended-notice", ".live-steer-unavailable"].map((selector) => Number(Boolean(container.querySelector(selector))))
    .concat(container.querySelectorAll(".image-path-chips li").length).join(":");
}

function finishFooterRefresh(): void {
  updateToastBottomOffset();
  if (!pendingFooterForceRefresh) return;
  pruneComposingInputs();
  const footer = document.querySelector('[data-trace-slot="footer"]');
  if (footer && Array.from(composingInputs).some((input) => footer.contains(input))) return;
  const selector = pendingFooterFocusSelector;
  pendingFooterForceRefresh = false;
  pendingFooterFocusSelector = null;
  if (selector) footer?.querySelector<HTMLElement>(selector)?.focus({ preventScroll: true });
}

function patchMonitorTraceSlots(shell: HTMLElement, slots: TraceSlots): HTMLElement[] {
  pruneComposingInputs();
  const patched: HTMLElement[] = [];
  for (const key of Object.keys(slots) as (keyof TraceSlots)[]) {
    const nextHtml = slots[key];
    if (traceSlotHtmlCache.get(key) === nextHtml && !(key === "footer" && pendingFooterForceRefresh)) continue;
    const el = shell.querySelector<HTMLElement>(`[data-trace-slot="${key}"]`);
    if (!el) continue;
    if (key === "footer") {
      const template = document.createElement("template");
      template.innerHTML = nextHtml;
      const composing = Array.from(composingInputs).some((input) => el.contains(input));
      const focused = document.activeElement;
      if (composing || (!pendingFooterForceRefresh && el.contains(focused) && footerStructureSig(el) === footerStructureSig(template.content))) {
        deferredSlot = true;
        traceSlotHtmlCache.delete(key);
        syncFocusedFooter(el, nextHtml);
        continue;
      }
      if (focused?.id === "steer-prompt" && el.contains(focused) && template.content.querySelector("#followup-prompt")) {
        pendingSteerToFollowupFocus = true;
      }
    }
    const rail = key === "jumpRail" ? el.querySelector<HTMLElement>(".prompt-jump-rail") : null;
    if (rail && nextHtml) {
      const template = document.createElement("template");
      template.innerHTML = nextHtml;
      const next = template.content.querySelector(".prompt-jump-rail");
      if (next) rail.replaceChildren(...next.childNodes);
      else el.innerHTML = nextHtml;
    } else el.innerHTML = nextHtml;
    traceSlotHtmlCache.set(key, nextHtml);
    patched.push(el);
  }
  const stage = shell.querySelector<HTMLElement>(".trace-activity-stage");
  if (stage) stage.classList.toggle("has-jump-rail", Boolean(slots.jumpRail));
  shell.querySelectorAll<HTMLElement>("[data-detail-panel]").forEach((panel) => {
    if (panel.dataset.detailPanel === activeDetailTab) panel.removeAttribute("hidden");
    else if (!panel.hasAttribute("hidden")) panel.setAttribute("hidden", "until-found");
  });
  return patched;
}

function isTimelineVisible(box: HTMLElement): boolean {
  return !box.closest("[data-detail-panel][hidden]");
}

function refreshControlPreviewToggles(shell: HTMLElement): void {
  const panel = shell.querySelector<HTMLElement>('[data-detail-panel="control"]');
  if (!panel || panel.hasAttribute("hidden")) return;
  for (const button of panel.querySelectorAll<HTMLButtonElement>("[data-control-overflow-toggle]")) {
    if (button.getAttribute("aria-expanded") === "true") continue;
    const preview = button.previousElementSibling;
    if (preview?.matches(".control-event-preview")) button.hidden = preview.scrollHeight <= preview.clientHeight + 1;
  }
}

function refreshChatPreviewToggles(box: HTMLElement): void {
  const shell = box.closest<HTMLElement>(".trace-shell");
  if (shell) refreshControlPreviewToggles(shell);
  if (!isTimelineVisible(box)) return;
  for (const button of box.querySelectorAll<HTMLButtonElement>("[data-chat-overflow-toggle]")) {
    const text = button.previousElementSibling;
    if (text) button.hidden = text.scrollHeight <= text.clientHeight;
  }
}

function observeChatPreviews(box: HTMLElement | null): void {
  if (observedChatBox === box) return;
  chatPreviewObserver?.disconnect();
  chatPreviewObserver = null;
  observedChatBox = box;
  if (box && typeof ResizeObserver !== "undefined") {
    chatPreviewObserver = new ResizeObserver(() => refreshChatPreviewToggles(box));
    chatPreviewObserver.observe(box);
  }
}

function render(): void {
  if (!resourcesActive) return;
  const root = document.getElementById("root");
  if (!root) return;

  deferredSlot = deferredRender = false;
  let mountedSlots: TraceSlots | undefined;
  const onTraceSlots = (slots: TraceSlots) => { mountedSlots = slots; };
  const wasFocused = document.activeElement as HTMLElement | null;
  const overviewScroll = root.querySelector<HTMLElement>(".overview-card-list")?.scrollTop;
  const openPopovers = Array.from(root.querySelectorAll<HTMLElement>("[popover][id]"))
    .filter(el => typeof el.showPopover === "function" && el.matches(":popover-open")).map(el => el.id);
  const railOpen = Boolean(root.querySelector(".prompt-jump-rail.is-open"));
  const historySearch = wasFocused instanceof HTMLInputElement && wasFocused.id === "history-search-input"
    ? [wasFocused.selectionStart, wasFocused.selectionEnd] : null;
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
  const followupFocus = wasFocused instanceof HTMLInputElement && wasFocused.matches(draftSelector) ? wasFocused.id : "";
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
  const activityWasVisible = Boolean(existingBox && isTimelineVisible(existingBox));
  const viewTop = activityWasVisible ? existingBox!.getBoundingClientRect().top : 0;
  const anchor = activityWasVisible ? Array.from(existingBox!.querySelectorAll<HTMLElement>("[data-prompt-anchor], [data-trace-turn]"))
    .find(el => el.getBoundingClientRect().bottom > viewTop) : null;
  const anchorOffset = anchor ? anchor.getBoundingClientRect().top - viewTop : 0;
  const restoreUi = () => {
    disconnectAllTablistObservers();
    const list = root.querySelector<HTMLElement>(".overview-card-list");
    if (list && overviewScroll !== undefined) list.scrollTop = overviewScroll;
    const next = root.querySelector<HTMLElement>(".trace-shell");
    if (railOpen && trace && next?.dataset.traceGroup === trace.dataset.traceGroup && next?.dataset.traceMode === trace.dataset.traceMode) {
      next?.querySelector(".prompt-jump-rail")?.classList.add("is-open");
    }
    if (!document.activeElement?.matches?.("select")) for (const id of openPopovers) {
      const el = document.getElementById(id);
      if (el?.isConnected && el.hasAttribute("popover") && !el.matches(":popover-open")) el.showPopover();
    }
    if (pendingSteerToFollowupFocus) {
      const input = document.querySelector<HTMLInputElement>("#followup-prompt");
      if (input && input.dataset.followupInput === activeRunId) {
        pendingSteerToFollowupFocus = false;
        if (!document.activeElement || document.activeElement === document.body || followupFocus === "steer-prompt") {
          input.focus({ preventScroll: true });
          input.setSelectionRange(input.value.length, input.value.length);
        }
      }
    }
  };
  const currentMonitorId = trace?.dataset.traceMode === "monitor" ? trace.dataset.traceRun : undefined;
  const currentMonitorGroup = trace?.dataset.traceMode === "monitor" ? trace.dataset.traceGroup : undefined;
  const previousMessages = new Set(Array.from(existingBox?.querySelectorAll<HTMLElement>("[data-chat-message]") ?? [], (el) => el.dataset.chatMessage));
  const previousTurnBlocks = new Set(Array.from(existingBox?.querySelectorAll<HTMLElement>("[data-trace-turn]") ?? [], (el) => el.dataset.traceTurn));
  if (existingBox && trace && activityWasVisible) {
    if (trace.dataset.traceMode === "history" && trace.dataset.traceRun === historySelectedRunId) {
      historySavedScrollTop = existingBox.scrollTop;
    } else if (currentMonitorId === activeRunId) {
      monitorSavedScrollTop = existingBox.scrollTop;
      monitorUserPinnedToBottom =
        existingBox.scrollHeight - existingBox.scrollTop - existingBox.clientHeight < 36;
    }
  }
  const finishTimelinePatch = (changed: boolean) => {
    restoreUi();
    const box = document.getElementById("timeline-box");
    observeChatPreviews(box);
    if (box) refreshChatPreviewToggles(box);
    if (!box || !isTimelineVisible(box)) return;
    if (!changed && activityWasVisible) {
      const shell = box.closest<HTMLElement>(".trace-shell");
      const savedAnchor = shell?.dataset.traceGroup ? activeJumpAnchorByGroup.get(shell.dataset.traceGroup) : null;
      if (savedAnchor) applyActiveJumpAnchorDom(shell, savedAnchor);
      return;
    }
    // A native event replacing its legacy receipt has the same rendered key.
    const nextTrace = box.closest<HTMLElement>('[data-trace-mode="monitor"]');
    const sameMonitor = Boolean(
      (currentMonitorId && currentMonitorId === nextTrace?.dataset.traceRun) ||
      (currentMonitorGroup && currentMonitorGroup === nextTrace?.dataset.traceGroup),
    );
    const newMessage = sameMonitor && (
      Array.from(box.querySelectorAll<HTMLElement>("[data-chat-message]")).some((el) => !previousMessages.has(el.dataset.chatMessage)) ||
      Array.from(box.querySelectorAll<HTMLElement>("[data-trace-turn]")).some((el) => !previousTurnBlocks.has(el.dataset.traceTurn))
    );
    if (jumpBox === box) return;
    const history = box.closest<HTMLElement>('[data-trace-mode="history"]');
    if (anchor && ((sameMonitor && !monitorUserPinnedToBottom) || (history && history.dataset.traceRun === trace?.dataset.traceRun))) {
      const found = Array.from(box.querySelectorAll<HTMLElement>("[data-prompt-anchor], [data-trace-turn]"))
        .find(el => anchor.id ? el.id === anchor.id : el.dataset.traceTurn === anchor.dataset.traceTurn);
      if (found) {
        box.scrollTop += found.getBoundingClientRect().top - box.getBoundingClientRect().top - anchorOffset;
        if (history) historySavedScrollTop = box.scrollTop;
        else monitorSavedScrollTop = box.scrollTop;
      }
    }
    restoreTimelineScroll(box, newMessage);
    syncPromptRailScrollSpy(box);
  };

  root.className = viewMode === "panel" ? "app is-panel" : "app is-inline";

  if (viewMode === "inline") {
    const wasPanel = panelShellMounted;
    panelShellMounted = false;
    if (!currentRun) {
      root.innerHTML = inlineStartError
        ? `<div class="load-error-card" role="alert">${escapeHtml(inlineStartError)}</div>`
        : `<div class="empty-hint" style="padding:12px">等待 Codex Worker 启动...</div>`;
      finishTimelinePatch(true);
      finishFooterRefresh();
      updateConnectionBanner();
      return;
    }
    const state = { ...getMonitorTraceViewState(), onTraceSlots };
    const opts = { inline: true, compact: true, activeDetailTab };
    if (!wasPanel && trace && currentMonitorId === currentRun.run_id && mountedTraceRunId === currentRun.run_id) {
      const patched = patchMonitorTraceSlots(trace, renderTraceSlots(currentRun, state, opts));
      const changed = patched.some((el) => el.dataset.traceSlot === "tabActivity" || el.dataset.traceSlot === "jumpRail");
      if (changed) restorePreviews();
      paintLiveTimers();
      for (const container of patched) bindInteractions(container);
      finishTimelinePatch(changed);
    } else {
      root.innerHTML = renderTraceView(currentRun, state, opts);
      const shell = root.querySelector<HTMLElement>(".trace-shell-compact");
      if (shell) cacheMountedTraceSlots(shell, mountedSlots);
      restorePreviews();
      paintLiveTimers();
      bindInteractions();
      finishTimelinePatch(true);
    }
    finishFooterRefresh();
    updateConnectionBanner();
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
  const resumeAutoFollowBtnHtml = manualScopeOverride && latestSessionId && (scopeMode === "all" || scopeSessionId !== latestSessionId)
    ? `<button type="button" class="scope-pill-btn is-resume-follow" data-resume-auto-follow title="当前已手动锁定视图；点击切回并恢复自动跟随当前 Antigravity 主对话">回当前对话</button>` : "";
  const narrowScopeBarHtml = isMonitor && monitorView === "detail"
    ? `<div id="narrow-scope-bar" class="narrow-only-nav monitor-scope-bar">
        <label class="scope-bar-label" for="monitor-scope-select">会话</label>
        <select id="monitor-scope-select" data-scope-select class="scope-select" aria-label="按 Antigravity 大对话隔离子 Agent">${scopeSelectOptionsHtml}</select>
        ${narrowScopePillHtml}${resumeAutoFollowBtnHtml}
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

      <button type="button" id="btn-archive-all" class="icon-btn" title="关闭所有已完成标签" aria-label="清空已完成标签" aria-disabled="${scopeSwitching}"${scopeSwitching ? " disabled" : ""}>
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

  const wideStripHtml = isMonitor && monitorView === "detail"
    ? `<div id="wide-subagent-strip" class="wide-only-nav wide-subagent-strip">
        <div id="wide-agent-tablist" class="agent-tablist" role="tablist" aria-label="活跃子 Agent 对话标签">${wideTablistHtml}</div>
        <div class="wide-subagent-right">
          <select id="wide-scope-select" data-scope-select class="scope-select" aria-label="按 Antigravity 大对话隔离子 Agent">${scopeSelectOptionsHtml}</select>
          ${wideScopePillHtml}${resumeAutoFollowBtnHtml}
        </div>
      </div>`
    : "";

  const activeGroup = groups.find((g) => g.runs.some((r) => r.run_id === activeRunId));
  const monitorBody = () => {
    const fleetHtml = monitorView === "overview" ? renderAttentionQueue(attentionRuns, scopeMode === "session" ? scopeSessionId : null, null) : "";
    return fleetHtml + renderMonitorView({
      groups, activeRunId, currentRun,
      traceState: { ...getMonitorTraceViewState(activeGroup?.thread_group_id), onTraceSlots },
      retentionHours, scope: scopeInfo, onboarding: workbenchData?.doctor?.onboarding,
      monitorView, activeDetailTab, scopeSwitching, scopeLoadError, includeOverviewSessionBar: false,
    });
  };
  let bodyHtml = "";
  if (activeTab === "history") {
    const historySessions = visibleHistorySessions(historyPayload, historyFilter);
    const historyGroup = historySessions
      .flatMap((s) => s.groups)
      .find((g) => g.runs.some((r) => r.run_id === historySelectedRunId)) ?? historySessions[0]?.groups[0];
    bodyHtml = renderHistoryView({
      query: historyQuery,
      filter: historyFilter,
      missingRunId: historyMissingRunId,
      filterRelaxedNotice: historyFilterRelaxedNotice,
      payload: historyPayload,
      loading: historyLoading,
      loadError: historyLoadError,
      selectedRunId: historySelectedRunId,
      selectedRunDetail: historySelectedRunDetail,
      inspecting: historyInspecting,
      openSessionIds,
      traceState: getHistoryTraceViewState(historyGroup?.thread_group_id),
      retentionHours,
      activeDetailTab: historyActiveDetailTab,
    });
  } else if (activeTab === "stats") {
    bodyHtml = renderStatsView({
      range: statsRange,
      stats: statsPayload?.range === statsRange ? statsPayload : null,
      loading: statsLoading,
      loadingRange: statsLoadingRange,
      loadError: statsLoadError,
      retentionHours,
    });
  } else if (activeTab === "models") {
    bodyHtml = renderModelsView({
      isSidecarSurface,
      data: workbenchData,
      draft: workbenchDraft,
      modelManager: getModelManager(),
      configWritePending,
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

  const overviewScopeBarHtml = isMonitor && monitorView !== "detail"
    ? renderOverviewSessionBar(scopeInfo, { scopeSwitching, scopeOptionsHtml: scopeSelectOptionsHtml, resumeAutoFollowBtnHtml }) : "";
  const narrowSwitcherHtml = isMonitor && monitorView === "detail"
    ? renderNarrowAgentSwitcher(groups, activeRunId, narrowPickerOpen, scopeInfo, retentionHours, scopeSwitching) : "";
  if (!panelShellMounted || !root.querySelector("[data-slot=topbar]")) {
    root.innerHTML = `<div data-slot="topbar"></div><div id="version-mismatch-banner" class="version-mismatch-banner" role="status" hidden></div><div id="panel-update-region" data-slot="update"></div><div data-slot="scope"></div><div data-slot="paused"></div><div data-slot="wide-strip"></div><div class="panel-body" data-slot="body"></div>`;
    panelShellMounted = true;
    updateConnectionBanner();
    slotHtmlCache.clear();
    traceSlotHtmlCache.clear();
    mountedTraceRunId = null;
    mountedCliHintHtml = "";
  }
  const patchedContainers: HTMLElement[] = [];
  let timelinePatched = false;
  let configPatched = false;
  let sessionListPatched = false;
  const patchSlot = (name: string, html: string): boolean => {
    const slot = root.querySelector<HTMLElement>(`[data-slot="${name}"]`);
    if (!slot || slotHtmlCache.get(name) === html) return false;
    if ((name === "scope" || name === "wide-strip") && isMonitor && wasFocused?.matches?.("[data-scope-select]") &&
        slot.contains(wasFocused) && html.includes(`id="${wasFocused.id}"`)) {
      const bar = name === "scope" ? slot.querySelector(".overview-session-bar") : null;
      if (bar) {
        bar.classList.toggle("is-switching", scopeSwitching);
        const indicator = bar.querySelector(".overview-sync-pill");
        if (scopeSwitching && !indicator) {
          bar.insertAdjacentHTML("beforeend", '<span class="overview-sync-pill" aria-live="polite">同步中...</span>');
        } else if (!scopeSwitching) indicator?.remove();
      }
      slotHtmlCache.delete(name);
      deferredSlot = true;
      return false;
    }
    slot.innerHTML = html;
    slotHtmlCache.set(name, html);
    patchedContainers.push(slot);
    return true;
  };
  patchSlot("topbar", topbarHtml);
  patchSlot("update", renderUpdateBanner());
  patchSlot("scope", `${overviewScopeBarHtml}${narrowScopeBarHtml}${narrowSwitcherHtml}`);
  patchSlot("paused", pausedBannerHtml);
  patchSlot("wide-strip", wideStripHtml);

  // Fast sub-slot incremental patching inside Detail view: never disturb untouched headers, popovers, inputs, or tabs.
  let usedSubSlotPatch = false;
  const bodySlot = root.querySelector<HTMLElement>('[data-slot="body"]');
  if (bodySlot && isMonitor && monitorView === "detail" && activeGroup) {
    const row = activeGroup.runs.find(r => r.run_id === activeRunId);
    const targetRun = currentRun && currentRun.run_id === activeRunId ? currentRun : row;
    const onboarding = workbenchData?.doctor?.onboarding;
    const cliHintHtml = onboarding && onboarding.status !== "ready" ? onboarding.title : "";
    const existingShell = bodySlot.querySelector<HTMLElement>(".trace-shell-compact");
    const targetGroupId = activeGroup.thread_group_id || (targetRun ? runThreadId(targetRun) : "");
    if (
      targetRun && belongsToTraceGroup(targetRun, activeGroup) &&
      (scopeMode !== "session" || !scopeSessionId || (targetRun.parent_session_id || row?.parent_session_id || activeGroup.parent_session_id || "default") === scopeSessionId) &&
      existingShell?.dataset.traceMode === "monitor" && existingShell.dataset.traceRun === targetRun.run_id &&
      existingShell.dataset.traceGroup === targetGroupId && mountedTraceGroupId === targetGroupId &&
      mountedCliHintHtml === cliHintHtml
    ) {
      usedSubSlotPatch = true;
      const slots = renderTraceSlots(targetRun, getMonitorTraceViewState(targetGroupId), {
        readOnly: false,
        group: activeGroup,
        compact: true,
        activeDetailTab,
      });
      const tracePatched = patchMonitorTraceSlots(existingShell, slots);
      patchedContainers.push(...tracePatched);
      timelinePatched = tracePatched.some((el) => el.dataset.traceSlot === "tabActivity" || el.dataset.traceSlot === "jumpRail");
      slotHtmlCache.set("body", "__subslot__");
    }
  }
  if (!usedSubSlotPatch) {
    const bodyChanged = patchSlot("body", isMonitor ? monitorBody() : bodyHtml);
    if (bodyChanged) {
      timelinePatched = true;
      configPatched = activeTab === "models";
      sessionListPatched = activeTab === "history";
      traceSlotHtmlCache.clear();
      const shell = bodySlot?.querySelector<HTMLElement>(".trace-shell-compact");
      if (shell && activeTab === "subagents" && monitorView === "detail") {
        cacheMountedTraceSlots(shell, mountedSlots);
        const onboarding = workbenchData?.doctor?.onboarding;
        mountedCliHintHtml = onboarding && onboarding.status !== "ready" ? onboarding.title : "";
      } else {
        mountedTraceRunId = null;
        mountedTraceGroupId = null;
        mountedCliHintHtml = "";
      }
    }
  }

  updateVersionBanner();
  if (timelinePatched) restorePreviews();
  paintLiveTimers();
  setupPopoverAndInterestSupport();
  for (const container of patchedContainers) {
    bindInteractions(container);
  }
  paintManualRefreshButton();
  document.querySelectorAll<HTMLInputElement | HTMLButtonElement>(
    "[data-toggle-codex-master], #cfg-intercept-switch, #cfg-orch-switch, #save-workbench-btn-sticky, #discard-workbench-btn, #manager-save-done-btn",
  ).forEach((btn) => { btn.disabled = configWritePending || (btn.id === "manager-save-done-btn" && savingConfig); });

  const newConfigRoot = configPatched ? root.querySelector<HTMLElement>(".config-view-root") : null;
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
  const newSessionList = sessionListPatched ? document.getElementById("session-accordion") : null;
  if (newSessionList) newSessionList.scrollTop = sessionListScroll;
  if (historySearch && sessionListPatched) {
    const field = document.querySelector<HTMLInputElement>("#history-search-input");
    field?.focus({ preventScroll: true });
    if (field && historySearch[0] != null && historySearch[1] != null) field.setSelectionRange(historySearch[0], historySearch[1]);
  }
  finishTimelinePatch(timelinePatched);
  if (narrowPickerOpen) {
    const popover = document.getElementById("narrow-agent-popover");
    if (popover) popover.scrollTop = pickerScroll;
  }
  if (turnStripFocus && patchedContainers.some((el) => el.querySelector(".turn-strip"))) {
    document.querySelector<HTMLElement>(".turn-strip .turn-pill.is-active")?.focus({ preventScroll: true });
  } else if (followupFocus && trace?.dataset.traceRun === activeRunId && patchedContainers.some((el) => el.querySelector(`#${followupFocus}`))) {
    const field = document.getElementById(followupFocus);
    field?.focus({ preventScroll: true });
    if (field instanceof HTMLInputElement && followupSelection?.[0] != null && followupSelection[1] != null) {
      field.setSelectionRange(followupSelection[0], followupSelection[1]);
    }
  } else if (switcherFocusId && patchedContainers.some((el) => el.querySelector(".narrow-agent-switcher-bar"))) {
    const button = document.getElementById(switcherFocusId) ??
      (narrowPickerOpen ? document.querySelector<HTMLElement>('#narrow-agent-options [aria-selected="true"]') : null) ??
      document.getElementById("narrow-agent-picker-btn");
    button?.focus({ preventScroll: true });
  } else if (wideTabFocusId && patchedContainers.some((el) => el.querySelector("#wide-agent-tablist"))) {
    document.getElementById(wideTabFocusId)?.focus({ preventScroll: true });
  }
  finishFooterRefresh();
}

function restoreTimelineScroll(box: HTMLElement, newMessage: boolean): void {
  if (viewMode === "panel" && activeTab === "history") {
    const displayedRunId = box.closest<HTMLElement>(".trace-shell")?.dataset.traceRun;
    box.scrollTop = displayedRunId === historySelectedRunId ? historySavedScrollTop : 0;
  } else if (
    monitorUserPinnedToBottom &&
    (newMessage || (currentRun?.status === "running" && (viewMode === "inline" || activeTab === "subagents")))
  ) {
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
function bindInteractions(scope: ParentNode = document): void {
  const qAll = <T extends Element = HTMLElement>(sel: string) => scope.querySelectorAll<T>(sel);
  const qId = <T extends HTMLElement = HTMLElement>(id: string): T | null =>
    scope instanceof Element && scope.id === id ? (scope as unknown as T) : scope.querySelector<T>(`#${id}`);

  qAll<HTMLElement>(".prompt-jump-rail").forEach((rail) => {
    if (rail.dataset.railHoverBound === "1") return;
    rail.dataset.railHoverBound = "1";
    let dismissTimer: number | null = null;
    const cancelDismiss = () => { if (dismissTimer !== null) { window.clearTimeout(dismissTimer); dismissTimer = null; } };
    promptRailDismissCancelers.set(rail, cancelDismiss);
    rail.addEventListener("pointerenter", () => { cancelDismiss(); rail.classList.remove("is-dismissed"); rail.classList.add("is-open"); });
    rail.addEventListener("pointerleave", () => { cancelDismiss(); rail.classList.remove("is-dismissed"); dismissTimer = window.setTimeout(() => { dismissTimer = null; rail.classList.remove("is-open"); }, 200); });
    rail.addEventListener("focusout", ({ relatedTarget }) => {
      if (relatedTarget instanceof Element && rail.contains(relatedTarget)) return;
      rail.classList.remove("is-dismissed");
    });
  });

  qAll<HTMLElement>("[data-private-oauth-action]").forEach((button) => button.addEventListener("click", () => void handlePrivateOAuthAction(button.dataset.privateOauthAction || "")));
  setupPopoverAndInterestSupport();

  // Topbar navigation
  qAll<HTMLElement>("[data-nav-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.getAttribute("data-nav-tab") as PanelTab | null;
      if (!tab || tab === activeTab) return;
      switchTab(tab);
    });
  });

  qId("narrow-back-btn")?.addEventListener("click", () => {
    switchTab("subagents");
  });

  qAll<HTMLElement>("[data-open-detail-run]").forEach((card) => {
    card.addEventListener("click", () => {
      if (scopeSwitching || !card.isConnected) return;
      const id = card.getAttribute("data-open-detail-run");
      if (id) void selectRun(id);
    });
  });
  qAll<HTMLElement>("[data-monitor-view=overview]").forEach((button) => {
    button.addEventListener("click", () => {
      pendingScopeAutoEnterMutationSeq = null;
      monitorView = "overview";
      activeDetailTab = "activity";
      syncPollingTimers();
      render();
    });
  });
  qAll<HTMLElement>("[data-detail-tab]").forEach((tab) => {
    const setDetailTab = (val: typeof activeDetailTab) => {
      if (viewMode === "panel" && activeTab === "history") {
        if (val === historyActiveDetailTab) return false;
        historyActiveDetailTab = val;
      } else {
        if (val === activeDetailTab) return false;
        activeDetailTab = val;
      }
      return true;
    };
    tab.addEventListener("click", () => {
      const value = tab.getAttribute("data-detail-tab") as typeof activeDetailTab | null;
      if (!value || !setDetailTab(value)) return;
      render();
      const panelWrap = document.querySelector<HTMLElement>(".detail-tab-panels");
      if (panelWrap) panelWrap.scrollTop = 0;
    });
    tab.addEventListener("keydown", (ev) => {
      const list = tab.closest(".detail-tablist");
      if (!list) return;
      const tabs = Array.from(list.querySelectorAll<HTMLElement>("[data-detail-tab]"));
      const idx = tabs.indexOf(tab);
      if (idx < 0 || tabs.length === 0) return;
      let nextIdx = -1;
      if (ev.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
      else if (ev.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
      else if (ev.key === "Home") nextIdx = 0;
      else if (ev.key === "End") nextIdx = tabs.length - 1;
      if (nextIdx >= 0) {
        ev.preventDefault();
        const nextTab = tabs[nextIdx];
        const nextVal = nextTab.getAttribute("data-detail-tab") as typeof activeDetailTab | null;
        if (nextVal) {
          setDetailTab(nextVal);
          render();
          document.querySelector<HTMLElement>(`[data-detail-tab="${nextVal}"]`)?.focus({ preventScroll: true });
        }
      }
    });
  });
  qAll<HTMLElement>("[data-detail-panel]").forEach((panel) => {
    panel.addEventListener("beforematch", () => {
      const value = panel.getAttribute("data-detail-panel") as typeof activeDetailTab | null;
      if (!value) return;
      if (viewMode === "panel" && activeTab === "history") historyActiveDetailTab = value;
      else activeDetailTab = value;
      render();
    });
  });
  qAll<HTMLSelectElement>("[data-detail-turn-select]").forEach((select) => {
    select.addEventListener("change", () => {
      const runId = select.value;
      const groupId = select.closest<HTMLElement>(".trace-shell")?.dataset.traceGroup;
      if (!runId || !groupId) return;
      detailInspectTurnIdByGroup.set(groupId, runId);
      if (!turnEventsCache.has(runId) && runId !== monitorTimelineLoadedRunId && runId !== historyTimelineRunId) {
        void ensureTurnEventsLoaded(runId);
      }
      render();
    });
  });
  qAll<HTMLElement>("[data-jump-anchor]").forEach((btn) => {
    btn.addEventListener("click", (event) => {
      const anchorId = btn.getAttribute("data-jump-anchor");
      if (!anchorId) return;
      // 键盘激活刻度时保留 Tab 起点；鼠标点击仍要失焦，避免移出后回弹。
      if (event.detail !== 0 || !btn.classList.contains("prompt-rail-tick")) btn.blur();
      if (btn.hasAttribute("data-jump-pending")) {
        if (activeTab === "history") historyActiveDetailTab = "activity";
        else activeDetailTab = "activity";
        render();
      }
      const shell = document.querySelector<HTMLElement>(".trace-shell");
      const box = shell?.querySelector<HTMLElement>("#timeline-box") ?? document.getElementById("timeline-box");
      const target = box ? document.getElementById(anchorId) : null;
      if (!box || !target || !box.contains(target)) return;
      stopJump?.();
      const seq = ++jumpScrollSeq;
      const { traceRun, traceGroup, traceMode } = shell!.dataset;
      const stillHere = () => seq === jumpScrollSeq && box.isConnected && shell?.dataset.traceRun === traceRun &&
        shell.dataset.traceGroup === traceGroup && shell.dataset.traceMode === traceMode && document.getElementById("timeline-box") === box;
      jumpBox = box;
      monitorUserPinnedToBottom = false;
      const prefersReducedMotion =
        typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      const boxRect = box.getBoundingClientRect();
      const targetRect = target.getBoundingClientRect();
      const scrollMarginTop = Number.parseFloat(window.getComputedStyle(target).scrollMarginTop || "0") || 0;
      const nextTop = Math.max(0, box.scrollTop + (targetRect.top - boxRect.top) - scrollMarginTop);
      const scrollResult = box.scrollTo({ top: nextTop, behavior: prefersReducedMotion ? "auto" : "smooth" }) as unknown;
      applyActiveJumpAnchorDom(shell, anchorId);

      const rail = btn.closest<HTMLElement>(".prompt-jump-rail");
      if (rail) {
        const dismissRail = () => {
          promptRailDismissCancelers.get(rail)?.();
          rail.classList.remove("is-open");
          // 焦点和指针可能在这一帧之前就已离开，不能再次锁住目录。
          rail.classList.toggle("is-dismissed", rail.matches(":hover, :focus-within"));
        };
        if (typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(dismissRail);
        else window.setTimeout(dismissRail, 0);
      }

      let highlightApplied = false;
      const applyHighlight = () => {
        if (!stillHere() || !target.isConnected || highlightApplied) return;
        highlightApplied = true;
        box.querySelectorAll<HTMLElement>(".is-jump-highlight").forEach((el) => el.classList.remove("is-jump-highlight"));
        target.classList.add("is-jump-highlight");
        if (jumpHighlightTimer !== null) window.clearTimeout(jumpHighlightTimer);
        jumpHighlightTimer = window.setTimeout(() => {
          jumpHighlightTimer = null;
          target.classList.remove("is-jump-highlight");
        }, 1100);
      };
      const saveScrollState = () => {
        if (!stillHere()) return;
        if (viewMode === "panel" && activeTab === "history") {
          historySavedScrollTop = box.scrollTop;
        } else {
          monitorSavedScrollTop = box.scrollTop;
        }
        updateJumpButtonVisibility(box);
      };
      const cancel = () => {
        window.clearTimeout(timer);
        box.removeEventListener("scrollend", settleJump);
        if (stopJump === cancel) { stopJump = null; jumpBox = null; }
      };
      const settleJump = () => {
        if (stopJump !== cancel) return;
        cancel();
        applyHighlight();
        saveScrollState();
      };
      stopJump = cancel;
      const timer = window.setTimeout(settleJump, prefersReducedMotion ? 0 : 280);
      box.addEventListener("scrollend", settleJump, { once: true });
      if (scrollResult instanceof Promise) void scrollResult.then(settleJump, settleJump);
    });
  });

  paintManualRefreshButton();
  qId("panel-refresh-btn")?.addEventListener("click", () => void handleManualRefresh());
  bindUpdateActions(scope);

  qAll<HTMLInputElement | HTMLButtonElement>(
    "[data-toggle-codex-master], #cfg-intercept-switch, #cfg-orch-switch, #save-workbench-btn-sticky, #discard-workbench-btn, #manager-save-done-btn",
  ).forEach((btn) => { btn.disabled = configWritePending || (btn.id === "manager-save-done-btn" && savingConfig); });

  qAll<HTMLElement>("[data-toggle-codex-master]").forEach((btn) => {
    btn.addEventListener("click", () => {
      void toggleConfigFlag("enabled", !codexEnabled, "toggle_codex_enabled", [
        "已开启 Codex 子代理联动，通用子任务将默认走 Codex",
        "已暂停 Codex 子代理联动，新子任务已全部交由 Antigravity 原生子代理执行",
      ]);
    });
  });

  qId("retry-models-btn")?.addEventListener("click", () => {
    void refreshWorkbenchConfig();
  });

  qId("retry-history-btn")?.addEventListener("click", () => {
    void refreshHistory(undefined, true);
  });

  qId("retry-stats-btn")?.addEventListener("click", () => {
    void refreshStats(true);
  });

  qId("btn-archive-all")?.addEventListener("click", () => {
    void handleCloseAllFinished();
  });

  qId("empty-to-history")?.addEventListener("click", () => {
    switchTab("history");
  });

  const refreshExplicitScope = () => {
    clearMonitorForScopeSwitch();
    const mutation = monitorRunMutationSeq;
    if (scopeMode === "session") pendingScopeAutoEnterMutationSeq = mutation;
    syncPollingTimers();
    render();
    void refreshMonitorRuns(true).catch((err) => {
      if (resourcesActive && mutation === monitorRunMutationSeq) showToast(`切换会话过滤失败: ${errorText(err)}`);
    });
  };

  qAll<HTMLElement>("[data-retry-scope], #retry-scope-btn").forEach((button) => {
    button.addEventListener("click", () => {
      if (scopeSwitching) return;
      scopeLoadError = null;
      scopeSwitching = true;
      const mutation = monitorRunMutationSeq;
      render();
      void refreshMonitorRuns(true).catch((err) => {
        if (resourcesActive && mutation === monitorRunMutationSeq) showToast(`刷新会话列表失败: ${errorText(err)}`);
      });
    });
  });

  qAll<HTMLElement>("[data-resume-auto-follow]").forEach((btn) => {
    btn.addEventListener("click", () => {
      manualScopeOverride = false;
      deferredAutoFollowSessionId = null;
      if (!latestSessionId) return;
      scopeMode = "session";
      scopeSessionId = latestSessionId;
      const meta = resolveSessionMeta(latestSessionId);
      scopeSessionTitle = meta.title;
      scopeSessionProject = meta.project;
      refreshExplicitScope();
    });
  });

  qAll<HTMLSelectElement>("[data-scope-select]").forEach((select) => {
    select.addEventListener("change", () => {
      releasePointerPress();
      const value = select.value;
      if (!value || value === "__current__") return;
      deferredAutoFollowSessionId = null;
      if (value === "__all__") {
        scopeMode = "all";
        manualScopeOverride = true;
      } else {
        scopeSessionId = value;
        const meta = resolveSessionMeta(value);
        scopeSessionTitle = meta.title ?? value;
        scopeSessionProject = meta.project;
        scopeMode = "session";
        manualScopeOverride = value !== latestSessionId;
      }
      refreshExplicitScope();
    });
  });

  qAll<HTMLElement>("[data-fleet-run]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-fleet-run");
      if (id && id !== activeRunId) void selectRun(id);
    });
  });

  qAll<HTMLElement>("[data-jump-attention-run]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-jump-attention-run");
      const sid = btn.getAttribute("data-jump-attention-session");
      if (sid && (scopeMode !== "session" || sid !== scopeSessionId)) {
        scopeSessionId = sid;
        const meta = resolveSessionMeta(sid);
        scopeSessionTitle = meta.title ?? sid;
        scopeSessionProject = meta.project;
        scopeMode = "session";
        manualScopeOverride = sid !== latestSessionId;
        deferredAutoFollowSessionId = null;
        clearMonitorForScopeSwitch();
        syncPollingTimers();
        render();
        const mutation = monitorRunMutationSeq;
        void refreshMonitorRuns(true).then(() => {
          if (resourcesActive && mutation === monitorRunMutationSeq && scopeMode === "session" && sid === scopeSessionId &&
              id && activeTab === "subagents" && panelRuns.some(run => run.run_id === id && matchesMonitorScope(run))) return selectRun(id);
        }).catch((err) => { if (resourcesActive && mutation === monitorRunMutationSeq) showToast(`跳转待处理任务失败: ${errorText(err)}`); });
      } else if (id) {
        void selectRun(id).catch(() => refreshMonitorRuns(true));
      }
    });
  });

  qAll<HTMLElement>("[data-toggle-scope]").forEach((btn) => {
    btn.addEventListener("click", () => {
      deferredAutoFollowSessionId = null;
      if (scopeMode === "session") {
        scopeMode = "all";
        manualScopeOverride = true;
      } else {
        const targetSid = latestSessionId || scopeSessionId || activeSessions[0]?.session_id || null;
        if (!targetSid) return;
        scopeSessionId = targetSid;
        const meta = resolveSessionMeta(targetSid);
        scopeSessionTitle = meta.title ?? targetSid;
        scopeSessionProject = meta.project;
        scopeMode = "session";
        manualScopeOverride = targetSid !== latestSessionId;
      }
      refreshExplicitScope();
    });
  });

  const picker = qId("narrow-agent-picker-btn");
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
  qId("narrow-agent-prev")?.addEventListener("click", () => stepAgent(-1));
  qId("narrow-agent-next")?.addEventListener("click", () => stepAgent(1));
  qId("narrow-archive-finished")?.addEventListener("click", () => void handleCloseAllFinished());
  const options = Array.from(qAll<HTMLElement>("[data-narrow-run]"));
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
  qAll<HTMLElement>('[role="tab"].agent-tab-btn').forEach((btn) => {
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

  const wideTablist = qId("wide-agent-tablist");
  if (wideTablist) attachTablistOverflowHints(wideTablist);

  qAll<HTMLElement>("[data-close-run]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const id = btn.getAttribute("data-close-run");
      if (id) void handleCloseRun(id);
    });
  });

  // Trace interactions (routed cleanly between Monitor & History)
  const timelineBox = qId("timeline-box");
  if (timelineBox && !timelineBox.dataset.scrollBound) {
    timelineBox.dataset.scrollBound = "1";
    timelineBox.addEventListener("scroll", () => {
      if (!isTimelineVisible(timelineBox)) return;
      if (viewMode === "panel" && activeTab === "history") {
        historySavedScrollTop = timelineBox.scrollTop;
      } else {
        monitorSavedScrollTop = timelineBox.scrollTop;
        monitorUserPinnedToBottom =
          timelineBox.scrollHeight - timelineBox.scrollTop - timelineBox.clientHeight < 36;
      }
      updateJumpButtonVisibility(timelineBox);
      schedulePromptRailScrollSpy(timelineBox);
    });
  }

  qId("jump-latest-btn")?.addEventListener("click", () => {
    monitorUserPinnedToBottom = true;
    const box = document.getElementById("timeline-box");
    if (box) {
      box.scrollTop = box.scrollHeight;
      monitorSavedScrollTop = box.scrollTop;
      updateJumpButtonVisibility(box);
    }
  });

  qAll<HTMLElement>("[data-toggle-prov]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-toggle-prov");
      if (!id) return;
      if (provenanceExpandedIds.has(id)) provenanceExpandedIds.delete(id);
      else provenanceExpandedIds.add(id);
      render();
    });
  });

  qAll<HTMLElement>("[data-toggle-diff-preview]").forEach((btn) => {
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

  qAll<HTMLElement>("[data-prefill-decision]").forEach((btn) => {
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

  const renderTraceToggle = (attr: string, key: string) => {
    render();
    Array.from(document.querySelectorAll<HTMLElement>(`[${attr}]`))
      .find((button) => button.getAttribute(attr) === key)?.focus({ preventScroll: true });
  };

  qAll<HTMLElement>("[data-toggle-prompt]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-toggle-prompt");
      if (!id) return;
      if (promptExpandedIds.has(id)) promptExpandedIds.delete(id);
      else promptExpandedIds.add(id);
      renderTraceToggle("data-toggle-prompt", id);
    });
  });

  qAll<HTMLElement>("[data-toggle-control-events]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-toggle-control-events");
      if (!id) return;
      if (controlEventsCollapsedIds.has(id)) controlEventsCollapsedIds.delete(id);
      else controlEventsCollapsedIds.add(id);
      render();
    });
  });

  qAll<HTMLElement>("[data-toggle-control-preview]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.getAttribute("data-toggle-control-preview");
      if (!key) return;
      if (expandedControlPreviewKeys.has(key)) expandedControlPreviewKeys.delete(key);
      else expandedControlPreviewKeys.add(key);
      renderTraceToggle("data-toggle-control-preview", key);
    });
  });

  qAll<HTMLElement>("[data-jump-fork-source]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-jump-fork-source");
      if (!id) return;
      const source = panelRuns.find((run) => run.run_id === id);
      if (source) void selectRun(id);
      else switchTab("history", id);
    });
  });

  qAll<HTMLElement>("[data-toggle-trace]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-toggle-trace");
      if (!id) return;
      const curOpenAttr = btn.getAttribute("data-current-open");
      const curOpen = curOpenAttr != null
        ? curOpenAttr === "1"
        : Boolean(traceExpandedOverrides.get(id));
      const nextOpen = !curOpen;
      traceExpandedOverrides.set(id, nextOpen);
      if (nextOpen && !turnEventsCache.has(id) && id !== monitorTimelineLoadedRunId && id !== historyTimelineRunId) {
        void ensureTurnEventsLoaded(id);
      }
      render();
    });
  });

  qAll<HTMLElement>("[data-toggle-group]").forEach((btn) => {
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

  qAll<HTMLElement>("[data-toggle-cmd]").forEach((btn) => {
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

  qAll<HTMLElement>("[data-open-file]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const filePath = btn.getAttribute("data-open-file");
      if (filePath) void openFileInAuxPane(filePath);
    });
  });

  for (const id of ["stop-run-btn", "force-stop-broker-btn", "refresh-stop-btn"]) {
    const button = qId<HTMLButtonElement>(id);
    button?.addEventListener("click", () => {
      const runId = button.dataset.stopRun;
      if (!runId || runId !== activeRunId || !button.isConnected) return;
      if (id === "stop-run-btn") void handleStopRun(runId);
      else if (id === "force-stop-broker-btn") void handleForceStopBroker(runId);
      else void handleManualRefresh();
    });
  }

  qId("send-review-msg-btn")?.addEventListener("click", async () => {
    if (!currentRun) return;
    const resObj =
      currentRun.result && typeof currentRun.result === "object" ? currentRun.result : null;
    const files = (resObj?.kind !== "review" && Array.isArray(resObj?.changed_files)
      ? resObj.changed_files.filter((file) => typeof file === "string").join(", ") : "") || "模型未报告变更";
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

  bindSteer(scope);
  bindFollowup(scope);
  qAll<HTMLButtonElement>("[data-resume-conversation]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const input = document.querySelector<HTMLInputElement>("#followup-prompt");
      if (input && input.dataset.followupInput === btn.dataset.resumeConversation) input.focus();
    });
  });
  qAll<HTMLElement>("[data-question-input]").forEach((input) => {
    input.addEventListener("focusout", () => setTimeout(() => flushDeferredAutoFollow(), 0));
  });
  qAll<HTMLElement>("[data-dismiss-turn-ended]").forEach((btn) => btn.addEventListener("click", () => { const key = btn.getAttribute("data-dismiss-turn-ended"); if (key) { clearTurnEndedNotice(key); render(); } }));
  qAll<HTMLButtonElement>("[data-send-next-turn]").forEach((button) => {
    button.addEventListener("click", () => {
      const id = button.dataset.sendNextTurn;
      const run = id ? findActionRun(id) : undefined;
      if (!run) return;
      const draft = followupDrafts.get(runThreadId(run)) ?? { prompt: "", images: [] };
      void submitFollowup(run, draft, true);
    });
  });
  bindRunLifecycle(scope);
  qAll<HTMLElement>("[data-select-turn]").forEach((button) => {
    button.addEventListener("click", () => {
      const id = button.dataset.selectTurn;
      if (id && id !== activeRunId) void selectRun(id);
    });
  });
  qAll<HTMLElement>("[data-retry-run], [data-confirm-retry-run]").forEach((button) => {
    button.addEventListener("click", () => {
      const id = button.dataset.confirmRetryRun ?? button.dataset.retryRun;
      if (id) void submitRetry(id, Boolean(button.dataset.confirmRetryRun));
    });
  });
  qAll<HTMLElement>("[data-cancel-retry-run]").forEach((button) => {
    button.addEventListener("click", () => {
      if (pendingWriteRetryRunId === button.dataset.cancelRetryRun) pendingWriteRetryRunId = null;
      render();
    });
  });
  qAll<HTMLElement>("[data-reopen-run]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-reopen-run");
      if (id) void handleReopenRun(id);
    });
  });

  qAll<HTMLElement>("[data-jump-active]").forEach((btn) => {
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
  qAll<HTMLInputElement>("#history-search-input, #manager-search-input, #model-search-input").forEach((field) => {
    field.addEventListener("input", event => {
      if (!(event as InputEvent).isComposing && !isComposingInput(field)) scheduleSearch(field);
    });
  });

  qAll<HTMLElement>("[data-hfilter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const f = btn.getAttribute("data-hfilter") as HistoryFilter | null;
      if (!f) return;
      clearHistoryFocusNotice();
      historyMutationSeq++;
      historyFilter = f;
      pendingDestroyRunId = null;
      render();
      pendingWriteRetryRunId = null;
      historyInspecting = false;
      void refreshHistory(undefined, true);
    });
  });

  qAll<HTMLElement>("[data-hselect]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-hselect");
      if (!id) return;
      clearHistoryFocusNotice();
      historyInspecting = true;
      void loadHistoryRunDetail(id);
    });
  });

  qId("history-reset-focus-btn")?.addEventListener("click", () => {
    clearHistoryFocusNotice();
    historyMutationSeq++;
    historyFilter = "all";
    historyQuery = "";
    historyInspecting = false;
    void refreshHistory(undefined, true);
  });

  qId("history-back-list")?.addEventListener("click", () => {
    historyInspecting = false;
    pendingDestroyRunId = null;
    render();
    syncPollingTimers();
  });

  const accRoot = qId("session-accordion");
  const toggleAllBtn = qId("acc-toggle-all");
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
  qAll<HTMLElement>("[data-stats-range]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const rg = btn.getAttribute("data-stats-range") as StatsPayload["range"] | null;
      if (rg) changeStatsRange(rg);
    });
  });

  // Copy buttons
  qAll<HTMLElement>('[data-copy], [data-copy-action="main-agent"]').forEach((btn) => {
    btn.addEventListener("click", async () => {
      let txt = btn.getAttribute("data-copy") || "";
      if (btn.dataset.copyAction === "main-agent") {
        const kind = btn.dataset.copyKind;
        const history = activeTab === "history" && viewMode === "panel";
        const active = history ? historySelectedRunDetail : currentRun;
        const shell = btn.closest<HTMLElement>(".trace-shell");
        if (!active || shell?.dataset.traceRun !== active.run_id || !btn.isConnected ||
            (kind !== "troubleshoot" && kind !== "merge" && kind !== "question")) return;
        const groups = history ? visibleHistorySessions(historyPayload, historyFilter).flatMap(s => s.groups) : getMonitorGroups();
        const group = groups.find(g => g.thread_group_id === shell.dataset.traceGroup && belongsToTraceGroup(active, g));
        const state = history ? getHistoryTraceViewState() : getMonitorTraceViewState();
        const run = orderedThreadTurns(active, group, state).find(r => r.run_id === btn.dataset.copyRun);
        if (!run || (group && !belongsToTraceGroup(run, group))) return;
        txt = buildMainAgentCopyPrompt(run, kind);
        if (!txt) return;
      }
      try {
        await navigator.clipboard.writeText(txt);
        showToast("已复制到剪贴板");
      } catch {
        showToast("无法访问剪贴板，请选中文本手动复制。");
      }
    });
  });

  // Models & Config interactions
  if (activeTab === "models") {
    const configRoot = scope.querySelector<HTMLElement>(".config-view-root");
    if (configRoot) {
      wireHelpTips(configRoot);
      const updateDraft = (event: Event) => {
        const target = event.target as Element | null;
        const inManager = Boolean(target?.closest("#model-manager-panel"));
        const isModelLimit = Boolean(target?.matches("[data-model-limit]"));
        if (inManager && !isModelLimit) return;
        syncDraftFromDom();
        updateDirtySaveBar();
        updateToastBottomOffset();
        if (!workbenchData || isModelLimit) return;
        syncModelManagerProvider(catalogSyncProvider(workbenchData, workbenchDraft));
      };
      configRoot.addEventListener("input", updateDraft);
      configRoot.addEventListener("change", updateDraft);
    }
  }

  qId("cfg-intercept-switch")?.addEventListener("change", (ev) => {
    void toggleConfigFlag("intercept_native_subagents", (ev.target as HTMLInputElement).checked,
      "toggle_intercept_native_subagents", ["已启用默认接管原生子代理路由", "已改为仅按需使用 Codex（不自动拦截原生子代理）"]);
  });

  qId("cfg-orch-switch")?.addEventListener("change", (ev) => {
    void toggleConfigFlag("exclude_orchestrator_models", (ev.target as HTMLInputElement).checked,
      "toggle_exclude_orchestrator", ["已开启 Orchestrator 模型排除保护", "已解除 Orchestrator 模型派发限制"]);
  });

  qId("run-doctor-btn")?.addEventListener("click", () => void runDoctorCheck());
  qId("start-cli-install-btn")?.addEventListener("click", () => {
    cliConfirmOpen = true;
    render();
    document.getElementById("confirm-cli-install-btn")?.focus();
  });
  qId("confirm-cli-install-btn")?.addEventListener("click", () => void installCli());
  qId("cancel-cli-install-btn")?.addEventListener("click", () => {
    cliConfirmOpen = false;
    render();
    document.getElementById("start-cli-install-btn")?.focus();
  });
  qAll<HTMLButtonElement>("[data-cli-docs-url]").forEach((button) => {
    button.addEventListener("click", () => {
      const url = button.dataset.cliDocsUrl;
      if (url && /^https:\/\/developers\.openai\.com\//i.test(url)) {
        void openExternalUrl(url).catch((err) => showToast(`打开官方文档失败：${errorText(err)}`));
      }
    });
  });
  qId("batch-probe-btn")?.addEventListener("click", () => void toggleBatchProbe());
  qId("manage-models-btn")?.addEventListener("click", () => toggleModelManager());
  qAll<HTMLButtonElement>("[data-open-model-manager]").forEach((button) => {
    button.addEventListener("click", () => {
      const initial = button.dataset.openModelManager as ModelManagerFilter | undefined;
      openModelManager(initial || "all");
    });
  });
  qAll<HTMLButtonElement>("[data-hide-model]").forEach((button) => {
    button.addEventListener("click", () => {
      const slug = button.dataset.hideModel;
      if (slug) void toggleModelEnabled(slug, false);
    });
  });

  const managerPanel = qId("model-manager-panel");
  if (managerPanel) {
    managerPanel.querySelector("#manager-save-done-btn")?.addEventListener("click", () => {
      void saveAndCloseModelManager();
    });
    managerPanel.querySelector("#sync-provider-models-btn")?.addEventListener("click", () => void syncProviderModels());
    managerPanel.querySelector("#close-model-manager-btn")?.addEventListener("click", () => {
      closeModelManager();
      document.getElementById("manage-models-btn")?.focus({ preventScroll: true });
    });
    managerPanel.querySelectorAll<HTMLInputElement>('input[name="catalog-sync-target"]').forEach((input) => {
      input.addEventListener("change", () => {
        if (input.checked) setModelManagerTarget(input.value);
      });
    });
    managerPanel.querySelectorAll<HTMLButtonElement>("[data-manager-filter]").forEach((button) => {
      button.addEventListener("click", () => {
        const filter = button.dataset.managerFilter as ModelManagerFilter | undefined;
        if (filter) setModelManagerFilter(filter);
      });
    });
    managerPanel.querySelector<HTMLInputElement>("#manager-add-slug")?.addEventListener("input", (ev) => {
      setManagerManualDraft({ slug: (ev.target as HTMLInputElement).value });
    });
    managerPanel.querySelector<HTMLInputElement>("#manager-add-cw")?.addEventListener("input", (ev) => {
      setManagerManualDraft({ contextWindow: (ev.target as HTMLInputElement).value });
    });
    managerPanel.querySelector<HTMLSelectElement>("#manager-add-effort")?.addEventListener("change", (ev) => {
      const val = (ev.target as HTMLSelectElement).value;
      if (val === "standard" || val === "extended" || val === "full") {
        setManagerManualDraft({ effort: val as CatalogSyncEffortPreset });
      }
    });
    managerPanel.querySelector("#manager-add-submit")?.addEventListener("click", () => void addManualModel());
    managerPanel.querySelectorAll<HTMLButtonElement>("[data-manager-group-toggle]").forEach((button) => {
      button.addEventListener("click", () => {
        const prefix = button.dataset.managerGroupToggle;
        const action = button.dataset.managerGroupAction;
        if (prefix && (action === "on" || action === "off")) {
          void toggleManagerGroup(prefix, action === "on");
        }
      });
    });
    managerPanel.querySelectorAll<HTMLInputElement>("[data-manager-switch]").forEach((input) => {
      input.addEventListener("change", () => {
        const slug = input.dataset.managerSwitch;
        if (slug) void toggleModelEnabled(slug, input.checked);
      });
    });
    managerPanel.querySelectorAll<HTMLButtonElement>("[data-manager-edit-toggle]").forEach((button) => {
      button.addEventListener("click", () => {
        const slug = button.dataset.managerEditToggle;
        if (slug) toggleManagerRowEdit(slug);
      });
    });
    managerPanel.querySelectorAll<HTMLInputElement>("[data-manager-context]").forEach((input) => {
      input.addEventListener("input", () => {
        const slug = input.dataset.managerContext;
        if (slug) setManagerRowDraft(slug, { contextWindow: input.value });
      });
    });
    managerPanel.querySelectorAll<HTMLSelectElement>("[data-manager-effort]").forEach((select) => {
      select.addEventListener("change", () => {
        const slug = select.dataset.managerEffort;
        if (slug) setManagerRowDraft(slug, { effort: select.value });
      });
    });
    managerPanel.querySelectorAll<HTMLButtonElement>("[data-manager-save-params]").forEach((button) => {
      button.addEventListener("click", () => {
        const slug = button.dataset.managerSaveParams;
        if (slug) void saveManagerRowParams(slug);
      });
    });
  }

  qAll<HTMLButtonElement>("[data-probe-model]").forEach((button) => {
    button.addEventListener("click", () => {
      if (!canUseSettings() || probingModel || batchProbeAbort || configWritePending) return;
      const model = workbenchData?.models.find((row) => row.slug === button.dataset.probeModel);
      if (model) void probeModel(model);
    });
  });

  qId("save-workbench-btn-sticky")?.addEventListener("click", () => void saveWorkbenchConfig());
  qId("discard-workbench-btn")?.addEventListener("click", () => {
    if (!workbenchData || configWritePending) return;
    workbenchDraft = cloneConfig(workbenchData.workbench_config);
    Object.assign(workbenchDraft, currentConfigFlags());
    syncModelManagerProvider(catalogSyncProvider(workbenchData, workbenchDraft));
    configStatusMsg = configErrorMsg = previewError = null;
    previewRequestSeq++;
    previewLoading = false;
    previewPayload = null;
    // 用户直接编辑过的 DOM 与缓存模板不同，放弃时必须用已保存配置重新挂载控件。
    slotHtmlCache.delete("body");
    render();
  });

  qId("preview-cmd-btn")?.addEventListener("click", () => void previewWorkbenchCommand());

  qAll<HTMLInputElement>("[data-preset-enabled]").forEach((input) => {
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
        row?.querySelectorAll<HTMLSelectElement>("[data-preset-field]").forEach((field) => { field.disabled = !input.checked || (key === "adversarial-review" && field.dataset.presetField === "mode"); });
      }
      updateDirtySaveBar();
    });
  });
  qAll<HTMLButtonElement>("[data-del-preset]").forEach((button) => {
    button.addEventListener("click", () => {
      const key = button.dataset.delPreset;
      if (!workbenchDraft || !key || isBuiltinPreset(key) || configWritePending) return;
      syncDraftFromDom();
      delete workbenchDraft.presets[key];
      workbenchDraft.disabled_presets = workbenchDraft.disabled_presets?.filter((name) => name !== key);
      render();
    });
  });

  qId("add-preset-btn")?.addEventListener("click", () => {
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

  qAll<HTMLElement>("[data-pick-default-model]").forEach((btn) => {
    btn.addEventListener("click", () => {
      syncDraftFromDom();
      const slug = btn.getAttribute("data-pick-default-model");
      if (!slug || !workbenchDraft) return;
      workbenchDraft.defaults.model = slug;
      configStatusMsg = `默认模型已选为 ${slug}（点击“保存配置”持久化）`;
      render();
    });
  });

}

function scheduleSearch(field: HTMLInputElement): void {
  const id = field.id;
  if (!resourcesActive || !["model-search-input", "history-search-input", "manager-search-input"].includes(id)) return;
  if (id === "history-search-input") {
    if (historyQuery !== field.value) {
      clearHistoryFocusNotice();
      historyMutationSeq++;
    }
    historyQuery = field.value;
  }
  else if (id === "manager-search-input") setModelManagerQuery(field.value);
  else {
    syncDraftFromDom();
    modelSearchQuery = field.value;
  }
  window.clearTimeout(searchTimers.get(id));
  searchTimers.set(id, window.setTimeout(() => {
    searchTimers.delete(id);
    if (!resourcesActive || !document.getElementById(id)) return;
    if (id === "history-search-input") void refreshHistory(undefined, true);
    else renderBackground();
  }, 200));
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

function resetMonitorTimelineState(preserveExpansion = false): void {
  monitorTimeline = [];
  monitorTimelineLoadedRunId = null;
  monitorItemIndexById = new Map();
  latestSeq = 0;
  localTimeoutDeadlineMs = null;
  if (!preserveExpansion) {
    monitorExpandedCmdIds = new Set();
    monitorGroupOpenOverrides = new Map();
    monitorUserPinnedToBottom = true;
    monitorSavedScrollTop = 0;
  }
}

function eventCursor(run: RunSnapshot): number {
  let cursor = Number.isFinite(run.latest_seq) ? Math.max(0, run.latest_seq!) : 0;
  if (Array.isArray(run.events)) {
    for (const event of run.events) {
      if (Number.isFinite(event.seq)) cursor = Math.max(cursor, event.seq!);
    }
  }
  return cursor;
}

function mergeTimelineEvents(
  timeline: TimelineEvent[], index: Map<string, number>, events: TimelineEvent[], expanded?: Set<string>,
): boolean {
  let changed = false;
  for (const ev of events) {
    if (ev.kind === "session" || ev.kind === "turn_done") continue;
    // 同一个 broker 条目的开始、输出和完成是更新，而非三条不同的命令。
    const itemId = "item_id" in ev && typeof ev.item_id === "string" ? ev.item_id : "";
    const key = itemId ? `item:${ev.kind}:${itemId}` : Number.isFinite(ev.seq) ? `seq:${ev.seq}` : null;
    const idx = key ? index.get(key) : undefined;
    if (idx !== undefined) {
      const previous = timeline[idx];
      if ((previous.seq ?? 0) > (ev.seq ?? 0) ||
          (previous.seq === ev.seq && JSON.stringify(previous) === JSON.stringify(ev))) continue;
      timeline[idx] = ev;
    } else {
      if (key) index.set(key, timeline.length);
      timeline.push(ev);
    }
    if (itemId && ev.kind === "command" && typeof ev.exit_code === "number" && ev.exit_code !== 0) {
      expanded?.add(itemId);
    }
    changed = true;
  }
  return changed;
}

function applyIncomingEvents(events: TimelineEvent[], autoExpandFailures = true): boolean {
  return mergeTimelineEvents(monitorTimeline, monitorItemIndexById, events, autoExpandFailures ? monitorExpandedCmdIds : undefined);
}

function resetMonitorSelection(runId: string | null, summary: RunSnapshot | null): number {
  const token = ++selectRunSeq;
  cancelStopConfirmation(false);
  deferredHeadFromId = null;
  pendingSteerToFollowupFocus = false;
  if (activeRunId !== runId) {
    eventBackoff.reset();
    pendingWriteRetryRunId = null;
    if (activeTab === "subagents") pendingDestroyRunId = null;
  }
  monitorSelectionPending = false;
  activeRunId = runId;
  currentRun = summary;
  inlineStartError = null;
  actionFeedback = null;
  resetMonitorTimelineState();
  if (summary) updateLocalTiming(summary);
  return token;
}

function resetRunTimeline(run: RunSnapshot, preserveExpansion = false): void {
  const keepExpansion = preserveExpansion && monitorTimelineLoadedRunId === run.run_id;
  const cursor = eventCursor(run);
  currentRun = { ...withoutEvents(run), latest_seq: keepExpansion ? Math.max(latestSeq, cursor) : cursor };
  activeRunId = run.run_id;
  // 没有游标的首帧无法去重，等待 since_seq=0 的完整日志。迟到的全量快照不得抹掉更新的日志。
  if (!keepExpansion || (cursor >= latestSeq && Array.isArray(run.events))) {
    resetMonitorTimelineState(keepExpansion);
    monitorTimelineLoadedRunId = run.run_id;
    if (cursor && Array.isArray(run.events)) {
      applyIncomingEvents(run.events, !keepExpansion);
      latestSeq = cursor;
    }
  }
  updateLocalTiming(run);
}

// 断线状态独立于版本提示；只更新顶部节点，避免打断输入或清空已有轨迹。
function updateConnectionBanner(): void {
  if (!resourcesActive) return;
  const root = document.getElementById("root");
  if (!root) return;
  let banner = document.getElementById("connection-banner");
  const attempts = Math.max(
    canPollMonitorList() ? listBackoff.failures : 0,
    canPollActiveRun() ? eventBackoff.failures : 0,
    canPollHistoryRun() ? historyBackoff.failures : 0,
    viewMode === "panel" ? updaterController.updateBackoff.failures : 0,
    canUseSettings() ? settingsController.cliBackoff.failures : 0,
  );
  if (!offline && attempts < 2) {
    banner?.remove();
    return;
  }
  if (!banner) {
    banner = document.createElement("div");
    banner.id = "connection-banner";
    banner.className = "version-mismatch-banner";
    banner.setAttribute("role", "status");
    root.prepend(banner);
  }
  const message = offline ? "网络已离线，已暂停刷新。恢复联网后将自动重连。" : `与工作台失联，正在重连（第 ${attempts} 次）`;
  if (banner.dataset.message === message) return;
  banner.dataset.message = message;
  banner.innerHTML = `<span class="version-mismatch-copy">${message}</span>${offline ? "" : '<button type="button" class="btn btn-primary btn-sm" id="retry-poll-btn">立即重试</button>'}`;
  banner.querySelector("#retry-poll-btn")?.addEventListener("click", retryFailedPolls);
}

function retryFailedPolls(): void {
  if (!pollingEnabled()) return;
  // 只重试只读查询，不重放停止、续聊、更新等写操作。
  if (canPollMonitorList() && listBackoff.failures) void refreshMonitorRuns();
  if (canPollActiveRun() && eventBackoff.failures) void fetchIncrementalEvents();
  if (canPollHistoryRun() && historyBackoff.failures) void fetchHistoryLiveMetrics();
  if (updaterController.updateBackoff.failures) void refreshUpdateStatus().catch(() => { /* 更新卡展示错误。 */ });
  if (settingsController.cliBackoff.failures) void pollCliInstall();
}

function resetPollBackoff(): void {
  for (const backoff of [listBackoff, eventBackoff, historyBackoff, updaterController.updateBackoff, settingsController.cliBackoff]) {
    backoff.reset();
  }
}

function pollingEnabled(): boolean {
  return resourcesActive && !offline && !document.hidden;
}

function canPollActiveRun(): boolean {
  return (
    pollingEnabled() && !monitorSelectionPending &&
    (viewMode === "inline" || (viewMode === "panel" && activeTab === "subagents" && monitorView === "detail")) &&
    Boolean(activeRunId) &&
    currentRun?.status === "running"
  );
}

function canPollMonitorList(): boolean {
  return pollingEnabled() && viewMode === "panel" && activeTab === "subagents";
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
  return pollingEnabled() && viewMode === "panel" && activeTab === "history" &&
    !historyLoading && historySelectedRunDetail?.status === "running" &&
    historySelectedRunDetail.run_id === historySelectedRunId && historyTimelineRunId === historySelectedRunId &&
    (historyInspecting || Boolean(document.querySelector<HTMLElement>(".history-detail-col")?.getClientRects?.().length));
}

function paintLiveTimers(): void {
  const nowSec = Date.now() / 1000;
  document.querySelectorAll<HTMLElement>("[data-live-started-at]").forEach((el) => {
    const started = Number(el.dataset.liveStartedAt);
    if (Number.isFinite(started) && started > 0) {
      el.textContent = formatDuration(Math.max(0, nowSec - started));
    }
  });
  document.querySelectorAll<HTMLElement>("[data-started-at]:not(#metric-elapsed-timer)").forEach((el) => {
    const started = Number(el.dataset.startedAt);
    if (Number.isFinite(started) && started > 0) {
      el.textContent = formatDuration(Math.max(0, nowSec - started));
    }
  });
  document.querySelectorAll<HTMLElement>("[data-timeout-at], [data-question-deadline]").forEach(el => {
    const question = el.dataset.questionDeadline !== undefined;
    const at = Number(question ? el.dataset.questionDeadline : el.dataset.timeoutAt);
    if (!Number.isFinite(at) || at <= 0) return;
    el.textContent = question && at <= nowSec ? "已到时限，待核实" :
      `${question ? "剩余" : "超时剩余"} ${formatDuration(Math.max(0, at - nowSec))}`;
  });
  const metric = document.querySelector<HTMLElement>("#metric-elapsed-timer");
  if (metric) {
    const started = Number(metric.dataset.startedAt);
    if (Number.isFinite(started) && started > 0) {
      const live = Math.max(0, nowSec - started);
      metric.textContent = formatDuration(live);
      const total = metric.parentElement?.querySelector<HTMLElement>("[data-metric-duration-base]");
      if (total) total.textContent = `累计 ${formatDuration(Number(total.dataset.metricDurationBase) + live)}`;
    }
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
}

function syncTickTimer(): void {
  const overviewLive = pollingEnabled() && viewMode === "panel"
    && activeTab === "subagents" && monitorView === "overview" && activeRunsCount > 0;
  const activeTraceLive = pollingEnabled() && currentRun?.status === "running" &&
    (viewMode === "inline" || (activeTab === "subagents" && monitorView === "detail"));
  if (activeTraceLive || canPollHistoryRun() || overviewLive) {
    if (tickTimer === null) {
      tickTimer = window.setInterval(() => {
        if (!pollingEnabled()) return;
        paintLiveTimers();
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
  }, (monitor ? eventBackoff : historyBackoff).delay(1750));
}

function scheduleNextMonitorListRefresh(): void {
  if (!canPollMonitorList() || listInFlight) {
    stopPanelRefresh();
    return;
  }
  if (panelRefreshTimer !== null) return;
  const normalMs = activeRunsCount > 0 || globalActiveRuns > 0 ? 4500 : (isSidecarSurface ? 12000 : 8000);
  panelRefreshTimer = window.setTimeout(() => {
    panelRefreshTimer = null;
    if (canPollMonitorList()) void refreshMonitorRuns();
  }, listBackoff.delay(normalMs));
}

function syncPollingTimers(): void {
  updateConnectionBanner();
  syncTickTimer();
  scheduleNextEventPoll();
  scheduleNextMonitorListRefresh();
}

function runAlertSignature(run: RunSnapshot | null): string {
  return JSON.stringify([run?.health, run?.in_flight_command, run?.recent_errors, run?.live_phase]);
}

function runMetricSignature(run: RunSnapshot | null): string {
  return JSON.stringify([run?.context_usage_pct, run?.context_tokens, run?.context_window, run?.last_turn_usage, run?.usage, run?.pinned, run?.steer_count, run?.completed_commands, run?.in_flight_command, run?.task_prompt, run?.context_files]);
}

function runRecoverySignature(run: RunSnapshot | null): string {
  return JSON.stringify([run?.reason_code, run?.can_resume_next_turn, run?.resumable, run?.persist, run?.session_id,
    run?.active_turn_id, run?.can_steer_live, run?.control_seq, run?.control_events, run?.transport_state,
    run?.pending_question, run?.reverse_handoff, run?.live_diff_preview, run?.live_plan_preview, run?.forked_from_run_id, run?.steer_count, run?.completed_commands, run?.in_flight_command, run?.task_prompt, run?.context_files,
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
  const meta = resolveSessionMeta(scopeSessionId);
  return {
    sessionId: scopeSessionId,
    sessionTitle: meta.title,
    sessionProject: meta.project,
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
      const seqOrBucket = typeof r.latest_seq === "number" ? `s${r.latest_seq}` : "";
      return `${r.run_id}:${r.status}:${r.closed ? 1 : 0}:${r.tokens_used ?? 0}:${seqOrBucket}:${runAlertSignature(r)}:${runMetricSignature(r)}:${runRecoverySignature(r)}`;
    })
    .join(",");
  const groupSig = getMonitorGroups().map((g) => `${g.thread_group_id}:${g.head_run_id}:${g.turn_count}:${g.pinned}:${g.total_tokens}:${groupRunning(g) ? "" : g.total_duration_sec}`).join(",");
  const sessSig = activeSessions.map((s) => `${s.session_id}:${s.group_count}:${s.running_count}:${s.project_name ?? ""}:${s.title}`).join(",");
  return `${runsSig}|att=${attentionRuns.map((item) => `${item.run_id}:${item.kind}:${item.label}:${item.detail ?? ""}`).join(",")}|g=${groupSig}|sess=${sessSig}|ls=${latestSessionId ?? ""}:${latestSessionSeq ?? ""}|a=${activeRunsCount}|ga=${globalActiveRuns}|tu=${totalUnclosedRuns}|os=${otherSessionsRuns}|sm=${scopeMode}:${scopeSwitching}:${scopeLoadError ?? ""}|sid=${scopeSessionId ?? ""}|c=${closed24hCount}|m=${maxConcurrentRuns}|en=${codexEnabled ? 1 : 0}|eo=${excludeOrchestratorModels ? 1 : 0}|rh=${retentionHours}|act=${activeRunId ?? ""}`;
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

function traceSnapshotSignature(run: RunSnapshot | null): string {
  return JSON.stringify([run?.status, run?.tokens_used, run?.error, run?.result, run?.title,
    runAlertSignature(run), runMetricSignature(run), runRecoverySignature(run), runNativeResultSignature(run)]);
}

function mergeMonitorEvents(incoming: RunSnapshot): boolean {
  const previous = currentRun;
  const cursor = Array.isArray(incoming.events) ? eventCursor(incoming) : latestSeq;
  const firstLoad = monitorTimelineLoadedRunId !== incoming.run_id;
  const next = { ...previous, ...mergeRunSummary(incoming, previous), latest_seq: Math.max(latestSeq, cursor) };
  const changed = firstLoad || traceSnapshotSignature(next) !== traceSnapshotSignature(previous);
  noteTurnEnded(previous, next);
  currentRun = next;
  monitorTimelineLoadedRunId = next.run_id;
  updateLocalTiming(next);
  const advanced = cursor > latestSeq;
  latestSeq = next.latest_seq;
  const newEvents = advanced && Array.isArray(incoming.events) && applyIncomingEvents(incoming.events);
  const idx = panelRuns.findIndex((r) => r.run_id === next.run_id);
  if (idx >= 0) panelRuns[idx] = mergeRunSummary({ ...panelRuns[idx], ...next }, panelRuns[idx]);
  if (next.status !== "running") {
    cacheTurnSnapshot(next, monitorTimeline);
    if (viewMode === "panel" && previous?.status === "running") queueMonitorRefresh();
  }
  return changed || newEvents;
}

async function fetchIncrementalEvents(): Promise<void> {
  if (!activeRunId || pollInFlight || !canPollActiveRun()) return;
  const targetRunId = activeRunId;
  const pollToken = selectRunSeq;
  const epoch = pollEpoch;
  const current = () => epoch === pollEpoch && pollToken === selectRunSeq && activeRunId === targetRunId && canPollActiveRun();
  pollInFlight = true;
  try {
    const res = await callTool("get_run_events", { run_id: targetRunId, since_seq: latestSeq });
    const incoming = res?.structuredContent as RunSnapshot | undefined;
    if (!current()) return;
    if (res?.isError || incoming?.run_id !== targetRunId || (viewMode === "panel" && !matchesMonitorOwner(incoming, currentRun))) {
      throw new Error("任务事件接口返回无效数据");
    }
    eventBackoff.reset();
    if (mergeMonitorEvents(incoming)) renderBackground();
  } catch {
    if (current()) eventBackoff.fail();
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
  const epoch = pollEpoch;
  const valid = historyReadGuard(historyQuery, historyFilter, historyMutationSeq);
  const current = () => valid() && epoch === pollEpoch && historyDetailSeq === sequence &&
    previous.run_id === historySelectedRunId && canPollHistoryRun();
  historyMetricPollInFlight = true;
  try {
    const since = previous.latest_seq ?? 0;
    const res = await callTool("get_run_events", { run_id: previous.run_id, since_seq: since });
    const data = res?.structuredContent as RunSnapshot | undefined;
    if (!current()) return;
    if (res?.isError || data?.run_id !== previous.run_id) throw new Error("历史事件接口返回无效数据");
    historyBackoff.reset();
    const base = historySelectedRunDetail!;
    const cursor = eventCursor(data);
    const next = { ...base, ...mergeRunSummary(data, base), latest_seq: Math.max(base.latest_seq ?? 0, cursor) };
    historySelectedRunDetail = next;
    const changed = cursor > since && Array.isArray(data.events) &&
      mergeTimelineEvents(historyTimeline, historyItemIndexById, data.events, historyExpandedCmdIds);
    if (next.status !== "running") {
      cacheTurnSnapshot(next, historyTimeline);
      void refreshHistory(undefined, true);
    }
    if (changed || traceSnapshotSignature(next) !== traceSnapshotSignature(base)) renderBackground();
  } catch {
    if (current()) historyBackoff.fail();
  } finally {
    historyMetricPollInFlight = false;
    syncPollingTimers();
  }
}

function clearMonitorForScopeSwitch(): void {
  // 先撤销旧选择与在途详情，再展示目标范围的只读总览，缓存命中也不能复用旧操作目标。
  monitorRunMutationSeq++;
  pendingScopeAutoEnterMutationSeq = null;
  scopeLoadError = null;
  resetMonitorSelection(null, null);
  monitorView = "overview";
  narrowPickerOpen = false;
  const cached = runsCacheByScope.get(activeScopeCacheKey());
  panelRuns = cached?.runs.filter(matchesMonitorScope) ?? [];
  monitorServerGroups = cached?.groups;
  activeRunsCount = panelRuns.filter((r) => r.status === "running").length;
  otherSessionsRuns = scopeMode === "all" ? 0 : Math.max(0, totalUnclosedRuns - panelRuns.length);
  scopeSwitching = true;
}

// Extracted controllers are wired with live state accessors.
const transportController = createWorkbenchTransport({
  app,
  isSidecarSurface,
  cleanupUiResources,
  showToast,
  getActiveTab: () => activeTab,
  getHistorySelectedRunDetail: () => historySelectedRunDetail,
  getCurrentRun: () => currentRun,
});
const callTool = transportController.callTool;
const errorText = transportController.errorText;
const extractToolErrorMessage = transportController.extractToolErrorMessage;
const { openExternalUrl, openFileInAuxPane } = transportController;
const controllerContext: Record<string, any> = {};
Object.defineProperties(controllerContext, {
  slotHtmlCache: { enumerable: true, get: () => slotHtmlCache },
  isSidecarSurface: { enumerable: true, get: () => isSidecarSurface },
  isComposingInput: { enumerable: true, get: () => isComposingInput },
  renderBackground: { enumerable: true, get: () => renderBackground },
  activeRunId: { enumerable: true, get: () => activeRunId, set: (value: any) => { activeRunId = value; } },
  activeRunsCount: { enumerable: true, get: () => activeRunsCount, set: (value: any) => { activeRunsCount = value; } },
  activeScopeParentSessionId: { enumerable: true, get: () => activeScopeParentSessionId },
  activeSessions: { enumerable: true, get: () => activeSessions, set: (value: any) => { activeSessions = value; } },
  activeTab: { enumerable: true, get: () => activeTab, set: (value: any) => { activeTab = value; } },
  applyArchiveResult: { enumerable: true, get: () => applyArchiveResult },
  applyRunListMetadata: { enumerable: true, get: () => applyRunListMetadata },
  batchProbeAbort: { enumerable: true, get: () => batchProbeAbort, set: (value: any) => { batchProbeAbort = value; } },
  batchProbeProgress: { enumerable: true, get: () => batchProbeProgress, set: (value: any) => { batchProbeProgress = value; } },
  callTool: { enumerable: true, get: () => callTool },
  checkVersionMismatch: { enumerable: true, get: () => checkVersionMismatch },
  clearTurnEndedNotice: { enumerable: true, get: () => clearTurnEndedNotice },
  cliConfirmOpen: { enumerable: true, get: () => cliConfirmOpen, set: (value: any) => { cliConfirmOpen = value; } },
  cliInstall: { enumerable: true, get: () => cliInstall, set: (value: any) => { cliInstall = value; } },
  cliInstallPollTimer: { enumerable: true, get: () => cliInstallPollTimer, set: (value: any) => { cliInstallPollTimer = value; } },
  cliInstallRevision: { enumerable: true, get: () => cliInstallRevision, set: (value: any) => { cliInstallRevision = value; } },
  cliStarting: { enumerable: true, get: () => cliStarting, set: (value: any) => { cliStarting = value; } },
  cliStatusRequestPending: { enumerable: true, get: () => cliStatusRequestPending, set: (value: any) => { cliStatusRequestPending = value; } },
  codexEnabled: { enumerable: true, get: () => codexEnabled, set: (value: any) => { codexEnabled = value; } },
  configErrorMsg: { enumerable: true, get: () => configErrorMsg, set: (value: any) => { configErrorMsg = value; } },
  configMutationSeq: { enumerable: true, get: () => configMutationSeq, set: (value: any) => { configMutationSeq = value; } },
  configRefresh: { enumerable: true, get: () => configRefresh },
  configStatusMsg: { enumerable: true, get: () => configStatusMsg, set: (value: any) => { configStatusMsg = value; } },
  configWritePending: { enumerable: true, get: () => configWritePending, set: (value: any) => { configWritePending = value; } },
  currentRun: { enumerable: true, get: () => currentRun, set: (value: any) => { currentRun = value; } },
  destroyFromList: { enumerable: true, get: () => destroyFromList, set: (value: any) => { destroyFromList = value; } },
  doctorBusy: { enumerable: true, get: () => doctorBusy, set: (value: any) => { doctorBusy = value; } },
  errorText: { enumerable: true, get: () => errorText },
  excludeOrchestratorModels: { enumerable: true, get: () => excludeOrchestratorModels, set: (value: any) => { excludeOrchestratorModels = value; } },
  extractToolErrorMessage: { enumerable: true, get: () => extractToolErrorMessage },
  findActionRun: { enumerable: true, get: () => findActionRun },
  flushDeferredAutoFollow: { enumerable: true, get: () => flushDeferredAutoFollow },
  focusTransitionRun: { enumerable: true, get: () => focusTransitionRun },
  followupDrafts: { enumerable: true, get: () => followupDrafts },
  followupSending: { enumerable: true, get: () => followupSending },
  getMonitorGroups: { enumerable: true, get: () => getMonitorGroups },
  globalActiveRuns: { enumerable: true, get: () => globalActiveRuns, set: (value: any) => { globalActiveRuns = value; } },
  historyDetailSeq: { enumerable: true, get: () => historyDetailSeq, set: (value: any) => { historyDetailSeq = value; } },
  historyFilter: { enumerable: true, get: () => historyFilter, set: (value: any) => { historyFilter = value; } },
  historyInspecting: { enumerable: true, get: () => historyInspecting, set: (value: any) => { historyInspecting = value; } },
  historyLoadError: { enumerable: true, get: () => historyLoadError, set: (value: any) => { historyLoadError = value; } },
  historyMutationSeq: { enumerable: true, get: () => historyMutationSeq, set: (value: any) => { historyMutationSeq = value; } },
  historyPayload: { enumerable: true, get: () => historyPayload, set: (value: any) => { historyPayload = value; } },
  historySelectedRunDetail: { enumerable: true, get: () => historySelectedRunDetail, set: (value: any) => { historySelectedRunDetail = value; } },
  historySelectedRunId: { enumerable: true, get: () => historySelectedRunId, set: (value: any) => { historySelectedRunId = value; } },
  interceptNativeSubagents: { enumerable: true, get: () => interceptNativeSubagents, set: (value: any) => { interceptNativeSubagents = value; } },
  lifecycleBusy: { enumerable: true, get: () => lifecycleBusy, set: (value: any) => { lifecycleBusy = value; } },
  maxConcurrentRuns: { enumerable: true, get: () => maxConcurrentRuns, set: (value: any) => { maxConcurrentRuns = value; } },
  modelSearchQuery: { enumerable: true, get: () => modelSearchQuery, set: (value: any) => { modelSearchQuery = value; } },
  modelsLoadError: { enumerable: true, get: () => modelsLoadError, set: (value: any) => { modelsLoadError = value; } },
  modelsLoading: { enumerable: true, get: () => modelsLoading, set: (value: any) => { modelsLoading = value; } },
  monitorRunMutationSeq: { enumerable: true, get: () => monitorRunMutationSeq, set: (value: any) => { monitorRunMutationSeq = value; } },
  monitorServerGroups: { enumerable: true, get: () => monitorServerGroups, set: (value: any) => { monitorServerGroups = value; } },
  narrowPickerOpen: { enumerable: true, get: () => narrowPickerOpen, set: (value: any) => { narrowPickerOpen = value; } },
  newArchiveBadge: { enumerable: true, get: () => newArchiveBadge, set: (value: any) => { newArchiveBadge = value; } },
  openExternalUrl: { enumerable: true, get: () => openExternalUrl },
  panelRuns: { enumerable: true, get: () => panelRuns, set: (value: any) => { panelRuns = value; } },
  pendingDestroyRunId: { enumerable: true, get: () => pendingDestroyRunId, set: (value: any) => { pendingDestroyRunId = value; } },
  pendingFollowupRequestIds: { enumerable: true, get: () => pendingFollowupRequestIds },
  pendingRetryRequestIds: { enumerable: true, get: () => pendingRetryRequestIds },
  pendingSteerRequestIds: { enumerable: true, get: () => pendingSteerRequestIds },
  pendingWriteRetryRunId: { enumerable: true, get: () => pendingWriteRetryRunId, set: (value: any) => { pendingWriteRetryRunId = value; } },
  populateHistoryTimelineFromRun: { enumerable: true, get: () => populateHistoryTimelineFromRun },
  previewError: { enumerable: true, get: () => previewError, set: (value: any) => { previewError = value; } },
  previewLoading: { enumerable: true, get: () => previewLoading, set: (value: any) => { previewLoading = value; } },
  previewPayload: { enumerable: true, get: () => previewPayload, set: (value: any) => { previewPayload = value; } },
  previewRequestSeq: { enumerable: true, get: () => previewRequestSeq, set: (value: any) => { previewRequestSeq = value; } },
  privateOAuthBusy: { enumerable: true, get: () => privateOAuthBusy, set: (value: any) => { privateOAuthBusy = value; } },
  privateOAuthRevision: { enumerable: true, get: () => privateOAuthRevision, set: (value: any) => { privateOAuthRevision = value; } },
  probingModel: { enumerable: true, get: () => probingModel, set: (value: any) => { probingModel = value; } },
  refreshHistory: { enumerable: true, get: () => refreshHistory },
  refreshMonitorRuns: { enumerable: true, get: () => refreshMonitorRuns },
  render: { enumerable: true, get: () => render },
  requestFooterRefresh: { enumerable: true, get: () => requestFooterRefresh },
  resetMonitorSelection: { enumerable: true, get: () => resetMonitorSelection },
  resetRunTimeline: { enumerable: true, get: () => resetRunTimeline },
  offline: { enumerable: true, get: () => offline },
  pollEpoch: { enumerable: true, get: () => pollEpoch },
  updateConnectionBanner: { enumerable: true, get: () => updateConnectionBanner },
  resourcesActive: { enumerable: true, get: () => resourcesActive, set: (value: any) => { resourcesActive = value; } },
  retentionHours: { enumerable: true, get: () => retentionHours, set: (value: any) => { retentionHours = value; } },
  retrySending: { enumerable: true, get: () => retrySending },
  revealMonitorRunScope: { enumerable: true, get: () => revealMonitorRunScope },
  scopeSwitching: { enumerable: true, get: () => scopeSwitching },
  scopeMode: { enumerable: true, get: () => scopeMode, set: (value: any) => { scopeMode = value; } },
  selectRun: { enumerable: true, get: () => selectRun },
  settingsSession: { enumerable: true, get: () => settingsSession, set: (value: any) => { settingsSession = value; } },
  showToast: { enumerable: true, get: () => showToast },
  steerSending: { enumerable: true, get: () => steerSending },
  switchTab: { enumerable: true, get: () => switchTab },
  syncPollingTimers: { enumerable: true, get: () => syncPollingTimers },
  transitionFeedback: { enumerable: true, get: () => transitionFeedback, set: (value: any) => { transitionFeedback = value; } },
  updateCheck: { enumerable: true, get: () => updateCheck, set: (value: any) => { updateCheck = value; } },
  updateCheckError: { enumerable: true, get: () => updateCheckError, set: (value: any) => { updateCheckError = value; } },
  updateCheckSeq: { enumerable: true, get: () => updateCheckSeq, set: (value: any) => { updateCheckSeq = value; } },
  updateChecking: { enumerable: true, get: () => updateChecking, set: (value: any) => { updateChecking = value; } },
  updateLifecycleSeq: { enumerable: true, get: () => updateLifecycleSeq, set: (value: any) => { updateLifecycleSeq = value; } },
  updatePollTimer: { enumerable: true, get: () => updatePollTimer, set: (value: any) => { updatePollTimer = value; } },
  updateStartError: { enumerable: true, get: () => updateStartError, set: (value: any) => { updateStartError = value; } },
  updateStarting: { enumerable: true, get: () => updateStarting, set: (value: any) => { updateStarting = value; } },
  updateStatus: { enumerable: true, get: () => updateStatus, set: (value: any) => { updateStatus = value; } },
  updateStatusError: { enumerable: true, get: () => updateStatusError, set: (value: any) => { updateStatusError = value; } },
  updateStatusRequest: { enumerable: true, get: () => updateStatusRequest, set: (value: any) => { updateStatusRequest = value; } },
  updateStatusSeq: { enumerable: true, get: () => updateStatusSeq, set: (value: any) => { updateStatusSeq = value; } },
  viewMode: { enumerable: true, get: () => viewMode, set: (value: any) => { viewMode = value; } },
  workbenchData: { enumerable: true, get: () => workbenchData, set: (value: any) => { workbenchData = value; } },
  workbenchDraft: { enumerable: true, get: () => workbenchDraft, set: (value: any) => { workbenchDraft = value; } },
  closed24hCount: { enumerable: true, get: () => closed24hCount, set: (value: any) => { closed24hCount = value; } },
  savingConfig: { enumerable: true, get: () => savingConfig, set: (value: any) => { savingConfig = value; } },
});
const popoverController = createPopoverController({ get resourcesActive() { return resourcesActive; } });
const runActionsController = createRunActionsController(controllerContext);
const settingsController = createSettingsController(controllerContext);
const updaterController = createUpdaterController(controllerContext);
const { handleCloseRun, handleCloseAllFinished, handleReopenRun, addRunImage, mutateRunLifecycle,
  getStopState, handleStopRun, handleForceStopBroker, cancelStopConfirmation, cleanupRunActions, getTransitionFeedback,
  bindRunLifecycle, submitSteer, submitFollowup, submitRetry, bindSteer, bindFollowup } = runActionsController;
const { cloneConfig, comparableWorkbenchConfig, isWorkbenchDirty, updateDirtySaveBar, currentConfigFlags,
  applyConfigFlags, beginConfigWrite, endConfigWrite, toggleConfigFlag, refreshWorkbenchConfig,
  loadWorkbenchConfig, canUseSettings, stopCliInstallPolling, suspendSettingsWork, scheduleCliInstallPolling,
  acceptCliInstall, pollCliInstall, installCli, runDoctorCheck, probeModel, toggleBatchProbe,
  handlePrivateOAuthAction, syncDraftFromDom, saveWorkbenchConfig, saveAndCloseModelManager, previewWorkbenchCommand,
  getModelManager, openModelManager, closeModelManager, toggleModelManager, syncModelManagerProvider,
  setModelManagerTarget, setModelManagerFilter, setModelManagerQuery, toggleManagerRowEdit,
  setManagerRowDraft, setManagerManualDraft, syncProviderModels, toggleModelEnabled, toggleManagerGroup,
  saveManagerRowParams, addManualModel } = settingsController;
const { getUpdateViewState, checkForUpdates, stopUpdatePolling, scheduleUpdatePolling, applyUpdateStatus,
  refreshUpdateStatus, startPluginUpdate, hasUpdateNotice, renderUpdateBanner, bindUpdateActions,
  renderUpdateUi } = updaterController;
const { setupPopoverAndInterestSupport, positionTipFallback, wireHelpTips, disconnectAllTablistObservers,
  attachTablistOverflowHints } = popoverController;

function activateUiResources(): void {
  resourcesActive = true;
  bindGlobalInteractions();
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
    activeDetailTab = "activity";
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
  const replay = panelScopeInitialized && viewMode === "panel";
  const editing = replay && hasActiveComposerInputOrDraft();
  const preserveManualScope = replay && (manualScopeOverride || editing);
  const before = replay ? computeMonitorSnapshotSig() : "";
  const oldGroupId = replay ? followedGroupId() : undefined;
  activateUiResources();
  checkVersionMismatch(sc);
  if (!replay) {
    suspendSettingsWork();
    viewMode = "panel";
    narrowPickerOpen = false;
    activeTab = sc.tab === "history" || sc.tab === "stats" || sc.tab === "models" ? sc.tab : "subagents";
    activeDetailTab = "activity";
    panelScopeInitialized = true;
    manualScopeOverride = false;
    deferredAutoFollowSessionId = null;
  }
  const text = (value: unknown) => typeof value === "string" && value.trim() ? value.trim() : null;
  const rawRuns = Array.isArray(sc.runs) ? (sc.runs as RunSnapshot[]) : [];
  const incomingScopeId = sc.scope_mode === "all" ? null : text(sc.scope_session_id);
  const incomingSeq = typeof sc.latest_session_seq === "number" && Number.isFinite(sc.latest_session_seq)
    ? sc.latest_session_seq : null;
  if (replay && incomingSeq != null && latestSessionSeq != null && incomingSeq < latestSessionSeq) {
    queueMonitorRefresh();
    return;
  }
  if (Array.isArray(sc.active_sessions)) activeSessions = sc.active_sessions as ActiveSessionSummary[];
  if (!replay || "latest_session_id" in sc) {
    latestSessionId = text(sc.latest_session_id);
    latestSessionTitle = text(sc.latest_session_title);
    latestSessionProject = text(sc.latest_session_project);
    latestSessionSeq = incomingSeq;
  }
  const previousSid = activeScopeParentSessionId() ?? null;
  if (editing && !manualScopeOverride && latestSessionId !== previousSid) deferredAutoFollowSessionId = latestSessionId;
  // 全部与单会话互不等价。不能把另一范围的截断列表当成本地空结果，也不能让重放打断草稿。
  if (preserveManualScope && (incomingScopeId !== previousSid || !rawRuns.every(matchesMonitorScope) ||
      (activeRunId && !rawRuns.some((run) => run.run_id === activeRunId)))) {
    queueMonitorRefresh();
    return;
  }
  // 在途切换只接受明确标注为目标范围的列表，不能用重放的空壳结束禁用窗口。
  if (replay && scopeSwitching && (!Array.isArray(sc.runs) || !("scope_session_id" in sc || sc.scope_mode === "all") ||
      incomingScopeId !== previousSid || !rawRuns.every(matchesMonitorScope))) {
    queueMonitorRefresh();
    return;
  }
  const autoScoped = !preserveManualScope && !incomingScopeId && Boolean(latestSessionId);
  const sid = preserveManualScope ? previousSid : incomingScopeId ?? latestSessionId;
  const scopeChanged = replay && previousSid !== sid;
  const meta = resolveSessionMeta(sid);
  scopeSessionId = sid;
  scopeSessionTitle = text(sc.scope_session_title) ?? meta.title;
  scopeSessionProject = text(sc.scope_session_project) ?? meta.project;
  scopeMode = sid ? "session" : "all";
  if (scopeChanged) clearMonitorForScopeSwitch();
  else if (!replay) monitorRunMutationSeq++;
  scopeSwitching = false;
  scopeLoadError = null;
  storeMonitorRuns(rawRuns, !autoScoped && Array.isArray(sc.groups) ? sc.groups as ThreadGroupSummary[] : undefined);
  if (Array.isArray(sc.attention_runs)) attentionRuns = sc.attention_runs as AttentionRunItem[];
  totalUnclosedRuns = Number(sc.total_unclosed_runs ?? rawRuns.length);
  activeRunsCount = panelRuns.filter((r) => r.status === "running").length;
  globalActiveRuns = Number(sc.global_active_runs ?? activeRunsCount);
  otherSessionsRuns = autoScoped ? Math.max(0, totalUnclosedRuns - panelRuns.length) : Number(sc.other_sessions_runs ?? 0);
  closed24hCount = Number(sc.closed_24h_count ?? closed24hCount);
  maxConcurrentRuns = Number(sc.max_concurrent_runs ?? 5);
  if (!configWritePending) applyConfigFlags(sc as ConfigFlags);
  if (typeof sc.retention_hours === "number") retentionHours = sc.retention_hours;

  const keepSelection = replay && !scopeChanged;
  const followedId = keepSelection ? nextFollowedHead(getMonitorGroups(), oldGroupId, editing) : null;
  const requested = keepSelection ? followedId ?? activeRunId : text(sc.selected_run_id);
  const target = panelRuns.find((r) => r.run_id === requested) ?? null;
  if (!keepSelection || !target) {
    monitorView = target ? "detail" : "overview";
    if ((!target || activeTab !== "subagents") && (!keepSelection || activeRunId || currentRun)) {
      resetMonitorSelection(target?.run_id ?? null, target);
    }
  }
  if (activeTab === "subagents" && target && monitorView === "detail" &&
      (!keepSelection || followedId || (!monitorSelectionPending && currentRun?.status !== target.status))) {
    void selectRun(target.run_id, false, replay);
  } else {
    if (keepSelection && target && currentRun?.run_id === target.run_id) {
      currentRun = { ...currentRun, ...target, prompt: currentRun.prompt ?? target.prompt };
    }
    if (!replay) {
      if (activeTab === "history") newArchiveBadge = false;
      render();
      if (activeTab === "history") void refreshHistory(undefined, true);
      else if (activeTab === "stats") void refreshStats(true);
      else if (activeTab === "models") void refreshWorkbenchConfig();
    } else if (before !== computeMonitorSnapshotSig()) renderBackground();
    syncPollingTimers();
  }
  if (autoScoped) queueMonitorRefresh();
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

app.ontoolresult = (result) => applyToolResult(result?.structuredContent || {});

function applyToolResult(sc: Record<string, unknown>): void {
  if (sc.view === "panel") {
    applyPanelPayload(sc);
    return;
  }
  const capacity = modelCapacityMessage(sc);
  if (capacity) {
    // 不把原线程的 run_id 当作新轮次，也不让无 run_id 的拒绝停留在“启动中”。
    if (viewMode === "inline" && !activeRunId) {
      resetMonitorSelection(null, null);
      inlineStartError = capacity;
      syncPollingTimers();
      render();
    } else showToast(capacity);
    return;
  }
  if (typeof sc.run_id !== "string" || !sc.run_id) return;
  const run = sc as unknown as RunSnapshot;
  const reconnecting = !resourcesActive;
  activateUiResources();
  if (viewMode === "inline" && activeRunId === run.run_id && currentRun?.run_id === run.run_id) {
    // 宿主可重放最初的全量结果。复用已合并的条目、控制游标和折叠态，完全相同的重放不碰 DOM。
    const stale = run.status === "running" && eventCursor(run) < latestSeq &&
      (run.control_seq ?? 0) <= (currentRun.control_seq ?? 0);
    const changed = !stale && mergeMonitorEvents(run);
    if (reconnecting || changed) renderBackground();
    if (reconnecting || changed || pollTimer === null) syncPollingTimers();
    return;
  }
  viewMode = "inline";
  suspendSettingsWork();
  stopUpdatePolling();
  narrowPickerOpen = false;
  stopPanelRefresh();
  resetMonitorSelection(run.run_id, withoutEvents(run));
  if (Array.isArray(run.events)) resetRunTimeline(run);
  syncPollingTimers();
  render();
}

function cleanupUiResources(): void {
  resourcesActive = false;
  pollEpoch++;
  sidecarReload?.abort();
  sidecarReload = null;
  resetPollBackoff();
  setHostStatus(null);
  document.getElementById("connection-banner")?.remove();
  suspendSettingsWork();
  stopUpdatePolling();
  updateLifecycleSeq++;
  updateStatusSeq++;
  updateCheckSeq++;
  updateStatusRequest = null;
  updateInitialized = updateChecking = updateStarting = false;
  panelScopeInitialized = false;
  panelShellMounted = false;
  slotHtmlCache.clear();
  traceSlotHtmlCache.clear();
  mountedTraceRunId = null;
  mountedTraceGroupId = null;
  mountedCliHintHtml = "";
  if (scrollSpyRafId !== null) {
    window.cancelAnimationFrame(scrollSpyRafId);
    scrollSpyRafId = null;
  }
  jumpScrollSeq++;
  if (jumpHighlightTimer !== null) {
    window.clearTimeout(jumpHighlightTimer);
    jumpHighlightTimer = null;
  }
  selectRunSeq++;
  historyDetailSeq++;
  historyMutationSeq++;
  pendingDestroyRunId = null;
  for (const queue of [monitorRefresh, historyRefresh, statsRefresh, configRefresh]) queue.cancelPending();
  stopPolling();
  stopPanelRefresh();
  for (const timer of [...searchTimers.values(), pointerTimer, deferredTimer, toastTimer]) {
    if (timer !== null) window.clearTimeout(timer);
  }
  searchTimers.clear();
  pointerTimer = deferredTimer = toastTimer = null;
  interactionListeners?.abort();
  interactionListeners = null;
  composingInputs.clear();
  pendingFooterForceRefresh = false;
  pendingFooterFocusSelector = null;
  pendingScopeAutoEnterMutationSeq = null;
  statsLoading = false;
  statsLoadingRange = null;
  deferredSlot = deferredRender = pointerPressed = pendingSteerToFollowupFocus = false;
  stopJump?.();
  cleanupRunActions();
  for (const cache of [openSessionIds, monitorExpandedCmdIds, monitorGroupOpenOverrides, traceExpandedOverrides,
    promptExpandedIds, provenanceExpandedIds, controlEventsCollapsedIds, expandedControlPreviewKeys,
    historyExpandedCmdIds, historyGroupOpenOverrides, diffPreviewByRunId, runsCacheByScope,
    turnEventsCache, turnDetailCache, activeJumpAnchorByGroup, detailInspectTurnIdByGroup]) cache.clear();
  cleanupPopoverResources();
  observeChatPreviews(null);
  disconnectSizeObserver?.();
  disconnectSizeObserver = null;
  document.getElementById("toast-bar")?.classList.add("is-hidden");
  setNarrowPickerOpen(false);
}

function showReconnectCard(message: string): void {
  const root = document.getElementById("root");
  if (!root) return;
  const epoch = pollEpoch;
  root.innerHTML = `<div class="load-error-card" role="alert"><div>${message}</div>
    <div class="load-error-actions"><button type="button" id="reconnect-app-btn" class="btn btn-primary btn-sm">重新连接</button></div></div>`;
  const button = root.querySelector<HTMLButtonElement>("#reconnect-app-btn");
  if (!button) return;
  button.addEventListener("click", async () => {
    if (epoch !== pollEpoch || resourcesActive || button.disabled) return;
    button.disabled = true;
    button.textContent = "正在连接...";
    try {
      // 工具取消没有关闭 MCP 通道，不重复 connect 或重发原工具输入。
      const runId = viewMode === "inline" ? activeRunId : null;
      const result = runId
        ? await callTool("get_run_events", { run_id: runId, since_seq: 0 })
        : await callTool("open_codex_panel", { tab: activeTab });
      if (epoch !== pollEpoch || resourcesActive) return;
      const data = result?.structuredContent;
      if (result?.isError || (runId ? data?.run_id !== runId : data?.view !== "panel")) throw new Error("未收到工作台状态");
      applyToolResult(data);
    } catch {
      if (epoch === pollEpoch && !resourcesActive) showReconnectCard("未能重新连接，请重试或在宿主中重新打开工作台。");
    }
  });
}

app.onclose = cleanupUiResources;
app.ontoolcancelled = () => {
  cleanupUiResources();
  showReconnectCard("工具调用已取消，工作台刷新已暂停。");
};
app.onteardown = () => {
  cleanupUiResources();
  return {};
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

function handlePageWakeup(): void {
  if (!pollingEnabled()) return;
  const now = Date.now();
  if (now - lastWakeupMs < 1750) return;
  lastWakeupMs = now;
  // 聚焦事件不能绕过失败退避；显式点击「立即重试」才提前请求。
  if (canPollActiveRun() && !eventBackoff.failures) void fetchIncrementalEvents();
  if (viewMode === "inline") return;
  if (activeTab === "subagents") {
    if (!listBackoff.failures) void refreshMonitorRuns();
  } else if (activeTab === "history") {
    if (!historyBackoff.failures) void refreshHistory();
  } else if (activeTab === "stats") {
    void refreshStats();
  } else if (activeTab === "models") {
    if (!settingsController.cliBackoff.failures) void refreshWorkbenchConfig(true);
  }
}

function pausePolling(): void {
  suspendSettingsWork();
  stopPolling();
  stopPanelRefresh();
  stopUpdatePolling();
}

function resumePolling(): void {
  if (!pollingEnabled()) return;
  // 即使唤醒请求被防抖，也必须先恢复隐藏前的定时器。
  syncPollingTimers();
  scheduleUpdatePolling();
  scheduleCliInstallPolling();
  handlePageWakeup();
}

function releasePointerPress(): void {
  if (pointerTimer !== null) window.clearTimeout(pointerTimer);
  pointerTimer = null;
  pointerPressed = false;
  flushAfterInteraction();
}

function bindGlobalInteractions(): void {
  if (interactionListeners) return;
  interactionListeners = new AbortController();
  const { signal } = interactionListeners;
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) pausePolling();
    else resumePolling();
  }, { signal });

  window.addEventListener("offline", () => {
    offline = true;
    // 已取消的 iframe 没有活跃轮询，网络变化不能让重新连接按钮失效。
    if (!resourcesActive) return;
    pollEpoch++;
    updateStatusSeq++;
    updateStatusRequest = null;
    sidecarReload?.abort();
    pausePolling();
    updateConnectionBanner();
  }, { signal });
  window.addEventListener("online", () => {
    if (offline) {
      offline = false;
      resetPollBackoff();
      updateConnectionBanner();
      resumePolling();
    } else handlePageWakeup();
  }, { signal });
  window.addEventListener("pagehide", pausePolling, { signal });
  window.addEventListener("pageshow", (event) => { if (event.persisted) resumePolling(); }, { signal });
  window.addEventListener("focus", handlePageWakeup, { signal });

  document.addEventListener("pointerdown", (event) => {
    const target = event.target as Element | null;
    if (!target?.closest?.("select")) {
      pointerPressed = true;
      if (pointerTimer !== null) window.clearTimeout(pointerTimer);
      pointerTimer = window.setTimeout(releasePointerPress, 1500);
    }
    if (narrowPickerOpen && !target?.closest?.(".narrow-agent-switcher-bar")) setNarrowPickerOpen(false);
    if (!target?.closest?.("#stop-run-btn, #force-stop-broker-btn")) {
      const armed = getStopState(activeRunId);
      cancelStopConfirmation(false);
      if (armed.stopConfirm || armed.forceStopConfirm) deferredRender = true;
    }
  }, { capture: true, signal });
  for (const type of ["pointerup", "pointercancel"]) document.addEventListener(type, releasePointerPress, { capture: true, signal });
  window.addEventListener("blur", () => {
    releasePointerPress();
    cancelStopConfirmation();
  }, { signal });
  window.addEventListener("resize", () => {
    updateToastBottomOffset();
    const shell = document.getElementById("timeline-box")?.closest<HTMLElement>(".trace-shell");
    if (shell) refreshControlPreviewToggles(shell);
    if (activeTab === "history" && viewMode === "panel") syncPollingTimers();
  }, { signal });
  document.addEventListener("focusout", () => { if (deferredSlot) flushAfterInteraction(); }, { signal });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.isComposing || event.defaultPrevented) return;
    cancelStopConfirmation();
    if (narrowPickerOpen) {
      event.preventDefault();
      setNarrowPickerOpen(false, true);
    }
  }, { signal });
  for (const type of ["compositionstart", "compositionupdate"]) {
    document.addEventListener(type, event => {
      if (event.target instanceof HTMLInputElement) composingInputs.add(event.target);
    }, { capture: true, signal });
  }
  document.addEventListener("compositionend", event => {
    const input = event.target;
    if (!(input instanceof HTMLInputElement)) return;
    // 同一事件轮次的最终 input 可能晚于 compositionend。按原 run 归档，不能写给新选中的会话。
    const id = input.dataset.steerInput || input.dataset.followupInput || input.dataset.followupImageInput;
    const run = id ? findActionRun(id) : null;
    queueMicrotask(() => {
      if (signal.aborted) return;
      composingInputs.delete(input);
      if (run && run.run_id === id) {
        const key = runThreadId(run);
        const draft = followupDrafts.get(key) ?? { prompt: "", images: [] };
        const field = input.dataset.followupImageInput ? "imageInput" : "prompt";
        followupDrafts.set(key, { ...draft, [field]: input.value });
      } else if (input.isConnected) scheduleSearch(input);
      flushAfterInteraction();
    });
  }, { capture: true, signal });
}

bindGlobalInteractions();

async function init(): Promise<void> {
  try {
    if (isSidecarSurface) {
      transportController.loadSidecarSid();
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
    if (transportController.isAuthLost()) return;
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
