import type { CliOnboardingInfo, RunSnapshot, ThreadGroupSummary } from "../types";
import {
  groupHead,
  groupRunning,
  ICONS,
  renderTurnCountBadge,
  escapeHtml,
  formatDuration,
  getRunDisplayTitle,
  getRunRole,
  getRunShortTitle,
  getRunStatusMeta,
  statusDotClass,
} from "../utils";
import { renderTraceView, type TraceViewState } from "./trace";

export interface MonitorScopeInfo {
  sessionId: string | null;
  mode: "session" | "all";
  otherSessionsRuns: number;
  totalUnclosedRuns: number;
}

export interface MonitorViewState {
  groups: ThreadGroupSummary[];
  activeRunId: string | null;
  currentRun: RunSnapshot | null;
  traceState: TraceViewState;
  retentionHours: number;
  scope?: MonitorScopeInfo;
  onboarding?: CliOnboardingInfo;
}

export function renderMonitorTablist(
  groups: ThreadGroupSummary[],
  activeRunId: string | null,
  idPrefix: string,
): string {
  if (groups.length === 0) {
    return `<span class="tablist-empty">当前无活跃会话</span>`;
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
          <span class="${statusDotClass(isRunning ? "running" : run.status)}" aria-hidden="true"></span>
          <span class="tab-label-text">${escapeHtml(shortTitle)}</span>
          ${renderTurnCountBadge(group)}
        </button>
        ${closeBtnHtml}
      </div>`;
    })
    .join("");
}

function getRunAlert(run: RunSnapshot): { label: string; badgeClass: string } | null {
  if (run.status === "error" || run.health === "error") return getRunStatusMeta("error");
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
): string {
  const activeGroup = groups.find((group) => group.runs.some((run) => run.run_id === activeRunId)) ?? groups[0];
  if (!activeGroup) return "";
  const activeRun = groupHead(activeGroup);
  const activeTitle = getRunDisplayTitle(activeRun);
  const runningCount = groups.filter(groupRunning).length;
  const counts = `${groups.length} 个会话 | ${runningCount} 运行中`;
  const otherAlerts = groups.filter((group) => group !== activeGroup).flatMap((group) => group.runs.map(getRunAlert));
  const hasError = otherAlerts.some((alert) => alert?.badgeClass === "badge-err");
  const alertDot = otherAlerts.some(Boolean)
    ? `<span class="switcher-alert-dot${hasError ? " is-error" : ""}" role="img" aria-label="其他任务有异常" title="其他任务有异常"></span>`
    : "";
  const scopeLabel = scope?.sessionId
    ? (scope.mode === "session" ? "当前对话子 Agent" : "全部对话子 Agent")
    : "活跃子 Agent";
  const scopeActionBtn = scope?.sessionId
    ? (scope.mode === "session" && scope.otherSessionsRuns > 0
      ? `<button type="button" data-toggle-scope class="link-btn">查看全部 (+${scope.otherSessionsRuns})</button>`
      : scope.mode === "all"
        ? `<button type="button" data-toggle-scope class="link-btn">仅看本对话</button>`
        : "")
    : "";

  return `<div class="narrow-agent-switcher-bar">
    <button type="button" id="narrow-agent-picker-btn" aria-haspopup="listbox" aria-controls="narrow-agent-options" aria-expanded="${open}" title="${escapeHtml(activeTitle)}">
      <span class="${statusDotClass(groupRunning(activeGroup) ? "running" : activeRun.status)}" aria-hidden="true"></span>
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
        <span id="narrow-agent-options-label">${scopeLabel} (共 ${counts})</span>
        <div class="switcher-popover-actions">
          ${scopeActionBtn}
          ${runningCount < groups.length ? `<button type="button" id="narrow-archive-finished" class="btn btn-sm">清空已完成</button>` : ""}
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
          const meta = `${model} | ${effort} | ${isRunning ? "已运行" : "用时"} ${formatDuration(run.duration_sec ?? run.elapsed_sec ?? 0)}`;
          return `<div class="switcher-option-row${selected ? " is-selected" : ""}" role="presentation">
            <button type="button" role="option" id="narrow-option-${id}" data-narrow-run="${id}" aria-selected="${selected}" tabindex="${selected ? 0 : -1}" class="switcher-option">
              <span class="${statusDotClass(isRunning ? "running" : run.status)}" aria-hidden="true"></span>
              <span class="switcher-option-copy">
                <span class="switcher-option-title">${title}</span>
                <span class="switcher-option-badges">
                  <span class="badge badge-info">${escapeHtml(getRunRole(run))}</span>
                  ${renderTurnCountBadge(group)}
                  ${alert ? `<span class="badge ${alert.badgeClass}" title="${escapeHtml(run.health_reason || alert.label)}">${alert.label}</span>` : ""}
                </span>
                <span class="switcher-option-meta trace-muted">${escapeHtml(meta)}</span>
              </span>
              ${selected ? `<span class="switcher-selected-mark" aria-hidden="true">✓</span>` : ""}
            </button>
            ${!isRunning ? `<button type="button" id="narrow-archive-${id}" class="icon-btn" data-close-run="${id}" aria-label="关闭标签 ${title}" title="关闭标签">${ICONS.closeX}</button>` : ""}
          </div>`;
        }).join("")}
      </div>
    </div>
  </div>`;
}

export function renderMonitorView(st: MonitorViewState): string {
  const onboarding = st.onboarding;
  const cliHint = onboarding && onboarding.status !== "ready" ? `<div class="cli-monitor-hint banner-warn">
    <span>${escapeHtml(onboarding.title)}</span>
    <button type="button" data-nav-tab="models" class="btn btn-sm">前往设置安装</button>
  </div>` : "";
  if (st.groups.length === 0) {
    const isolatedOther = Boolean(st.scope?.sessionId && st.scope.mode === "session" && st.scope.otherSessionsRuns > 0);
    const otherCount = st.scope?.otherSessionsRuns ?? 0;
    return `${cliHint}<div class="empty-state-center">
      <div class="empty-state-card s-card"><div class="empty-state-icon" aria-hidden="true">
        <svg width="20" height="20" viewBox="0 0 16 16" fill="none">
          <path d="M3 8l3.2 3.2L13 4.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
        </svg>
      </div>
      <div class="empty-state-title">${isolatedOther ? "当前对话暂无活跃 Codex 会话" : "当前无活跃 Codex 会话"}</div>
      <p class="empty-state-desc">${
        isolatedOther
          ? `其他并行 Antigravity 对话中另有 ${otherCount} 个活跃任务已自动隔离；你也可以随时点击下方切换查看全部对话。`
          : "在主对话派发子任务后，运行进度和日志会实时显示在这里。"
      } 未手动归档的会话在运行结束后 ${st.retentionHours} 小时自动销毁。</p>
      <div class="empty-state-actions">
        ${isolatedOther ? `<button type="button" id="empty-show-all-scope" data-toggle-scope class="btn">查看全部对话 (${otherCount})</button>` : ""}
        <button type="button" id="empty-to-history" class="btn">查看历史记录</button>
        <button type="button" data-nav-tab="models" class="btn">模型与设置</button>
      </div>
    </div></div>`;
  }

  const group = st.groups.find((group) => group.runs.some((run) => run.run_id === st.activeRunId)) ?? st.groups[0];
  const targetRun = st.currentRun && st.currentRun.run_id === st.activeRunId
    ? st.currentRun
    : group.runs.find((run) => run.run_id === st.activeRunId) ?? groupHead(group);

  if (!targetRun) {
    return `${cliHint}<div class="empty-hint">正在加载子 Agent 运行日志...</div>`;
  }

  return `${cliHint}<div role="tabpanel" id="panel-${escapeHtml(targetRun.run_id)}" class="monitor-tabpanel">
    ${renderTraceView(targetRun, st.traceState, { readOnly: false, group })}
  </div>`;
}
