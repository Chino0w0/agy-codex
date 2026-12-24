import type { ActiveSessionSummary, CliOnboardingInfo, RunSnapshot, ThreadGroupSummary } from "../types";
import {
  groupHead,
  groupRunning,
  ICONS,
  renderTurnCountBadge,
  escapeHtml,
  renderRunDuration,
  formatNumber,
  formatSessionLabel,
  getRunDisplayTitle,
  getRunRole,
  getRunShortTitle,
  getRunStatusMeta,
  statusDotClass,
} from "../utils";
import { belongsToTraceGroup, isSchemaOnlyHandoffFallback, renderPersistenceBadge, renderTraceView, type TraceViewState } from "./trace";

export interface MonitorScopeInfo {
  sessionId: string | null;
  sessionTitle: string | null;
  sessionProject?: string | null;
  mode: "session" | "all";
  otherSessionsRuns: number;
  totalUnclosedRuns: number;
  sessions: ActiveSessionSummary[];
  latestSessionId: string | null;
}

export interface MonitorViewState {
  groups: ThreadGroupSummary[];
  activeRunId: string | null;
  currentRun: RunSnapshot | null;
  traceState: TraceViewState;
  retentionHours: number;
  scope?: MonitorScopeInfo;
  onboarding?: CliOnboardingInfo;
  monitorView?: "overview" | "detail";
  activeDetailTab?: "activity" | "prompt" | "diff" | "control";
  scopeSwitching?: boolean;
  scopeLoadError?: string | null;
  includeOverviewSessionBar?: boolean;
  scopeOptionsHtml?: string;
  resumeAutoFollowBtnHtml?: string;
}

function shortScopeTitle(title: string, maxLen = 34): string {
  const clean = title.trim();
  return clean.length > maxLen ? `${clean.slice(0, maxLen - 1)}…` : clean;
}

export function renderScopeSelectOptions(scope?: MonitorScopeInfo): string {
  const sessions = scope?.sessions ?? [];
  const selectedId = scope?.mode === "session" ? scope.sessionId : null;
  const totalRuns = scope?.totalUnclosedRuns ?? 0;
  if (sessions.length === 0 && !selectedId) {
    return `<option value="__current__" selected>当前对话 (暂无活跃任务)</option>`;
  }
  const hasSelected = Boolean(selectedId && sessions.some((s) => s.session_id === selectedId));
  const items: ActiveSessionSummary[] = hasSelected || !selectedId
    ? sessions
    : [{
      session_id: selectedId,
      title: scope?.sessionTitle || selectedId,
      project_name: scope?.sessionProject ?? null,
      running_count: 0,
      total_count: 0,
      group_count: 0,
    }, ...sessions];
  const sessionOptions = items
    .map((session) => {
      const counts = session.running_count > 0
        ? `${session.group_count} 线程, ${session.running_count} 运行中`
        : `${session.group_count} 线程`;
      const fullLabel = formatSessionLabel(session.title, session.project_name, session.session_id);
      const label = `${shortScopeTitle(fullLabel)} (${counts})`;
      return `<option value="${escapeHtml(session.session_id)}"${selectedId === session.session_id ? " selected" : ""}>${escapeHtml(label)}</option>`;
    })
    .join("");
  const allOption = `<option value="__all__"${!selectedId ? " selected" : ""}>全部并行对话 (${totalRuns})</option>`;
  return `${sessionOptions}${allOption}`;
}

