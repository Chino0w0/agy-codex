import type { CommandEvent, ErrorEvent, FileChangeEvent, RunSnapshot, ThreadGroupSummary, TimelineEvent } from "../types";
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
  followupDrafts: Map<string, FollowupDraft>;
  retrySending: boolean;
  destroyFromList: boolean;
  pendingDestroyRunId: string | null;
  lifecycleBusy: boolean;
  pendingWriteRetryRunId: string | null;
  transitionFeedback: TransitionFeedback | null;
  followupSending: boolean;
  steerSending: boolean;
  userPinnedToBottom: boolean;
  canSendMessage: boolean;
  retentionHours: number;
  actionFeedback: string | null;
}

export interface TraceRenderOptions {
  readOnly?: boolean;
  inline?: boolean;
  group?: ThreadGroupSummary | null;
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
): string {
  if (ev.kind === "command") {
    const cmdEv = ev as CommandEvent;
    const id = cmdEv.item_id || `cmd_${idx}`;
    const expanded = expandedCmdIds.has(id);
    const isRunning = cmdEv.status === "in_progress" || cmdEv.exit_code === null;
    const isFailed = typeof cmdEv.exit_code === "number" && cmdEv.exit_code !== 0;
    const cls = classifyCommand(cmdEv);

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
    const outputBody = cmdEv.output
      ? `$ ${cmdEv.command}\n\n${cmdEv.output}`
      : `$ ${cmdEv.command}`;
    const outputHtml = expanded
      ? `<pre class="step-output">${escapeHtml(outputBody)}</pre>`
      : "";

    return `<div class="step-item">
      <button type="button" class="${rowClass}" data-toggle-cmd="${escapeHtml(id)}" title="${escapeHtml(cmdEv.command)}">
        ${leadIcon}${runningDot}<span class="${labelClass}">${escapeHtml(cls.label)}</span>
        ${expanded ? ICONS.chevronDown : ICONS.chevron}
      </button>
      ${outputHtml}
    </div>`;
  }

  if (ev.kind === "file_change") {
    const fcEv = ev as FileChangeEvent;
    const chips = (fcEv.changes || [])
      .map((c) => {
        const name = shortFileName(c.path, cwd);
        return `<button type="button" class="file-link" data-open-file="${escapeHtml(c.path)}" title="在侧边栏打开 ${escapeHtml(c.path)}">${renderKindTag(c.kind)}<span>${escapeHtml(name)}</span></button>`;
      })
      .join("");
    return `<div class="file-row">${chips}</div>`;
  }

  if (ev.kind === "error" || ev.kind === "log") {
    const msg = String((ev as ErrorEvent).message || (ev as ErrorEvent).text || "");
    return `<div class="log-error">${escapeHtml(msg)}</div>`;
  }

  return "";
}

