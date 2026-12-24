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
import { buildThreadGroups, createClientRequestId, escapeHtml, formatDuration, formatSessionLabel, getRunShortTitle, groupHead, groupRunning, MAX_RUN_IMAGES, renderCodexToggleButton, runThreadId } from "./utils";
import { renderHistoryView, visibleHistorySessions, type HistoryFilter } from "./views/history";
import { catalogSyncProvider, isBuiltinPreset, isUpdateRunning, MCP_REFRESH_GUIDANCE, remoteUpdateLabel, renderModelsView, renderUpdateCard, updateBlockReason, updateComparisonWarning } from "./views/models";
import { renderMonitorTablist, renderMonitorView, renderNarrowAgentSwitcher, renderScopeSelectOptions } from "./views/monitor";
import { renderAttentionQueue, renderFleetRail } from "./views/fleet";
import { renderStatsView } from "./views/stats";
import { canFollowup, canRetry, renderTraceSlots, renderTraceView, type FollowupDraft, type TraceSlots, type TraceViewState, type TransitionFeedback } from "./views/trace";
import { UI_VERSION } from "./version";
import { PollBackoff } from "./polling";
import { createWorkbenchTransport, createRefreshQueue } from "./transport";
import { createPopoverController, cleanupPopoverResources } from "./popover";
import { createUpdaterController } from "./controllers/updater";
import { createRunActionsController } from "./controllers/run_actions";
import { createSettingsController } from "./controllers/settings";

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
const runsCacheByScope = new Map<string, { runs: RunSnapshot[]; groups?: ThreadGroupSummary[] }>();
const turnEndedWhileComposing = new Map<string, number>();
let pendingSteerToFollowupFocus = false;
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
let monitorView: "overview" | "detail" = "overview";
let activeDetailTab: "activity" | "prompt" | "diff" | "control" = "activity";
let scopeSwitching = false;
let currentRun: RunSnapshot | null = null;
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
let panelShellMounted = false;
const slotHtmlCache = new Map<string, string>();
const traceSlotHtmlCache = new Map<string, string>();
let mountedTraceRunId: string | null = null;
let mountedTraceGroupId: string | null = null;
let mountedCliHintHtml = "";
let chatPreviewObserver: ResizeObserver | null = null;
let observedChatBox: HTMLElement | null = null;
const MAX_CACHED_TURNS = 120;
const turnEventsCache = new Map<string, TimelineEvent[]>();
const turnDetailCache = new Map<string, RunSnapshot>();
const turnEventsLoading = new Set<string>();
const detailInspectTurnIdByGroup = new Map<string, string>();
const activeJumpAnchorByGroup = new Map<string, string>();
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
const cancellingRuns = new Set<string>();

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
      hostMessage = `Antigravity 宿主当前禁用了 agy-codex MCP（${status}），自动派发与左侧全局入口暂不可用；请在设置/插件 -> MCP 核查策略或账号，当前仍可在工作台查看历史与直连对话。`;
    } else {
      hostMessage = `Antigravity 宿主当前未连接 agy-codex MCP（${status}），自动派发与左侧全局入口暂不可用；当前仍可在工作台查看历史与直连对话。`;
    }
  }
  const messages = [hostMessage, versionMessage].filter(Boolean);
  const message = messages.join(" ");
  banner.hidden = !message;
  const showReloadBtn = Boolean(isSidecarSurface && sidecarProcessOutdated && !sidecarReloadMessage);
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
    const result = await callTool("restart_sidecar", {});
    if (!active()) return;
    if (result?.isError || result?.structuredContent?.ok !== true) {
      sidecarReloadMessage = "工作台未接受重启请求，请重新打开 Agy Codex 面板。";
      return;
    }
    await new Promise((resolve) => window.setTimeout(resolve, 1200));
    const deadline = Date.now() + 8000;
    while (active() && Date.now() < deadline) {
      const healthy = await transportController.probeSidecarHealth(Math.min(2000, deadline - Date.now()), reload.signal);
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

function touchBoundedMap<K, V>(map: Map<K, V>, key: K, value: V, limit = MAX_CACHED_TURNS): void {
  if (map.has(key)) map.delete(key);
  map.set(key, value);
  while (map.size > limit) {
    const oldest = map.keys().next().value;
    if (oldest === undefined) break;
    map.delete(oldest);
  }
}

function cacheTurnSnapshot(run: RunSnapshot | null | undefined, events?: TimelineEvent[] | null): void {
  if (!run?.run_id) return;
  touchBoundedMap(turnDetailCache, run.run_id, run);
  const rawEvents = Array.isArray(events) ? events : Array.isArray(run.events) ? run.events : null;
  if (rawEvents) {
    const filtered = rawEvents.filter((ev) => ev.kind !== "session" && ev.kind !== "turn_done");
    touchBoundedMap(turnEventsCache, run.run_id, filtered);
  }
}

async function ensureTurnEventsLoaded(runId: string): Promise<void> {
  if (!resourcesActive || !runId || turnEventsCache.has(runId) || turnEventsLoading.has(runId)) return;
  turnEventsLoading.add(runId);
  try {
    const res = await callTool("get_run_events", { run_id: runId, since_seq: 0 });
    const data = res?.structuredContent as RunSnapshot | undefined;
    if (!res?.isError && data?.run_id === runId) {
      const filtered = Array.isArray(data.events)
        ? data.events.filter((ev) => ev.kind !== "session" && ev.kind !== "turn_done")
        : [];
      if (data.status !== "running") {
        cacheTurnSnapshot(data, filtered);
      } else {
        touchBoundedMap(turnDetailCache, runId, data);
      }
      const idx = panelRuns.findIndex((r) => r.run_id === runId);
      if (idx >= 0) panelRuns[idx] = { ...panelRuns[idx], ...data };
    } else {
      touchBoundedMap(turnEventsCache, runId, []);
    }
  } catch {
    // Allow explicit retry on subsequent expand if network errored.
  } finally {
    turnEventsLoading.delete(runId);
    if (resourcesActive && (viewMode === "inline" || activeTab === "subagents" || activeTab === "history")) {
      render();
    }
  }
}

function ensureGroupOlderTurnsLoaded(group: ThreadGroupSummary | null | undefined, excludeRunId: string | null): void {
  if (!group || group.runs.length <= 1) return;
  const candidates = [...group.runs]
    .filter(
      (r) =>
        r.run_id !== excludeRunId &&
        !r.expired &&
        r.status !== "running" &&
        !turnEventsCache.has(r.run_id) &&
        !turnEventsLoading.has(r.run_id),
    )
    .sort((a, b) => (b.turn_index ?? 0) - (a.turn_index ?? 0))
    .slice(0, 8);
  for (const turn of candidates) {
    void ensureTurnEventsLoaded(turn.run_id);
  }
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
  const active = document.activeElement;
  if (active instanceof HTMLElement) {
    if (active.matches("[data-steer-input], [data-followup-input], [data-question-input], #followup-image-input, [data-steer-form], [data-followup-form], [data-question-form]")) {
      return true;
    }
    if (active.closest("[data-steer-form], [data-followup-form], [data-question-form]")) {
      return true;
    }
  }
  const activeRun = currentRun ?? (activeRunId ? panelRuns.find((run) => run.run_id === activeRunId) ?? null : null);
  const key = activeRun ? runThreadId(activeRun) : null;
  const draft = key ? followupDrafts.get(key) : null;
  return Boolean(draft && (draft.prompt.trim() || draft.images.length > 0));
}

function flushDeferredAutoFollow(): void {
  if (manualScopeOverride || !deferredAutoFollowSessionId || hasActiveComposerInputOrDraft()) return;
  const target = deferredAutoFollowSessionId;
  deferredAutoFollowSessionId = null;
  if (latestSessionId !== target || (scopeMode === "session" && scopeSessionId === target)) return;
  scopeSessionId = target;
  const meta = resolveSessionMeta(target);
  scopeSessionTitle = meta.title;
  scopeSessionProject = meta.project;
  scopeMode = "session";
  clearMonitorForScopeSwitch();
  void refreshMonitorRuns(true);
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
  if (Array.isArray(data.attention_runs)) attentionRuns = data.attention_runs;
  if (Array.isArray(data.runs)) {
    panelRuns = data.runs;
    monitorServerGroups = data.groups;
    runsCacheByScope.set(activeScopeCacheKey(), { runs: data.runs, groups: data.groups });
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
  if (!resourcesActive || offline) return;
  const epoch = pollEpoch;
  stopPanelRefresh();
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
    if (!resourcesActive || epoch !== pollEpoch || viewMode !== "panel") return;
    if (res?.isError || !Array.isArray(data?.runs)) {
      throw new Error(extractToolErrorMessage(res, "任务列表接口返回空数据"));
    }
    // 列表请求期间如果发生续接、归档或范围切换，不覆盖较新的本地状态。
    if (listReadSeq !== monitorRunMutationSeq || parentSid !== activeScopeParentSessionId()) return;
    listBackoff.reset();
    scopeSwitching = false;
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
    } else if (monitorView === "detail" && (followedId || !activeRunId || !panelRuns.some((r) => r.run_id === activeRunId))) {
      const nextId = followedId || groupHead(groups[0]).run_id;
      if (force || activeTab === "subagents") {
        await selectRun(nextId, force);
        return;
      }
      resetMonitorSelection(nextId, panelRuns.find((run) => run.run_id === nextId) ?? null);
      focusedChanged = true;
    } else if (monitorView === "detail" && force && activeRunId) {
      await selectRun(activeRunId, true);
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
          await selectRun(activeRunId, true);
          return;
        }
      }
    }

    const nextSig = computeMonitorSnapshotSig();
    const sigChanged = nextSig !== prevSig || activeRunId !== prevActiveId || focusedChanged;
    if ((force || sigChanged) && viewMode === "panel" && activeTab === "subagents") {
      render();
    }
  } catch (err) {
    if (!resourcesActive || epoch !== pollEpoch || viewMode !== "panel") return;
    if (canPollMonitorList()) listBackoff.fail();
    if (force) throw err;
  } finally {
    listInFlight = false;
    syncTickTimer();
    // 列表刷新不抢跑、不推迟已有的增量请求。
    if (pollTimer === null) scheduleNextEventPoll();
    scheduleNextMonitorListRefresh();
  }
}