export function renderMonitorTablist(
  groups: ThreadGroupSummary[],
  activeRunId: string | null,
  idPrefix: string,
): string {
  if (groups.length === 0) {
    return `<span class="tablist-empty">当前对话暂无活跃子 Agent</span>`;
  }
  return groups
    .map((group, index) => {
      const run = groupHead(group);
      const isSel = group.runs.some((turn) => turn.run_id === activeRunId);
      const isRunning = groupRunning(group);
      const shortTitle = getRunShortTitle(run);
      const role = getRunRole(run);
      const model = run.observed?.model || run.model || run.effective?.model || "默认模型";
      const closeBtnHtml = isRunning
        ? ""
        : `<button type="button" class="tab-close-btn" tabindex="-1" data-close-run="${escapeHtml(run.run_id)}" title="关闭标签（不改变归档状态）" aria-label="关闭标签 ${escapeHtml(shortTitle)}">${ICONS.closeX}</button>`;
      return `<div class="tab-unit${isSel ? " is-selected" : ""}${isRunning ? " is-running-tab" : ""}" role="presentation">
        <button type="button" role="tab" id="${escapeHtml(idPrefix)}-tab-${escapeHtml(group.thread_group_id)}" data-run-id="${escapeHtml(run.run_id)}" aria-selected="${isSel ? "true" : "false"}" tabindex="${isSel || (!activeRunId && index === 0) ? "0" : "-1"}" class="agent-tab-btn" title="${escapeHtml(`${shortTitle} | ${role} | ${model}`)}">
          <span class="${statusDotClass(isRunning ? "running" : (isSchemaOnlyHandoffFallback(run) ? "blocked" : run.status))}" aria-hidden="true"></span>
          <span class="tab-label-text">${escapeHtml(shortTitle)}</span>
          ${renderTurnCountBadge(group)}
        </button>
        ${closeBtnHtml}
      </div>`;
    })
    .join("");
}

function getRunAlert(run: RunSnapshot): { label: string; badgeClass: string } | null {
  if (isSchemaOnlyHandoffFallback(run)) return { label: "未附 JSON", badgeClass: "badge-warn" };
  if (run.status === "error" || run.health === "error") return getRunStatusMeta("error");
  if (run.transport_state === "lost") return { label: "连接已断开", badgeClass: "badge-err" };
  if (run.pending_question) return { label: "等待主 Agent 回答", badgeClass: "badge-warn" };
  if (run.transport_state === "reconciling") return { label: "正在重连核对", badgeClass: "badge-warn" };
  if (run.health === "stalled") return { label: "输出停滞", badgeClass: "badge-warn" };
  if (run.health === "loop_warning") return { label: "疑似循环", badgeClass: "badge-warn" };
  if (run.status === "partial" || run.status === "blocked") return getRunStatusMeta(run.status);
  return null;
}