export function renderHandoffFlat(run: RunSnapshot): string {
  const res = run.result;
  if (!res || run.status === "running" || (typeof res === "object" && res.kind === "review")) return "";

  if (typeof res === "string") {
    return `<div class="handoff-flat">
      <div class="handoff-section-label">结果交接</div>
      <div class="handoff-summary prose-inline-code">${formatInlineMarkdown(res)}</div>
    </div>`;
  }

  const summaryHtml = typeof res.summary === "string" && res.summary
    ? `<div class="handoff-summary prose-inline-code">${formatInlineMarkdown(res.summary)}</div>`
    : "";

  const files = Array.isArray(res.changed_files) ? res.changed_files.filter((f) => typeof f === "string" && f.trim()) : [];
  const filesHtml =
    files.length > 0
      ? `<div class="file-row">${files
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
      ? `<div class="verify-list">${checks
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
  if (run.codex_home_mode === "temporary" || run.persist_effective === false) {
    return { label: "临时", badgeClass: "badge-warn", title: run.persist_fallback_reason };
  }
  return { label: formatTtlRemaining(group ?? run, retentionHours), badgeClass: "badge-warn" };
}

export function renderPersistenceBadge(run: RunSnapshot, group?: ThreadGroupSummary | null, retentionHours = 24): string {
  const { label, badgeClass, title } = persistenceMeta(run, group, retentionHours);
  return `<span class="badge persistence-badge ${badgeClass}"${title ? ` title="${escapeHtml(title)}"` : ""}>${escapeHtml(label)}</span>`;
}

function renderReverseHandoff(run: RunSnapshot): string {
  const handoff = run.reverse_handoff;
  if (!handoff) return "";
  let content: string;
  if (handoff.source === "observed_git") {
    content = `<strong>Git 实测改动</strong><span>${handoff.observed_files?.length ?? 0} 个文件</span>
      ${handoff.stats ? `<span class="reverse-handoff-stats">${escapeHtml(handoff.stats.trim().replace(/\s+/g, " "))}</span>` : ""}
      ${handoff.artifact_ref ? `<code class="artifact-ref">${escapeHtml(handoff.artifact_ref)}</code>` : ""}
      ${handoff.truncated ? '<span class="badge badge-warn">已截断</span>' : ""}`;
  } else if (handoff.source === "model_reported") {
    content = `<strong>模型自报改动</strong><span>${handoff.model_reported_files?.length ?? 0} 个文件</span>`;
  } else {
    content = "<strong>未采集改动观测</strong>";
  }
  return `<div class="reverse-handoff-bar" aria-label="改动观测">${content}</div>`;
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

function renderTurnStrip(group: ThreadGroupSummary | null | undefined, activeRunId: string, readOnly: boolean): string {
  if (!group || group.runs.length <= 1) return "";
  return `<nav class="turn-strip custom-scroll" aria-label="查看对话轮次">${group.runs.map((turn, index) => {
    const active = turn.run_id === activeRunId;
    return `<button type="button" class="turn-pill${active ? " is-active" : ""}" ${readOnly ? "data-hselect" : "data-select-turn"}="${escapeHtml(turn.run_id)}" aria-current="${active ? "true" : "false"}">
      <span class="${statusDotClass(turn.status)}" role="img" aria-label="${escapeHtml(getRunStatusMeta(turn.status).label)}"></span>
      第 ${escapeHtml(String(safeTurnNumber(turn.turn_index, index + 1)))} 轮${turn.retry_of_run_id ? "<small>重试</small>" : ""}${turn.run_id === group.head_run_id ? "<small>最新</small>" : ""}
    </button>`;
  }).join("")}</nav>`;
}

export function renderLifecycleActions(run: RunSnapshot, group: ThreadGroupSummary | null | undefined, st: TraceViewState, quick = false): string {
  if (run.expired) return "";
  const rawId = group?.head_run_id ?? run.run_id;
  const id = escapeHtml(rawId);
  const pinned = group?.pinned ?? run.pinned;
  const disabled = st.lifecycleBusy ? " disabled" : "";
  const running = group ? groupRunning(group) : run.status === "running";
  const destroy = running ? "" : st.pendingDestroyRunId === rawId && st.destroyFromList === quick ? `<div class="trace-action-note banner-warn" role="group" aria-label="确认销毁">
    <span>将删除该会话的磁盘日志与私有会话文件，统计数据会保留。</span>
    <button type="button" class="btn btn-sm btn-danger" data-confirm-destroy-run="${id}"${disabled}>确认销毁</button>
    <button type="button" class="btn btn-sm btn-ghost" data-cancel-destroy-run="${id}"${disabled}>取消</button>
  </div>` : `<button type="button" class="btn btn-sm btn-danger" data-destroy-run="${id}" data-destroy-from-list="${quick}"${disabled}>${quick ? "销毁" : "立即销毁"}</button>`;
  return `<button type="button" class="btn btn-sm" data-pin-run="${id}" data-pin-next="${pinned ? 0 : 1}"${disabled}>${pinned ? "取消归档" : "归档保留"}</button>${destroy}`;
}

export function renderMetricStrip(run: RunSnapshot, group?: ThreadGroupSummary | null): string {
  const head = run.run_id === group?.head_run_id ? group : null;
  const rawPct = run.context_usage_pct;
  const pct = typeof rawPct === "number" && Number.isFinite(rawPct) ? Math.min(100, Math.max(0, rawPct)) : null;
  const compact = (n: number | null | undefined) => n == null ? "--" : formatNumber(n);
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
  const cache = usage && hasIn && hasCached && uIn > 0 ? `缓存命中 ${Math.round(uCached / uIn * 100)}%` : "缓存未知";
  const usageParts = [
    hasIn && `输入 ${uIn.toLocaleString()}`,
    hasCached && `缓存 ${uCached.toLocaleString()}`,
    hasOut && `输出 ${uOut.toLocaleString()}`,
  ].filter(Boolean).join(" / ");
  const tokenTip = [usageParts,
    groupTokens != null && `本轮 ${compact(tokens)} / 整组累计 ${compact(groupTokens)}`].filter(Boolean).join(" | ");
  const elapsed = run.duration_sec ?? run.total_duration_sec ?? run.elapsed_sec;
  const started = run.started_at && run.started_at > 0 ? run.started_at : Date.now() / 1000 - (elapsed ?? 0);
  const running = run.status === "running";
  const current = running ? Math.max(0, Date.now() / 1000 - started) : elapsed;
  const cumulative = multi ? group?.total_duration_sec : null;
  return `<div class="metric-strip tabular-nums" aria-label="运行指标">
    <div class="metric-cell"><span>上下文占用</span><strong>${pct == null ? "--" : `${pct}%`}</strong>
      <small>${pct == null ? "未知" : `${compact(run.context_tokens ?? head?.context_tokens)} / ${compact(run.context_window ?? head?.context_window)}`}</small>
      ${pct == null ? "" : `<div class="context-track" role="progressbar" aria-label="上下文占用" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}"><div class="context-fill${pct >= 90 ? " is-critical" : pct >= 75 ? " is-warn" : ""}" style="width:${pct}%"></div></div>`}
    </div>
    <div class="metric-cell" title="${escapeHtml(tokenTip)}"><span>已消耗 Token</span><strong>${compact(tokens)}</strong>
      <small>${cache}${groupTokens != null ? ` | 累计 ${compact(groupTokens)}` : ""}</small>
    </div>
    <div class="metric-cell"><span>工作时长</span><strong${running ? ` id="metric-elapsed-timer" data-started-at="${started}"` : ""}>${current == null ? "--" : formatDuration(current)}</strong>
      <small>${multi ? `第 ${safeTurnNumber(run.turn_index, 1)} 轮${cumulative != null ? ` | <span${running ? ` data-metric-duration-base="${cumulative}"` : ""}>累计 ${formatDuration(cumulative + (running ? current ?? 0 : 0))}</span>` : ""}` : running ? "运行中" : "本轮耗时"}</small>
    </div>
  </div>`;
}

function renderControlEvents(run: RunSnapshot): string {
  const events = run.control_events ?? [];
  if (!events.length) return "";
  const actor = (value: string) => value === "user" ? "用户" : value === "agent" ? "主 Agent" : value;
  const disposition = (value: string) => value === "accepted" ? "已送达" : value === "rejected" ? "已拒绝" : "状态未知";
  const cls = (value: string) => value === "accepted" ? "badge-ok" : value === "rejected" ? "badge-err" : "badge-warn";
  return `<section class="control-events" aria-label="控制事件"><div class="handoff-section-label">控制事件</div>${events.slice(-8).map((event) => `<div class="control-event"><span class="badge badge-info">${escapeHtml(actor(event.actor))}</span><span>${escapeHtml(event.summary || event.kind)}</span><span class="badge ${cls(event.disposition)}">${disposition(event.disposition)}</span>${event.reason_code ? `<code>${escapeHtml(event.reason_code)}</code>` : ""}</div>`).join("")}</section>`;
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
  if (!run.live_diff_preview && !planText) return "";
  return `<section class="live-preview-stack" aria-label="实时预览">${run.live_diff_preview ? `<details data-live-preview="diff"><summary>实时 diff 预览</summary><pre>${escapeHtml(run.live_diff_preview)}</pre></details>` : ""}${planText ? `<details data-live-preview="plan"><summary>实时计划预览</summary><pre>${escapeHtml(planText)}</pre></details>` : ""}</section>`;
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
  return `<div class="pending-question-strip" role="alert"><strong>等待主 Agent 回答盘中提问</strong><span>${escapeHtml(`${header}${body}`)}</span>${optionsHtml}</div>`;
}

export function renderTraceView(
  run: RunSnapshot,
  st: TraceViewState,
  opts: TraceRenderOptions = {},
): string {
  const readOnly = Boolean(opts.readOnly);
  const group = opts.group;
  const elapsedSec =
    typeof run.duration_sec === "number"
      ? run.duration_sec
      : typeof run.elapsed_sec === "number"
        ? run.elapsed_sec
        : 0;

  const roleText = getRunRole(run);
  const statusMeta = getRunStatusMeta(run.status);
  const modelLabel = run.observed?.model || run.model || run.effective?.model || "默认模型";
  const effortLabel = run.observed?.effort || run.effort || run.effective?.effort || "";
  const storage = persistenceMeta(run, group, st.retentionHours);
  const provOpen = st.provenanceExpandedIds.has(run.run_id);
  const promptOpen = st.promptExpandedIds.has(run.run_id);

  const remTimeoutSec =
    run.status === "running" && typeof run.timeout_sec === "number" && run.timeout_sec > 0
      ? Math.max(0, run.remaining_timeout_sec ?? run.timeout_sec - elapsedSec)
      : null;

  // Auto-collapse execution rail when completed cleanly; auto-expand when running/blocked/error/partial
  const defaultTraceOpen =
    run.status === "running" ||
    run.status === "partial" ||
    run.status === "blocked" ||
    run.status === "error" ||
    run.status === "cancelled";
  const traceOpen = st.traceExpandedOverrides.has(run.run_id)
    ? st.traceExpandedOverrides.get(run.run_id)!
    : defaultTraceOpen;

  const hasObserved = Boolean(run.observed?.model || run.observed?.effort);
  const observedText = hasObserved
    ? `${run.observed?.model || "未知"} / ${run.observed?.effort || "未知"}`
    : "CLI --json 未回传";

  const reqText = `${run.requested?.model || "默认"} / ${run.requested?.effort || "默认"}`;
  const effText = `${run.effective?.model || run.model || "默认"} / ${run.effective?.effort || run.effort || "默认"}`;

  const homeMode = run.codex_home_mode === "private" ? "插件私有目录 (隔离不污染个人 Codex Desktop)"
    : run.codex_home_mode === "shared" ? "共享个人 Codex 目录"
      : run.codex_home_mode === "temporary" ? "临时无痕 (--ephemeral)" : run.codex_home_mode;
  const provenanceHtml = provOpen
    ? `<div class="prov-drawer">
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
            ? `<div>超时限制: <span class="prov-val">${escapeHtml(formatDuration(run.timeout_sec))}${remTimeoutSec !== null ? ` (<span${!readOnly ? ' id="timeout-remaining-hint"' : ""}>超时剩余 ${escapeHtml(formatDuration(remTimeoutSec))}</span>)` : ""}</span></div>`
            : ""
        }
        ${
          run.worktree?.cleanup_command
            ? `<div class="prov-full">Worktree 清理: <button type="button" class="btn btn-sm" data-copy="${escapeHtml(run.worktree.cleanup_command)}">复制清理命令</button></div>`
            : ""
        }
      </div>`
    : "";

  const ctxBarHtml = `<div class="trace-ctx-bar">
    <div class="trace-ctx-row">
      <div class="trace-ctx-left">
        <span class="${statusDotClass(run.status)}" aria-hidden="true"></span>
        ${run.status !== "running" ? `<span class="badge ${statusMeta.badgeClass}">${escapeHtml(statusMeta.label)}</span>` : ""}
        ${run.transport_state === "reconciling" ? `<span class="badge badge-warn">正在重连核对</span>` : run.transport_state === "lost" ? `<span class="badge badge-err">连接已断开</span>` : ""}
        <span class="badge badge-info">${escapeHtml(roleText)}</span>
        <span class="trace-model-name">${escapeHtml(modelLabel)}</span>
        ${effortLabel ? `<span class="trace-muted">${escapeHtml(effortLabel)}</span>` : ""}
        ${
          run.worktree?.branch
            ? `<button type="button" class="wt-chip" data-copy="${escapeHtml(run.worktree.branch)}" title="点击复制 Worktree 分支">wt: ${escapeHtml(run.worktree.branch)}</button>`
            : ""
        }
        ${renderPersistenceBadge(run, group, st.retentionHours)}
      </div>
      <div class="trace-ctx-right">
        <button type="button" class="btn btn-sm" data-toggle-prov="${escapeHtml(run.run_id)}">${provOpen ? "收起详情" : "详情"}</button>
      </div>
    </div>
    ${run.status === "running" && run.in_flight_command
      ? `<div class="trace-in-flight trace-muted" title="${escapeHtml(run.in_flight_command)}">正在执行: <code>${escapeHtml(run.in_flight_command)}</code></div>`
      : ""}
    ${provenanceHtml}
  </div>`;

  const healthLabel = run.health === "stalled" ? "输出停滞" : run.health === "loop_warning" ? "疑似循环" : "";
  const healthBannerHtml = healthLabel
    ? `<div class="health-alert-banner"><strong>${healthLabel}</strong>${run.health_reason ? `<span>${escapeHtml(run.health_reason)}</span>` : ""}
        ${run.status === "running" ? `<span>预警本身不会停止任务；可继续观察，或${readOnly ? "前往活跃监控停止" : "点击底部「停止」"}。</span>` : ""}
      </div>`
    : "";
  const recentErrors = run.status === "running" && Array.isArray(run.recent_errors)
    ? run.recent_errors.filter((error) => typeof error === "string" && error.trim()).slice(-2)
    : [];
  const recentErrorsHtml = recentErrors.length
    ? `<div class="health-alert-banner is-error"><strong>最近报错</strong><ul>${recentErrors.map((error) => `<li title="${escapeHtml(error)}">${escapeHtml(error)}</li>`).join("")}</ul></div>`
    : "";

  const warnHtml =
    Array.isArray(run.warnings) && run.warnings.length > 0
      ? `<div class="banner-warn">${run.warnings.map((w) => escapeHtml(w)).join("<br/>")}</div>`
      : "";

  const promptBodyText = run.prompt || run.prompt_preview || "";
  const promptCardHtml = promptBodyText
    ? `<div class="prompt-card">
        <div class="prompt-card-head">
          <span class="prompt-card-title">${run.origin === "user" ? "用户消息" : "派发任务指令"}</span>
          <button type="button" class="link-btn" data-toggle-prompt="${escapeHtml(run.run_id)}">${promptOpen ? "收起" : "展开全文"}</button>
        </div>
        <div class="prompt-card-body${promptOpen ? " is-expanded" : ""}">${escapeHtml(promptBodyText)}</div>
      </div>`
    : "";

  // 任何视图中，上一轮的时间线和展开状态都不能用于新轮。
  const timelineMatches = st.timelineRunId === run.run_id;
  const events = timelineMatches ? st.timelineEntries : (run.events ?? []).filter((ev) => ev.kind !== "session" && ev.kind !== "turn_done");
  const timelineLoading = !timelineMatches && !Array.isArray(run.events) && !run.expired;
  const expandedCmdIds = timelineMatches ? st.expandedCmdIds : new Set<string>();
  const blocks = buildTimelineBlocks(events);
  let lastGroupIdx = -1;
  for (let i = blocks.length - 1; i >= 0; i--) {
    if (blocks[i].type === "group") {
      lastGroupIdx = i;
      break;
    }
  }

  const stepCount = events.filter((e) => e.kind !== "session" && e.kind !== "turn_done").length;
  const railHeading =
    run.status === "running"
      ? `执行中 ${formatDuration(elapsedSec)} | ${stepCount} 个步骤`
      : `用时 ${formatDuration(elapsedSec)} | ${stepCount} 个执行步骤`;

  const railContentHtml =
    blocks.length === 0
      ? `<div class="empty-hint">${
          run.status === "running"
              ? "正在等待 Codex 输出..."
              : run.error
                ? escapeHtml(run.error)
                : "暂无中间步骤记录。"
        }</div>`
      : blocks
          .map((blk, bIdx) => {
            if (blk.type === "commentary") {
              return `<div class="commentary prose-inline-code">${formatInlineMarkdown(blk.text)}</div>`;
            }
            const { icon, title, hasRunning } = summarizeGroup(blk.events);
            const isLastGroup = bIdx === lastGroupIdx;
            const defaultOpen = hasRunning || isLastGroup || blk.events.length <= 4;
            const isOpen = timelineMatches && st.groupOpenOverrides.has(blk.id)
              ? st.groupOpenOverrides.get(blk.id)!
              : defaultOpen;
            const innerHtml = isOpen
              ? `<div class="group-rail">${blk.events
                  .map((ev, eIdx) => renderStepEvent(ev, eIdx, run.cwd || ".", expandedCmdIds))
                  .join("")}</div>`
              : "";
            return `<div class="group">
              <button type="button" class="group-header" data-toggle-group="${escapeHtml(blk.id)}" data-current-open="${isOpen ? "1" : "0"}">
                ${icon}<span class="group-header-label">${escapeHtml(title)}</span>${isOpen ? ICONS.chevronDown : ICONS.chevron}
              </button>
              ${innerHtml}
            </div>`;
          })
          .join("");

  const execRailHtml =
    timelineLoading
      ? `<div class="empty-hint">正在加载此任务的执行日志...</div>`
      : stepCount > 0 || run.status === "running"
      ? `<div class="exec-rail">
          <button type="button" class="rail-toggle-btn" data-toggle-trace="${escapeHtml(run.run_id)}">
            ${traceOpen ? ICONS.chevronDown : ICONS.chevron}
            <span>${escapeHtml(railHeading)}</span>
          </button>
          ${traceOpen ? `<div class="rail-body">${railContentHtml}</div>` : ""}
        </div>`
      : "";

  const errorBannerHtml =
    run.error && blocks.every((b) => b.type !== "group" || !b.events.some((e) => e.kind === "error"))
      ? `<div class="log-error">${escapeHtml(run.error)}</div>`
      : "";

  const resultHtml = renderNativeReview(run) || renderHandoffFlat(run);

  const feedbackHtml = st.actionFeedback
    ? `<div class="banner-ok">${escapeHtml(st.actionFeedback)}</div>`
    : "";

  const reviewButton = st.canSendMessage
    ? `<button type="button" class="btn btn-sm" id="send-review-msg-btn">发给主 Agent 复核</button>`
    : "";

  const runId = escapeHtml(run.run_id);
  const head = group ? groupHead(group) : run;
  const showRetry = !opts.inline && canRetry(run, group);
  const retryTip = run.mode === "write" ? "按冻结参数开启新线程和新工作树，不续接原线程"
    : "按冻结参数开启新线程，不续接原线程";
  const retryButton = showRetry ? `<button type="button" class="btn btn-sm" data-retry-run="${runId}" title="${retryTip}"${st.retrySending ? " disabled" : ""}>新任务重试</button>` : "";
  const lifecycleActions = opts.inline ? "" : renderLifecycleActions(run, group, st);
  const confirmationHtml = showRetry && st.pendingWriteRetryRunId === run.run_id ? `<div class="trace-action-note banner-warn" role="group" aria-label="确认可写重试">
    <span>可写重试将在 Git 仓库创建新的独立 Worktree 分支，不覆盖旧目录。非 Git 工作目录不支持可写重试。</span>
    <button type="button" class="btn btn-sm btn-primary" data-confirm-retry-run="${runId}"${st.retrySending ? " disabled" : ""}>确认新任务重试</button>
    <button type="button" class="btn btn-sm" data-cancel-retry-run="${runId}">取消</button>
  </div>` : "";
  const failure = st.transitionFeedback?.runId === run.run_id ? st.transitionFeedback : null;
  const lateTurn = !readOnly && !opts.inline && failure?.reasonCode === "turn_already_completed";
  const receiptStyle = failure?.disposition === "accepted" ? 'class="trace-action-note banner-ok" role="status"'
    : 'class="trace-action-note banner-warn" role="alert"';
  const failureHtml = failure ? `<div ${receiptStyle}><span>${escapeHtml(failure.error)}</span>${lateTurn ? `<button type="button" class="btn btn-primary btn-sm" data-send-next-turn="${runId}"${st.followupSending ? " disabled" : ""}>作为下一轮发送</button>` : ""}</div>` : "";

  let footerHtml = "";
  if (readOnly) {
    const actionBtn = run.closed && !run.expired
      ? `<button type="button" class="btn btn-primary btn-sm" data-reopen-run="${runId}">恢复到活跃标签栏</button>`
      : !run.closed ? `<button type="button" class="btn btn-sm" data-jump-active="${runId}">前往活跃标签</button>` : "";
    footerHtml = `<div class="trace-footer">
      <div class="trace-footer-actions">${actionBtn}${retryButton}${lifecycleActions}</div>${confirmationHtml}${failureHtml}</div>`;
  } else if (run.status === "running") {
    const draft = st.followupDrafts.get(runThreadId(run));
    const canSteer = run.can_steer_live === true && Boolean(run.active_turn_id);
    const steerForm = !opts.inline && canSteer ? `<form class="trace-footer-form steer-form" data-steer-form="${runId}">
      <input id="steer-prompt" type="text" maxlength="4096" data-steer-input="${runId}" value="${escapeHtml(draft?.prompt ?? "")}" aria-label="补充本轮" placeholder="补充本轮：输入消息"${st.steerSending ? " disabled" : ""} />
      <button type="submit" class="btn btn-primary btn-sm"${st.steerSending || st.followupSending || lateTurn ? " disabled" : ""}>${st.steerSending ? "发送中..." : "补充本轮"}</button>
    </form>` : !opts.inline && run.can_steer_live !== true ? `<div class="trace-muted live-steer-unavailable">当前可执行（临时模式），暂不可实时插话</div>` : "";
    footerHtml = `<div class="trace-footer">
      ${steerForm}
      <div class="trace-footer-status"><span class="status-dot is-running" aria-hidden="true"></span><span id="running-footer-elapsed">已运行 ${escapeHtml(formatDuration(elapsedSec))}</span></div>
      <div class="trace-footer-actions">${lifecycleActions}<button type="button" class="btn btn-danger btn-sm" id="stop-run-btn" data-stop-run="${runId}">停止</button></div>
      ${failureHtml}
    </div>`;
  } else {
    const draft = st.followupDrafts.get(runThreadId(run));
    const images = draft?.images ?? [];
    const sending = st.followupSending || st.steerSending ? " disabled" : "";
    const attachDisabled = st.followupSending || st.steerSending || images.length >= MAX_RUN_IMAGES ? " disabled" : "";
    const followupForm = !opts.inline && canFollowup(run, group) ? `<form class="trace-footer-form followup-form" data-followup-form="${runId}">
      <input id="followup-prompt" type="text" data-followup-input="${runId}" value="${escapeHtml(draft?.prompt ?? "")}" aria-label="同线程继续" placeholder="同线程继续：输入消息"${sending} />
      <button type="button" id="followup-toggle-images" class="btn btn-sm" aria-expanded="${Boolean(draft?.imagesOpen)}"${sending}>+ 图片${images.length ? ` (${images.length})` : ""}</button>
      <button type="submit" class="btn btn-primary btn-sm"${sending}>${st.followupSending ? "发送中…" : "开下一轮 (同线程继续)"}</button>
      ${draft?.imagesOpen ? `<div class="attachment-field">
        <div class="image-path-row"><input id="followup-image-input" type="text" spellcheck="false" aria-label="本地图片路径" aria-describedby="followup-image-note" value="${escapeHtml(draft.imageInput ?? "")}"${attachDisabled} />
        <button type="button" id="followup-add-image" class="btn btn-sm"${attachDisabled}>添加</button></div>
        <span id="followup-image-note" class="trace-muted">本地 PNG/JPEG 路径将在执行机读取并发送给当前 Provider（最多 ${MAX_RUN_IMAGES} 张）</span>
        ${renderImagePathChips(images, st.followupSending)}
      </div>` : ""}
    </form>` : "";
    const headHint = !opts.inline && head.run_id !== run.run_id && canFollowup(head, group)
      ? `<div class="trace-action-note"><span class="trace-muted">当前查看较早轮次。</span><button type="button" class="link-btn" data-select-turn="${escapeHtml(head.run_id)}">切到最新轮同线程继续</button></div>` : "";
    const canArchive = !run.closed && !run.expired && (!group || !groupRunning(group));
    const statusDesc = !followupForm && !headHint
      ? `<span class="trace-muted">${run.persist ? "此轮不可续聊" : "会话不可续聊"}</span>` : "";
    footerHtml = `<div class="trace-footer">${followupForm}${headHint}${confirmationHtml}${failureHtml}${statusDesc}
      <div class="trace-footer-actions">${retryButton}${lifecycleActions}${reviewButton}
        ${canArchive ? `<button type="button" class="btn btn-sm" data-close-run="${escapeHtml(head.run_id)}">关闭标签</button>` : ""}
      </div>
    </div>`;
  }

  return `<div class="trace-shell" data-trace-run="${escapeHtml(run.run_id)}" data-trace-mode="${readOnly ? "history" : "monitor"}">
    ${ctxBarHtml}
    ${renderMetricStrip(run, group)}
    ${renderTurnStrip(group, run.run_id, readOnly)}
    ${renderPendingQuestionStrip(run)}
    <div class="trace-scroll-wrap">
      <div class="trace-scroll custom-scroll" id="timeline-box">
        ${healthBannerHtml || recentErrorsHtml ? `<div class="trace-alerts">${healthBannerHtml}${recentErrorsHtml}</div>` : ""}
        ${warnHtml}
        ${feedbackHtml}
        ${renderControlEvents(run)}
        ${renderLivePreviews(run)}
        ${promptCardHtml}
        ${execRailHtml}
        ${errorBannerHtml}
        ${renderReverseHandoff(run)}
        ${resultHtml}
      </div>
      ${
        !readOnly && run.status === "running"
          ? `<button type="button" class="jump-circle-btn" id="jump-latest-btn" title="回到底部" style="display:${!st.userPinnedToBottom ? "inline-flex" : "none"}">${ICONS.arrowDown}</button>`
          : ""
      }
    </div>
    ${footerHtml}
  </div>`;
}
