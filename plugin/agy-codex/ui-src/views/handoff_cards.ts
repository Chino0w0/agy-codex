/**
 * Task prompt summary, structured decision cards, and conservative read-only
 * diff preview + copy helpers for the Sidecar trace view.
 */
import type { DiffPreviewPayload, RunSnapshot } from "../types";
import { escapeHtml } from "../utils";

export interface DiffPreviewState {
  loading: boolean;
  error: string | null;
  payload: DiffPreviewPayload | null;
  expanded: boolean;
}

const TEMPLATE_HEAD_RE =
  /^(?:\s*(?:[1-6]\.\s*(?:业务背景与当前实现|必读锚点文件|精确规格与接口契约|改动范围与明确不做|反脑补熔断|可机检验收标准)\s*[：:]\s*))+\s*/;

export function extractSmartPromptSummary(rawPrompt: string): {
  headline: string;
  isTemplateStripped: boolean;
} {
  const raw = rawPrompt.trim();
  const stripped = raw.replace(TEMPLATE_HEAD_RE, "").trim();
  const headline =
    (stripped || raw)
      .split(/\r?\n/)
      .map((line) => line.trim())
      .find(Boolean) ?? "";
  return {
    headline: headline.slice(0, 180),
    isTemplateStripped: stripped !== raw,
  };
}

function collectResultText(run: RunSnapshot): string {
  const result = run.result;
  if (!result) return "";
  if (typeof result === "string") return result;
  if ("kind" in result && result.kind === "review") return result.summary ?? "";
  return [result.summary, ...(result.risks ?? [])].filter(Boolean).join("\n");
}

export function decisionItems(run: RunSnapshot): string[] {
  if (run.status !== "blocked" && run.status !== "partial") return [];
  const text = collectResultText(run);
  if (!/(?:conflict|decision_needed|待裁决|裁决|冲突)/i.test(text)) return [];
  const items = text.split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => /^\d+[.)、：:]|^[-*]\s/.test(line));
  return items.length ? items : [text];
}

export function renderDecisionCard(
  run: RunSnapshot,
  opts: { readOnly?: boolean } = {},
): string {
  const items = decisionItems(run);
  if (!items.length) return "";
  const rows = items
    .map((item) => `<li>${escapeHtml(item.replace(/^(?:\d+[.)、：:]|[-*])\s*/, ""))}</li>`)
    .join("");
  const canFollowup = run.can_resume_next_turn !== false && run.persist !== false;

  return `<section class="decision-card" id="decision-${escapeHtml(run.run_id)}" tabindex="-1" aria-label="待裁决清单">
    <div class="decision-card-head">
      <strong>待裁决清单</strong>
      <span class="badge badge-warn">${escapeHtml(run.status === "blocked" ? "待拍板" : "部分完成")}</span>
    </div>
    <ol>${rows}</ol>
    ${!opts.readOnly && canFollowup
      ? `<button type="button" class="btn btn-sm" data-prefill-decision="${escapeHtml(run.run_id)}">预填裁决模板</button>`
      : ""}
  </section>`;
}

type MainAgentCopyKind = "merge" | "troubleshoot" | "question";

export function renderMainAgentCopyButton(run: RunSnapshot, kind: MainAgentCopyKind, label: string): string {
  return `<button type="button" class="btn btn-sm" data-copy-action="main-agent" data-copy-run="${escapeHtml(run.run_id)}" data-copy-kind="${kind}">${escapeHtml(label)}</button>`;
}

export function buildMainAgentCopyPrompt(
  run: RunSnapshot,
  kind: MainAgentCopyKind,
): string {
  const title = run.title || run.prompt_preview || run.run_id;
  if (kind === "question") {
    const pending = run.pending_question;
    if (!pending) return "";
    const question = pending.question?.trim() || pending.prompt?.trim() || pending.header?.trim() || "请查看待答问题";
    return `子 Agent 任务「${title}」（run_id=${run.run_id}，question_id=${pending.question_id}）正在等待回答：${question}。请核对问题和选项并通过提问应答通道处理，普通插话不能替代回答。`;
  }
  if (kind === "merge") {
    const branch = run.worktree?.branch || "目标分支";
    const cleanup = run.worktree?.cleanup_command
      ? ` 合并验收通过后再执行清理：${run.worktree.cleanup_command}`
      : "";
    return `请验收并合并子 Agent 任务「${title}」（run_id=${run.run_id}）。先检查 Worktree 分支 ${branch} 的 Diff 与测试输出，确认无误后再合入主工作区。${cleanup}`;
  }
  const reasonParts = [
    `状态=${run.status}`,
    run.health && run.health !== "healthy" ? `健康=${run.health}` : "",
    run.health_reason ? `原因=${run.health_reason}` : "",
    run.error ? `报错=${run.error}` : "",
  ].filter(Boolean);
  return `请协助处理子 Agent 任务「${title}」（run_id=${run.run_id}，${reasonParts.join("，")}）。请结合运行日志、最近报错和当前改动定位根因并决定续跑或接管。`;
}

