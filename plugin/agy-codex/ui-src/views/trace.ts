import type { CommandEvent, DiffPreviewPayload, ErrorEvent, FileChangeEvent, RunSnapshot, SteerTimelineEvent, ThreadGroupSummary, TimelineEvent } from "../types";
import {
  renderMainAgentCopyButton,
  decisionItems,
  countUnifiedDiffLines,
  extractSmartPromptSummary,
  hasDiffPatch,
  renderDecisionCard,
  renderDiffLines,
  renderDiffPreviewPanel,
} from "./handoff_cards";
import {
  ICONS,
  buildTimelineBlocks,
  classifyCommand,
  escapeHtml,
  formatDuration,
  formatInlineMarkdown,
  formatNumber,
  formatTtlRemaining,
  getRunRole,
  groupHead,
  groupRunning,
  isCommandInProgress,
  isSteerTimelineEvent,
  MAX_RUN_IMAGES,
  renderImagePathChips,
  runThreadId,
  getRunStatusMeta,
  shortFileName,
  statusDotClass,
  summarizeGroup,
} from "../utils";

export interface FollowupDraft {
  prompt: string;
  images: string[];
  imagesOpen?: boolean;
  imageInput?: string;
}

export interface TransitionFeedback {
  runId: string;
  error: string;
  disposition?: "accepted" | "rejected" | "unknown";
  reasonCode?: "turn_already_completed";
}

export interface TraceViewState {
  timelineEntries: TimelineEvent[];
  timelineRunId: string | null;
  expandedCmdIds: Set<string>;
  groupOpenOverrides: Map<string, boolean>;
  traceExpandedOverrides: Map<string, boolean>;
  promptExpandedIds: Set<string>;
  provenanceExpandedIds: Set<string>;
  controlEventsCollapsedIds: Set<string>;
  expandedControlPreviewKeys: Set<string>;
  followupDrafts: Map<string, FollowupDraft>;
  retrySending: boolean;
  destroyFromList: boolean;
  pendingDestroyRunId: string | null;
  lifecycleBusy: boolean;
  pendingWriteRetryRunId: string | null;
  transitionFeedback: TransitionFeedback | null;
  getTransitionFeedback?: (runId: string) => TransitionFeedback | null;
  followupSending: boolean;
  steerSending: boolean;
  userPinnedToBottom: boolean;
  canSendMessage: boolean;
  isSidecarSurface?: boolean;
  stopPending?: boolean;
  stopConfirm?: boolean;
  stopUnconfirmed?: boolean;
  canForceStop?: boolean;
  forceStopConfirm?: boolean;
  onTraceSlots?: (slots: TraceSlots) => void;
  retentionHours: number;
  actionFeedback: string | null;
  turnEndedNoticeTurnIndex?: number | null;
  diffPreviewByRunId?: Map<string, { loading: boolean; error: string | null; payload: DiffPreviewPayload | null; expanded: boolean }>;
  turnEventsByRunId?: Map<string, TimelineEvent[]>;
  turnDetailsByRunId?: Map<string, RunSnapshot>;
  turnLoadingIds?: Set<string>;
  detailInspectTurnId?: string | null;
  activeJumpAnchor?: string | null;
}

export interface PromptJumpNode {
  anchorId: string;
  runId: string;
  kind: "prompt" | "steer";
  actor: "agent" | "user";
  label: string;
  timeLabel: string;
  summary: string;
  turnNumber: number;
}

export interface TraceRenderOptions {
  readOnly?: boolean;
  inline?: boolean;
  group?: ThreadGroupSummary | null;
  compact?: boolean;
  activeDetailTab?: "activity" | "prompt" | "diff" | "control";
}

function renderKindTag(kind: string): string {
  const lower = kind.toLowerCase();
  if (lower === "add" || lower === "create") return `<span class="kind-add">+</span>`;
  if (lower === "delete" || lower === "remove") return `<span class="kind-delete">-</span>`;
  return `<span class="kind-update">~</span>`;
}

export function renderStepEvent(
  ev: TimelineEvent,
  idx: number,
  cwd: string,
  expandedCmdIds: Set<string>,
  keyPrefix = "",
): string {
  if (ev.kind === "command") {
    const cmdEv = ev as CommandEvent;
    const rawId = cmdEv.item_id || `cmd_${idx}`;
    const id = keyPrefix ? `${keyPrefix}${rawId}` : rawId;
    const expanded = expandedCmdIds.has(id);
    const isRunning = isCommandInProgress(cmdEv);
    const exitCode = cmdEv.exit_code;
    const isFailed = Number.isInteger(exitCode) && exitCode !== 0;
    const cls = classifyCommand(cmdEv);

    const exitBadge = isFailed ? `<span class="exit-badge exit-fail">实测退出码 ${exitCode}</span>` : "";
    const rowClass = `step-row${isFailed ? " is-failed" : ""}${isRunning ? " is-running" : ""}`;
    const leadIcon =
      cls.semantic === "read"
        ? ICONS.doc
        : cls.semantic === "list"
          ? ICONS.folder
          : cls.semantic === "search"
            ? ICONS.search
            : ICONS.terminal;
    const runningDot = isRunning
      ? `<span class="status-dot is-running" aria-hidden="true"></span>`
      : "";
    const labelClass = `step-label${cls.isProseLabel ? " is-prose-label" : ""}`;
    const outputBody = `$ ${cmdEv.command}${exitCode === 0 ? "\n[实测退出码 0]" : ""}${cmdEv.output ? `\n\n${cmdEv.output}` : ""}`;
    const outputHtml = expanded
      ? `<pre class="step-output">${escapeHtml(outputBody)}</pre>`
      : "";

    return `<div class="step-item">
      <button type="button" class="${rowClass}" data-toggle-cmd="${escapeHtml(id)}" title="${escapeHtml(cmdEv.command)}">
        ${leadIcon}${runningDot}<span class="${labelClass}">${escapeHtml(cls.label)}</span>${exitBadge}
        ${expanded ? ICONS.chevronDown : ICONS.chevron}
      </button>
      ${outputHtml}
    </div>`;
  }

  if (ev.kind === "file_change") {
    const fcEv = ev as FileChangeEvent;
    const chips = (fcEv.changes || [])
      .map((c) => {
        const rel = escapeHtml(shortFileName(c.path, cwd));
        return `<button type="button" class="file-link" data-open-file="${escapeHtml(c.path)}" title="${rel}">${renderKindTag(c.kind)}<span class="file-link-name">${rel}</span></button>`;
      })
      .join("");
    return `<div class="file-row">${chips}</div>`;
  }

  if (ev.kind === "error" || ev.kind === "log") {
    const msg = String((ev as ErrorEvent).message || (ev as ErrorEvent).text || "");
    return `<div class="${ev.kind === "error" ? "log-error" : "log-message"}">${escapeHtml(msg)}</div>`;
  }

  return "";
}

const STRUCTURED_HANDOFF_FAILURES = new Set([
  "missing_structured_handoff",
  "incomplete_structured_handoff",
  "malformed_structured_handoff",
  "invalid_structured_handoff",
]);

function incompleteHandoff(run: RunSnapshot): boolean {
  return run.status !== "running" && run.result == null && STRUCTURED_HANDOFF_FAILURES.has(run.handoff_failure_reason || "");
}

export function getFlatHandoffReply(run: RunSnapshot): string {
  // 诊断与退出状态不是模型回复，不能用它们伪造成功的交接正文。
  return incompleteHandoff(run) ? run.last_agent_message?.trim() || "" : "";
}

export function isSchemaOnlyHandoffFallback(run: RunSnapshot): boolean {
  return run.status !== "error" && (run.exit_code == null || run.exit_code === 0) && Boolean(getFlatHandoffReply(run));
}

export function isSchemaNoiseEvent(run: RunSnapshot, ev: TimelineEvent): boolean {
  if (!incompleteHandoff(run) || ev.kind !== "error") return false;
  const msg = String((ev as ErrorEvent).message || (ev as ErrorEvent).text || "").trim();
  // 只去掉交接诊断栏已完整展示的同一条错误，不模糊过滤其他报错。
  return Boolean(msg && (msg === run.error?.trim() || msg === run.diagnostic_output?.trim()));
}

export function renderHandoffFlat(run: RunSnapshot): string {
  const flatReply = getFlatHandoffReply(run);
  const res = run.result;
  if (incompleteHandoff(run)) {
    const diagnostics = [...new Set([run.error, run.diagnostic_output].map((text) => text?.trim())
      .filter((text) => text && text !== flatReply))];
    return `<div class="handoff-flat is-schema-fallback">
      <div class="handoff-schema-notice" role="note"><span class="badge badge-warn">交接不完整，待核验</span></div>
      ${flatReply ? `<div class="handoff-section-label">模型回复</div><div class="handoff-summary prose-inline-code">${formatInlineMarkdown(flatReply)}</div>` : ""}
      <div class="handoff-section-label">交接诊断</div>
      <div class="${run.status === "error" ? "log-error" : "log-message"}">${escapeHtml(diagnostics.join("\n") || run.handoff_failure_reason || "缺少结构化交接")}</div>
    </div>`;
  }
  if (!res || run.status === "running" || (typeof res === "object" && res.kind === "review")) return "";

  if (typeof res === "string") {
    const isNaturalChat = run.turn_origin === "user" || run.raw === true;
    return `<div class="handoff-flat${isNaturalChat ? " is-chat-reply" : ""}">
      ${isNaturalChat ? "" : '<div class="handoff-section-label">结果交接</div>'}
      <div class="handoff-summary prose-inline-code">${formatInlineMarkdown(res)}</div>
    </div>`;
  }

  const summaryHtml = typeof res.summary === "string" && res.summary
    ? `<div class="handoff-summary prose-inline-code">${formatInlineMarkdown(res.summary)}</div>`
    : "";

  const files = Array.isArray(res.changed_files) ? res.changed_files.filter((f) => typeof f === "string" && f.trim()) : [];
  const filesHtml =
    files.length > 0
      ? `<div class="handoff-section-label">模型自报改动</div><div class="file-row">${files
          .map(
            (f) =>
              `<button type="button" class="file-link" data-open-file="${escapeHtml(f)}" title="在侧边栏打开 ${escapeHtml(f)}"><span class="kind-update">~</span><span>${escapeHtml(shortFileName(f, run.cwd || "."))}</span></button>`,
          )
          .join("")}</div>`
      : "";

  const checks = Array.isArray(res.verification)
    ? res.verification.filter((v) => v && typeof v === "object" && !Array.isArray(v) &&
        typeof v.command === "string" && typeof v.passed === "boolean")
    : [];
  const verifyHtml =
    checks.length > 0
      ? `<div class="handoff-section-label">模型自报验证</div><div class="verify-list">${checks
          .map((v) => {
            const cls = v.passed ? "exit-ok" : "exit-fail";
            const label = v.passed ? "PASS" : "FAIL";
            const notes = typeof v.notes === "string" && v.notes ? `<span class="verify-note">${escapeHtml(v.notes)}</span>` : "";
            return `<div class="verify-item"><span class="exit-badge ${cls}">${label}</span><code class="verify-cmd">${escapeHtml(v.command)}</code>${notes}</div>`;
          })
          .join("")}</div>`
      : "";

  const risks = Array.isArray(res.risks) ? res.risks.filter((r) => typeof r === "string" && r.trim()) : [];
  const risksHtml =
    risks.length > 0
      ? `<div class="risks-box">${risks
          .map((r) => `<p class="risks-item">${escapeHtml(r)}</p>`)
          .join("")}</div>`
      : "";

  if (!summaryHtml && !verifyHtml && !filesHtml && !risksHtml) return "";

  return `<div class="handoff-flat">
    <div class="handoff-section-label">结果交接</div>
    ${summaryHtml}
    ${filesHtml}
    ${verifyHtml}
    ${risksHtml}
  </div>`;
}

