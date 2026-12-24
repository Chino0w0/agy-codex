/**
 * Multi-agent fleet overview rail and cross-session attention queue banner.
 *
 * Single responsibility: render compact situational-awareness controls above
 * the active trace view without coupling to transport or polling state.
 */
import type { AttentionRunItem, RunSnapshot, ThreadGroupSummary } from "../types";
import {
  escapeHtml,
  renderRunDuration,
  getRunShortTitle,
  groupHead,
  groupRunning,
  statusDotClass,
} from "../utils";
import { isSchemaOnlyHandoffFallback } from "./trace";

const ATTENTION_RANK: Record<AttentionRunItem["kind"], number> = {
  question_pending: 0,
  error: 1,
  blocked: 2,
  transport_lost: 3,
  stalled: 4,
  loop_warning: 5,
};

export function renderAttentionQueue(
  items: AttentionRunItem[],
  currentScopeSessionId: string | null,
  activeRunId: string | null = null,
): string {
  const visible = items.filter((item) => {
    if (item.run_id === activeRunId) return false;
    return !currentScopeSessionId || item.parent_session_id !== currentScopeSessionId;
  });
  if (visible.length === 0) return "";

  const rank = (item: AttentionRunItem) => Number.isFinite(ATTENTION_RANK[item.kind]) ? ATTENTION_RANK[item.kind] : 99;
  const sorted = visible.sort(
    (a, b) => (rank(a) - rank(b)) || ((b.updated_at ?? 0) - (a.updated_at ?? 0)),
  );
  const top = sorted[0];
  const detailText = top.detail ? ` - ${escapeHtml(top.detail)}` : "";
  return `<div class="attention-queue-bar" role="status">
    <span class="status-dot is-warn" aria-hidden="true"></span>
    <span class="attention-queue-copy">另有 ${sorted.length} 个任务需关注: <strong>${escapeHtml(top.title)}</strong> (${escapeHtml(top.label)})${detailText}</span>
    <button type="button" class="btn btn-sm" data-jump-attention-run="${escapeHtml(top.run_id)}" data-jump-attention-session="${escapeHtml(top.parent_session_id)}">立即查看</button>
  </div>`;
}

function formatFleetActionPhrase(run: RunSnapshot): string {
  if (run.status === "error") return "执行失败";
  if (isSchemaOnlyHandoffFallback(run)) return "交接不完整";
  if (run.pending_question) return "盘中提问";
  if (run.status === "blocked" || run.status === "partial" || run.health === "error") return "异常/待裁决";
  if (run.health === "stalled") return "输出停滞";
  if (run.health === "loop_warning") return "疑似循环";
  if (run.in_flight_command) {
    const cmd = run.in_flight_command.trim();
    return `执行: ${cmd.slice(0, 28)}${cmd.length > 28 ? "…" : ""}`;
  }
  if (run.live_phase === "thinking") return "思考中";
  if (run.live_phase === "starting" && run.status === "running") return "启动中";
  if ((run.completed_commands ?? 0) > 0) return `${run.completed_commands} 步`;
  if (run.status === "running") return "运行中";
  if (run.status === "done") return "已完成";
  if (run.status === "cancelled") return "已取消";
  return run.status;
}

export function renderFleetRail(
  groups: ThreadGroupSummary[],
  activeRunId: string | null,
): string {
  if (groups.length < 2) return "";
  const rows = groups
    .map((group) => {
      const head = groupHead(group);
      const selected = group.runs.some((run) => run.run_id === activeRunId);
      const running = groupRunning(group);
      return `<button type="button" class="fleet-row${selected ? " is-selected" : ""}" data-fleet-run="${escapeHtml(head.run_id)}" aria-current="${selected ? "true" : "false"}">
        <span class="${statusDotClass(running ? "running" : (isSchemaOnlyHandoffFallback(head) ? "blocked" : head.status))}" aria-hidden="true"></span>
        <span class="fleet-row-title">${escapeHtml(getRunShortTitle(head))}</span>
        <span class="fleet-row-action">${escapeHtml(formatFleetActionPhrase(head))}</span>
        ${renderRunDuration(head, "fleet-row-duration")}
      </button>`;
    })
    .join("");
  return `<div class="fleet-rail custom-scroll" aria-label="并行编队总览">${rows}</div>`;
}