export function renderNarrowAgentSwitcher(
  groups: ThreadGroupSummary[],
  activeRunId: string | null,
  open: boolean,
  scope?: MonitorScopeInfo,
  retentionHours = 24,
  scopeSwitching = false,
): string {
  const disabled = scopeSwitching ? ` disabled aria-disabled="true"` : "";
  const activeGroup = groups.find((group) => group.runs.some((run) => run.run_id === activeRunId)) ?? groups[0];
  if (!activeGroup) {
    return `<div class="narrow-agent-switcher-bar is-standby">
      <div class="switcher-standby-row">
        <span class="status-dot is-idle" aria-hidden="true"></span>
        <span class="switcher-standby-title">暂无活跃子 Agent</span>
        <span class="tab-count-pill switcher-count tabular-nums">0 个线程 | 0 运行中</span>
      </div>
    </div>`;
  }
  const activeRun = groupHead(activeGroup);
  const activeTitle = getRunDisplayTitle(activeRun);
  const runningCount = groups.filter(groupRunning).length;
  const counts = `${groups.length} 个线程 | ${runningCount} 运行中`;
  const otherAlerts = groups.filter((group) => group !== activeGroup).flatMap((group) => group.runs.map(getRunAlert));
  const hasError = otherAlerts.some((alert) => alert?.badgeClass === "badge-err");
  const alertDot = otherAlerts.some(Boolean)
    ? `<span class="switcher-alert-dot${hasError ? " is-error" : ""}" role="img" aria-label="其他任务需要关注" title="其他任务需要关注"></span>`
    : "";
  const scopeLabel = scope?.mode === "session" && scope?.sessionId
    ? `对话: ${shortScopeTitle(formatSessionLabel(scope.sessionTitle, scope.sessionProject, scope.sessionId), 24)}`
    : "全部对话子 Agent";
  const canToggleScope = Boolean(scope?.sessionId || scope?.latestSessionId || (scope?.sessions.length ?? 0) > 0);
  const scopeActionBtn = canToggleScope
    ? (scope?.mode === "session" && (scope.otherSessionsRuns ?? 0) > 0
      ? `<button type="button" data-toggle-scope class="link-btn">查看全部 (+${scope.otherSessionsRuns})</button>`
      : scope?.mode === "all"
        ? `<button type="button" data-toggle-scope class="link-btn">仅看本对话</button>`
        : "")
    : "";
  const showSessionTag = scope?.mode === "all";

  return `<div class="narrow-agent-switcher-bar">
    <button type="button" id="narrow-agent-picker-btn" aria-haspopup="listbox" aria-controls="narrow-agent-options" aria-expanded="${open}" title="${escapeHtml(activeTitle)}">
      <span class="${statusDotClass(groupRunning(activeGroup) ? "running" : (isSchemaOnlyHandoffFallback(activeRun) ? "blocked" : activeRun.status))}" aria-hidden="true"></span>
      <span class="switcher-current-title">${escapeHtml(activeTitle)}</span>
      ${renderTurnCountBadge(activeGroup)}
      <span class="tab-count-pill switcher-count">${counts}${alertDot}</span>
      <span aria-hidden="true">▾</span>
    </button>
    ${groups.length > 1 ? `
      <button type="button" id="narrow-agent-prev" class="icon-btn switcher-step" aria-label="上一会话" title="上一会话">&lt;</button>
      <button type="button" id="narrow-agent-next" class="icon-btn switcher-step" aria-label="下一会话" title="下一会话">&gt;</button>
    ` : ""}
    <div id="narrow-agent-popover" class="custom-scroll"${open ? "" : " hidden"}>
      <div class="switcher-popover-head">
        <span id="narrow-agent-options-label">${escapeHtml(scopeLabel)} (共 ${counts})</span>
        <div class="switcher-popover-actions">
          ${scopeActionBtn}
          ${runningCount < groups.length ? `<button type="button" id="narrow-archive-finished" class="btn btn-sm"${disabled}>清空已完成</button>` : ""}
        </div>
      </div>
      <div id="narrow-agent-options" role="listbox" aria-labelledby="narrow-agent-options-label">
        ${groups.map((group) => {
          const run = groupHead(group);
          const isRunning = groupRunning(group);
          const selected = group === activeGroup;
          const id = escapeHtml(run.run_id);
          const title = escapeHtml(getRunDisplayTitle(run, Infinity));
          const model = run.observed?.model || run.model || run.effective?.model || "默认模型";
          const effort = run.observed?.effort || run.effort || run.effective?.effort || "默认";
          const alert = group.runs.map(getRunAlert).sort((a, b) => Number(b?.badgeClass === "badge-err") - Number(a?.badgeClass === "badge-err")).find(Boolean);
          const sessionMeta = showSessionTag
            ? scope?.sessions.find((s) => s.session_id === (run.parent_session_id || "default"))
            : undefined;
          const sessionPrefix = showSessionTag
            ? `${shortScopeTitle(formatSessionLabel(run.parent_session_title || sessionMeta?.title, sessionMeta?.project_name, run.parent_session_id || "default"), 20)} | `
            : "";
          const meta = `${sessionPrefix}${model} | ${effort} | ${isRunning ? "已运行" : "用时"}`;
          return `<div class="switcher-option-row${selected ? " is-selected" : ""}" role="presentation">
            <button type="button" role="option" id="narrow-option-${id}" data-narrow-run="${id}" aria-selected="${selected}" tabindex="${selected ? 0 : -1}" class="switcher-option">
              <span class="${statusDotClass(isRunning ? "running" : (isSchemaOnlyHandoffFallback(run) ? "blocked" : run.status))}" aria-hidden="true"></span>
              <span class="switcher-option-copy">
                <span class="switcher-option-title">${title}</span>
                <span class="switcher-option-badges">
                  <span class="badge badge-info">${escapeHtml(getRunRole(run))}</span>
                  ${renderTurnCountBadge(group)}
                  ${renderPersistenceBadge(run, group, retentionHours)}
                  ${alert ? `<span class="badge ${alert.badgeClass}" title="${escapeHtml(run.health_reason || alert.label)}">${alert.label}</span>` : ""}
                </span>
                <span class="switcher-option-meta trace-muted">${escapeHtml(meta)} ${renderRunDuration(run, "switcher-duration")}</span>
              </span>
              ${selected ? `<span class="switcher-selected-mark" aria-hidden="true">✓</span>` : ""}
            </button>
            ${!isRunning ? `<button type="button" id="narrow-archive-${id}" class="icon-btn" data-close-run="${id}" aria-label="关闭标签 ${title}" title="关闭标签"${disabled}>${ICONS.closeX}</button>` : ""}
          </div>`;
        }).join("")}
      </div>
    </div>
  </div>`;
}