function persistenceMeta(run: RunSnapshot, group: ThreadGroupSummary | null | undefined, retentionHours: number) {
  if (run.pinned || group?.pinned) {
    return { label: "已固定", badgeClass: "badge-ok", title: "归档已保留，不会自动销毁" };
  }
  if (run.codex_home_mode === "private") {
    const expires = run.expires_at != null ? new Date(run.expires_at * 1000) : null;
    const pad = (value: number) => String(value).padStart(2, "0");
    const stamp = expires && Number.isFinite(expires.getTime())
      ? `${pad(expires.getMonth() + 1)}-${pad(expires.getDate())} ${pad(expires.getHours())}:${pad(expires.getMinutes())}`
      : null;
    return { label: stamp ? `私有保存至 ${stamp}` : "私有保存 24h", badgeClass: "badge-info" };
  }
  if (run.codex_home_mode === "shared") {
    return { label: "个人存储 (不受插件 TTL 管理)", badgeClass: "badge-info" };
  }
  if (run.ephemeral_broker === true || (run.backend === "broker" && run.persist_effective === false)) {
    return { label: "临时（可插话）", badgeClass: "badge-info" };
  }
  if (run.codex_home_mode === "temporary" || run.persist_effective === false) {
    return { label: "临时", badgeClass: "badge-warn", title: run.persist_fallback_reason };
  }
  return { label: formatTtlRemaining(group ?? run, retentionHours), badgeClass: "badge-warn" };
}

export function renderPersistenceBadge(run: RunSnapshot, group?: ThreadGroupSummary | null, retentionHours = 24): string {
  const { label, badgeClass, title } = persistenceMeta(run, group, retentionHours);
  return `<span class="badge persistence-badge ${badgeClass}"${title ? ` title="${escapeHtml(title)}"` : ""}>${escapeHtml(label)}</span>`;
}

