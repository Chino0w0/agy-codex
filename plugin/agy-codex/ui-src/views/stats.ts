import type { StatsBucketCounts, StatsDimRow, StatsPayload, StatsRecentIssue } from "../types";
import {
  escapeHtml,
  formatBytes,
  formatDuration,
  formatNumber,
  formatTimestamp,
  renderDailySvgChart,
} from "../utils";

export interface StatsViewState {
  range: "today" | "7d" | "30d" | "all";
  stats: StatsPayload | null;
  loading: boolean;
  loadingRange?: StatsPayload["range"] | null;
  loadError?: string | null;
  retentionHours: number;
}

function statusSummary(counts: StatsBucketCounts, includeFailure = true): string {
  return `完成 ${counts.done} / 裁决 ${counts.blocked} / 部分 ${counts.partial}${includeFailure ? ` / 失败 ${counts.error}` : ""}`;
}

function dimensionStatus(row: StatsDimRow, isV2: boolean): string {
  if (isV2 && row.counts_by_status) return statusSummary(row.counts_by_status);
  return typeof row.success_rate === "number" ? `完成率 ${row.success_rate}%` : "";
}

function renderDimBreakdown(
  rows: StatsDimRow[],
  totalCount: number,
  emptyText: string,
  fillClass: string,
  isV2: boolean,
): string {
  if (!rows || rows.length === 0) {
    return `<div class="empty-hint">${escapeHtml(emptyText)}</div>`;
  }
  const denom = Math.max(1, totalCount, ...rows.map((r) => r.count));
  return `<div class="breakdown-list">
    ${rows
      .slice(0, 12)
      .map((row) => {
        const pct = Math.round((row.count / denom) * 100);
        const avgDur =
          row.avg_duration_sec !== null && row.avg_duration_sec !== undefined
            ? `均 ${formatDuration(row.avg_duration_sec)}`
            : "";
        const cacheTxt =
          row.cache_hit_rate !== null && row.cache_hit_rate !== undefined
            ? `缓存 ${row.cache_hit_rate}%`
            : "";
        const meta = [
          `${row.count} 次`,
          dimensionStatus(row, isV2),
          avgDur,
          cacheTxt,
          row.tokens > 0 ? `${formatNumber(row.tokens)} tok` : "",
        ]
          .filter(Boolean)
          .join(" | ");
        return `<div class="breakdown-item s-row">
          <div class="breakdown-row-head">
            <span class="breakdown-name">${escapeHtml(row.name)}</span>
            <span class="breakdown-meta tabular-nums">${escapeHtml(meta)}</span>
          </div>
          <div class="progress-track">
            <div class="progress-fill ${fillClass}" style="width:${pct}%"></div>
          </div>
        </div>`;
      })
      .join("")}
  </div>`;
}

function renderRecentIssues(title: string, issues: StatsRecentIssue[], showAdjudicationStatus = false): string {
  if (issues.length === 0) return "";
  return `<div class="section-card s-card">
    <div class="section-title section-card-head"><span>${escapeHtml(title)} (${issues.length})</span></div>
    <div class="error-list">
      ${issues.slice(0, 8).map((issue) => `<div class="snippet-item s-row">
        <div class="snippet-main">
          <div class="snippet-meta">
            <span class="badge ${showAdjudicationStatus ? "badge-info" : "badge-err"}">${escapeHtml(issue.model)}</span>
            ${showAdjudicationStatus ? `<span class="trace-muted">${issue.status === "partial" ? "部分完成" : "需裁决"}</span>` : ""}
            <span class="trace-muted">${escapeHtml(formatTimestamp(issue.ts))}</span>
          </div>
          <div class="snippet-err-msg">${escapeHtml(issue.error)}</div>
        </div>
        <button type="button" class="btn btn-sm" data-copy="${escapeHtml(issue.error)}">复制</button>
      </div>`).join("")}
    </div>
  </div>`;
}