function overviewStatusPhrase(run: RunSnapshot): string {
  if (isSchemaOnlyHandoffFallback(run)) return "交接不完整，待核验";
  if (run.pending_question) return "等待回答";
  if (run.health === "error" || run.status === "error") return "出错";
  if (run.status === "blocked" || run.status === "partial") return "待裁决";
  if (run.status === "unknown") return "状态未知";
  if (run.in_flight_command) {
    const command = run.in_flight_command.trim();
    return `执行: ${command.slice(0, 26)}${command.length > 26 ? "…" : ""}`;
  }
  if (run.live_phase === "thinking") return "思考中";
  if ((run.completed_commands ?? 0) > 0) return `${run.completed_commands} 步`;
  if (run.status === "running") return "运行中";
  if (run.status === "done") return "已完成";
  if (run.status === "cancelled") return "已取消";
  return run.status;
}

function overviewAlert(run: RunSnapshot): string {
  if (isSchemaOnlyHandoffFallback(run)) return "交接不完整";
  if (run.pending_question) return "待回答";
  if (run.status === "blocked" || run.status === "partial") return "待裁决";
  if (run.status === "error" || run.health === "error") return "异常";
  if (run.transport_state === "lost") return "连接断开";
  if (run.health === "stalled") return "输出停滞";
  if (run.health === "loop_warning") return "疑似循环";
  return "";
}

function overviewMetric(run: RunSnapshot): string {
  const context = typeof run.context_usage_pct === "number" ? `上下文 ${Math.round(run.context_usage_pct)}%` : "";
  const rawTokens = run.total_tokens ?? run.tokens_used;
  const tokens = typeof rawTokens === "number" && Number.isFinite(rawTokens) && rawTokens > 0
    ? `${formatNumber(rawTokens)} Token` : "";
  return [context, tokens].filter(Boolean).join(" | ");
}

interface OverviewSessionBarOptions {
  scopeSwitching?: boolean;
  scopeOptionsHtml?: string;
  resumeAutoFollowBtnHtml?: string;
}

export function renderOverviewSessionBar(scope?: MonitorScopeInfo, options?: OverviewSessionBarOptions): string {
  const scopeAction = scope?.mode === "session" && (scope.otherSessionsRuns ?? 0) > 0
    ? `<button type="button" data-toggle-scope class="scope-pill-btn is-scoped" title="其他并行对话另有 ${scope.otherSessionsRuns} 个活跃任务，点击查看全部">+${scope.otherSessionsRuns} 其他</button>`
    : scope?.mode === "all" && scope?.sessionId
      ? `<button type="button" data-toggle-scope class="scope-pill-btn" title="切回仅看当前对话">仅本对话</button>`
      : "";
  const scopeOptionsHtml = options?.scopeOptionsHtml ?? renderScopeSelectOptions(scope);
  return `<div class="overview-session-bar${options?.scopeSwitching ? " is-switching" : ""}">
    <label class="scope-bar-label" for="overview-scope-select">会话</label>
    <select id="overview-scope-select" data-scope-select class="scope-select overview-scope-select" aria-label="切换 Antigravity 主对话">${scopeOptionsHtml}</select>
    ${scopeAction}${options?.resumeAutoFollowBtnHtml ?? ""}${options?.scopeSwitching ? `<span class="overview-sync-pill" aria-live="polite">同步中...</span>` : ""}
  </div>`;
}

interface MonitorOverviewOptions extends OverviewSessionBarOptions {
  scopeLoadError?: string | null;
  includeSessionBar?: boolean;
  cliHint?: string;
}