export interface UnifiedDiffStats {
  added: number;
  deleted: number;
  files: number;
}

function diffLines(diff: string): Array<{ line: string; kind: string }> {
  const lines = diff.split(/\r?\n/);
  if (lines[lines.length - 1] === "") lines.pop();
  let oldRemaining = 0;
  let newRemaining = 0;
  return lines.map((line) => {
    if (line.startsWith("diff --git ")) {
      oldRemaining = newRemaining = 0;
      return { line, kind: "file" };
    }
    if (line.startsWith("@@")) {
      const range = /^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@/.exec(line);
      oldRemaining = range ? Number(range[1] ?? 1) : 0;
      newRemaining = range ? Number(range[2] ?? 1) : 0;
      return { line, kind: "hunk" };
    }
    // Header-like source lines can be real changes within a hunk.
    const inHunk = oldRemaining > 0 || newRemaining > 0;
    if (line.startsWith("+") && (inHunk || !/^\+\+\+(?:\s|$)/.test(line))) {
      newRemaining--;
      return { line, kind: "add" };
    }
    if (line.startsWith("-") && (inHunk || !/^---(?:\s|$)/.test(line))) {
      oldRemaining--;
      return { line, kind: "delete" };
    }
    if (line.startsWith(" ")) {
      oldRemaining--;
      newRemaining--;
    }
    return { line, kind: "" };
  });
}

export function countUnifiedDiffLines(diffText: string): UnifiedDiffStats {
  const stats = { added: 0, deleted: 0, files: 0 };
  for (const { kind } of diffLines(diffText)) {
    if (kind === "add") stats.added++;
    else if (kind === "delete") stats.deleted++;
    else if (kind === "file") stats.files++;
  }
  return stats;
}

export function hasDiffPatch(run: RunSnapshot): boolean {
  return /(?:^|[:/])artifacts\/diff\.patch$/.test(run.reverse_handoff?.artifact_ref ?? "");
}

export function renderDiffLines(diff: string): string {
  return diffLines(diff)
    .map(({ line, kind }) => `<span class="diff-line${kind ? ` is-${kind}` : ""}">${escapeHtml(line)}</span>`)
    .join("");
}

export function renderDiffPreviewPanel(
  run: RunSnapshot,
  state: DiffPreviewState,
): string {
  if (run.status === "running") return "";
  const hasDiffArtifact = hasDiffPatch(run);
  const hasWorktree = Boolean(run.worktree?.branch);
  if (!hasDiffArtifact && !hasWorktree) return "";

  const payload = state.payload;

  let bodyHtml = "";
  if (state.loading) {
    bodyHtml = `<div class="trace-muted">正在读取 Diff...</div>`;
  } else if (state.error) {
    bodyHtml = `<div class="banner-warn">${escapeHtml(state.error)} ${renderMainAgentCopyButton(run, "troubleshoot", "复制报错回主对话")}</div>`;
  } else if (state.expanded && payload) {
    if (!payload.available || !payload.diff.trim()) {
      bodyHtml = `<div class="trace-muted">当前任务未生成独立 Diff 补丁。</div>`;
    } else {
      bodyHtml = `<pre class="diff-preview-pre">${renderDiffLines(payload.diff)}${payload.truncated ? '<span class="diff-line">[Diff 已截断]</span>' : ""}</pre>`;
    }
  }

  return `<section class="diff-preview-box" aria-label="代码改动预览与快捷指令">
    <div class="diff-preview-actions">
      ${hasDiffArtifact
        ? `<button type="button" class="btn btn-sm" data-toggle-diff-preview="${escapeHtml(run.run_id)}">${state.expanded ? "收起 Diff" : "查看代码 Diff"}</button>`
        : ""}
      ${hasWorktree
        ? renderMainAgentCopyButton(run, "merge", "复制验收/合并指令")
        : ""}
      ${run.worktree?.cleanup_command
        ? `<button type="button" class="btn btn-sm" data-copy="${escapeHtml(run.worktree.cleanup_command)}">复制清理命令</button>`
        : ""}
    </div>
    ${bodyHtml}
  </section>`;
}