function diffCount(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

function getRunDiffStats(run: RunSnapshot, liveDiff: string) {
  const handoff = run.reverse_handoff;
  const live = liveDiff ? countUnifiedDiffLines(liveDiff) : undefined;
  // 非独立工作树的计数是占位零，不能覆盖实时预览或模型自报。补丁路径本身也不是变更凭证。
  const observed = handoff?.source === "observed_git" ? handoff : undefined;
  const reportedFiles = handoff?.source === "model_reported" && Array.isArray(handoff.model_reported_files)
    ? handoff.model_reported_files.length : 0;
  const added = diffCount(observed?.added_lines);
  const deleted = diffCount(observed?.deleted_lines);
  const count = diffCount(observed?.file_count);
  const observedFiles = Math.max(count ?? 0, Array.isArray(observed?.observed_files) ? observed.observed_files.length : 0);
  const measured = Boolean(observedFiles || added || deleted);
  const clean = !measured && observed?.truncated === false && count === 0 && added === 0 && deleted === 0;
  const files = observed ? observedFiles : live?.files || reportedFiles;
  return {
    files, measured, clean, reportedFiles, live,
    added: observed ? added : live?.added,
    deleted: observed ? deleted : live?.deleted,
  };
}

function renderDiffStats({ added, deleted }: { added?: number; deleted?: number }): string {
  return [
    typeof added === "number" ? `<span class="diff-stat-add">+${added}</span>` : "",
    typeof deleted === "number" ? `<span class="diff-stat-del">-${deleted}</span>` : "",
  ].filter(Boolean).join(" ");
}

function renderReverseHandoff(run: RunSnapshot, stats: ReturnType<typeof getRunDiffStats>): string {
  const handoff = run.reverse_handoff;
  if (!handoff) return "";
  let content: string;
  if (handoff.source === "observed_git") {
    const verdict = stats.measured ? "Git 实测改动" : stats.clean ? "Git 实测无文件改动" : "Git 观测不完整，待核验";
    const counts = stats.measured ? renderDiffStats(stats) : "";
    content = `<strong>${verdict}</strong>${stats.files ? `<span>${stats.files} 个文件</span>` : ""}${counts}
      ${stats.measured && !counts && handoff.stats ? `<span class="reverse-handoff-stats">${escapeHtml(handoff.stats.trim().replace(/\s+/g, " "))}</span>` : ""}
      ${handoff.artifact_ref ? `<code class="artifact-ref">${escapeHtml(handoff.artifact_ref)}</code>` : ""}
      ${handoff.truncated ? '<span class="badge badge-warn">已截断</span>' : ""}`;
  } else if (handoff.source === "model_reported" && stats.reportedFiles) {
    content = `<strong>模型自报改动</strong><span>${stats.reportedFiles} 个文件，未经 Git 核验</span>`;
  } else {
    content = run.mode === "write" ? '<strong>暂无实测 Diff。</strong>' : "";
  }
  return content ? `<div class="reverse-handoff-bar" aria-label="改动观测">${content}</div>` : "";
}

function renderNativeReview(run: RunSnapshot): string {
  const review = run.review_result ?? (typeof run.result === "object" && run.result?.kind === "review" ? run.result : null);
  if (!review) return "";
  const findings = review.findings ?? [];
  const verdict = review.verdict === "findings" ? `发现 ${findings.length} 项问题`
    : review.verdict === "no_findings" ? "未发现问题" : "结论未定";
  const badgeClass = review.verdict === "no_findings" ? "badge-ok" : "badge-warn";
  return `<section class="native-review-card" aria-label="原生 Git 审查">
    <div class="native-review-head"><strong>原生 Git 审查</strong><span class="badge ${badgeClass}">${verdict}</span></div>
    ${review.target_changed === true ? '<div class="banner-warn">审查期间工作区已变化</div>' : ""}
    ${review.summary ? `<div class="native-review-summary">${escapeHtml(review.summary)}</div>` : ""}
    ${findings.length ? `<ul class="native-review-findings">${findings.map((finding) => `<li>
      ${finding.path ? `<code>${escapeHtml(finding.path)}${finding.line != null ? `:${escapeHtml(String(finding.line))}` : ""}</code>` : ""}
      <span>${escapeHtml(finding.message)}</span></li>`).join("")}</ul>` : ""}
  </section>`;
}

export function canRetry(run: RunSnapshot, group?: ThreadGroupSummary | null): boolean {
  return !run.expired && !run.closed && run.status !== "running" && (!group || (
    !group.closed && group.head_run_id === run.run_id && !groupRunning(group)
  ));
}

export function canFollowup(run: RunSnapshot, group?: ThreadGroupSummary | null): boolean {
  const canResume = typeof run.can_resume_next_turn === "boolean" ? run.can_resume_next_turn
    : run.can_resume_next_turn === undefined && Boolean(run.resumable && run.persist && run.session_id);
  return Boolean(!run.expired && !run.closed && !group?.closed && ["done", "partial", "blocked", "error", "cancelled"].includes(run.status) &&
    canResume && (!group || (
      group.head_run_id === run.run_id && !groupRunning(group) &&
      (run.turn_index == null || run.turn_index >= group.turn_count)
    )));
}

function safeTurnNumber(raw: unknown, fallback: number): number {
  return typeof raw === "number" && Number.isInteger(raw) && raw >= 1 ? raw : fallback;
}

function renderTurnStrip(group: ThreadGroupSummary | null | undefined, _activeRunId: string, _readOnly: boolean): string {
  if (!group) return "";
  const visible = group.runs.length;
  const total = Math.max(visible, safeTurnNumber(group.turn_count, visible));
  if (total <= 1) return "";
  const label = visible < total ? `已加载 ${visible} / 共 ${total} 轮` : `共 ${total} 轮对话`;
  return `<div class="thread-continuity-bar"><span class="thread-continuity-badge">${label}</span><span class="turn-continuity-hint" title="复用同一 Codex 线程 session_id 与工作树，上下文连续继承">同线程上下文连续</span></div>`;
}

function renderPinAction(run: RunSnapshot, group: ThreadGroupSummary | null | undefined, st: TraceViewState): string {
  if (run.expired) return "";
  const rawId = group?.head_run_id ?? run.run_id;
  const id = escapeHtml(rawId);
  const pinned = group?.pinned ?? run.pinned;
  const disabled = st.lifecycleBusy ? " disabled" : "";
  return `<button type="button" class="btn btn-sm" data-pin-run="${id}" data-pin-next="${pinned ? 0 : 1}"${disabled}>${pinned ? "取消归档" : "归档保留"}</button>`;
}

function renderDestroyAction(run: RunSnapshot, group: ThreadGroupSummary | null | undefined, st: TraceViewState, quick = false): { button: string; confirm: string } {
  if (run.expired) return { button: "", confirm: "" };
  const rawId = group?.head_run_id ?? run.run_id;
  const id = escapeHtml(rawId);
  const disabled = st.lifecycleBusy ? " disabled" : "";
  const running = group ? groupRunning(group) : run.status === "running";
  if (running) return { button: "", confirm: "" };
  if (st.pendingDestroyRunId === rawId && st.destroyFromList === quick) {
    return {
      button: "",
      confirm: `<div class="trace-action-note banner-warn" role="group" aria-label="确认销毁">
    <span>将删除该会话的磁盘日志与私有会话文件，统计数据会保留。</span>
    <button type="button" class="btn btn-sm btn-danger" data-confirm-destroy-run="${id}"${disabled}>确认销毁</button>
    <button type="button" class="btn btn-sm btn-ghost" data-cancel-destroy-run="${id}"${disabled}>取消</button>
  </div>`,
    };
  }
  return {
    button: `<button type="button" class="btn btn-sm ${quick ? "btn-danger" : "btn-danger-ghost"}" data-destroy-run="${id}" data-destroy-from-list="${quick}"${disabled}>${quick ? "销毁" : "立即销毁"}</button>`,
    confirm: "",
  };
}

export function renderLifecycleActions(run: RunSnapshot, group: ThreadGroupSummary | null | undefined, st: TraceViewState, quick = false): string {
  const pin = renderPinAction(run, group, st);
  const destroy = renderDestroyAction(run, group, st, quick);
  return `${pin}${destroy.confirm || destroy.button}`;
}

export function renderMetricStrip(run: RunSnapshot, group?: ThreadGroupSummary | null, flat = false): string {
  const head = run.run_id === group?.head_run_id ? group : null;
  const rawPct = run.context_usage_pct;
  const pct = typeof rawPct === "number" && Number.isFinite(rawPct) ? Math.min(100, Math.max(0, rawPct)) : null;
  const compact = (n: number | null | undefined) => typeof n === "number" && Number.isFinite(n) ? formatNumber(n) : "--";
  const usage = run.usage ?? run.last_turn_usage ?? head?.last_turn_usage;
  const hasIn = typeof usage?.input_tokens === "number" && Number.isFinite(usage.input_tokens);
  const hasCached = typeof usage?.cached_input_tokens === "number" && Number.isFinite(usage.cached_input_tokens);
  const hasOut = typeof usage?.output_tokens === "number" && Number.isFinite(usage.output_tokens);
  const uIn = hasIn ? usage!.input_tokens : 0;
  const uCached = hasCached ? usage!.cached_input_tokens : 0;
  const uOut = hasOut ? usage!.output_tokens : 0;
  const tokens = run.total_tokens ?? run.tokens_used ?? (usage && hasIn && hasOut ? uIn + uOut : null);
  const multi = (group?.turn_count ?? 1) > 1;
  const groupTokens = multi && (group?.total_tokens || tokens != null) ? group?.total_tokens : null;
  const cache = usage && hasIn && hasCached && uIn > 0 ? `缓存命中 ${Math.round(uCached / uIn * 100)}%` : (run.status === "running" && tokens == null && run.backend !== "broker" && run.codex_home_mode === "temporary" ? "临时 CLI 结束后汇总" : "缓存未知");
  const usageParts = [
    hasIn && `输入 ${uIn.toLocaleString()}`,
    hasCached && `缓存 ${uCached.toLocaleString()}`,
    hasOut && `输出 ${uOut.toLocaleString()}`,
  ].filter(Boolean).join(" / ");
  const tokenTip = [usageParts,
    groupTokens != null && `本轮 ${compact(tokens)} / 整组累计 ${compact(groupTokens)}`].filter(Boolean).join(" | ");
  const elapsed = diffCount(run.duration_sec) ?? diffCount(run.total_duration_sec) ?? diffCount(run.elapsed_sec);
  const started = diffCount(run.started_at) ?? 0;
  const running = run.status === "running";
  const current = running ? (started ? 0 : null) : elapsed;
  const cumulative = multi ? diffCount(group?.total_duration_sec) : null;
  return `<div class="metric-strip${flat ? " is-flat" : ""} tabular-nums" aria-label="运行指标">
    <div class="metric-cell"><span>上下文占用</span><strong>${pct == null ? "--" : `${pct}%`}</strong>
      <small>${pct == null ? "未知" : `${compact(run.context_tokens ?? head?.context_tokens)} / ${compact(run.context_window ?? head?.context_window)}`}</small>
      ${pct == null ? "" : `<div class="context-track" role="progressbar" aria-label="上下文占用" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}"><div class="context-fill${pct >= 90 ? " is-critical" : pct >= 75 ? " is-warn" : ""}" style="width:${pct}%"></div></div>`}
    </div>
    <div class="metric-cell" title="${escapeHtml(tokenTip)}"><span>已消耗 Token</span><strong>${compact(tokens)}</strong>
      <small>${cache}${groupTokens != null ? ` | 累计 ${compact(groupTokens)}` : ""}</small>
    </div>
    <div class="metric-cell"><span>工作时长</span><strong${running ? ` id="metric-elapsed-timer" data-started-at="${started}"` : ""}>${current == null ? "--" : formatDuration(current)}</strong>
      <small>${multi ? `第 ${safeTurnNumber(run.turn_index, 1)} 轮${typeof run.completed_commands === "number" && run.completed_commands > 0 ? ` | ${run.completed_commands} 条命令` : ""}${cumulative != null ? ` | <span${running ? ` data-metric-duration-base="${cumulative}"` : ""}>累计 ${formatDuration(cumulative + (running ? current ?? 0 : 0))}</span>` : ""}` : `${running ? "运行中" : "本轮耗时"}${typeof run.completed_commands === "number" && run.completed_commands > 0 ? ` | ${run.completed_commands} 条命令` : ""}`}</small>
    </div>
  </div>`;
}

function renderControlEvents(run: RunSnapshot, st: TraceViewState): string {
  const events = run.control_events ?? [];
  if (!events.length) return "";
  const collapsed = st.controlEventsCollapsedIds.has(run.run_id);
  const actor = (value: string) => value === "user" ? "用户" : value === "agent" ? "主 Agent" : value === "broker" ? "系统" : value;
  const disposition = (value: string) => value === "accepted" ? "已送达" : value === "rejected" ? "已拒绝" : "状态未知";
  const cls = (value: string) => value === "accepted" ? "badge-ok" : value === "rejected" ? "badge-err" : "badge-warn";
  const actions: Record<string, string> = { steer: "盘中插话", question_pending: "盘中提问", question_answer: "提问应答", interrupt: "中止", question_expired: "提问超时", question_disconnected: "提问断连" };
  const time = (ts?: number) => ts == null ? "" : new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
  const body = collapsed ? "" : events.map((event) => {
    const key = `${run.run_id}:${event.seq}`;
    const tsText = time(event.ts);
    const tsHtml = tsText ? `<time class="control-event-time tabular-nums">${escapeHtml(tsText)}</time>` : "";
    const preview = event.prompt_preview || "";
    const expanded = st.expandedControlPreviewKeys.has(key);
    const toggleHidden = !expanded && preview.length <= 48 && !preview.includes("\n");
    const previewHtml = preview ? `<div class="control-event-preview-wrap">
      <div class="control-event-preview${expanded ? " is-expanded" : ""}">${escapeHtml(preview)}</div>
      <button type="button" class="link-btn control-preview-toggle" data-toggle-control-preview="${escapeHtml(key)}" data-control-overflow-toggle aria-expanded="${expanded}"${toggleHidden ? " hidden" : ""}>${expanded ? "收起" : "展开预览"}</button>
    </div>` : "";
    return `<div class="control-event-item"><div class="control-event-meta">${tsHtml}<span class="badge badge-info">${escapeHtml(actor(event.actor))}</span><span>${escapeHtml(actions[event.kind] || event.kind)}</span><span class="badge ${cls(event.disposition)}">${disposition(event.disposition)}</span>${event.reason_code ? `<code>${escapeHtml(event.reason_code)}</code>` : ""}</div>${previewHtml}</div>`;
  }).join("");
  return `<section class="control-events" aria-label="轮内插话与控制记录"><div class="control-events-head"><span class="handoff-section-label">轮内插话与控制记录 (${events.length})</span><button type="button" class="link-btn" data-toggle-control-events="${escapeHtml(run.run_id)}">${collapsed ? "展开" : "收起"}</button></div>${body}</section>`;
}

function cleanTaskPrompt(run: RunSnapshot): string {
  const prompt = run.task_prompt || run.prompt || run.prompt_preview || "";
  const marker = "\n\n[TASK]\n";
  if ((prompt.startsWith("[READ-FIRST CONTEXT FILES]") || prompt.startsWith("[ACCEPTANCE CRITERIA]") || prompt.startsWith("[NON-GOALS & BOUNDARIES]")) && prompt.includes(marker)) return prompt.slice(prompt.indexOf(marker) + marker.length).trim();
  return prompt.trim();
}

function chatTimestamp(ts?: number): string {
  if (typeof ts !== "number" || !Number.isFinite(ts) || ts <= 0) return "";
  const date = new Date(ts * 1000);
  if (!Number.isFinite(date.getTime())) return "";
  const time = [date.getHours(), date.getMinutes(), date.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":");
  return `<time class="tabular-nums" datetime="${date.toISOString()}">${time}</time>`;
}

function safeContextNames(files: string[] | undefined): string[] {
  if (!Array.isArray(files)) return [];
  return files.flatMap((file) => {
    if (typeof file !== "string") return [];
    const name = file.trim().replace(/^artifact:/i, "").replace(/^[A-Za-z]:/, "").split(/[\\/]/).filter(Boolean).pop();
    return name && name !== "." && name !== ".." && !/^[A-Za-z]:$/.test(name) ? [name] : [];
  });
}

function renderContextNameChips(names: string[]): string {
  return names.map((name) => `<span class="context-file-chip">${escapeHtml(name)}</span>`).join("");
}

function formatTimeHHMM(ts?: number): string {
  if (typeof ts !== "number" || !Number.isFinite(ts) || ts <= 0) return "";
  const date = new Date(ts * 1000);
  if (!Number.isFinite(date.getTime())) return "";
  return [date.getHours(), date.getMinutes()].map((n) => String(n).padStart(2, "0")).join(":");
}

function summarizeJumpText(raw: string, maxChars = 28): string {
  const singleLine = raw.replace(/\s+/g, " ").trim();
  if (!singleLine) return "无正文摘要";
  const chars = Array.from(singleLine);
  return chars.length > maxChars ? `${chars.slice(0, maxChars - 1).join("").trimEnd()}…` : singleLine;
}

function renderDispatchBubble(run: RunSnapshot, prompt: string, expanded: boolean): string {
  if (!prompt) return "";
  const names = safeContextNames(run.context_files);
  const isUser = (run.turn_origin ?? run.origin) === "user";
  const longPrompt = Array.from(prompt).length > 220 || prompt.split(/\r?\n/).length > 4 || names.length > 0;
  const open = !longPrompt || expanded;
  const anchor = `prompt-anchor-${run.run_id}`;
  const titleLabel = isUser
    ? ((run.turn_index ?? 1) > 1 ? "用户消息" : "用户派发指令")
    : "主 Agent 派发指令";
  return `<article id="${escapeHtml(anchor)}" data-prompt-anchor="${escapeHtml(anchor)}" tabindex="-1" class="chat-bubble chat-bubble-outbound chat-bubble-dispatch${isUser ? " is-user" : ""}">
    <header class="chat-bubble-head"><strong>${titleLabel}</strong>${chatTimestamp(run.started_at)}</header>
    <div class="chat-bubble-text${open ? "" : " is-clamped"}">${escapeHtml(prompt)}</div>
    ${names.length ? `<div class="chat-attachments"><span>参考文件 (${names.length}):</span>${renderContextNameChips(names)}</div>` : ""}
    ${longPrompt ? `<button type="button" class="link-btn chat-toggle" data-toggle-prompt="${escapeHtml(run.run_id)}" aria-expanded="${open}">${open ? "收起" : "展开全文"}</button>` : ""}
  </article>`;
}

function renderChatMessage(run: RunSnapshot, st: TraceViewState, id: string, event: SteerTimelineEvent): string {
  const key = `msg:${run.run_id}:${id}`;
  const expanded = st.expandedControlPreviewKeys.has(key);
  const answer = event.kind === "question_answer";
  const actor = event.actor === "user" ? "用户" : "主 Agent";
  const time = typeof event.wall_ts === "number" && Number.isFinite(event.wall_ts) && event.wall_ts > 0
    ? event.wall_ts
    : typeof run.started_at === "number" && typeof event.ts === "number" ? run.started_at + event.ts : undefined;
  const text = typeof event.text === "string" ? event.text.trim() : "";
  const lines = text.split(/\r?\n/);
  const truncated = Array.from(text).length > 280 || lines.length > 6;
  const preview = truncated ? `${Array.from(lines.slice(0, 6).join("\n")).slice(0, 279).join("").trimEnd()}…` : text;
  const images = diffCount(event.attachments?.images) ?? 0;
  const names = safeContextNames(event.attachments?.context_files);
  const counts = [images ? `${images} 张图片` : "", names.length ? `${names.length} 个文件` : ""].filter(Boolean);
  const anchor = `prompt-anchor-${run.run_id}-${id}`;
  return `<article id="${escapeHtml(anchor)}" data-prompt-anchor="${escapeHtml(anchor)}" tabindex="-1" class="chat-bubble chat-bubble-outbound${answer ? " is-answer" : event.actor === "user" ? " is-user" : ""}" data-chat-message="${escapeHtml(key)}">
    <header class="chat-bubble-head"><strong>${answer ? "盘中提问应答" : actor}</strong>${answer ? "" : '<span class="chat-steer-tag">盘中插话</span>'}${chatTimestamp(time)}<span class="badge badge-ok">已送达</span></header>
    ${text ? `<div class="chat-bubble-text${expanded ? "" : " is-clamped"}">${escapeHtml(expanded ? text : preview)}</div>
    <button type="button" class="link-btn chat-toggle" data-toggle-control-preview="${escapeHtml(key)}" aria-expanded="${expanded}"${!expanded && !truncated ? ' data-chat-overflow-toggle hidden' : ""}>${expanded ? "收起" : "展开全文"}</button>` : ""}
    ${counts.length ? `<div class="chat-attachments"><span>附件: ${counts.join(", ")}</span>${renderContextNameChips(names)}</div>` : ""}
  </article>`;
}

export function mergeTimelineWithLegacyControls(events: TimelineEvent[], run: RunSnapshot): TimelineEvent[] {
  const nativeById = new Map<string, number>();
  events.forEach((event, index) => {
    if (isSteerTimelineEvent(event) && event.item_id) nativeById.set(event.item_id, index);
  });
  const merged = events.filter((event, index) =>
    !isSteerTimelineEvent(event) || !event.item_id || nativeById.get(event.item_id) === index);
  const seen = new Set(nativeById.keys());
  for (const ce of run.control_events ?? []) {
    if ((ce.kind !== "steer" && ce.kind !== "question_answer") || ce.disposition !== "accepted" || !ce.prompt_preview?.trim()) continue;
    const id = `control-${ce.seq}`;
    if (seen.has(id)) continue;
    seen.add(id);
    const message: SteerTimelineEvent = {
      kind: ce.kind, item_id: id, actor: ce.actor, disposition: ce.disposition,
      text: ce.prompt_preview, wall_ts: ce.ts,
      ts: typeof ce.ts === "number" && typeof run.started_at === "number" ? Math.max(0, ce.ts - run.started_at) : undefined,
    };
    merged.push(message);
  }
  if (!merged.some((event) => isSteerTimelineEvent(event) && (event.disposition === undefined || event.disposition === "accepted"))) return merged;
  const time = (event: TimelineEvent) => {
    const started = run.started_at;
    const ts = "ts" in event ? event.ts : undefined;
    if (typeof ts === "number" && Number.isFinite(ts)) {
      // Older broker command and commentary events can carry epoch seconds.
      return !isSteerTimelineEvent(event) && ts >= 1e9 && typeof started === "number" ? Math.max(0, ts - started) : ts;
    }
    if (isSteerTimelineEvent(event) && typeof event.wall_ts === "number" && Number.isFinite(event.wall_ts) && typeof started === "number") {
      return Math.max(0, event.wall_ts - started);
    }
    return Infinity;
  };
  return merged.sort((a, b) => time(a) - time(b));
}

function formatPlanPreview(plan: RunSnapshot["live_plan_preview"]): string {
  if (!plan) return "";
  if (typeof plan === "string") return plan.trim();
  if (!Array.isArray(plan) || !plan.length) return "";
  return plan
    .map((item) => {
      const step = typeof item?.step === "string" ? item.step.trim() : "";
      if (!step) return "";
      const status = typeof item?.status === "string" && item.status.trim() ? `[${item.status.trim()}] ` : "";
      return `${status}${step}`;
    })
    .filter(Boolean)
    .join("\n");
}

function renderLivePreviews(run: RunSnapshot): string {
  const planText = formatPlanPreview(run.live_plan_preview);
  if (!planText) return "";
  return `<section class="live-preview-stack" aria-label="实时预览"><details data-live-preview="${escapeHtml(run.run_id)}:plan"><summary>实时计划预览</summary><pre>${escapeHtml(planText)}</pre></details></section>`;
}

function renderPendingQuestionStrip(run: RunSnapshot): string {
  const pq = run.pending_question;
  if (!pq) return "";
  const header = typeof pq.header === "string" && pq.header.trim() ? `${pq.header.trim()}：` : "";
  const body = (typeof pq.question === "string" && pq.question.trim())
    || (typeof pq.prompt === "string" && pq.prompt.trim())
    || "";
  const options = Array.isArray(pq.options)
    ? pq.options
      .map((opt) => {
        if (typeof opt === "string") return opt.trim();
        if (opt && typeof opt === "object") {
          const label = typeof opt.label === "string" ? opt.label.trim() : "";
          const desc = typeof opt.description === "string" ? opt.description.trim() : "";
          return label && desc ? `${label} (${desc})` : label || desc;
        }
        return "";
      })
      .filter(Boolean)
    : [];
  const optionsHtml = options.length
    ? `<div class="pending-question-options">${options.map((text) => `<span class="badge badge-info">${escapeHtml(text)}</span>`).join("")}</div>`
    : "";
  return `<div class="pending-question-strip" id="question-${escapeHtml(run.run_id)}" tabindex="-1"><strong>等待主 Agent 回答盘中提问</strong><span>${escapeHtml(`${header}${body}`)}</span>${optionsHtml}</div>`;
}

function renderPendingActions(turns: RunSnapshot[], head: RunSnapshot): string {
  const questions = turns.filter((turn) => turn.pending_question);
  const pending = questions[questions.length - 1];
  // 旧轮的裁决卡保留为历史记录，不重复计入当前线程的待办。
  const count = decisionItems(head).length;
  if (!pending && !count) return "";
  const deadline = pending?.pending_question?.deadline_at;
  const timer = typeof deadline === "number" && Number.isFinite(deadline) && deadline > 0
    ? `<span class="tabular-nums" aria-live="off" data-question-deadline="${deadline}">核对时限中</span>`
    : "<span>时限未知</span>";
  const jump = (anchor: string, label: string) => `<button type="button" class="link-btn" data-jump-pending data-jump-anchor="${escapeHtml(anchor)}">${label}</button>`;
  return `<div class="trace-pending-actions" role="status">
    ${pending ? `${jump(`question-${pending.run_id}`, `待回答 ${questions.length}`)}${timer}${renderMainAgentCopyButton(pending, "question", "复制提醒主对话")}` : ""}
    ${count ? jump(`decision-${head.run_id}`, `待裁决 ${count}`) : ""}
    ${pending ? '<span class="trace-muted">普通插话不能替代业务问题的回答。</span>' : ""}
  </div>`;
}

export interface TraceSlots {
  header: string;
  metrics: string;
  turns: string;
  pendingQ: string;
  tablist: string;
  tabActivity: string;
  jumpRail: string;
  tabPrompt: string;
  tabDiff: string;
  tabControl: string;
  footer: string;
}

// 仅允许当前列表确认归属的轮次参与详情与写操作，不能把旧作用域的快照拼入新组。
export function belongsToTraceGroup(run: RunSnapshot, group: ThreadGroupSummary): boolean {
  const row = group.runs.find((item) => item.run_id === run.run_id);
  if (!row || !run.run_id || !group.thread_group_id) return false;
  if (row.thread_group_id && row.thread_group_id !== group.thread_group_id) return false;
  if (run.thread_group_id && run.thread_group_id !== group.thread_group_id) return false;
  const session = row.parent_session_id || run.parent_session_id || group.parent_session_id;
  return (!group.parent_session_id || group.parent_session_id === session)
    && (!run.parent_session_id || run.parent_session_id === session);
}

export function orderedThreadTurns(
  run: RunSnapshot,
  group: ThreadGroupSummary | null | undefined,
  st: TraceViewState,
): RunSnapshot[] {
  const byId = new Map<string, RunSnapshot>();
  for (const item of group?.runs ?? []) {
    const cached = st.turnDetailsByRunId?.get(item.run_id);
    const sameTurn = cached?.run_id === item.run_id && (!cached.thread_group_id || cached.thread_group_id === group?.thread_group_id)
      && (!cached.parent_session_id || !item.parent_session_id || cached.parent_session_id === item.parent_session_id);
    // 摘要通常没有完整正文。仅在快照同属该轮且不会将终态回滚为运行中时采用详情。
    const useDetail = sameTurn && (item.status === "running" || cached.status !== "running");
    byId.set(item.run_id, useDetail ? { ...item, ...cached } : item);
  }
  const existing = byId.get(run.run_id);
  if (!group || belongsToTraceGroup(run, group)) {
    byId.set(run.run_id, existing ? { ...existing, ...run } : run);
  }
  return [...byId.values()].sort(
    (a, b) =>
      (a.turn_index ?? 999999) - (b.turn_index ?? 999999) ||
      (a.started_at ?? 0) - (b.started_at ?? 0) ||
      a.run_id.localeCompare(b.run_id),
  );
}

export function resolveTurnEvents(
  turn: RunSnapshot,
  activeRunId: string,
  st: TraceViewState,
): { events: TimelineEvent[]; loaded: boolean; loading: boolean } {
  if (turn.run_id === st.timelineRunId) {
    return { events: st.timelineEntries, loaded: true, loading: false };
  }
  const cached = st.turnEventsByRunId?.get(turn.run_id);
  if (cached) {
    return { events: cached, loaded: true, loading: false };
  }
  if (Array.isArray(turn.events)) {
    return {
      events: turn.events.filter((ev) => ev.kind !== "session" && ev.kind !== "turn_done"),
      loaded: true,
      loading: false,
    };
  }
  const loading = Boolean(st.turnLoadingIds?.has(turn.run_id)) || (turn.run_id === activeRunId && !turn.expired);
  return { events: [], loaded: Boolean(turn.expired), loading };
}

export function buildPromptJumpNodes(
  turns: RunSnapshot[],
  activeRunId: string,
  st: TraceViewState,
): PromptJumpNode[] {
  const nodes: PromptJumpNode[] = [];
  for (let idx = 0; idx < turns.length; idx++) {
    const turn = turns[idx];
    const turnNumber = safeTurnNumber(turn.turn_index, idx + 1);
    const prompt = cleanTaskPrompt(turn);
    if (prompt) {
      const actor: "agent" | "user" = (turn.turn_origin ?? turn.origin) === "user" ? "user" : "agent";
      nodes.push({
        anchorId: `prompt-anchor-${turn.run_id}`,
        runId: turn.run_id,
        kind: "prompt",
        actor,
        label: actor === "user" ? "用户" : "主 Agent",
        timeLabel: formatTimeHHMM(turn.started_at),
        summary: summarizeJumpText(prompt, 30),
        turnNumber,
      });
    }
    const { events } = resolveTurnEvents(turn, activeRunId, st);
    const blocks = buildTimelineBlocks(mergeTimelineWithLegacyControls(events, turn));
    for (const blk of blocks) {
      if (blk.type !== "message") continue;
      const wallTs =
        typeof blk.event.wall_ts === "number" && Number.isFinite(blk.event.wall_ts) && blk.event.wall_ts > 0
          ? blk.event.wall_ts
          : typeof turn.started_at === "number" && typeof blk.event.ts === "number"
            ? turn.started_at + blk.event.ts
            : undefined;
      const actor: "agent" | "user" = blk.event.actor === "user" ? "user" : "agent";
      nodes.push({
        anchorId: `prompt-anchor-${turn.run_id}-${blk.id}`,
        runId: turn.run_id,
        kind: "steer",
        actor,
        label: blk.event.kind === "question_answer" ? "应答" : "插话",
        timeLabel: formatTimeHHMM(wallTs),
        summary: summarizeJumpText(typeof blk.event.text === "string" ? blk.event.text : "", 30),
        turnNumber,
      });
    }
  }
  return nodes;
}

export function renderPromptJumpRail(
  nodes: PromptJumpNode[],
  activeAnchor?: string | null,
): string {
  if (nodes.length <= 1) return "";
  const activeId = activeAnchor && nodes.some((n) => n.anchorId === activeAnchor)
    ? activeAnchor
    : nodes[nodes.length - 1].anchorId;
  const ticksHtml = nodes
    .map((node) => {
      const isActive = node.anchorId === activeId;
      const aria = `${node.label}${node.timeLabel ? ` ${node.timeLabel}` : ""}：${node.summary}`;
      return `<button type="button" class="prompt-rail-tick is-${node.actor} is-${node.kind}${isActive ? " is-active" : ""}" data-jump-anchor="${escapeHtml(node.anchorId)}" aria-current="${isActive ? "true" : "false"}" aria-label="${escapeHtml(aria)}" title="${escapeHtml(aria)}"><span class="prompt-rail-bar" aria-hidden="true"></span></button>`;
    })
    .join("");
  const itemsHtml = nodes
    .map((node) => {
      const isActive = node.anchorId === activeId;
      return `<li><button type="button" class="prompt-rail-item is-${node.actor} is-${node.kind}${isActive ? " is-active" : ""}" data-jump-anchor="${escapeHtml(node.anchorId)}" aria-current="${isActive ? "true" : "false"}">
        <span class="prompt-rail-dot is-${node.actor} is-${node.kind}" aria-hidden="true"></span>
        <span class="prompt-rail-meta"><span class="prompt-rail-badge is-${node.actor} is-${node.kind}">${escapeHtml(node.label)}</span>${node.timeLabel ? `<time class="prompt-rail-time tabular-nums">${escapeHtml(node.timeLabel)}</time>` : ""}</span>
        <span class="prompt-rail-summary">${escapeHtml(node.summary)}</span>
      </button></li>`;
    })
    .join("");
  return `<nav class="prompt-jump-rail" aria-label="Prompt 快速定位">
    <div class="prompt-rail-ticks">${ticksHtml}</div>
    <div class="prompt-rail-popover" role="region" aria-label="对话节点预览">
      <div class="prompt-rail-card">
        <div class="prompt-rail-popover-head">对话定位 (${nodes.length})</div>
        <ul class="prompt-rail-list">${itemsHtml}</ul>
      </div>
    </div>
  </nav>`;
}

function renderDetailTurnPicker(turns: RunSnapshot[], selectedTurnId: string): string {
  if (turns.length <= 1) return "";
  const optionsHtml = turns
    .map((turn, idx) => {
      const num = safeTurnNumber(turn.turn_index, idx + 1);
      const who = (turn.turn_origin ?? turn.origin) === "user" ? "用户" : "主 Agent";
      const stamp = formatTimeHHMM(turn.started_at);
      const label = `第 ${num} 轮 (${who}${stamp ? ` / ${stamp}` : ""})`;
      return `<option value="${escapeHtml(turn.run_id)}"${turn.run_id === selectedTurnId ? " selected" : ""}>${escapeHtml(label)}</option>`;
    })
    .join("");
  return `<div class="detail-turn-picker">
    <label class="detail-turn-picker-label">查看轮次</label>
    <select class="detail-turn-select" data-detail-turn-select aria-label="切换查看轮次">${optionsHtml}</select>
  </div>`;
}

function renderTurnSectionHtml(
  turn: RunSnapshot,
  index: number,
  totalTurns: number,
  isHeadTurn: boolean,
  activeRunId: string,
  st: TraceViewState,
  readOnly: boolean,
  compact: boolean,
): string {
  const isLiveHead = turn.run_id === activeRunId;
  const isOlderCompleted = !isHeadTurn && turn.status !== "running";
  const keyPrefix = isLiveHead ? "" : `${turn.run_id}:`;
  const promptText = cleanTaskPrompt(turn);
  const promptOpen = st.promptExpandedIds.has(turn.run_id);
  const { events, loaded, loading } = resolveTurnEvents(turn, activeRunId, st);
  const mergedEvents = mergeTimelineWithLegacyControls(events, turn);
  const filteredEvents = mergedEvents.filter((ev) => !isSchemaNoiseEvent(turn, ev));
  const blocks = buildTimelineBlocks(filteredEvents);
  const flatReply = getFlatHandoffReply(turn);
  const finalReplyText = flatReply || (turn.status !== "running" && typeof turn.result === "string" ? turn.result : "");
  const normalizeText = (value: string) => value.replace(/\s+/g, " ").trim();
  const finalReplyNorm = normalizeText(finalReplyText);
  let duplicateCommentaryIdx = -1;
  if (finalReplyNorm) {
    for (let i = blocks.length - 1; i >= 0; i -= 1) {
      const block = blocks[i];
      if (block.type !== "commentary") continue;
      const commentaryNorm = normalizeText(block.text);
      const commentaryPrefix = commentaryNorm.endsWith("...") ? commentaryNorm.slice(0, -3).trimEnd() : commentaryNorm;
      if (
        commentaryNorm &&
        (commentaryNorm === finalReplyNorm || (commentaryPrefix.length >= 1800 && finalReplyNorm.startsWith(commentaryPrefix)))
      ) {
        duplicateCommentaryIdx = i;
      }
      break;
    }
  }
  let lastGroupIdx = -1;
  for (let i = blocks.length - 1; i >= 0; i--) {
    if (blocks[i].type === "group") {
      lastGroupIdx = i;
      break;
    }
  }

  const rawStepCount = filteredEvents.filter((ev) => !isSteerTimelineEvent(ev)).length;
  const stepCount = Math.max(0, rawStepCount - (duplicateCommentaryIdx >= 0 ? 1 : 0));
  const visibleBlockCount = blocks.length - (duplicateCommentaryIdx >= 0 ? 1 : 0);
  const reportedSteps = typeof turn.completed_commands === "number" && turn.completed_commands > 0 ? turn.completed_commands : 0;
  const summaryStepCount = stepCount > 0 ? stepCount : reportedSteps;
  const turnElapsed =
    typeof turn.duration_sec === "number"
      ? turn.duration_sec
      : typeof turn.elapsed_sec === "number"
        ? turn.elapsed_sec
        : 0;
  const started = diffCount(turn.started_at) ?? 0;
  const liveElapsed = `<span data-trace-elapsed data-started-at="${started}">${started ? "0s" : "--"}</span>`;

  // Older completed turns default-collapse into a single compact line; current/latest turn stays expanded.
  const defaultTraceOpen = !isOlderCompleted;
  const traceOpen = st.traceExpandedOverrides.has(turn.run_id)
    ? st.traceExpandedOverrides.get(turn.run_id)!
    : defaultTraceOpen;

  const railHeading = isOlderCompleted
    ? (traceOpen
      ? escapeHtml(summaryStepCount > 0 ? `已完成 ${summaryStepCount} 步，收起` : "收起本轮步骤")
      : escapeHtml(summaryStepCount > 0 ? `已完成 ${summaryStepCount} 步，展开查看` : (loaded ? "展开本轮步骤" : "查看本轮执行步骤")))
    : turn.status === "running"
      ? `执行中 ${liveElapsed} | ${stepCount} 个步骤`
      : escapeHtml(`用时 ${formatDuration(turnElapsed)} | ${stepCount} 个执行步骤`);

  let lastCommand: CommandEvent | undefined;
  for (let i = events.length - 1; i >= 0; i--) {
    const event = events[i];
    if (event.kind === "command") {
      lastCommand = event as CommandEvent;
      break;
    }
  }
  let lastCommandVisible = false;
  let hasMessages = false;
  const expandedCmdIds = isLiveHead && st.timelineRunId !== turn.run_id ? new Set<string>() : st.expandedCmdIds;
  const stepGroupsHtml = blocks.map((blk, bIdx) => {
    if (bIdx === duplicateCommentaryIdx) return "";
    if (blk.type === "message") {
      hasMessages = true;
      return renderChatMessage(turn, st, blk.id, blk.event);
    }
    if (!traceOpen) return "";
    if (blk.type === "commentary") {
      return `<div class="commentary prose-inline-code">${formatInlineMarkdown(blk.text)}</div>`;
    }
    const { icon, title, hasRunning } = summarizeGroup(blk.events);
    const groupKey = keyPrefix ? `${keyPrefix}${blk.id}` : blk.id;
    const defaultOpen = hasRunning || bIdx === lastGroupIdx || blk.events.length <= 4;
    // 首显后冻结自动展开结果，避免命令完成或新增分组时收起用户正在查看的内容。
    if (!st.groupOpenOverrides.has(groupKey)) st.groupOpenOverrides.set(groupKey, defaultOpen);
    const isOpen = st.groupOpenOverrides.get(groupKey)!;
    if (isOpen && lastCommand && blk.events.includes(lastCommand)) lastCommandVisible = true;
    const innerHtml = isOpen
      ? `<div class="group-rail">${blk.events
          .map((ev, eIdx) => renderStepEvent(ev, eIdx, turn.cwd || ".", expandedCmdIds, keyPrefix))
          .join("")}</div>`
      : "";
    return `<div class="group">
      <button type="button" class="group-header" data-toggle-group="${escapeHtml(groupKey)}" data-current-open="${isOpen ? "1" : "0"}">
        ${icon}<span class="group-header-label">${escapeHtml(title)}</span>${isOpen ? ICONS.chevronDown : ICONS.chevron}
      </button>
      ${innerHtml}
    </div>`;
  }).join("");

  let liveStatusHtml = "";
  if (turn.status === "running") {
    const inFlight = turn.in_flight_command;
    const commandVisible = lastCommandVisible && lastCommand && isCommandInProgress(lastCommand) &&
      (lastCommand.command === inFlight || lastCommand.display_command === inFlight);
    const phaseText = inFlight ? `正在执行: <code>${escapeHtml(inFlight)}</code>`
      : visibleBlockCount > 0 ? `模型推理与整理中（已运行 ${liveElapsed}）`
        : turn.live_phase === "starting" ? "正在启动 Codex 运行时..."
          : `模型推理中（已运行 ${liveElapsed}）`;
    if (!inFlight || !commandVisible) {
      liveStatusHtml = `<div class="rail-live-status${inFlight ? " is-cmd" : ""}"><span class="status-dot is-running" aria-hidden="true"></span><span>${phaseText}</span></div>`;
    }
  }

  const showOlderLoader = isOlderCompleted && traceOpen && loading;
  const railContentHtml = showOlderLoader
    ? `<div class="empty-hint">正在加载本轮执行步骤...</div>`
    : visibleBlockCount > 0 || turn.status === "running"
      ? stepGroupsHtml + liveStatusHtml
      : `<div class="empty-hint">${turn.error && !incompleteHandoff(turn) ? escapeHtml(turn.error) : "暂无中间步骤记录。"}</div>`;

  const showRailToggle = isOlderCompleted
    ? summaryStepCount > 0 || (!loaded && !turn.expired)
    : stepCount > 0 || turn.status === "running";
  const railToggle = showRailToggle
    ? `<button type="button" class="rail-toggle-btn${isOlderCompleted ? " is-compact-turn" : ""}" aria-expanded="${traceOpen}" data-toggle-trace="${escapeHtml(turn.run_id)}" data-current-open="${traceOpen ? "1" : "0"}">
        ${traceOpen ? ICONS.chevronDown : ICONS.chevron}<span>${railHeading}</span>
      </button>`
    : "";
  const execRailHtml = `${!isOlderCompleted && loading ? '<div class="empty-hint">正在加载此任务的执行日志...</div>' : ""}${
    ((isOlderCompleted || !loading) && railToggle) || hasMessages
      ? `<div class="exec-rail">${(!isOlderCompleted && loading) ? "" : railToggle}${
          traceOpen || hasMessages ? `<div class="rail-body${hasMessages || compact ? " trace-chat-flow" : ""}">${
            (!isOlderCompleted && loading) || !traceOpen ? stepGroupsHtml : railContentHtml
          }</div>` : ""
        }</div>`
      : ""
  }`;

  const healthLabel = turn.health === "stalled" ? "输出停滞" : turn.health === "loop_warning" ? "疑似循环" : "";
  const healthBannerHtml = healthLabel
    ? `<div class="health-alert-banner"><strong>${healthLabel}</strong>${turn.health_reason ? `<span>${escapeHtml(turn.health_reason)}</span>` : ""}
        ${turn.status === "running" ? `<span>预警本身不会停止任务；可继续观察，或${readOnly ? "前往活跃监控停止" : "点击底部「停止」"}。</span>` : ""}
      </div>`
    : "";
  const recentErrors = turn.status === "running" && Array.isArray(turn.recent_errors)
    ? turn.recent_errors.filter((error) => typeof error === "string" && error.trim()).slice(-2)
    : [];
  const recentErrorsHtml = recentErrors.length
    ? `<div class="health-alert-banner is-error"><strong>最近报错</strong><ul>${recentErrors.map((error) => `<li title="${escapeHtml(error)}">${escapeHtml(error)}</li>`).join("")}</ul></div>`
    : "";
  const warnHtml = Array.isArray(turn.warnings) && turn.warnings.length > 0
    ? `<div class="banner-warn">${turn.warnings.map((w) => escapeHtml(w)).join("<br/>")}</div>`
    : "";
  const errorBannerHtml =
    turn.error && !incompleteHandoff(turn) && blocks.every((b) => b.type !== "group" || !b.events.some((e) => e.kind === "error"))
      ? `<div class="log-error">${escapeHtml(turn.error)}</div>`
      : "";
  const feedbackHtml = isHeadTurn && st.actionFeedback ? `<div class="banner-ok">${escapeHtml(st.actionFeedback)}</div>` : "";
  const pendingQuestionHtml = renderPendingQuestionStrip(turn);
  const stamp = formatTimeHHMM(turn.started_at);
  const dividerLabel = `${turn.retry_of_run_id ? "重试" : "续聊"}${stamp ? ` / ${stamp}` : ""}`;
  const dividerHtml = index > 0
    ? `<div class="thread-turn-divider" role="separator" aria-label="${escapeHtml(dividerLabel)}"><span>${escapeHtml(dividerLabel)}</span></div>`
    : "";

  const bodyHtml = `${renderDispatchBubble(turn, promptText, promptOpen)}${pendingQuestionHtml}${healthBannerHtml || recentErrorsHtml ? `<div class="trace-alerts">${healthBannerHtml}${recentErrorsHtml}</div>` : ""}${warnHtml}${feedbackHtml}${renderLivePreviews(turn)}${execRailHtml}${errorBannerHtml}${renderDecisionCard(turn, { readOnly })}${renderNativeReview(turn)}${renderHandoffFlat(turn)}`;
  if (totalTurns <= 1) return bodyHtml;
  return `${dividerHtml}<section class="thread-turn-block" data-trace-turn="${escapeHtml(turn.run_id)}" data-turn-index="${safeTurnNumber(turn.turn_index, index + 1)}">${bodyHtml}</section>`;
}

function renderDiffSection(run: RunSnapshot, st: TraceViewState): { diffLabel: string; tabDiff: string; diffHtml: string } {
  const liveDiff = run.live_diff_preview?.trim() ? run.live_diff_preview : "";
  const diffStats = getRunDiffStats(run, liveDiff);
  const diffCounts = renderDiffStats(diffStats);
  const hasChanges = diffStats.files > 0 || Boolean(diffStats.added || diffStats.deleted);
  const diffLabel = hasChanges ? `Diff${diffStats.files ? ` (${diffStats.files})` : ""}${diffCounts ? ` ${diffCounts}` : ""}` : "Diff";
  const live = diffStats.live;
  const showLiveDiff = live && (run.status === "running" || !hasDiffPatch(run) || !diffStats.measured);
  const liveDiffHtml = showLiveDiff ? `<section class="diff-preview-box" aria-label="实时 Diff 预览">
    <div class="diff-preview-actions"><strong>实时 Diff 预览</strong>${renderDiffStats(live)}${live.files ? `<span>${live.files} 个文件</span>` : ""}</div>
    <pre class="diff-preview-pre">${renderDiffLines(liveDiff)}</pre>
  </section>` : "";
  const diffHtml = `${renderReverseHandoff(run, diffStats)}${renderDiffPreviewPanel(run, st.diffPreviewByRunId?.get(run.run_id) ?? { loading: false, error: null, payload: null, expanded: false })}${liveDiffHtml}`;
  const tabDiff = diffHtml || `<div class="trace-muted">${run.mode === "read-only" ? "只读模式，暂无实测 Diff。" : "暂无实测 Diff。"}</div>`;
  return { diffLabel, tabDiff, diffHtml };
}

function renderPromptTabCard(run: RunSnapshot, compact: boolean, promptOpen: boolean): string {
  const promptBodyText = cleanTaskPrompt(run);
  if (!promptBodyText) return "";
  const promptSummary = extractSmartPromptSummary(promptBodyText);
  const contextFilesHtml = Array.isArray(run.context_files) && run.context_files.length > 0
    ? `<div class="prompt-context-files"><span>参考文件 (${run.context_files.length}):</span>${run.context_files.map((file) => file.startsWith("artifact:") ? `<span class="context-file-chip is-artifact">${escapeHtml(file)}</span>` : `<button type="button" class="file-link context-file-chip" data-open-file="${escapeHtml(file)}">${escapeHtml(shortFileName(file, run.cwd || "."))}</button>`).join("")}</div>`
    : "";
  return `<div class="prompt-card">
    <div class="prompt-card-head">
      <span class="prompt-card-title">${(run.turn_origin ?? run.origin) === "user" ? "用户消息" : "派发任务指令"}</span>
      <div class="prompt-card-actions">
        ${compact ? `<button type="button" class="link-btn" data-copy="${escapeHtml(promptBodyText)}">复制</button>` : ""}
        ${compact ? "" : `<button type="button" class="link-btn" data-toggle-prompt="${escapeHtml(run.run_id)}">${promptOpen ? "收起" : "展开全文"}</button>`}
      </div>
    </div>
    <div class="prompt-card-body${promptOpen || compact ? " is-expanded" : ""}">${escapeHtml(promptOpen || compact ? promptBodyText : (promptSummary?.headline ?? promptBodyText))}</div>${contextFilesHtml}
  </div>`;
}

function buildTraceParts(
  run: RunSnapshot,
  st: TraceViewState,
  opts: TraceRenderOptions = {},
): TraceSlots & {
  readOnly: boolean;
  compact: boolean;
  activeDetailTab: "activity" | "prompt" | "diff" | "control";
  nonCompactScrollBody: string;
} {
  const readOnly = Boolean(opts.readOnly);
  const compact = Boolean(opts.compact);
  const activeDetailTab = opts.activeDetailTab ?? "activity";
  const group = opts.group;
  if (group && !belongsToTraceGroup(run, group)) {
    return {
      readOnly, compact, activeDetailTab, nonCompactScrollBody: "",
      header: '<div class="empty-hint">正在核对当前会话和线程，请稍候。</div>',
      metrics: "", turns: "", pendingQ: "", tablist: "", tabActivity: "", jumpRail: "",
      tabPrompt: "", tabDiff: "", tabControl: "", footer: "",
    };
  }
  const roleText = getRunRole(run);
  const schemaFallback = isSchemaOnlyHandoffFallback(run);
  const statusMeta = schemaFallback ? { label: "未附 JSON", badgeClass: "badge-warn" } : getRunStatusMeta(run.status);
  const statusClass = schemaFallback ? "status-dot is-blocked" : statusDotClass(run.status);
  const modelLabel = run.observed?.model || run.model || run.effective?.model || "默认模型";
  const effortLabel = run.observed?.effort || run.effort || run.effective?.effort || "";
  const storage = persistenceMeta(run, group, st.retentionHours);
  const provOpen = st.provenanceExpandedIds.has(run.run_id);

  const timeoutAt = run.status === "running" && diffCount(run.started_at) && diffCount(run.timeout_sec)
    ? run.started_at! + run.timeout_sec! : null;

  const hasObserved = Boolean(run.observed?.model || run.observed?.effort);
  const observedText = hasObserved
    ? `${run.observed?.model || "未知"} / ${run.observed?.effort || "未知"}`
    : "CLI --json 未回传";

  const reqText = `${run.requested?.model || "默认"} / ${run.requested?.effort || "默认"}`;
  const effText = `${run.effective?.model || run.model || "默认"} / ${run.effective?.effort || run.effort || "默认"}`;

  const homeMode = run.codex_home_mode === "private" ? "插件私有目录 (隔离不污染个人 Codex Desktop)"
    : run.codex_home_mode === "shared" ? "共享个人 Codex 目录"
      : run.codex_home_mode === "temporary" ? "临时无痕 (--ephemeral)" : run.codex_home_mode;
  const provenanceBodyHtml = `<div class="prov-drawer">
        <div>所属大会话: <span class="prov-val">${escapeHtml(run.parent_session_title || run.parent_session_id || "当前会话")}</span></div>
        <div>运行 ID: <code>${escapeHtml(run.run_id)}</code></div>
        <div>线程组: <code>${escapeHtml(group?.thread_group_id || runThreadId(run))}</code> (第 ${escapeHtml(String(safeTurnNumber(run.turn_index, 1)))} 轮)</div>
        ${homeMode ? `<div>Codex 存储: <span class="prov-val">${escapeHtml(homeMode)}</span></div>` : ""}
        ${run.persist_fallback_reason ? `<div class="prov-full banner-warn">持久化降级: ${escapeHtml(run.persist_fallback_reason)}</div>` : ""}
        ${run.retry_of_run_id ? `<div>重试自: <code>${escapeHtml(run.retry_of_run_id)}</code></div>` : ""}
        ${run.forked_from_run_id ? `<div>分叉自: <code>${escapeHtml(run.forked_from_run_id)}</code></div>` : ""}
        ${run.cloned_from_run_id ? `<div>新建自: <code>${escapeHtml(run.cloned_from_run_id)}</code></div>` : ""}
        ${run.images?.length ? `<div class="prov-full">图片附件<ul>${run.images.map((image) => `<li>${escapeHtml(image.name)}: <code>${escapeHtml(image.path)}</code></li>`).join("")}</ul></div>` : ""}
        <div>请求参数: <span class="prov-val">${escapeHtml(reqText)}</span></div>
        <div>实际生效: <span class="prov-val">${escapeHtml(effText)}</span></div>
        <div>实测模型: <span class="prov-val">${escapeHtml(observedText)}</span></div>
        <div>会话模式: <span class="prov-val">${run.persist ? "持久化恢复模式 (persist=true)" : "--ephemeral --thread-source subagent"}</span></div>
        <div>权限沙箱: <span class="prov-val">${escapeHtml(run.mode)} (${escapeHtml(run.config_mode || "isolated")})</span></div>
        <div>留存策略: <span class="prov-val">${escapeHtml(storage.label)}</span></div>
        ${
          typeof run.timeout_sec === "number" && run.timeout_sec > 0
            ? `<div>超时限制: <span class="prov-val">${escapeHtml(formatDuration(run.timeout_sec))}${timeoutAt !== null ? ` (<span data-timeout-at="${timeoutAt}">核对超时时限中</span>)` : ""}</span></div>`
            : ""
        }
        ${
          run.worktree?.cleanup_command
            ? `<div class="prov-full">Worktree 清理: <button type="button" class="btn btn-sm" data-copy="${escapeHtml(run.worktree.cleanup_command)}">复制清理命令</button></div>`
            : ""
        }
      </div>`;
  const provenanceHtml = provOpen ? provenanceBodyHtml : "";

  const transportBadge = run.transport_state === "reconciling"
    ? `<span class="badge badge-warn">正在重连核对</span>`
    : run.transport_state === "lost"
      ? `<span class="badge badge-err">连接已断开</span>`
      : "";
  const worktreeChip = run.worktree?.branch
    ? `<button type="button" class="wt-chip" data-copy="${escapeHtml(run.worktree.branch)}" title="点击复制 Worktree 分支">wt: ${escapeHtml(run.worktree.branch)}</button>`
    : "";
  const forkLink = run.forked_from_run_id
    ? `<button type="button" class="link-btn" data-jump-fork-source="${escapeHtml(run.forked_from_run_id)}">分叉自 ${escapeHtml(shortFileName(run.forked_from_run_id, run.cwd || "."))}</button>`
    : "";

  const infoPopoverId = `trace-info-pop-${escapeHtml(run.run_id)}`;
  const infoPopoverHtml = compact
    ? `<div id="${infoPopoverId}" class="trace-info-popover" popover="auto" data-popover-anchor>
        <div class="trace-info-popover-head">
          <strong>任务详情与留存信息</strong>
          ${renderPersistenceBadge(run, group, st.retentionHours)}
        </div>
        <div class="trace-info-badges">
          <span class="badge badge-info">${escapeHtml(roleText)}</span>
          ${transportBadge}
          ${worktreeChip}
          ${forkLink}
        </div>
        ${provenanceBodyHtml}
      </div>`
    : "";
  const ctxBarHtml = `<div class="trace-ctx-bar${compact ? " is-compact" : ""}">
    <div class="trace-ctx-row trace-ctx-primary">
      <div class="trace-ctx-primary-left">
        ${compact && !readOnly && !opts.inline ? `<button type="button" id="detail-back-overview-btn" class="trace-back-btn" data-monitor-view="overview" aria-label="返回任务列表">← 列表</button>` : ""}
        <span class="${statusClass}" aria-hidden="true"></span>
        ${run.status !== "running" ? `<span class="badge ${statusMeta.badgeClass}">${escapeHtml(statusMeta.label)}</span>` : ""}
        <span class="badge ${run.mode === "read-only" ? "badge-mode-ro" : "badge-mode-rw"}">${run.mode === "read-only" ? "只读" : "可写"}</span>
        <span class="trace-model-name" title="${escapeHtml(modelLabel)}">${escapeHtml(modelLabel)}</span>
        ${effortLabel ? `<span class="trace-muted">(${escapeHtml(effortLabel)})</span>` : ""}
        ${compact ? transportBadge : ""}
      </div>
      <div class="trace-ctx-right">
        ${compact ? `<button type="button" class="icon-btn trace-info-trigger" popovertarget="${infoPopoverId}" aria-controls="${infoPopoverId}" aria-expanded="false" data-popover-anchor aria-label="任务详情与留存信息" title="任务详情与留存信息">ℹ</button>` : `<button type="button" class="btn btn-sm" data-toggle-prov="${escapeHtml(run.run_id)}">${provOpen ? "收起详情" : "详情"}</button>`}
      </div>
    </div>
    ${compact ? "" : `<div class="trace-ctx-meta">
        <span class="badge badge-info">${escapeHtml(roleText)}</span>
        ${transportBadge}
        ${worktreeChip}
        ${forkLink}
        ${renderPersistenceBadge(run, group, st.retentionHours)}
    </div>`}
    ${run.status === "running" && run.in_flight_command
      ? `<div class="trace-in-flight trace-muted" title="${escapeHtml(run.in_flight_command)}">正在执行: <code>${escapeHtml(run.in_flight_command)}</code></div>`
      : ""}
    ${compact ? "" : provenanceHtml}
  </div>${infoPopoverHtml}`;

  const orderedTurns = orderedThreadTurns(run, group, st);
  const detailTurn = orderedTurns.find((t) => t.run_id === st.detailInspectTurnId) ?? orderedTurns[orderedTurns.length - 1] ?? run;
  const detailTurnPickerHtml = renderDetailTurnPicker(orderedTurns, detailTurn.run_id);
  const promptCardHtml = renderPromptTabCard(detailTurn, compact, st.promptExpandedIds.has(detailTurn.run_id));
  const jumpNodes = buildPromptJumpNodes(orderedTurns, run.run_id, st);
  const jumpRailHtml = renderPromptJumpRail(jumpNodes, st.activeJumpAnchor);
  const continuousTurnsHtml = orderedTurns
    .map((turn, idx) =>
      renderTurnSectionHtml(turn, idx, orderedTurns.length, idx === orderedTurns.length - 1, run.run_id, st, readOnly, compact),
    )
    .join("");
  const activityHtml = orderedTurns.length > 1
    ? `<div class="thread-continuous-flow">${continuousTurnsHtml}</div>`
    : continuousTurnsHtml;

  const reviewButton = st.canSendMessage
    ? `<button type="button" class="btn btn-sm" id="send-review-msg-btn">发给主 Agent 复核</button>`
    : "";

  const runId = escapeHtml(run.run_id);
  const head = group ? groupHead(group) : run;
  const showRetry = !opts.inline && canRetry(run, group);
  const retryTip = run.mode === "write" ? "按冻结参数开启新线程和新工作树，不续接原线程"
    : "按冻结参数开启新线程，不续接原线程";
  const retryButton = showRetry ? `<button type="button" class="btn btn-sm" data-retry-run="${runId}" title="${retryTip}"${st.retrySending ? " disabled" : ""}>新任务重试</button>` : "";
  const pinAction = opts.inline ? "" : renderPinAction(run, group, st);
  const destroyAction = opts.inline ? { button: "", confirm: "" } : renderDestroyAction(run, group, st, false);
  const confirmationHtml = showRetry && st.pendingWriteRetryRunId === run.run_id ? `<div class="trace-action-note banner-warn" role="group" aria-label="确认可写重试">
    <span>可写重试将在 Git 仓库创建新的独立 Worktree 分支，不覆盖旧目录。非 Git 工作目录不支持可写重试。</span>
    <button type="button" class="btn btn-sm btn-primary" data-confirm-retry-run="${runId}"${st.retrySending ? " disabled" : ""}>确认新任务重试</button>
    <button type="button" class="btn btn-sm" data-cancel-retry-run="${runId}">取消</button>
  </div>` : "";
  const failure = st.transitionFeedback?.runId === run.run_id ? st.transitionFeedback : null;
  const lateTurn = !readOnly && !opts.inline && failure?.reasonCode === "turn_already_completed";
  const receiptStyle = failure?.disposition === "accepted" ? 'class="trace-action-note banner-ok" role="status"'
    : 'class="trace-action-note banner-warn" role="alert"';
  const receipt = failure ? `<span>${escapeHtml(failure.error)}</span>` : "";
  const retryAsNext = lateTurn ? `<button type="button" class="btn btn-primary btn-sm" data-send-next-turn="${runId}"${st.followupSending ? " disabled" : ""}>作为下一轮发送</button>` : "";
  const auditReceiptHtml = compact && (failure?.disposition != null || lateTurn) ? `<div ${receiptStyle}>${receipt}</div>` : "";
  const headFeedback = head.run_id !== run.run_id ? st.getTransitionFeedback?.(head.run_id) ?? st.transitionFeedback : null;
  const olderTurnNotice = !readOnly && !opts.inline
    && headFeedback?.runId === head.run_id && headFeedback.reasonCode === "turn_already_completed"
    ? `<div class="trace-action-note banner-warn" role="alert"><span>最新轮的插话未送达。</span><button type="button" class="link-btn" data-select-turn="${escapeHtml(head.run_id)}">切回最新轮处理</button></div>` : "";
  const pendingFeedbackHtml = `${olderTurnNotice}${failure && (!compact || failure.disposition !== "accepted" || lateTurn)
    ? `<div ${receiptStyle} data-control-feedback>${receipt}${retryAsNext}</div>` : ""}`;

  const moreId = `trace-more-pop-${runId}`;
  const renderMoreMenu = (itemsHtml: string, dangerHtml = "") => {
    if (!itemsHtml && !dangerHtml) return "";
    return `<div class="trace-compact-overflow">
      <button type="button" class="icon-btn" popovertarget="${moreId}" aria-controls="${moreId}" aria-expanded="false" data-popover-anchor aria-label="更多任务操作" title="更多任务操作">⋯</button>
      <div id="${moreId}" class="trace-more-popover" popover="auto">
        ${itemsHtml}
        ${itemsHtml && dangerHtml ? `<hr class="trace-more-divider" />` : ""}
        ${dangerHtml}
      </div>
    </div>`;
  };

  let footerHtml = "";
  if (readOnly) {
    const actionBtn = run.closed && !run.expired
      ? `<button type="button" class="btn btn-primary btn-sm" data-reopen-run="${runId}">恢复到活跃标签栏</button>`
      : !run.closed ? `<button type="button" class="btn btn-sm" data-jump-active="${runId}">前往活跃标签</button>` : "";
    footerHtml = `<div class="trace-footer">
      <div class="trace-footer-actions trace-footer-actions-split"><div class="trace-footer-safe">${actionBtn}${retryButton}${pinAction}</div>${destroyAction.button ? `<div class="trace-footer-danger">${destroyAction.button}</div>` : ""}</div>${destroyAction.confirm}${confirmationHtml}</div>`;
  } else if (run.status === "running") {
    const canControl = !run.closed && !run.expired && (!group || (!group.closed && group.head_run_id === run.run_id
      && group.runs.some((item) => item.run_id === run.run_id && item.status === "running" && !item.closed && !item.expired)));
    const canSteer = canControl && st.isSidecarSurface === true && run.can_steer_live === true && Boolean(run.active_turn_id);
    const steerPlaceholder = run.ephemeral_broker
      ? "执行中，发送将实时插话（临时线程）..."
      : "执行中，发送将实时插话...";
    const runningTroubleshootBtn = run.health && run.health !== "healthy"
      ? renderMainAgentCopyButton(run, "troubleshoot", "复制回主对话")
      : "";
    const moreMenu = compact && !opts.inline ? renderMoreMenu(`${pinAction}${runningTroubleshootBtn}`) : "";
    const unavailableReason = !canControl ? "当前轮次已变化，请刷新核对最新任务。"
      : !st.isSidecarSurface ? "当前面板不支持实时插话，请打开 Sidecar 工作台。"
      : run.can_steer_live === true && !run.active_turn_id
        ? "正在等待当前轮次就绪，稍后可实时插话..."
        : run.steer_unavailable_reason || (run.backend === "broker" ? "当前运行在回退通道，暂不可实时插话" : "当前任务运行在标准执行通道，完成后可继续对话");
    const steerUnavailable = !opts.inline && !canSteer
      ? `<div class="trace-muted live-steer-unavailable">${escapeHtml(unavailableReason)}</div>` : "";
    const stopLabel = st.stopPending ? "停止中..." : st.stopConfirm ? "确认停止" : st.stopUnconfirmed ? "重试停止" : "停止";
    const stopButton = `<button type="button" class="btn btn-danger btn-sm" id="stop-run-btn" data-stop-run="${runId}"${!canControl || st.stopPending ? " disabled" : ""}>${stopLabel}</button>`;
    const stopNotice = canControl && st.stopUnconfirmed ? `<div class="trace-action-note banner-warn stop-unconfirmed" role="alert">
      <span>停止未确认，请刷新核对或重试。</span>
      <button type="button" class="btn btn-sm" id="refresh-stop-btn" data-stop-run="${runId}">刷新核对</button>
      ${st.canForceStop && st.isSidecarSurface ? `<span>强制结束 Broker 会影响其他运行中的任务。</span>
        <button type="button" class="btn btn-danger btn-sm" id="force-stop-broker-btn" data-stop-run="${runId}"${st.stopPending ? " disabled" : ""}>${st.forceStopConfirm ? "确认强制结束 Broker" : "强制结束 Broker"}</button>` : ""}
    </div>` : "";
    const steerInput = `<input id="steer-prompt" type="text" maxlength="4096" data-steer-input="${runId}" aria-label="盘中插话" placeholder="${steerPlaceholder}"${st.steerSending || st.followupSending ? " readonly" : ""} />`;
    const steerSubmit = `<button type="submit" id="steer-submit-btn" class="btn btn-steer btn-sm"${st.steerSending || st.followupSending || lateTurn || st.stopPending ? " disabled" : ""}>${st.steerSending ? "发送中..." : "盘中插话"}</button>`;
    // 提交在 DOM 中紧跟输入框；停止按钮仅在视觉上排到左端，避免 Tab 误停。
    const steerForm = !opts.inline && canSteer
      ? (compact
        ? `<form class="trace-footer-form steer-form trace-composer is-steer" data-steer-form="${runId}">
            <div class="trace-composer-input-row">${steerInput}</div>
            <div class="trace-composer-toolbar">
              ${steerSubmit}${moreMenu}${stopButton}
              <span class="trace-composer-hint"><span class="status-dot is-running" aria-hidden="true"></span>${run.ephemeral_broker ? "临时线程" : "运行中"}</span>
            </div>
          </form>`
        : `<form class="trace-footer-form steer-form" data-steer-form="${runId}">${steerInput}${steerSubmit}</form>`)
      : steerUnavailable;
    footerHtml = compact && !opts.inline
      ? `<div class="trace-footer trace-footer-compact">
          ${stopNotice}
          ${canSteer ? steerForm : `<div class="trace-compact-bar">${stopButton}${steerUnavailable}${moreMenu}</div>`}
        </div>`
      : `<div class="trace-footer">
          ${stopNotice}${steerForm}
          <div class="trace-footer-status"><span class="status-dot is-running" aria-hidden="true"></span><span>已运行 <span data-live-started-at="${diffCount(run.started_at) ?? 0}">0s</span></span></div>
          <div class="trace-footer-actions trace-footer-actions-split"><div class="trace-footer-safe">${pinAction}${runningTroubleshootBtn}</div><div class="trace-footer-danger">${stopButton}</div></div>
        </div>`;
  } else {
    const draft = st.followupDrafts.get(runThreadId(run));
    const images = draft?.images ?? [];
    const sending = st.followupSending || st.steerSending ? " disabled" : "";
    const readOnlyDraft = sending ? " readonly" : "";
    const attachDisabled = st.followupSending || st.steerSending || images.length >= MAX_RUN_IMAGES ? " disabled" : "";
    const canArchive = !run.closed && !run.expired && (!group || !groupRunning(group));
    const closeTabBtn = canArchive ? `<button type="button" class="btn btn-sm" data-close-run="${escapeHtml(head.run_id)}">关闭标签</button>` : "";
    const troubleshootBtn = (run.status === "error" || run.status === "blocked" || run.status === "partial")
      ? renderMainAgentCopyButton(run, "troubleshoot", "复制回主对话")
      : "";
    const followupAvailable = !opts.inline && canFollowup(run, group);
    const moreMenu = compact && !opts.inline
      ? renderMoreMenu(
          `${followupAvailable ? retryButton : ""}${pinAction}${reviewButton}${troubleshootBtn}${closeTabBtn}`,
          destroyAction.button,
        )
      : "";
    const attachmentFieldHtml = draft?.imagesOpen ? `<div class="attachment-field">
        <div class="image-path-row"><input id="followup-image-input" type="text" spellcheck="false" aria-label="本地图片路径" aria-describedby="followup-image-note" data-followup-image-input="${runId}"${readOnlyDraft}${images.length >= MAX_RUN_IMAGES ? " disabled" : ""} />
        <button type="button" id="followup-add-image" class="btn btn-sm"${attachDisabled}>添加</button></div>
        <span id="followup-image-note" class="trace-muted">本地 PNG/JPEG 路径将在执行机读取并发送给当前 Provider（最多 ${MAX_RUN_IMAGES} 张）</span>
        ${renderImagePathChips(images, st.followupSending)}
      </div>` : "";
    const brokerNotice = followupAvailable && run.reason_code === "broker_offline" && run.session_id?.trim()
      ? `<div class="trace-action-note banner-warn" role="alert"><span>Broker 已断线，本轮不会自动续跑。发送新消息可在同一线程继续。</span><button type="button" class="btn btn-primary btn-sm" data-resume-conversation="${runId}"${sending}>继续上次对话</button></div>`
      : "";
    const turnEndedNotice = followupAvailable && typeof st.turnEndedNoticeTurnIndex === "number"
      ? `<div class="trace-action-note banner-warn trace-turn-ended-notice" role="status" data-turn-ended-notice="${runId}"><span>本轮刚结束，继续发送将直接接着对话。</span><button type="button" class="link-btn" data-dismiss-turn-ended="${escapeHtml(runThreadId(run))}">知道了</button></div>`
      : "";
    const followupForm = followupAvailable
      ? (compact
        ? `<form class="trace-footer-form followup-form trace-composer" data-followup-form="${runId}">
            <div class="trace-composer-input-row">
              <input id="followup-prompt" type="text" data-followup-input="${runId}" aria-label="继续在此线程对话" placeholder="继续在此线程对话..."${readOnlyDraft} />
            </div>
            ${attachmentFieldHtml}
            <div class="trace-composer-toolbar">
              <div class="trace-composer-tools">
                <button type="button" id="followup-toggle-images" class="btn btn-sm trace-composer-ghost" aria-expanded="${Boolean(draft?.imagesOpen)}"${sending}>+ 图片${images.length ? ` (${images.length})` : ""}</button>
              </div>
              <div class="trace-composer-actions">
                ${moreMenu}
                <button type="submit" id="followup-submit-btn" class="btn btn-primary btn-sm"${sending}>${st.followupSending ? "发送中..." : "发送"}</button>
              </div>
            </div>
          </form>`
        : `<form class="trace-footer-form followup-form" data-followup-form="${runId}">
            <input id="followup-prompt" type="text" data-followup-input="${runId}" aria-label="继续在此线程对话" placeholder="继续在此线程对话..."${readOnlyDraft} />
            <button type="button" id="followup-toggle-images" class="btn btn-sm" aria-expanded="${Boolean(draft?.imagesOpen)}"${sending}>+ 图片${images.length ? ` (${images.length})` : ""}</button>
            <button type="submit" id="followup-submit-btn" class="btn btn-primary btn-sm"${sending}>${st.followupSending ? "发送中..." : "发送"}</button>
            ${attachmentFieldHtml}
          </form>`)
      : "";
    const headHint = !opts.inline && !olderTurnNotice && head.run_id !== run.run_id && canFollowup(head, group)
      ? `<div class="trace-action-note"><span class="trace-muted">当前查看较早轮次。</span><button type="button" class="link-btn" data-select-turn="${escapeHtml(head.run_id)}">切到最新轮同线程继续</button></div>` : "";
    const statusDesc = !followupForm && !headHint && !olderTurnNotice
      ? `<span class="trace-muted">${run.persist ? "此轮不可续聊" : "会话不可续聊"}</span>` : "";
    footerHtml = compact && !opts.inline
      ? `<div class="trace-footer trace-footer-compact">${brokerNotice}${turnEndedNotice}${headHint}${destroyAction.confirm}${confirmationHtml}
          ${followupForm || `<div class="trace-compact-bar"><div class="trace-compact-fallback">${statusDesc}${retryButton}</div>${moreMenu}</div>`}
        </div>`
      : `<div class="trace-footer">${brokerNotice}${turnEndedNotice}${followupForm}${headHint}${destroyAction.confirm}${confirmationHtml}${statusDesc}
          <div class="trace-footer-actions trace-footer-actions-split"><div class="trace-footer-safe">${retryButton}${pinAction}${reviewButton}${troubleshootBtn}
            ${closeTabBtn}
          </div>${destroyAction.button ? `<div class="trace-footer-danger">${destroyAction.button}</div>` : ""}</div>
        </div>`;
  }

  const { diffLabel, tabDiff, diffHtml } = renderDiffSection(detailTurn, st);
  const pendingQuestionHtml = renderPendingActions(orderedTurns, orderedTurns.find((turn) => turn.run_id === head.run_id) ?? head);
  const totalControlCount = orderedTurns.reduce((sum, turn) => sum + (turn.control_events?.length ?? 0), 0);
  const controlBodyHtml = `${detailTurn.run_id === run.run_id ? auditReceiptHtml : ""}${renderControlEvents(detailTurn, st)}`;
  const tablistHtml = ([
    ["activity", "动态"],
    ["prompt", "指令"],
    ["diff", diffLabel],
    ["control", `控制${totalControlCount ? ` (${totalControlCount})` : ""}${auditReceiptHtml && failure?.disposition !== "accepted" ? ' <span class="badge badge-warn" aria-label="有待查看的控制反馈">!</span>' : ""}`],
  ] as const).map(([key, label]) => `<button type="button" role="tab" class="detail-tab" data-detail-tab="${key}" aria-selected="${activeDetailTab === key ? "true" : "false"}" aria-controls="detail-panel-${key}">${label}</button>`).join("");

  const nonCompactScrollBody = `${activityHtml}${renderControlEvents(run, st)}${diffHtml}`;

  return {
    readOnly,
    compact,
    activeDetailTab,
    nonCompactScrollBody,
    header: ctxBarHtml,
    metrics: renderMetricStrip(run, group, compact),
    turns: renderTurnStrip(group, run.run_id, readOnly),
    pendingQ: pendingQuestionHtml + pendingFeedbackHtml,
    tablist: tablistHtml,
    tabActivity: activityHtml,
    jumpRail: jumpRailHtml,
    tabPrompt: `${detailTurnPickerHtml}${promptCardHtml || `<div class="trace-muted">暂无任务正文。</div>`}`,
    tabDiff: `${detailTurnPickerHtml}${tabDiff}`,
    tabControl: `${detailTurnPickerHtml}${controlBodyHtml || `<div class="trace-muted">暂无控制记录。</div>`}`,
    footer: footerHtml,
  };
}

/**
 * Stable slot contract for incremental monitor patching. Callers can retain the
 * shell and replace only the slot whose HTML changed.
 */
export function renderTraceSlots(
  run: RunSnapshot,
  st: TraceViewState,
  opts: TraceRenderOptions = {},
): TraceSlots {
  const { header, metrics, turns, pendingQ, tablist, tabActivity, jumpRail, tabPrompt, tabDiff, tabControl, footer } =
    buildTraceParts(run, st, { ...opts, compact: true });
  return { header, metrics, turns, pendingQ, tablist, tabActivity, jumpRail, tabPrompt, tabDiff, tabControl, footer };
}

export function renderTraceView(
  run: RunSnapshot,
  st: TraceViewState,
  opts: TraceRenderOptions = {},
): string {
  const parts = buildTraceParts(run, st, opts);
  const { readOnly, compact, activeDetailTab, nonCompactScrollBody, ...slots } = parts;
  const threadGroupId = escapeHtml(opts.group?.thread_group_id || runThreadId(run));
  const jumpLatest = !readOnly
    ? `<button type="button" class="jump-circle-btn" id="jump-latest-btn" aria-label="回到底部" title="回到底部" style="display:${!st.userPinnedToBottom ? "inline-flex" : "none"}">${ICONS.arrowDown}</button>`
    : "";
  if (compact) {
    st.onTraceSlots?.(slots);
    return `<div class="trace-shell trace-shell-compact" data-trace-run="${escapeHtml(run.run_id)}" data-trace-group="${threadGroupId}" data-trace-mode="${readOnly ? "history" : "monitor"}">
      <div data-trace-slot="header">${parts.header}</div>
      <div data-trace-slot="metrics">${parts.metrics}</div>
      <div data-trace-slot="turns">${parts.turns}</div>
      <div data-trace-slot="pendingQ">${parts.pendingQ}</div>
      <div class="detail-tablist" role="tablist" aria-label="任务详情分区" data-trace-slot="tablist">${parts.tablist}</div>
      <div class="detail-tab-panels">
        <section id="detail-panel-activity" role="tabpanel" data-detail-panel="activity"${activeDetailTab === "activity" ? "" : ` hidden="until-found"`}><div class="detail-tab-inner detail-tab-inner-activity"><div class="trace-activity-stage${parts.jumpRail ? " has-jump-rail" : ""}"><div class="jump-rail-slot" data-trace-slot="jumpRail">${parts.jumpRail}</div><div class="trace-scroll custom-scroll" id="timeline-box" role="region" aria-label="同线程连续对话流" tabindex="0" data-trace-slot="tabActivity">${parts.tabActivity}</div>${jumpLatest}</div></div></section>
        <section id="detail-panel-prompt" role="tabpanel" data-detail-panel="prompt"${activeDetailTab === "prompt" ? "" : ` hidden="until-found"`}><div class="detail-tab-inner" data-trace-slot="tabPrompt">${parts.tabPrompt}</div></section>
        <section id="detail-panel-diff" role="tabpanel" data-detail-panel="diff"${activeDetailTab === "diff" ? "" : ` hidden="until-found"`}><div class="detail-tab-inner" data-trace-slot="tabDiff">${parts.tabDiff}</div></section>
        <section id="detail-panel-control" role="tabpanel" data-detail-panel="control"${activeDetailTab === "control" ? "" : ` hidden="until-found"`}><div class="detail-tab-inner" data-trace-slot="tabControl">${parts.tabControl}</div></section>
      </div>
      <div data-trace-slot="footer">${parts.footer}</div>
    </div>`;
  }
  return `<div class="trace-shell" data-trace-run="${escapeHtml(run.run_id)}" data-trace-group="${threadGroupId}" data-trace-mode="${readOnly ? "history" : "monitor"}">
    ${parts.header}
    ${parts.metrics}
    ${parts.turns}
    ${parts.pendingQ}
    <div class="trace-scroll-wrap trace-activity-stage${parts.jumpRail ? " has-jump-rail" : ""}">
      <div class="jump-rail-slot">${parts.jumpRail}</div>
      <div class="trace-scroll custom-scroll" id="timeline-box" role="region" aria-label="同线程连续对话流" tabindex="0">${nonCompactScrollBody}</div>
      ${jumpLatest}
    </div>
    ${parts.footer}
  </div>`;
}