export function renderMonitorOverview(
  groups: ThreadGroupSummary[],
  activeRunId: string | null,
  scope?: MonitorScopeInfo,
  options?: MonitorOverviewOptions,
): string {
  const sessionBar = options?.includeSessionBar === true ? renderOverviewSessionBar(scope, options) : "";
  const switching = options?.scopeSwitching === true;
  const disabled = switching ? ` disabled aria-disabled="true"` : "";
  const listAttrs = `class="overview-card-list fleet-rail${switching ? " is-switching" : ""}"${switching ? ` aria-busy="true"` : ""}`;
  const scopeError = !switching && options?.scopeLoadError
    ? `<div class="banner-warn overview-scope-error" role="alert"><span>刷新会话列表失败：${escapeHtml(options.scopeLoadError)}</span><button type="button" id="retry-scope-btn" data-retry-scope class="btn btn-primary btn-sm">重试刷新</button></div>`
    : "";
  const overviewStart = `${options?.cliHint ?? ""}<div class="monitor-overview" data-monitor-overview>${sessionBar}`;
  if (groups.length === 0) {
    const isolatedOther = Boolean(scope?.sessionId && scope.mode === "session" && scope.otherSessionsRuns > 0);
    const otherCount = scope?.otherSessionsRuns ?? 0;
    return `${overviewStart}<div ${listAttrs}>${scopeError}
      <div class="overview-card overview-empty-card">
        <span class="status-dot is-idle" aria-hidden="true"></span>
        <div class="overview-empty-copy">
          <strong>${isolatedOther ? "当前对话暂无活跃子 Agent" : "暂无活跃子 Agent"}</strong>
          <span class="trace-muted">${isolatedOther ? `其他并行对话另有 ${otherCount} 个活跃任务已自动隔离。` : "主对话派发任务后将在此实时显示。"}</span>
        </div>
        ${isolatedOther ? `<button type="button" id="empty-show-all-scope" data-toggle-scope class="link-btn">查看全部 (${otherCount})</button>` : ""}
      </div>
    </div></div>`;
  }
  const projects = new Map((scope?.sessions ?? []).map((session) => [session.session_id, session.project_name]));
  const cards = groups.map((group) => {
    const run = groupHead(group);
    const selected = group.runs.some((item) => item.run_id === activeRunId);
    const running = groupRunning(group);
    const sessionId = run.parent_session_id || group.parent_session_id || "default";
    const project = scope?.mode === "all"
      ? shortScopeTitle(projects.get(sessionId)?.trim() || run.cwd?.split(/[\\/]/).filter(Boolean).pop() || sessionId, 20)
      : "";
    const title = getRunDisplayTitle(run);
    const model = run.observed?.model || run.model || run.effective?.model || "默认模型";
    const metric = overviewMetric(run);
    const alert = overviewAlert(run);
    const statusPhrase = overviewStatusPhrase(run);
    const metaParts = [project, model, statusPhrase && statusPhrase !== alert ? statusPhrase : "", metric].filter(Boolean).join(" | ");
    return `<article class="overview-card${selected ? " is-selected" : ""}" data-overview-card="${escapeHtml(run.run_id)}">
      <button type="button" class="overview-card-main" data-open-detail-run="${escapeHtml(run.run_id)}" aria-label="打开任务 ${escapeHtml([project, title].filter(Boolean).join(" / "))}"${disabled}>
        <span class="${statusDotClass(running ? "running" : (isSchemaOnlyHandoffFallback(run) ? "blocked" : run.status))}" aria-hidden="true"></span>
        <span class="overview-card-title">${escapeHtml(title)}</span>
        ${renderTurnCountBadge(group)}
        ${renderRunDuration(run, "overview-card-duration")}<span class="overview-card-arrow" aria-hidden="true">›</span>
        <span class="overview-card-meta"><span class="overview-card-meta-text" title="${escapeHtml(metaParts)}">${escapeHtml(metaParts)}</span>${alert ? `<span class="badge badge-warn">${escapeHtml(alert)}</span>` : ""}</span>
      </button>
      ${!running ? `<button type="button" class="icon-btn overview-card-close" data-close-run="${escapeHtml(run.run_id)}" aria-label="关闭标签 ${escapeHtml(title)}" title="关闭标签"${disabled}>${ICONS.closeX}</button>` : ""}
    </article>`;
  }).join("");
  return `${overviewStart}<div ${listAttrs} aria-label="子 Agent 任务总览">${scopeError}${cards}</div></div>`;
}