async function selectRun(runId: string, force = false): Promise<void> {
  if (!resourcesActive || !runId) return;
  const listRun = panelRuns.find((r) => r.run_id === runId) ?? null;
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
    if (viewMode === "inline" || activeTab === "subagents") render();
    const res = await callTool("get_run_events", { run_id: runId, since_seq: 0 });
    if (force && (res?.isError || (res?.structuredContent as RunSnapshot | undefined)?.run_id !== runId)) {
      throw new Error(extractToolErrorMessage(res, "任务事件接口返回空数据"));
    }
    if (token !== selectRunSeq || activeRunId !== runId) return;
    const data = res?.structuredContent as RunSnapshot | undefined;
    if (!res?.isError && data?.run_id === runId) {
      eventBackoff.reset();
      const previous = keepVisibleTrace ? currentRun : listRun;
      const snapshot = preserveControlCursor(data, previous);
      noteTurnEnded(previous, snapshot);
      const mergedRun = { ...previous, ...snapshot };
      resetRunTimeline(mergedRun, keepVisibleTrace);
      if (mergedRun.status !== "running") {
        cacheTurnSnapshot(mergedRun, monitorTimeline);
      } else {
        touchBoundedMap(turnDetailCache, runId, mergedRun);
      }
      const idx = panelRuns.findIndex((r) => r.run_id === runId);
      if (idx >= 0) panelRuns[idx] = { ...panelRuns[idx], ...snapshot };
      const ownerGroup = getMonitorGroups().find((g) => g.runs.some((r) => r.run_id === runId));
      ensureGroupOlderTurnsLoaded(ownerGroup, runId);
    }
  } catch (err) {
    if (force) throw err;
    // 保留列表摘要；下一次轮询从 0 重新取日志。
  } finally {
    if (token === selectRunSeq && activeRunId === runId) {
      monitorSelectionPending = false;
      syncPollingTimers();
      if (viewMode === "inline" || activeTab === "subagents") {
        render();
        if (pendingSteerToFollowupFocus) {
          pendingSteerToFollowupFocus = false;
          setTimeout(() => {
            const field = document.getElementById("followup-prompt") as HTMLInputElement | null;
            field?.focus({ preventScroll: true });
            field?.setSelectionRange(field.value.length, field.value.length);
          }, 0);
        }
      }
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
  const prevHistoryGroup = historySelectedRunDetail ? runThreadId(historySelectedRunDetail) : null;
  if (historySelectedRunId !== runId) {
    pendingWriteRetryRunId = null;
    pendingDestroyRunId = null;
  }
  historySelectedRunId = runId;
  const flatRuns = visibleHistorySessions(historyPayload, historyFilter).flatMap((s) => s.runs);
  const summaryRun = flatRuns.find((r) => r.run_id === runId) || null;
  if (summaryRun && prevHistoryGroup && runThreadId(summaryRun) !== prevHistoryGroup) {
    historyActiveDetailTab = "activity";
  }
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
      historyBackoff.reset();
      historySelectedRunDetail = { ...summaryRun, ...detail };
      populateHistoryTimelineFromRun(historySelectedRunDetail);
      if (historySelectedRunDetail.status !== "running") {
        cacheTurnSnapshot(historySelectedRunDetail, historyTimeline);
      }
    } else {
      historySelectedRunDetail = summaryRun;
      populateHistoryTimelineFromRun(summaryRun);
    }
    const historyGroup = visibleHistorySessions(historyPayload, historyFilter)
      .flatMap((s) => s.groups)
      .find((g) => g.runs.some((r) => r.run_id === runId));
    ensureGroupOlderTurnsLoaded(historyGroup, runId);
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
function revealMonitorRunScope(run: RunSnapshot): void {
  if (activeScopeParentSessionId() && activeScopeParentSessionId() !== run.parent_session_id) {
    scopeMode = "all";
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

function cacheMountedTraceSlots(shell: HTMLElement): void {
  traceSlotHtmlCache.clear();
  mountedTraceRunId = shell.dataset.traceRun ?? null;
  mountedTraceGroupId = shell.dataset.traceGroup ?? null;
  shell.querySelectorAll<HTMLElement>("[data-trace-slot]").forEach((el) => {
    const key = el.dataset.traceSlot;
    if (key) traceSlotHtmlCache.set(key, el.innerHTML);
  });
}

function patchMonitorTraceSlots(shell: HTMLElement, slots: TraceSlots): HTMLElement[] {
  const patched: HTMLElement[] = [];
  for (const key of Object.keys(slots) as (keyof TraceSlots)[]) {
    const nextHtml = slots[key];
    if (traceSlotHtmlCache.get(key) === nextHtml) continue;
    const el = shell.querySelector<HTMLElement>(`[data-trace-slot="${key}"]`);
    if (!el) continue;
    el.innerHTML = nextHtml;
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

function refreshChatPreviewToggles(box: HTMLElement): void {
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
  const activityWasVisible = Boolean(existingBox && isTimelineVisible(existingBox));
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
    const box = document.getElementById("timeline-box");
    observeChatPreviews(box);
    if (!box || !isTimelineVisible(box)) return;
    if (!changed && activityWasVisible) {
      const shell = box.closest<HTMLElement>(".trace-shell");
      const savedAnchor = shell?.dataset.traceGroup ? activeJumpAnchorByGroup.get(shell.dataset.traceGroup) : null;
      if (savedAnchor) applyActiveJumpAnchorDom(shell, savedAnchor);
      return;
    }
    refreshChatPreviewToggles(box);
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
    restoreTimelineScroll(box, newMessage);
    syncPromptRailScrollSpy(box);
  };

  disconnectAllTablistObservers();

  root.className = viewMode === "panel" ? "app is-panel" : "app is-inline";

  if (viewMode === "inline") {
    const wasPanel = panelShellMounted;
    panelShellMounted = false;
    if (!currentRun) {
      root.innerHTML = `<div class="empty-hint" style="padding:12px">等待 Codex Worker 启动...</div>`;
      finishTimelinePatch(true);
      updateConnectionBanner();
      return;
    }
    const state = getMonitorTraceViewState();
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
      if (shell) cacheMountedTraceSlots(shell);
      restorePreviews();
      paintLiveTimers();
      bindInteractions();
      finishTimelinePatch(true);
    }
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

  const wideStripHtml = isMonitor && monitorView === "detail"
    ? `<div id="wide-subagent-strip" class="wide-only-nav wide-subagent-strip">
        <div id="wide-agent-tablist" class="agent-tablist" role="tablist" aria-label="活跃子 Agent 对话标签">${wideTablistHtml}</div>
        <div class="wide-subagent-right">
          <select id="wide-scope-select" data-scope-select class="scope-select" aria-label="按 Antigravity 大对话隔离子 Agent">${scopeSelectOptionsHtml}</select>
          ${wideScopePillHtml}${resumeAutoFollowBtnHtml}
        </div>
      </div>`
    : "";

  let bodyHtml = "";
  if (activeTab === "subagents") {
    const fleetHtml = monitorView === "overview" ? renderAttentionQueue(attentionRuns, scopeSessionId, activeRunId) : "";
    const activeGroup = groups.find((g) => g.runs.some((r) => r.run_id === activeRunId)) ?? groups[0];
    bodyHtml = renderMonitorView({
      groups,
      activeRunId,
      currentRun,
      traceState: getMonitorTraceViewState(activeGroup?.thread_group_id),
      retentionHours,
      scope: scopeInfo,
      onboarding: workbenchData?.doctor?.onboarding,
      monitorView,
      activeDetailTab,
      scopeSwitching,
      scopeOptionsHtml: scopeSelectOptionsHtml,
      resumeAutoFollowBtnHtml,
    });
    bodyHtml = fleetHtml + bodyHtml;
  } else if (activeTab === "history") {
    const historySessions = visibleHistorySessions(historyPayload, historyFilter);
    const historyGroup = historySessions
      .flatMap((s) => s.groups)
      .find((g) => g.runs.some((r) => r.run_id === historySelectedRunId)) ?? historySessions[0]?.groups[0];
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
      traceState: getHistoryTraceViewState(historyGroup?.thread_group_id),
      retentionHours,
      activeDetailTab: historyActiveDetailTab,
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

  const narrowSwitcherHtml = isMonitor && monitorView === "detail" ? renderNarrowAgentSwitcher(groups, activeRunId, narrowPickerOpen, scopeInfo, retentionHours) : "";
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
    slot.innerHTML = html;
    slotHtmlCache.set(name, html);
    patchedContainers.push(slot);
    return true;
  };
  patchSlot("topbar", topbarHtml);
  patchSlot("update", renderUpdateBanner());
  patchSlot("scope", `${narrowScopeBarHtml}${narrowSwitcherHtml}`);
  patchSlot("paused", pausedBannerHtml);
  patchSlot("wide-strip", wideStripHtml);

  // Fast sub-slot incremental patching inside Detail view: never disturb untouched headers, popovers, inputs, or tabs.
  let usedSubSlotPatch = false;
  const bodySlot = root.querySelector<HTMLElement>('[data-slot="body"]');
  if (bodySlot && activeTab === "subagents" && monitorView === "detail" && groups.length > 0) {
    const activeGroup = groups.find((g) => g.runs.some((r) => r.run_id === activeRunId)) ?? groups[0];
    const targetRun = currentRun && currentRun.run_id === activeRunId
      ? currentRun
      : activeGroup.runs.find((r) => r.run_id === activeRunId) ?? groupHead(activeGroup);
    const onboarding = workbenchData?.doctor?.onboarding;
    const cliHintHtml = onboarding && onboarding.status !== "ready" ? onboarding.title : "";
    const existingShell = bodySlot.querySelector<HTMLElement>(".trace-shell-compact");
    const targetGroupId = activeGroup.thread_group_id || (targetRun ? runThreadId(targetRun) : "");
    if (
      targetRun &&
      existingShell &&
      (existingShell.dataset.traceRun === targetRun.run_id ||
        (Boolean(targetGroupId) &&
          existingShell.dataset.traceGroup === targetGroupId &&
          mountedTraceGroupId === targetGroupId)) &&
      mountedCliHintHtml === cliHintHtml
    ) {
      usedSubSlotPatch = true;
      if (existingShell.dataset.traceRun !== targetRun.run_id) {
        existingShell.dataset.traceRun = targetRun.run_id;
        mountedTraceRunId = targetRun.run_id;
      }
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
    const bodyChanged = patchSlot("body", bodyHtml);
    if (bodyChanged) {
      timelinePatched = true;
      configPatched = activeTab === "models";
      sessionListPatched = activeTab === "history";
      traceSlotHtmlCache.clear();
      const shell = bodySlot?.querySelector<HTMLElement>(".trace-shell-compact");
      if (shell && activeTab === "subagents" && monitorView === "detail") {
        cacheMountedTraceSlots(shell);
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
    "[data-toggle-codex-master], #cfg-intercept-switch, #cfg-orch-switch, #save-workbench-btn-sticky, #discard-workbench-btn",
  ).forEach((btn) => { btn.disabled = configWritePending; });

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
      const id = card.getAttribute("data-open-detail-run");
      if (id) void selectRun(id);
    });
  });
  qAll<HTMLElement>("[data-monitor-view=overview]").forEach((button) => {
    button.addEventListener("click", () => {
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
    btn.addEventListener("click", () => {
      const anchorId = btn.getAttribute("data-jump-anchor");
      if (!anchorId) return;
      const shell = btn.closest<HTMLElement>(".trace-shell") ?? document.querySelector<HTMLElement>(".trace-shell");
      const box = shell?.querySelector<HTMLElement>("#timeline-box") ?? document.getElementById("timeline-box");
      const target = box ? document.getElementById(anchorId) : null;
      if (!box || !target || !box.contains(target)) return;
      const seq = ++jumpScrollSeq;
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
          rail.classList.add("is-dismissed");
        };
        if (typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(dismissRail);
        else window.setTimeout(dismissRail, 0);
      }

      let highlightApplied = false;
      const applyHighlight = () => {
        if (seq !== jumpScrollSeq || highlightApplied) return;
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
        if (seq !== jumpScrollSeq) return;
        if (viewMode === "panel" && activeTab === "history") {
          historySavedScrollTop = box.scrollTop;
        } else {
          monitorSavedScrollTop = box.scrollTop;
        }
        updateJumpButtonVisibility(box);
      };
      const settleJump = () => {
        applyHighlight();
        saveScrollState();
      };
      if (scrollResult instanceof Promise) {
        void scrollResult.then(settleJump, settleJump);
      } else {
        queueMicrotask(applyHighlight);
      }
      window.setTimeout(settleJump, prefersReducedMotion ? 0 : 280);
    });
  });

  paintManualRefreshButton();
  qId("panel-refresh-btn")?.addEventListener("click", () => void handleManualRefresh());
  bindUpdateActions(scope);

  qAll<HTMLInputElement | HTMLButtonElement>(
    "[data-toggle-codex-master], #cfg-intercept-switch, #cfg-orch-switch, #save-workbench-btn-sticky, #discard-workbench-btn",
  ).forEach((btn) => { btn.disabled = configWritePending; });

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
      clearMonitorForScopeSwitch();
      syncPollingTimers();
      render();
      void refreshMonitorRuns(true);
      showToast("已切回并恢复跟随当前主对话");
    });
  });

  qAll<HTMLSelectElement>("[data-scope-select]").forEach((select) => {
    select.addEventListener("change", () => {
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
      clearMonitorForScopeSwitch();
      syncPollingTimers();
      render();
      void refreshMonitorRuns(true).then(() => {
        const label = scopeMode === "session"
          ? `已切换至对话「${formatSessionLabel(scopeSessionTitle, scopeSessionProject, scopeSessionId)}」(${getMonitorGroups().length} 个线程)`
          : `已切换为显示全部并行对话 (${getMonitorGroups().length} 个线程)`;
        showToast(label);
      }).catch((err) => showToast(`切换会话过滤失败: ${errorText(err)}`));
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
        void refreshMonitorRuns(true).then(() => (id ? selectRun(id) : undefined));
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

  const stopBtn = qId<HTMLButtonElement>("stop-run-btn");
  const paintStopButton = (btn: HTMLButtonElement) => {
    const busy = cancellingRuns.has(btn.dataset.stopRun || "");
    btn.disabled = busy;
    btn.textContent = busy ? "正在停止..." : "停止";
  };
  if (stopBtn) paintStopButton(stopBtn);
  stopBtn?.addEventListener("click", async () => {
    const id = stopBtn.getAttribute("data-stop-run") || activeRunId;
    if (!id || cancellingRuns.has(id)) return;
    cancellingRuns.add(id);
    paintStopButton(stopBtn);
    try {
      const res = await callTool("cancel_run", { run_id: id });
      if (res?.isError) throw new Error(extractToolErrorMessage(res, "停止任务失败"));
      if (activeRunId === id) await fetchIncrementalEvents();
      showToast("已发送停止信号");
    } catch {
      showToast("未确认停止结果，请先刷新任务状态。");
    } finally {
      cancellingRuns.delete(id);
      const current = document.querySelector<HTMLButtonElement>("#stop-run-btn");
      if (current?.dataset.stopRun === id) paintStopButton(current);
    }
  });

  qId("send-review-msg-btn")?.addEventListener("click", async () => {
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
  const histSearch = qId<HTMLInputElement>("history-search-input");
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

  qAll<HTMLElement>("[data-hfilter]").forEach((btn) => {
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

  qAll<HTMLElement>("[data-hselect]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-hselect");
      if (!id) return;
      historyInspecting = true;
      void loadHistoryRunDetail(id);
    });
  });

  qId("history-back-list")?.addEventListener("click", () => {
    historyInspecting = false;
    pendingDestroyRunId = null;
    render();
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
      if (rg) {
        statsRange = rg;
        void refreshStats(true);
      }
    });
  });

  // Copy buttons
  qAll<HTMLElement>("[data-copy]").forEach((btn) => {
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
    const configRoot = scope.querySelector<HTMLElement>(".config-view-root");
    if (configRoot) {
      wireHelpTips(configRoot);
      const updateDraft = (event: Event) => {
        if ((event.target as Element | null)?.closest("#model-manager-panel")) return;
        syncDraftFromDom();
        updateDirtySaveBar();
        if (!workbenchData) return;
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
    managerPanel.querySelector<HTMLInputElement>("#manager-search-input")?.addEventListener("input", (ev) => {
      const inp = ev.target as HTMLInputElement;
      const pos = inp.selectionStart ?? inp.value.length;
      setModelManagerQuery(inp.value);
      render();
      const el = document.getElementById("manager-search-input") as HTMLInputElement | null;
      if (el) {
        el.focus({ preventScroll: true });
        if (el.selectionStart !== null) el.setSelectionRange(pos, pos);
      }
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
    configStatusMsg = configErrorMsg = previewError = null;
    previewRequestSeq++;
    previewLoading = false;
    previewPayload = null;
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
        row?.querySelectorAll<HTMLSelectElement>("[data-preset-field]").forEach((field) => { field.disabled = !input.checked; });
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

  qId<HTMLInputElement>("model-search-input")?.addEventListener("input", (ev) => {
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

function applyIncomingEvents(events: TimelineEvent[], autoExpandFailures = true): void {
  for (const ev of events) {
    if (ev.kind === "session" || ev.kind === "turn_done") continue;
    const itemId = "item_id" in ev && typeof ev.item_id === "string" && ev.item_id ? ev.item_id : null;
    if (itemId && monitorItemIndexById.has(itemId)) {
      const idx = monitorItemIndexById.get(itemId)!;
      monitorTimeline[idx] = ev;
      if (autoExpandFailures && ev.kind === "command" && typeof ev.exit_code === "number" && ev.exit_code !== 0) {
        monitorExpandedCmdIds.add(itemId);
      }
    } else {
      const idx = monitorTimeline.length;
      monitorTimeline.push(ev);
      if (itemId) {
        monitorItemIndexById.set(itemId, idx);
        if (autoExpandFailures && ev.kind === "command" && typeof ev.exit_code === "number" && ev.exit_code !== 0) {
          monitorExpandedCmdIds.add(itemId);
        }
      }
    }
  }
}
function resetMonitorSelection(runId: string | null, summary: RunSnapshot | null): number {
  const token = ++selectRunSeq;
  if (activeRunId !== runId) {
    eventBackoff.reset();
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

function resetRunTimeline(run: RunSnapshot, preserveExpansion = false): void {
  const keepExpansion = preserveExpansion && monitorTimelineLoadedRunId === run.run_id;
  currentRun = run;
  activeRunId = run.run_id;
  resetMonitorTimelineState(keepExpansion);
  monitorTimelineLoadedRunId = run.run_id;
  updateLocalTiming(run);
  if (Array.isArray(run.events)) {
    applyIncomingEvents(run.events, !keepExpansion);
    latestSeq = typeof run.latest_seq === "number" ? run.latest_seq : latestSeq;
  }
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
    historyTimelineRunId === historySelectedRunId;
}

function paintLiveTimers(): void {
  const nowSec = Date.now() / 1000;
  document.querySelectorAll<HTMLElement>(".overview-card-duration[data-live-started-at]").forEach((el) => {
    const started = Number(el.dataset.liveStartedAt);
    if (Number.isFinite(started) && started > 0) {
      el.textContent = formatDuration(Math.max(0, nowSec - started));
    }
  });
  document.querySelectorAll<HTMLElement>("#trace-rail-elapsed, #trace-phase-elapsed").forEach((el) => {
    const started = Number(el.dataset.startedAt);
    if (Number.isFinite(started) && started > 0) {
      el.textContent = formatDuration(Math.max(0, nowSec - started));
    }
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
  return JSON.stringify([run?.health, run?.health_reason, run?.in_flight_command, run?.recent_errors, run?.live_phase]);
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
  const groupSig = getMonitorGroups().map((g) => `${g.thread_group_id}:${g.head_run_id}:${g.turn_count}:${g.pinned}:${g.total_tokens}:${g.total_duration_sec}`).join(",");
  const sessSig = activeSessions.map((s) => `${s.session_id}:${s.group_count}:${s.running_count}:${s.project_name ?? ""}:${s.title}`).join(",");
  return `${runsSig}|att=${attentionRuns.map((item) => `${item.run_id}:${item.kind}:${item.updated_at ?? 0}`).join(",")}|g=${groupSig}|sess=${sessSig}|ls=${latestSessionId ?? ""}:${latestSessionSeq ?? ""}|a=${activeRunsCount}|ga=${globalActiveRuns}|tu=${totalUnclosedRuns}|os=${otherSessionsRuns}|sm=${scopeMode}|sid=${scopeSessionId ?? ""}|c=${closed24hCount}|m=${maxConcurrentRuns}|en=${codexEnabled ? 1 : 0}|eo=${excludeOrchestratorModels ? 1 : 0}|rh=${retentionHours}|act=${activeRunId ?? ""}`;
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
  const epoch = pollEpoch;
  const current = () => epoch === pollEpoch && pollToken === selectRunSeq && activeRunId === targetRunId && canPollActiveRun();
  pollInFlight = true;
  try {
    const res = await callTool("get_run_events", { run_id: targetRunId, since_seq: latestSeq });
    const incoming = res?.structuredContent as RunSnapshot | undefined;
    if (!current()) return;
    if (res?.isError || incoming?.run_id !== targetRunId) throw new Error("任务事件接口返回无效数据");
    eventBackoff.reset();
    const data = preserveControlCursor(incoming, currentRun);

    const idx = panelRuns.findIndex((r) => r.run_id === targetRunId);
    if (idx >= 0) {
      panelRuns[idx] = { ...panelRuns[idx], ...data };
    }
    const previousRun = currentRun;
    const prevStatus = currentRun?.status;
    const prevTokens = currentRun?.tokens_used ?? null;
    const prevError = currentRun?.error ?? null;
    const prevAlerts = runAlertSignature(currentRun);
    const prevMetrics = runMetricSignature(currentRun);
    const prevRecovery = runRecoverySignature(currentRun);
    const prevNativeResult = runNativeResultSignature(currentRun);
    const prevSeq = latestSeq;
    const incomingEvents = Array.isArray(data.events) ? data.events : [];
    const firstTimelineLoad = monitorTimelineLoadedRunId !== targetRunId;

    noteTurnEnded(previousRun, data);
    currentRun = { ...currentRun, ...data };
    monitorTimelineLoadedRunId = targetRunId;
    updateLocalTiming(data);
    if (incomingEvents.length > 0) applyIncomingEvents(incomingEvents);
    if (typeof data.latest_seq === "number") latestSeq = Math.max(latestSeq, data.latest_seq);

    const changed =
      firstTimelineLoad ||
      incomingEvents.length > 0 ||
      data.status !== prevStatus ||
      (data.tokens_used ?? null) !== prevTokens ||
      (data.error ?? null) !== prevError ||
      runAlertSignature(data) !== prevAlerts ||
      runMetricSignature(data) !== prevMetrics ||
      runRecoverySignature(currentRun) !== prevRecovery ||
      runNativeResultSignature(currentRun) !== prevNativeResult ||
      latestSeq !== prevSeq;

    if (data.status !== "running") {
      cacheTurnSnapshot(currentRun, monitorTimeline);
    }
    if (data.status !== "running" && viewMode === "panel" && prevStatus === "running") {
      void refreshMonitorRuns();
    }
    if (changed && (viewMode === "inline" || activeTab === "subagents")) {
      render();
      if (pendingSteerToFollowupFocus) { pendingSteerToFollowupFocus = false; setTimeout(() => { const field = document.getElementById("followup-prompt") as HTMLInputElement | null; field?.focus({ preventScroll: true }); field?.setSelectionRange(field.value.length, field.value.length); }, 0); }
    }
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
  const current = () => epoch === pollEpoch && historyDetailSeq === sequence && canPollHistoryRun();
  historyMetricPollInFlight = true;
  try {
    const res = await callTool("get_run_events", { run_id: previous.run_id, since_seq: previous.latest_seq ?? 0 });
    const data = res?.structuredContent as RunSnapshot | undefined;
    if (!current()) return;
    if (res?.isError || data?.run_id !== previous.run_id) throw new Error("历史事件接口返回无效数据");
    historyBackoff.reset();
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
    if (current()) historyBackoff.fail();
  } finally {
    historyMetricPollInFlight = false;
    syncPollingTimers();
  }
}

function clearMonitorForScopeSwitch(): void {
  narrowPickerOpen = false;
  monitorRunMutationSeq++;
  const cached = runsCacheByScope.get(activeScopeCacheKey());
  if (cached) { panelRuns = cached.runs; monitorServerGroups = cached.groups; }
  // Stale-while-revalidate: keep the visible list and detail while the new scope resolves.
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
  followupSending: { enumerable: true, get: () => followupSending, set: (value: any) => { followupSending = value; } },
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
  resetMonitorSelection: { enumerable: true, get: () => resetMonitorSelection },
  resetRunTimeline: { enumerable: true, get: () => resetRunTimeline },
  offline: { enumerable: true, get: () => offline },
  pollEpoch: { enumerable: true, get: () => pollEpoch },
  updateConnectionBanner: { enumerable: true, get: () => updateConnectionBanner },
  resourcesActive: { enumerable: true, get: () => resourcesActive, set: (value: any) => { resourcesActive = value; } },
  retentionHours: { enumerable: true, get: () => retentionHours, set: (value: any) => { retentionHours = value; } },
  retrySending: { enumerable: true, get: () => retrySending, set: (value: any) => { retrySending = value; } },
  revealMonitorRunScope: { enumerable: true, get: () => revealMonitorRunScope },
  scopeMode: { enumerable: true, get: () => scopeMode, set: (value: any) => { scopeMode = value; } },
  selectRun: { enumerable: true, get: () => selectRun },
  settingsSession: { enumerable: true, get: () => settingsSession, set: (value: any) => { settingsSession = value; } },
  showToast: { enumerable: true, get: () => showToast },
  steerSending: { enumerable: true, get: () => steerSending, set: (value: any) => { steerSending = value; } },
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
  bindRunLifecycle, submitSteer, submitFollowup, submitRetry, bindSteer, bindFollowup } = runActionsController;
const { cloneConfig, comparableWorkbenchConfig, isWorkbenchDirty, updateDirtySaveBar, currentConfigFlags,
  applyConfigFlags, beginConfigWrite, endConfigWrite, toggleConfigFlag, refreshWorkbenchConfig,
  loadWorkbenchConfig, canUseSettings, stopCliInstallPolling, suspendSettingsWork, scheduleCliInstallPolling,
  acceptCliInstall, pollCliInstall, installCli, runDoctorCheck, probeModel, toggleBatchProbe,
  handlePrivateOAuthAction, syncDraftFromDom, saveWorkbenchConfig, previewWorkbenchCommand,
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
  const prevLatestId = latestSessionId;
  const prevLatestSeq = latestSessionSeq;
  activeSessions = Array.isArray(sc.active_sessions) ? (sc.active_sessions as ActiveSessionSummary[]) : [];
  latestSessionId = typeof sc.latest_session_id === "string" && sc.latest_session_id.trim()
    ? sc.latest_session_id.trim() : null;
  latestSessionTitle = typeof sc.latest_session_title === "string" && sc.latest_session_title.trim()
    ? sc.latest_session_title.trim() : null;
  latestSessionProject = typeof sc.latest_session_project === "string" && sc.latest_session_project.trim()
    ? sc.latest_session_project.trim() : null;
  latestSessionSeq = typeof sc.latest_session_seq === "number" && Number.isFinite(sc.latest_session_seq)
    ? sc.latest_session_seq : null;
  const rawRuns = Array.isArray(sc.runs) ? (sc.runs as RunSnapshot[]) : [];
  const incomingScopeId = typeof sc.scope_session_id === "string" && sc.scope_session_id.trim()
    ? sc.scope_session_id.trim() : null;
  const incomingScopeTitle = typeof sc.scope_session_title === "string" && sc.scope_session_title.trim()
    ? sc.scope_session_title.trim() : null;
  const incomingScopeProject = typeof sc.scope_session_project === "string" && sc.scope_session_project.trim()
    ? sc.scope_session_project.trim() : null;
  if (Array.isArray(sc.attention_runs)) {
    attentionRuns = sc.attention_runs as AttentionRunItem[];
  }
  const activeComposingGuard = panelScopeInitialized && !manualScopeOverride && hasActiveComposerInputOrDraft();
  if (activeComposingGuard && latestSessionId && (scopeMode !== "session" || scopeSessionId !== latestSessionId)) {
    deferredAutoFollowSessionId = latestSessionId;
  }
  const preserveManualScope = panelScopeInitialized && (manualScopeOverride || activeComposingGuard);
  if (!panelScopeInitialized) {
    monitorView = typeof sc.selected_run_id === "string" && Boolean(sc.selected_run_id) ? "detail" : "overview";
    activeDetailTab = "activity";
  }
  panelScopeInitialized = true;
  const autoScoped = Boolean(!preserveManualScope && !incomingScopeId && latestSessionId);
  if (preserveManualScope) {
    if (scopeMode === "session" && scopeSessionId) {
      const meta = resolveSessionMeta(scopeSessionId);
      scopeSessionTitle = meta.title ?? scopeSessionTitle;
      scopeSessionProject = meta.project;
      panelRuns = rawRuns.filter((r) => String(r.parent_session_id || "") === scopeSessionId);
      monitorServerGroups = undefined;
    } else {
      scopeMode = "all";
      panelRuns = rawRuns;
      monitorServerGroups = Array.isArray(sc.groups) ? sc.groups as ThreadGroupSummary[] : undefined;
    }
  } else if (incomingScopeId) {
    scopeSessionId = incomingScopeId;
    const meta = resolveSessionMeta(incomingScopeId);
    scopeSessionTitle = incomingScopeTitle ?? meta.title ?? null;
    scopeSessionProject = incomingScopeProject ?? meta.project;
    scopeMode = sc.scope_mode !== "all" ? "session" : "all";
    manualScopeOverride = false;
    panelRuns = rawRuns;
    monitorServerGroups = Array.isArray(sc.groups) ? sc.groups as ThreadGroupSummary[] : undefined;
  } else if (autoScoped) {
    scopeSessionId = latestSessionId;
    const meta = resolveSessionMeta(latestSessionId);
    scopeSessionTitle = meta.title;
    scopeSessionProject = meta.project;
    scopeMode = "session";
    manualScopeOverride = false;
    panelRuns = rawRuns.filter((r) => String(r.parent_session_id || "") === latestSessionId);
    monitorServerGroups = undefined;
  } else {
    scopeSessionId = null;
    scopeSessionTitle = null;
    scopeSessionProject = null;
    scopeMode = "all";
    manualScopeOverride = false;
    panelRuns = rawRuns;
    monitorServerGroups = Array.isArray(sc.groups) ? sc.groups as ThreadGroupSummary[] : undefined;
  }
  const locallyFiltered = preserveManualScope && scopeMode === "session" && Boolean(scopeSessionId);
  totalUnclosedRuns = Number(sc.total_unclosed_runs ?? rawRuns.length);
  activeRunsCount = autoScoped || locallyFiltered
    ? panelRuns.filter((r) => r.status === "running").length
    : Number(sc.active_runs ?? panelRuns.filter((r) => r.status === "running").length);
  globalActiveRuns = Number(sc.global_active_runs ?? activeRunsCount);
  otherSessionsRuns = autoScoped || locallyFiltered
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
  const rawExplicitSelectedId = typeof sc.selected_run_id === "string" && sc.selected_run_id ? sc.selected_run_id : null;
  const explicitSelectedId = rawExplicitSelectedId && (
    !(autoScoped || locallyFiltered) || panelRuns.some((r) => r.run_id === rawExplicitSelectedId)
  ) ? rawExplicitSelectedId : null;
  const fallbackHeadId = getMonitorGroups()[0]?.head_run_id ?? null;
  if (explicitSelectedId) {
    monitorView = "detail";
  } else if ((autoScoped || locallyFiltered) && !preservedRunId && !fallbackHeadId) {
    monitorView = "overview";
  }
  const targetId = preservedRunId ?? explicitSelectedId ?? (monitorView === "detail" ? fallbackHeadId : null);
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
    if (autoScoped || locallyFiltered) {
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

app.ontoolresult = (result) => applyToolResult(result?.structuredContent || {});

function applyToolResult(sc: Record<string, unknown>): void {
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
    if (Array.isArray(run.events)) resetRunTimeline(run);
    syncPollingTimers();
    render();
  }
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
  for (const timer of [historySearchTimer, toastTimer]) {
    if (timer !== null) window.clearTimeout(timer);
  }
  historySearchTimer = toastTimer = null;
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

document.addEventListener("visibilitychange", () => {
  if (document.hidden) pausePolling();
  else resumePolling();
});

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
});
window.addEventListener("online", () => {
  if (offline) {
    offline = false;
    resetPollBackoff();
    updateConnectionBanner();
    resumePolling();
  } else handlePageWakeup();
});
window.addEventListener("pagehide", pausePolling);
window.addEventListener("pageshow", (event) => { if (event.persisted) resumePolling(); });
window.addEventListener("focus", handlePageWakeup);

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