export function renderStatsView(st: StatsViewState): string {
  const ranges: Array<{ key: StatsViewState["range"]; label: string }> = [
    { key: "today", label: "今日" },
    { key: "7d", label: "近 7 天" },
    { key: "30d", label: "近 30 天" },
    { key: "all", label: "全部" },
  ];

  const headerHtml = `<div class="stats-header">
    <div class="trace-muted">统计 Antigravity 子 Agent 执行情况（不含费用估算）</div>
    <div class="stats-header-right">
      <div class="seg-group" role="group" aria-label="统计周期">
        ${ranges
          .map(
            (rg) =>
              `<button type="button" class="seg-btn${st.range === rg.key ? " is-active" : ""}" data-stats-range="${rg.key}" aria-pressed="${st.range === rg.key}">${escapeHtml(rg.label)}</button>`,
          )
          .join("")}
      </div>
    </div>
  </div>`;

  const s = st.stats;
  const statsMatchesRange = Boolean(s && s.range === st.range);
  if (!statsMatchesRange || !s) {
    if (st.loadError && !st.loading) {
      return `<div class="scroll-y custom-scroll">
        <div class="page-stack">
          ${headerHtml}
          <div class="load-error-card">
            <div>加载统计数据失败: ${escapeHtml(st.loadError)}</div>
            <div class="load-error-actions">
              <button type="button" id="retry-stats-btn" class="btn btn-primary btn-sm">重试加载</button>
            </div>
          </div>
        </div>
      </div>`;
    }
    return `<div class="scroll-y custom-scroll">
      ${headerHtml}
      <div class="empty-hint">正在加载统计数据...</div>
    </div>`;
  }

  const staleBanner = st.loadError
    ? `<div class="banner-warn stats-stale-banner" role="alert"><span>刷新统计失败，当前展示为上次缓存数据：${escapeHtml(st.loadError)}</span><button type="button" id="retry-stats-btn" class="btn btn-primary btn-sm">重试刷新</button></div>`
    : "";
  const ov = s.overview;
  const dispatchCount = ov.plugin_run_count ?? ov.total_items ?? 0;
  const isV2 = (s.stats_version ?? 0) >= 2;
  const counts = isV2 ? ov.counts_by_status : undefined;
  const rel = isV2 ? ov.execution_reliability : undefined;
  const fp = isV2 ? ov.first_pass : undefined;
  const done = counts?.done ?? ov.done_count;
  const term = done + (counts ? counts.blocked + counts.partial + counts.error : ov.error_count);
  const techErr = counts?.error ?? (isV2 ? ov.technical_error_count : undefined);
  const directCount = isV2 ? ov.user_direct_count ?? 0 : 0;
  const reliabilityText = rel && rel.denominator > 0 && rel.pct !== null ? `${rel.pct}%` : "无样本";
  const reliabilityDetail = rel
    ? `可靠 ${rel.numerator}/${rel.denominator} | 技术失败 ${techErr ?? 0}`
    : "旧版统计未区分技术失败与待裁决";
  const hasFirstPass = fp && fp.denominator > 0 && fp.pct !== null;
  const outcomeText = hasFirstPass ? `${fp.pct}%` : term > 0 ? `轮次完成 ${done}/${term}` : "无直通样本";
  const outcomeDetail = [
    hasFirstPass ? `直通 ${fp.numerator}/${fp.denominator}` : "",
    counts ? statusSummary(counts, !hasFirstPass) : `完成 ${done} / 未完成 ${ov.error_count}`,
    fp?.unknown_groups ? `旧记录 ${fp.unknown_groups}` : "",
  ].filter(Boolean).join(" | ");
  const sessionCount = ov.session_count ?? 0;
  const archiveCount = ov.archive_24h_count ?? 0;
  const archiveBytes = ov.archive_storage_bytes ?? 0;

  const warnHtml =
    s.warnings && s.warnings.length > 0
      ? `<div class="banner-warn">${s.warnings.map((w) => escapeHtml(w)).join("<br/>")}</div>`
      : "";

  const kpiHtml = `<div class="stats-kpi-grid">
    <div class="kpi-card s-card">
      <div class="kpi-label">累计联动派发</div>
      <div class="kpi-val tabular-nums">${dispatchCount} 次</div>
      <div class="kpi-sub">跨越 ${sessionCount} 个 Antigravity 会话${directCount > 0 ? ` | 含旧版直连 ${directCount} 次` : ""}</div>
    </div>
    <div class="kpi-card s-card">
      <div class="kpi-label">执行可靠率</div>
      <div class="kpi-val tabular-nums">${reliabilityText}</div>
      <div class="kpi-sub">${reliabilityDetail}</div>
    </div>
    <div class="kpi-card s-card">
      <div class="kpi-label">一次直通 / 状态分布</div>
      <div class="kpi-val tabular-nums">${outcomeText}</div>
      <div class="kpi-sub">${outcomeDetail}</div>
    </div>
    <div class="kpi-card s-card">
      <div class="kpi-label">联动 Token 用量</div>
      <div class="kpi-val tabular-nums">${formatNumber(ov.total_tokens || 0)}</div>
      <div class="kpi-sub" title="临时会话到期自动销毁，统计数据永久保留">缓存命中 ${ov.cache_hit_rate != null ? `${ov.cache_hit_rate}%` : "无样本"} | 已关闭 ${archiveCount} 条 (${formatBytes(archiveBytes)})</div>
    </div>
  </div>`;

  const trendHtml = `<div class="section-card s-card">
    <div class="section-title section-card-head">
      <span>Token 消耗与缓存命中趋势</span>
      <div class="chart-legend">
        <span class="legend-item"><span class="legend-swatch is-info"></span>总输入/输出</span>
        <span class="legend-item"><span class="legend-swatch is-success"></span>缓存命中</span>
      </div>
    </div>
    ${renderDailySvgChart(s.daily)}
  </div>`;

  const breakdownHtml = `<div class="stats-breakdown-grid">
    <div class="section-card s-card">
      <div class="section-title section-card-head"><span>按 Codex 模型分布</span></div>
      ${renderDimBreakdown(s.by_model || [], dispatchCount, "暂无模型分布记录。", "is-info", isV2)}
    </div>
    <div class="section-card s-card">
      <div class="section-title section-card-head"><span>按子 Agent 角色分布</span></div>
      ${renderDimBreakdown(s.by_role || [], dispatchCount, "暂无角色分布记录。", "is-success", isV2)}
    </div>
  </div>`;

  const renderDimChip = (row: StatsDimRow, badgeClass = "") => {
    const status = dimensionStatus(row, isV2);
    return `<span class="badge${badgeClass}">${escapeHtml(row.name)}: ${row.count} (${formatNumber(row.tokens)})${status ? ` | ${escapeHtml(status)}` : ""}</span>`;
  };
  const providerEffortHtml =
    (s.by_provider && s.by_provider.length > 0) || (s.by_effort && s.by_effort.length > 0)
      ? `<div class="section-card s-card">
          <div class="section-title section-card-head"><span>Provider 与推理档位分布</span></div>
          <div class="chip-row">
            <span class="trace-muted">Provider:</span>
            ${(s.by_provider || []).map((p) => renderDimChip(p)).join("") || `<span class="trace-muted">-</span>`}
          </div>
          <div class="chip-row" style="margin-top:6px">
            <span class="trace-muted">Effort:</span>
            ${(s.by_effort || []).map((e) => renderDimChip(e, " badge-info")).join("") || `<span class="trace-muted">-</span>`}
          </div>
        </div>`
      : "";

  const errHtml = isV2
    ? renderRecentIssues("最近技术报错", s.recent_technical_errors ?? []) +
      renderRecentIssues("最近需裁决 / 部分完成", s.recent_blocked ?? [], true)
    : renderRecentIssues("最近异常（旧版未分类）", s.recent_errors ?? []);

  return `<div class="scroll-y custom-scroll">
    <div class="page-stack">
      ${headerHtml}
      ${staleBanner}
      ${warnHtml}
      ${kpiHtml}
      ${trendHtml}
      ${breakdownHtml}
      ${providerEffortHtml}
      ${errHtml}
    </div>
  </div>`;
}