export function renderMonitorView(st: MonitorViewState): string {
  const onboarding = st.onboarding;
  const cliHint = onboarding && onboarding.status !== "ready" ? `<div class="cli-monitor-hint banner-warn">
    <span>${escapeHtml(onboarding.title)}</span>
    <button type="button" data-nav-tab="models" class="btn btn-sm">前往设置安装</button>
  </div>` : "";
  const overviewOptions: MonitorOverviewOptions = {
    scopeSwitching: st.scopeSwitching,
    scopeOptionsHtml: st.scopeOptionsHtml,
    resumeAutoFollowBtnHtml: st.resumeAutoFollowBtnHtml,
    scopeLoadError: st.scopeLoadError,
    includeSessionBar: st.includeOverviewSessionBar === true,
    cliHint,
  };
  if (st.monitorView !== "detail") {
    return renderMonitorOverview(st.groups, st.activeRunId, st.scope, overviewOptions);
  }
  if (st.groups.length === 0) {
    const isolatedOther = Boolean(st.scope?.sessionId && st.scope.mode === "session" && st.scope.otherSessionsRuns > 0);
    const otherCount = st.scope?.otherSessionsRuns ?? 0;
    const scopeHeading = st.scope?.mode === "session" && st.scope.sessionId
      ? formatSessionLabel(st.scope.sessionTitle, st.scope.sessionProject, st.scope.sessionId)
      : "等待主对话派发任务";
    return `${cliHint}<div role="tabpanel" class="monitor-tabpanel">
      <div class="trace-view is-standby">
        <div class="trace-ctx-bar">
          <div class="trace-ctx-row">
            <div class="trace-ctx-left">
              <span class="status-dot is-idle" aria-hidden="true"></span>
              <span class="badge badge-muted">待命</span>
              <span class="trace-model-name">${escapeHtml(scopeHeading)}</span>
              <span class="badge badge-muted">未归档 ${st.retentionHours}h 后销毁</span>
            </div>
          </div>
        </div>
        <div class="metric-strip is-standby" aria-label="子 Agent 实时指标">
          <div class="metric-cell">
            <span>上下文占用</span>
            <strong class="tabular-nums">--</strong>
            <small>未知</small>
            <div class="context-track" aria-hidden="true"><div class="context-fill" style="width:0%"></div></div>
          </div>
          <div class="metric-cell">
            <span>已消耗 Token</span>
            <strong class="tabular-nums">0</strong>
            <small>缓存命中 --</small>
          </div>
          <div class="metric-cell">
            <span>工作时长</span>
            <strong class="tabular-nums">0s</strong>
            <small>等待派发</small>
          </div>
        </div>
        <div class="trace-scroll custom-scroll empty-conversation-canvas">
          <div class="empty-conversation-hint">
            <p class="empty-conversation-title">${isolatedOther ? "当前对话暂无子 Agent 执行记录" : "暂无子 Agent 执行记录"}</p>
            <p class="empty-conversation-sub">${
              isolatedOther
                ? `其他并行对话另有 ${otherCount} 个活跃任务已自动隔离。`
                : "在 Antigravity 主对话派发任务后，子 Agent 的思考、命令与输出将在此实时呈现。"
            }</p>
            ${isolatedOther ? `<button type="button" id="empty-show-all-scope" data-toggle-scope class="link-btn">查看全部并行对话 (${otherCount})</button>` : ""}
          </div>
        </div>
      </div>
    </div>`;
  }

  const group = st.groups.find((group) => group.runs.some((run) => run.run_id === st.activeRunId));
  const row = group?.runs.find((run) => run.run_id === st.activeRunId);
  const targetRun = st.currentRun?.run_id === st.activeRunId ? st.currentRun : row;
  const session = st.scope?.mode === "session" ? st.scope.sessionId : null;
  if (!group || !targetRun || !belongsToTraceGroup(targetRun, group)
    || (session && (targetRun.parent_session_id || row?.parent_session_id || group.parent_session_id || "default") !== session)) {
    return renderMonitorOverview(st.groups, null, st.scope, overviewOptions);
  }

  return `${cliHint}<div role="tabpanel" id="panel-${escapeHtml(targetRun.run_id)}" class="monitor-tabpanel">
    ${renderTraceView(targetRun, st.traceState, { readOnly: false, group, compact: true, activeDetailTab: st.activeDetailTab ?? "activity" })}
  </div>`;
}
