import type { HistoryPayload, RunSnapshot, ThreadGroupSummary } from "../types";
import {
  buildThreadGroups,
  escapeHtml,
  groupHead,
  renderTurnCountBadge,
  formatDuration,
  formatSessionLabel,
  formatTimestamp,
  formatTokensBadge,
  getRunDisplayTitle,
  getRunRole,
  getRunStatusMeta,
  getRunWorkDigest,
  statusDotClass,
} from "../utils";
import { isSchemaOnlyHandoffFallback, renderLifecycleActions, renderPersistenceBadge, renderTraceView, type TraceViewState } from "./trace";

export type HistoryFilter = "all" | "pinned" | "temporary" | "issue";

function matchesHistoryFilter(run: RunSnapshot, filter: HistoryFilter): boolean {
  if (run.expired) return false;
  if (filter === "pinned") return Boolean(run.pinned);
  if (filter === "temporary") return !run.pinned;
  if (filter === "issue") {
    return (
      run.status === "error" ||
      run.status === "blocked" ||
      run.status === "cancelled" ||
      run.status === "partial"
    );
  }
  return true;
}

export function visibleHistorySessions(payload: HistoryPayload | null, filter: HistoryFilter) {
  return (payload?.sessions ?? []).map((session) => {
    const runs = session.runs.filter((run) => matchesHistoryFilter(run, filter));
    return { ...session, runs, groups: buildThreadGroups(runs, session.groups ?? payload?.groups) };
  }).filter((session) => session.groups.length > 0);
}

function summarizeGroupMetrics(group: ThreadGroupSummary): string[] {
  const usage = { input_tokens: 0, cached_input_tokens: 0, output_tokens: 0, reasoning_output_tokens: 0 };
  let elapsed = 0;
  let tokens = 0;
  let completeUsage = true;
  for (const run of group.runs) {
    elapsed += run.duration_sec ?? run.elapsed_sec ?? 0;
    tokens += run.tokens_used ?? ((run.usage?.input_tokens ?? 0) + (run.usage?.output_tokens ?? 0));
    if (run.usage) {
      usage.input_tokens += run.usage.input_tokens || 0;
      usage.cached_input_tokens += run.usage.cached_input_tokens || 0;
      usage.output_tokens += run.usage.output_tokens || 0;
    } else {
      completeUsage = false;
    }
  }
  const prefix = group.runs.length < group.turn_count ? "可见轮 " : group.turn_count > 1 ? "合计 " : "";
  const tokenBadge = formatTokensBadge(completeUsage ? usage : null, tokens);
  return [`${prefix}${formatDuration(elapsed)}`, ...(tokenBadge ? [tokenBadge] : [])];
}

export interface HistoryViewState {
  query: string;
  filter: HistoryFilter;
  payload: HistoryPayload | null;
  loading: boolean;
  loadError?: string | null;
  selectedRunId: string | null;
  missingRunId?: string | null;
  filterRelaxedNotice?: string | null;
  selectedRunDetail: RunSnapshot | null;
  inspecting: boolean;
  openSessionIds: Set<string>;
  traceState: TraceViewState;
  retentionHours: number;
  activeDetailTab?: "activity" | "prompt" | "diff" | "control";
}

export function renderHistoryView(st: HistoryViewState): string {
  const sessions = visibleHistorySessions(st.payload, st.filter);
  const retentionHours = st.payload?.retention_hours ?? st.retentionHours;
  const groups = sessions.flatMap((session) => session.groups);
  const selectedGroup = groups.find((group) => group.runs.some((run) => run.run_id === st.selectedRunId))
    ?? (st.missingRunId ? undefined : groups[0]);
  const selectedSummary = selectedGroup
    ? selectedGroup.runs.find((run) => run.run_id === st.selectedRunId) ?? groupHead(selectedGroup) : null;
  const selectedRun = st.selectedRunDetail?.run_id === selectedSummary?.run_id
    ? st.selectedRunDetail : selectedSummary;

  const allOpen = sessions.length > 0 && sessions.every((s) => st.openSessionIds.has(s.session_id));

  const filterPills: Array<{ key: HistoryFilter; label: string }> = [
    { key: "all", label: "全部" },
    { key: "pinned", label: "已归档" },
    { key: "temporary", label: `${retentionHours}h 临时` },
    { key: "issue", label: "需裁决" },
  ];

  const toolbarHtml = `<div class="history-toolbar">
    <div class="history-search-row">
      <input id="history-search-input" type="search" value="${escapeHtml(st.query)}" placeholder="搜索 Antigravity 大会话、子 Agent 角色或工作摘要..." />
      <button type="button" id="acc-toggle-all" class="btn btn-sm" aria-expanded="${allOpen ? "true" : "false"}">${allOpen ? "全部收起" : "全部展开"}</button>
    </div>
    <div class="history-filter-row">
      <div class="seg-group" role="group" aria-label="历史筛选">${filterPills
        .map(
          (fp) =>
            `<button type="button" class="seg-btn${st.filter === fp.key ? " is-active" : ""}" aria-pressed="${st.filter === fp.key}" data-hfilter="${fp.key}">${escapeHtml(fp.label)}</button>`,
        )
        .join("")}</div>
      <div class="history-filter-right">
        ${
          st.payload
            ? (() => {
                const total = st.payload.matched_runs ?? st.payload.total_runs;
                const returned = st.payload.returned_runs ?? total;
                const countLabel = returned < total ? `显示 ${returned} / 共 ${total} 条` : `共 ${total} 条`;
                return `<span class="history-total-hint">${countLabel} | 到期自动销毁，统计保留</span>`;
              })()
            : ""
        }
      </div>
    </div>
  </div>`;

  const focusNotice = st.filterRelaxedNotice
    ? `<div class="banner-info history-focus-notice" role="status">${escapeHtml(st.filterRelaxedNotice)}</div>`
    : "";
  const missingNotice = st.missingRunId
    ? `<div class="banner-warn history-missing-notice" role="alert"><span>未在历史记录中找到目标任务（<code>${escapeHtml(st.missingRunId)}</code>），可能已被清理或不属于当前可追溯窗口。</span><button type="button" id="history-reset-focus-btn" class="btn btn-sm">查看全部历史</button></div>`
    : "";

  let accordionHtml = "";
  if (st.loadError && !st.payload) {
    accordionHtml = `<div class="load-error-card">
      <div>加载历史对话失败: ${escapeHtml(st.loadError)}</div>
      <div class="load-error-actions">
        <button type="button" id="retry-history-btn" class="btn btn-primary btn-sm">重试加载</button>
      </div>
    </div>`;
  } else if (st.loading && !st.payload) {
    accordionHtml = `<div class="empty-hint">正在加载 Antigravity 会话历史...</div>`;
  } else if (sessions.length === 0) {
    accordionHtml = `<div class="empty-card">当前搜索或筛选条件下没有匹配的 Antigravity 子 Agent 记录。</div>`;
  } else {
    accordionHtml = sessions
      .map((sess) => {
        const isOpen = st.openSessionIds.has(sess.session_id);
        const runs = sess.runs || [];
        const actCount =
          typeof sess.active_count === "number"
            ? sess.active_count
            : runs.filter((r) => !r.closed).length;
        const issueCount = runs.filter(
          (r) =>
            r.status === "error" ||
            r.status === "blocked" ||
            r.status === "partial" ||
            r.status === "cancelled",
        ).length;
        const updatedLabel = formatTimestamp(sess.updated_at);
        const projectName = (sess.project_name || "").trim() || null;
        const baseTitle = sess.title && sess.title !== "default" ? sess.title : "未关联大会话 (default)";
        const sessionTitle = formatSessionLabel(baseTitle, projectName, sess.session_id);
        const extraWorkspace = sess.workspace && sess.workspace !== projectName ? sess.workspace : "";
        const metaParts = [extraWorkspace, updatedLabel !== "-" ? updatedLabel : ""].filter(
          Boolean,
        );
        const subParts = [
          actCount > 0 ? `${actCount} 活跃` : "",
          `${sess.groups.filter((group) => group.pinned).length} 已归档`,
          issueCount > 0 ? `${issueCount} 异常` : "",
        ].filter(Boolean);

        const itemsHtml = sess.groups
          .map((group) => {
            const r = groupHead(group);
            const isSel = selectedGroup === group;
            const role = getRunRole(r);
            const schemaFallback = isSchemaOnlyHandoffFallback(r);
            const statusMeta = schemaFallback ? { label: "未附 JSON", badgeClass: "badge-warn" } : getRunStatusMeta(r.status);
            const showStatusBadge =
              r.status === "running" ||
              r.status === "partial" ||
              r.status === "error" ||
              r.status === "blocked" ||
              r.status === "cancelled";
            const title = getRunDisplayTitle(r);
            const digest = getRunWorkDigest(r);
            const model = r.observed?.model || r.model || r.effective?.model || "默认模型";
            const effort = r.observed?.effort || r.effort || r.effective?.effort || "默认";
            const metaLine = [model, effort, ...summarizeGroupMetrics(group)]
              .filter(Boolean)
              .join(" | ");

            return `<div class="history-run-row${isSel ? " is-selected" : ""}"><button type="button" data-hselect="${escapeHtml(r.run_id)}" class="history-run-item${isSel ? " is-selected" : ""}">
              <div class="history-run-head">
                <div class="history-run-head-left">
                  <span class="${statusDotClass(schemaFallback ? "blocked" : r.status)}" aria-hidden="true"></span>
                  <span class="history-run-title" title="${escapeHtml(title)}">${escapeHtml(title)}</span>
                </div>
              </div>
              <div class="history-run-badges">
                ${renderPersistenceBadge(r, group, retentionHours)}
                <span class="badge badge-info badge-nowrap" title="${escapeHtml(role)}">${escapeHtml(role)}</span>
                ${showStatusBadge ? `<span class="badge ${statusMeta.badgeClass} badge-nowrap">${escapeHtml(statusMeta.label)}</span>` : ""}
                ${renderTurnCountBadge(group)}
              </div>
              <div class="history-run-digest">${escapeHtml(digest)}</div>
              <div class="history-run-meta" title="${escapeHtml(metaLine)}">${escapeHtml(metaLine)}</div>
            </button><div class="history-row-actions">${renderLifecycleActions(r, group, st.traceState, true)}</div></div>`;
          })
          .join("");

        return `<details class="session-group" data-session-id="${escapeHtml(sess.session_id)}"${isOpen ? " open" : ""}>
          <summary>
            <div class="session-summary-main">
              <div class="session-summary-left">
                <span class="session-title" title="${escapeHtml(sessionTitle)}">${escapeHtml(sessionTitle)}</span>
                ${metaParts.length ? `<span class="session-sub">${escapeHtml(metaParts.join(" | "))}</span>` : ""}
              </div>
              <div class="session-summary-right">
                <span class="badge badge-nowrap">${sess.groups.length} 个线程</span>
                <span class="session-count-sub${issueCount > 0 ? " is-warn" : ""}">${escapeHtml(subParts.join(" | "))}</span>
              </div>
            </div>
          </summary>
          <div class="session-children">${itemsHtml}</div>
        </details>`;
      })
      .join("");
  }

  const detailInnerHtml = selectedRun
    ? `<div class="history-detail-trace">${renderTraceView(selectedRun, st.traceState, {
        readOnly: true,
        group: selectedGroup,
        compact: true,
        activeDetailTab: st.activeDetailTab ?? "activity",
      })}</div>`
    : `<div class="empty-hint" style="padding:18px">${st.missingRunId
        ? "未找到目标任务，暂无可显示的详情。"
        : "点击左侧任意 Antigravity 会话下的子 Agent，查看它执行的具体任务和日志。"}</div>`;

  return `<div class="history-view${st.inspecting ? " is-inspecting" : ""}">
    ${toolbarHtml}
    ${focusNotice}
    ${missingNotice}
    <div class="history-master-detail">
      <div class="history-list-col">
        <section id="session-accordion" class="session-accordion custom-scroll" aria-label="按 Antigravity 大会话分组的 Codex 子 Agent 记录">
          ${accordionHtml}
        </section>
      </div>
      <div class="history-detail-col">
        <div class="history-back-bar">
          <button type="button" id="history-back-list" class="link-btn">← 返回会话列表</button>
          <span class="trace-muted">子 Agent 审计</span>
        </div>
        ${detailInnerHtml}
      </div>
    </div>
  </div>`;
}
