"""Integration tests for the standard-library sidecar and its authenticated workbench contract."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote


SERVER = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "server" / "sidecar_server.py"
PORT_ENV = "ANTIGRAVITY_SIDECAR_WEB_PORT"
TOKEN_ENV = "ANTIGRAVITY_SIDECAR_UI_TOKEN"
TOKEN = "host-secret+x/y&z"
LS_ENV = ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN")
# Windows TerminateProcess 不派发 Python SIGTERM；以 stdin 触发真实 SIGINT 处理器。
RUN_WITH_INTERRUPT = """
import _thread, runpy, sys, threading
def interrupt_on_input():
    if sys.stdin.buffer.read(1):
        _thread.interrupt_main()
threading.Thread(target=interrupt_on_input, daemon=True).start()
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n", encoding="utf-8", newline="\n")


class TestWorkbenchUiContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.plugin = SERVER.parent.parent
        asset = (cls.plugin / "assets" / "app.html").read_text(encoding="utf-8")
        # esbuild may escape Unicode in bundled JS strings while leaving the template literal HTML intact.
        cls.source = cls.plugin / "ui-src"
        cls.trace = (cls.source / "views" / "trace.ts").read_text(encoding="utf-8")
        cls.main = (cls.source / "main.ts").read_text(encoding="utf-8")
        cls.run_actions = (cls.source / "controllers" / "run_actions.ts").read_text(encoding="utf-8")
        cls.settings = (cls.source / "controllers" / "settings.ts").read_text(encoding="utf-8")
        cls.models = (cls.source / "views" / "models.ts").read_text(encoding="utf-8")
        cls.model_manager = (cls.source / "views" / "model_manager.ts").read_text(encoding="utf-8")
        cls.model_manager_settings = (cls.source / "controllers" / "model_manager.ts").read_text(encoding="utf-8")
        cls.app = re.sub(r"\\u([0-9A-Fa-f]{4})", lambda match: chr(int(match[1], 16)), asset)

    def test_persistence_badges_and_wrapping(self) -> None:
        for label in ("已固定", "私有保存至", "私有保存 24h", "个人存储 (不受插件 TTL 管理)", '"临时"'):
            with self.subTest(label=label):
                self.assertIn(label, self.app)
        for field in ("codex_home_mode", "persist_effective", "expires_at", "persist_fallback_reason"):
            self.assertIn(field, self.app)
        self.assertRegex(self.app, r"title:\w+\.persist_fallback_reason")
        self.assertRegex(
            self.app,
            r"\.persistence-badge,\s*\.reverse-handoff-bar,\s*\.native-review-card\s*\{"
            r"[^}]*min-width:\s*0;[^}]*max-width:\s*100%;[^}]*overflow-wrap:\s*anywhere;",
        )

    def test_same_thread_and_new_task_have_separate_controls(self) -> None:
        self.assertIn('placeholder="继续在此线程对话..."', self.app)
        self.assertIn("执行中，发送将实时插话...", self.app)
        self.assertRegex(self.app, r'data-retry-run="[^"\n]+"[^\n]*>新任务重试</button>')
        self.assertIn("开启新线程和新工作树，不续接原线程", self.app)
        self.assertIn('"send_followup",{run_id:', self.app)
        self.assertIn('"retry_run",{run_id:', self.app)
        self.assertRegex(
            self.app, r'typeof \w+\.can_resume_next_turn\s*={2,3}\s*"boolean"\?\w+\.can_resume_next_turn:'
            r'[^;]*\.resumable[^;]*\.persist[^;]*\.session_id',
        )

    def test_reverse_handoff_and_native_review_output(self) -> None:
        for marker in (
            "reverse_handoff", "observed_git", "model_reported", "artifact_ref", "observed_files",
            "model_reported_files", "Git 实测改动", "Git 实测无文件改动", "模型自报改动", "未经 Git 核验", "已截断",
            "review_result", "native-review-card", "原生 Git 审查", "未发现问题", "发现 ${",
            "项问题", "结论未定", "审查期间工作区已变化", "target_changed",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, self.app)
        self.assertRegex(self.app, r'\.result\??\.kind={2,3}"review"')

    def test_broker_turn_and_terminal_reply_use_mutually_exclusive_forms(self) -> None:
        footer = self.trace.split('let footerHtml = "";', 1)[1]
        running, terminal = footer.split('} else if (run.status === "running") {', 1)[1].split(
            '} else {', 1,
        )
        self.assertIn('run.can_steer_live === true && Boolean(run.active_turn_id)', running)
        self.assertIn('data-steer-form=', running)
        self.assertNotIn('data-followup-form=', running)
        self.assertIn('run.steer_unavailable_reason || (run.backend === "broker" ? "当前运行在回退通道，暂不可实时插话" : "当前任务运行在标准执行通道，完成后可继续对话")', running)
        self.assertIn('run.ephemeral_broker', running)
        self.assertIn('canFollowup(run, group)', terminal)
        self.assertIn('data-followup-form=', terminal)
        self.assertNotIn('data-steer-form=', terminal)
        for marker in (
            'data-steer-form=', 'data-followup-form=', '继续在此线程对话...', '执行中，发送将实时插话...', '盘中插话', 'btn-danger-ghost',
            'trace-composer', 'trace-composer-toolbar', 'Conversation', 'fleet-rail', 'attention-queue-bar',
            'data-toggle-diff-preview', 'data-prefill-decision',
        ):
            self.assertIn(marker, self.app)
        self.assertNotIn('data-toggle-auto-follow', self.app)
        self.assertNotIn('cleanup_worktree', self.app)

    def test_steer_late_rejection_keeps_draft_and_requires_explicit_next_turn(self) -> None:
        steer = self.run_actions.split('async function submitSteer(', 1)[1].split('async function submitFollowup(', 1)[0]
        for marker in ('callTool("steer_run"', 'expected_turn_id: run.active_turn_id',
                       'const expectedControlSeq = reuse ? reuse.expectedControlSeq : (run.control_seq ?? 0)',
                       'expected_control_seq: expectedControlSeq', 'control_seq: seq', '投递状态未知'):
            self.assertIn(marker, steer)
        self.assertNotIn('"send_followup"', steer)
        before_ack, acknowledged = steer.split('result?.disposition === "accepted"', 1)
        self.assertIn('已拒绝 (本轮已结束)', before_ack)
        self.assertIn('reasonCode: reason', before_ack)
        self.assertNotIn('followupDrafts.delete', before_ack)
        self.assertIn('followupDrafts.delete', acknowledged)
        self.assertIn('turn_already_completed', self.trace)
        self.assertNotIn('value="${escapeHtml(draft?.prompt ?? "")}"', self.trace)
        self.assertIn('bindDraftInput(prompt, ctx.followupDrafts.get(key)?.prompt ?? ""', self.run_actions)
        self.assertIn('!ctx.isComposingInput(field) && field !== document.activeElement', self.run_actions)
        self.assertIn('syncFocusedFooter(el, nextHtml)', self.main)
        self.assertIn('data-send-next-turn=', self.trace)
        self.assertIn('作为下一轮发送', self.app)
        self.assertIn('void submitFollowup(run, draft, true)', self.main)
        self.assertIn('fromLateSteer ? !lateReceipt : !canFollowup(run, group)', self.run_actions)
        self.assertIn('const images = fromLateSteer ? [] : draft.images;', self.run_actions)

    def test_broker_attention_and_control_receipts_are_visible(self) -> None:
        for marker in ('pending-question-strip', '等待主 Agent 回答盘中提问', '正在重连核对', '连接已断开',
                       '主 Agent', '用户', '已送达', '已拒绝', '状态未知', '实时计划预览'):
            self.assertIn(marker, self.app)
        self.assertIn('实时 diff 预览', self.app.lower())
        self.assertIn('renderPendingQuestionStrip(turn)', self.trace)
        self.assertIn('pq.question', self.trace)
        self.assertIn('formatPlanPreview(run.live_plan_preview)', self.trace)
        self.assertIn('renderControlEvents(run, st)', self.trace)
        for marker in ('轮内插话与控制记录', '同线程上下文连续', '参考文件 ('):
            self.assertIn(marker, self.app)
        self.assertIn('if (run.pending_question)', (self.source / 'views' / 'monitor.ts').read_text(encoding='utf-8'))

    def test_trace_submit_handlers_read_the_current_snapshot(self) -> None:
        for name in ("Steer", "Followup"):
            with self.subTest(action=name):
                binding = self.run_actions.split(f"function bind{name}(", 1)[1]
                submit = binding.split('form.addEventListener("submit", (event) => {', 1)[1].split("});", 1)[0]
                self.assertRegex(submit, rf"const latest = ctx\.findActionRun\(runId\) \?\? run;\s+void submit{name}\(latest,")
        self.assertIn("runId: latest.run_id, error: ctx.errorText(err)", self.run_actions)

    def test_trace_chat_slots_keep_audit_out_of_activity(self) -> None:
        utils = (self.source / "utils.ts").read_text(encoding="utf-8")
        blocks = utils.split("export function buildTimelineBlocks(", 1)[1].split("export function", 1)[0]
        self.assertIn('if (ev.disposition !== undefined && ev.disposition !== "accepted") continue;', blocks)
        self.assertRegex(blocks, r'flushGroup\(\);\s+blocks\.push\(\{ type: "message"')
        self.assertIn("mergeTimelineWithLegacyControls(events, turn)", self.trace)
        self.assertIn('if (seen.has(id)) continue;', self.trace)
        self.assertIn('wall_ts: ce.ts', self.trace)
        self.assertIn('return merged.sort((a, b) => time(a) - time(b));', self.trace)
        self.assertIn('Array.from(text).length > 280 || lines.length > 6', self.trace)
        self.assertIn('renderContextNameChips(names)', self.trace)
        turn_body = self.trace.split("const bodyHtml =", 1)[1].split(";", 1)[0]
        self.assertRegex(turn_body, r'^ `\$\{renderDispatchBubble\(turn, promptText, promptOpen\)\}\$\{pendingQuestionHtml\}')
        self.assertNotIn("renderControlEvents", turn_body)
        self.assertNotIn("auditReceiptHtml", turn_body)
        self.assertIn('renderControlEvents(detailTurn, st)', self.trace)
        self.assertIn('tabControl: `${detailTurnPickerHtml}${controlBodyHtml || `<div class="trace-muted">暂无控制记录。</div>`}`', self.trace)
        self.assertIn('data-chat-message=', self.trace)
        self.assertIn('data-toggle-prompt=', self.trace)
        self.assertIn('data-toggle-control-preview=', self.trace)
        self.assertIn('monitorUserPinnedToBottom &&', self.main)
        self.assertIn('(newMessage || (currentRun?.status === "running"', self.main)
        self.assertIn('!previousMessages.has(el.dataset.chatMessage)', self.main)
        css = (self.source / "styles.css").read_text(encoding="utf-8")
        self.assertIn('width: calc(100% - 16px); margin-left: 16px;', css)
        self.assertIn('--chat-clamp-lines: 3', css)

    def test_v182_continuous_chat_jump_rail_and_schema_noise_reduction(self) -> None:
        # 1) Static contract checks on main.ts + built app.html
        for marker in (
            "turnEventsCache",
            "ensureTurnEventsLoaded",
            "ensureGroupOlderTurnsLoaded",
            "syncPromptRailScrollSpy",
            "schedulePromptRailScrollSpy",
            "data-jump-anchor",
            "monitorUserPinnedToBottom = false",
            "is-jump-highlight",
            "data-detail-turn-select",
            "mountedTraceGroupId",
        ):
            self.assertIn(marker, self.main)
        self.assertIn("本轮刚结束，继续发送将直接接着对话。", self.app)
        self.assertIn('data-trace-slot="jumpRail"', self.app)
        self.assertIn("prompt-jump-rail", self.app)
        self.assertIn("thread-turn-divider", self.app)
        self.assertIn("handoff-schema-notice", self.app)
        self.assertNotIn("\u00b7", self.app)
        self.assertNotIn("\u00b7", self.trace)
        self.assertNotIn("\u00b7", self.main)

        # 2) Behavioral execution of trace.ts via bundled esbuild + node
        node = shutil.which("node")
        esbuild_js = self.source / "node_modules" / "esbuild" / "lib" / "main.js"
        if not node or not esbuild_js.exists():
            self.skipTest("node/esbuild unavailable for runtime trace.ts behavioral test")
        script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";
const uiSrc = process.argv[1];
const esbuild = await import(pathToFileURL(path.join(uiSrc, "node_modules", "esbuild", "lib", "main.js")).href);
const built = await esbuild.build({
  entryPoints: [path.join(uiSrc, "views", "trace.ts")],
  bundle: true,
  format: "esm",
  write: false,
  platform: "neutral",
});
const mod = await import("data:text/javascript;base64," + Buffer.from(built.outputFiles[0].text).toString("base64"));

const baseState = () => ({
  isSidecarSurface: true,
  timelineEntries: [],
  timelineRunId: null,
  expandedCmdIds: new Set(),
  groupOpenOverrides: new Map(),
  traceExpandedOverrides: new Map(),
  promptExpandedIds: new Set(),
  provenanceExpandedIds: new Set(),
  controlEventsCollapsedIds: new Set(),
  expandedControlPreviewKeys: new Set(),
  followupDrafts: new Map(),
  retrySending: false,
  destroyFromList: false,
  pendingDestroyRunId: null,
  lifecycleBusy: false,
  pendingWriteRetryRunId: null,
  transitionFeedback: null,
  followupSending: false,
  steerSending: false,
  userPinnedToBottom: true,
  canSendMessage: false,
  retentionHours: 24,
  actionFeedback: null,
  turnEndedNoticeTurnIndex: null,
  turnEventsByRunId: new Map(),
  turnDetailsByRunId: new Map(),
  turnLoadingIds: new Set(),
  detailInspectTurnId: null,
  activeJumpAnchor: null,
});

// Case A: Single-turn single-prompt thread hides the jump rail (<= 1 node)
const singleRun = {
  run_id: "r_single",
  thread_group_id: "r_single",
  turn_index: 1,
  origin: "agent",
  turn_origin: "agent",
  status: "done",
  mode: "read-only",
  cwd: ".",
  started_at: 1700000000,
  task_prompt: "只读检查 README",
  result: { status: "done", summary: "检查完毕", changed_files: [], verification: [], risks: [], next_steps: [] },
};
const stSingle = baseState();
const singleSlots = mod.renderTraceSlots(singleRun, stSingle, { compact: true, group: { thread_group_id: "r_single", head_run_id: "r_single", runs: [singleRun], turn_count: 1, status: "done", pinned: false, closed: false, total_tokens: 0, total_duration_sec: 1 } });
if (singleSlots.jumpRail !== "") throw new Error("Expected empty jumpRail for <= 1 node, got: " + singleSlots.jumpRail);

// Case B: Multi-turn thread with Turn 1 (agent + 3 commands + accepted steer) and Turn 2 (user followup)
const turn1 = {
  run_id: "r_t1",
  thread_group_id: "r_t1",
  turn_index: 1,
  origin: "agent",
  turn_origin: "agent",
  status: "done",
  mode: "write",
  cwd: ".",
  started_at: 1700000100,
  duration_sec: 42,
  completed_commands: 3,
  task_prompt: "修复登录态刷新问题并补齐回归单测",
  result: { status: "done", summary: "已修复登录态刷新", changed_files: ["auth.py"], verification: [], risks: [], next_steps: [] },
  control_events: [{ seq: 1, kind: "steer", actor: "user", disposition: "accepted", ts: 1700000120, prompt_preview: "顺便检查 cookie SameSite" }],
};
const turn2 = {
  run_id: "r_t2",
  thread_group_id: "r_t1",
  turn_index: 2,
  origin: "agent",
  turn_origin: "user",
  status: "done",
  mode: "write",
  cwd: ".",
  started_at: 1700000300,
  duration_sec: 8,
  persist: true,
  resumable: true,
  session_id: "sess-1",
  can_resume_next_turn: true,
  task_prompt: "再解释一下为什么不会影响旧 token？",
  result: "旧 token 仍兼容验证路径，不会提前失效。",
};
const groupMulti = {
  thread_group_id: "r_t1",
  head_run_id: "r_t2",
  runs: [turn2, turn1],
  turn_count: 2,
  status: "done",
  pinned: false,
  closed: false,
  total_tokens: 500,
  total_duration_sec: 50,
};
const stMulti = baseState();
stMulti.timelineRunId = "r_t2";
stMulti.timelineEntries = [];
stMulti.turnEventsByRunId.set("r_t1", [
  { seq: 1, kind: "command", item_id: "c1", command: "rg token", exit_code: 0, ts: 2 },
  { seq: 2, kind: "steer", item_id: "control-1", actor: "user", disposition: "accepted", text: "顺便检查 cookie SameSite", wall_ts: 1700000120, ts: 20 },
  { seq: 3, kind: "command", item_id: "c2", command: "pytest -q", exit_code: 0, ts: 30 },
  { seq: 4, kind: "command", item_id: "c3", command: "git status", exit_code: 0, ts: 35 },
]);
stMulti.turnEndedNoticeTurnIndex = 2;
const multiSlots = mod.renderTraceSlots(turn2, stMulti, { compact: true, group: groupMulti });
if (multiSlots.turns.includes("turn-pill")) throw new Error("Old turn-pill strip should be removed");
if (!multiSlots.turns.includes("共 2 轮对话") || !multiSlots.turns.includes("同线程上下文连续")) {
  throw new Error("Expected continuity bar, got: " + multiSlots.turns);
}
const p1 = multiSlots.tabActivity.indexOf('id="prompt-anchor-r_t1"');
const pSteer = multiSlots.tabActivity.indexOf('id="prompt-anchor-r_t1-control-1"');
const p2 = multiSlots.tabActivity.indexOf('id="prompt-anchor-r_t2"');
if (!(p1 >= 0 && pSteer > p1 && p2 > pSteer)) {
  throw new Error(`Expected chronological anchors p1=${p1}, pSteer=${pSteer}, p2=${p2}`);
}
if (!multiSlots.tabActivity.includes("已完成 3 步，展开查看")) {
  throw new Error("Older completed turn should default-collapse to compact step summary");
}
if (!multiSlots.tabActivity.includes("thread-turn-divider") || !multiSlots.tabActivity.includes("续聊")) {
  throw new Error("Expected turn divider between Turn 1 and Turn 2");
}
if (!multiSlots.tabActivity.includes("用户消息") || !multiSlots.tabActivity.includes("旧 token 仍兼容")) {
  throw new Error("Expected user bubble and Turn 2 reply in continuous stream");
}
const jumpNodes = mod.buildPromptJumpNodes(mod.orderedThreadTurns(turn2, groupMulti, stMulti), "r_t2", stMulti);
if (jumpNodes.length !== 3) throw new Error("Expected 3 jump nodes, got " + jumpNodes.length);
if (jumpNodes[0].actor !== "agent" || jumpNodes[0].kind !== "prompt") throw new Error("Bad node 0: " + JSON.stringify(jumpNodes[0]));
if (jumpNodes[1].actor !== "user" || jumpNodes[1].kind !== "steer") throw new Error("Bad node 1: " + JSON.stringify(jumpNodes[1]));
if (jumpNodes[2].actor !== "user" || jumpNodes[2].kind !== "prompt") throw new Error("Bad node 2: " + JSON.stringify(jumpNodes[2]));
for (const n of jumpNodes) {
  if (!multiSlots.jumpRail.includes(`data-jump-anchor="${n.anchorId}"`)) {
    throw new Error("Jump rail missing anchor " + n.anchorId);
  }
  if (!multiSlots.tabActivity.includes(`id="${n.anchorId}"`)) {
    throw new Error("Activity missing matching DOM id " + n.anchorId);
  }
}
if (!multiSlots.footer.includes('placeholder="继续在此线程对话..."') || !multiSlots.footer.includes("本轮刚结束，继续发送将直接接着对话。")) {
  throw new Error("Unexpected footer HTML: " + multiSlots.footer);
}
const runningRun = { ...turn2, status: "running", can_steer_live: true, active_turn_id: "turn_live" };
const runningSlots = mod.renderTraceSlots(runningRun, baseState(), { compact: true });
if (!runningSlots.footer.includes('placeholder="执行中，发送将实时插话..."') || !runningSlots.footer.includes('id="stop-run-btn"')) {
  throw new Error("Unexpected running steer composer HTML: " + runningSlots.footer);
}
if (!multiSlots.tabPrompt.includes("data-detail-turn-select") || !multiSlots.tabDiff.includes("data-detail-turn-select") || !multiSlots.tabControl.includes("data-detail-turn-select")) {
  throw new Error("Expected turn selector in Prompt/Diff/Control sub-tabs for multi-turn thread");
}
if (multiSlots.tabActivity.includes("\u00b7") || multiSlots.jumpRail.includes("\u00b7") || multiSlots.footer.includes("\u00b7")) {
  throw new Error("Forbidden U+00B7 found in rendered HTML");
}

// Case C: preserve structured handoff errors and distinguish diagnostics from reply text.
const schemaRun = {
  run_id: "r_schema",
  thread_group_id: "r_schema",
  turn_index: 1,
  origin: "agent",
  turn_origin: "agent",
  status: "error",
  exit_code: 0,
  mode: "read-only",
  cwd: ".",
  started_at: 1700000500,
  task_prompt: "梳理缓存策略",
  result: null,
  handoff_failure_reason: "missing_structured_handoff",
  error: "missing_structured_handoff: 已完成梳理，共发现 2 处冗余读取。",
  diagnostic_output: "已完成梳理，共发现 2 处冗余读取。",
  last_agent_message: "已完成梳理，共发现 2 处冗余读取，建议合并缓存表。",
};
const stSchema = baseState();
stSchema.timelineRunId = "r_schema";
stSchema.timelineEntries = [
  { seq: 1, kind: "commentary", text: "已完成梳理，共发现 2 处冗余读取，建议合并缓存表。", ts: 5 },
  { seq: 2, kind: "error", message: "missing_structured_handoff: 已完成梳理，共发现 2 处冗余读取。" },
];
const schemaSlots = mod.renderTraceSlots(schemaRun, stSchema, { compact: true });
if (!schemaSlots.tabActivity.includes("handoff-schema-notice") || !schemaSlots.tabActivity.includes("建议合并缓存表")) {
  throw new Error("Expected quiet schema notice + full natural-language reply");
}
if (!schemaSlots.tabActivity.includes("log-error") || !schemaSlots.tabActivity.includes("交接不完整，待核验")) {
  throw new Error("Missing structured handoff diagnostics must be visible even with exit code zero");
}
const replyOccurrences = schemaSlots.tabActivity.split("建议合并缓存表").length - 1;
if (replyOccurrences !== 1) {
  throw new Error("Expected matching trailing commentary to be deduplicated, occurrences=" + replyOccurrences);
}
if (mod.isSchemaOnlyHandoffFallback(schemaRun) || schemaSlots.header.includes("未附 JSON") ||
    !schemaSlots.header.includes("status-dot is-error") || !schemaSlots.header.includes("执行失败")) {
  throw new Error("Expected actual error status in the header, got: " + schemaSlots.header);
}
if (!multiSlots.jumpRail.includes("prompt-rail-card")) {
  throw new Error("Expected inner .prompt-rail-card inside .prompt-rail-popover");
}
const execRunningRun = { ...turn2, status: "running", backend: "exec", can_steer_live: false, active_turn_id: null, steer_unavailable_reason: "当前任务使用了附加目录，运行在标准执行通道，完成后可继续对话" };
const execRunningSlots = mod.renderTraceSlots(execRunningRun, baseState(), { compact: true });
if (!execRunningSlots.footer.includes("附加目录") || execRunningSlots.footer.includes("通道已断开")) {
  throw new Error("Expected clear non-broker channel reason in footer, got: " + execRunningSlots.footer);
}

// Case D: raw=true free-text chat/debate turn deduplicates matching trailing commentary (including >2000-char "..." truncation) and hides empty step bar
const longDebateReply = "论点一：保持无状态设计更利于横向扩展。" + "详细论证内容。".repeat(290) + "最终结论：优先采用方案 B。";
const truncatedCommentary = longDebateReply.slice(0, 1997) + "...";
const rawChatTurn = {
  run_id: "r_raw_chat",
  thread_group_id: "r_raw_chat",
  turn_index: 1,
  origin: "agent",
  turn_origin: "agent",
  raw: true,
  status: "done",
  mode: "read-only",
  cwd: ".",
  started_at: 1700000600,
  duration_sec: 3,
  completed_commands: 0,
  task_prompt: "正反方辩论：缓存是否应下沉到 Worker 进程？",
  result: longDebateReply,
};
const stRawChat = baseState();
stRawChat.timelineRunId = "r_raw_chat";
stRawChat.timelineEntries = [
  { seq: 1, kind: "commentary", text: truncatedCommentary, ts: 2 },
];
const rawChatSlots = mod.renderTraceSlots(rawChatTurn, stRawChat, { compact: true });
if (rawChatSlots.tabActivity.split("论点一：保持无状态设计更利于横向扩展。").length - 1 !== 1) {
  throw new Error("Expected raw=true matching commentary to be deduplicated to 1 occurrence");
}
if (rawChatSlots.tabActivity.includes("rail-toggle-btn") || rawChatSlots.tabActivity.includes("1 个执行步骤")) {
  throw new Error("Expected empty step rail toggle to be hidden when only duplicate commentary exists: " + rawChatSlots.tabActivity);
}
if (rawChatSlots.tabActivity.includes("结果交接") || !rawChatSlots.tabActivity.includes("handoff-flat is-chat-reply")) {
  throw new Error("Expected natural chat reply without stiff 结果交接 label: " + rawChatSlots.tabActivity);
}

// Case E: turn_origin="user" human follow-up deduplicates matching commentary across both older and head turns, hides empty step rail, and deducts 1 step when real commands exist
const userFollowupOld = {
  run_id: "r_u1",
  thread_group_id: "r_u1",
  turn_index: 1,
  origin: "agent",
  turn_origin: "user",
  status: "done",
  mode: "read-only",
  cwd: ".",
  started_at: 1700000700,
  duration_sec: 2,
  completed_commands: 0,
  task_prompt: "顺便聊聊这个方案的优点",
  result: "核心优点是结构清晰且无额外持久化成本。",
};
const userFollowupHead = {
  run_id: "r_u2",
  thread_group_id: "r_u1",
  turn_index: 2,
  origin: "agent",
  turn_origin: "user",
  status: "done",
  mode: "read-only",
  cwd: ".",
  started_at: 1700000720,
  duration_sec: 4,
  completed_commands: 1,
  task_prompt: "帮我查一下目录里有没有遗留临时文件",
  result: "已检查完毕，目录干净，没有遗留临时文件。",
};
const userGroup = {
  thread_group_id: "r_u1",
  head_run_id: "r_u2",
  runs: [userFollowupHead, userFollowupOld],
  turn_count: 2,
  status: "done",
  pinned: false,
  closed: false,
  total_tokens: 100,
  total_duration_sec: 6,
};
const stUser = baseState();
stUser.timelineRunId = "r_u2";
stUser.turnEventsByRunId.set("r_u1", [
  { seq: 1, kind: "commentary", text: "核心优点是结构清晰且无额外持久化成本。", ts: 1 },
]);
stUser.timelineEntries = [
  { seq: 1, kind: "command", item_id: "u-cmd-1", command: "ls -la", exit_code: 0, ts: 1 },
  { seq: 2, kind: "commentary", text: "已检查完毕，目录干净，没有遗留临时文件。", ts: 3 },
];
const userSlots = mod.renderTraceSlots(userFollowupHead, stUser, { compact: true, group: userGroup });
if (userSlots.tabActivity.split("核心优点是结构清晰且无额外持久化成本。").length - 1 !== 1) {
  throw new Error("Expected older user follow-up commentary to be deduplicated");
}
if (userSlots.tabActivity.split("已检查完毕，目录干净，没有遗留临时文件。").length - 1 !== 1) {
  throw new Error("Expected head user follow-up commentary to be deduplicated");
}
if (userSlots.tabActivity.includes("已完成 1 步，展开查看")) {
  throw new Error("Expected older pure-chat user turn with only duplicate commentary to hide step collapse bar");
}
if (!userSlots.tabActivity.includes("1 个执行步骤") || userSlots.tabActivity.includes("2 个执行步骤")) {
  throw new Error("Expected head turn step count to deduct duplicate commentary (1 instead of 2): " + userSlots.tabActivity);
}
if (userSlots.tabActivity.includes("结果交接")) {
  throw new Error("Expected user follow-up string replies to omit 结果交接 heading");
}
console.log("TRACE_RUNTIME_OK");
"""
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script, str(self.source)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("TRACE_RUNTIME_OK", proc.stdout)

    def test_v183_rail_popover_bridge_and_sidecar_version_reload_contracts(self) -> None:
        css = (self.source / "styles.css").read_text(encoding="utf-8")
        popover_block = css.split(".prompt-rail-popover {", 1)[1].split("}", 1)[0]
        self.assertIn("left: 100%;", popover_block)
        self.assertIn("padding-left: 8px;", popover_block)
        self.assertIn("display: none;", popover_block)
        self.assertIn("max-height: min(320px, 100%);", popover_block)
        self.assertNotIn(".prompt-rail-popover::before", css)
        self.assertNotIn("overflow-y: auto;", popover_block)
        self.assertIn(".prompt-rail-card {", css)
        self.assertIn(".prompt-rail-list {", css)
        self.assertIn(".version-mismatch-banner[hidden] { display: none; }", css)
        self.assertIn(".version-mismatch-banner[hidden]", self.app)
        self.assertIn(".prompt-jump-rail:not(.is-dismissed):is(:hover, .is-open, :focus-within) .prompt-rail-popover", css)
        for marker in ("pointerenter", "pointerleave", "is-open", "is-dismissed", "reload-sidecar-btn", "restart_sidecar", "刷新 MCP 不会重启侧边栏", "立即重载工作台"):
            self.assertIn(marker, self.main)
        for marker in ("reload-sidecar-btn", "立即重载工作台", "刷新 MCP 不会重启侧边栏", "prompt-rail-card", "未附 JSON"):
            self.assertIn(marker, self.app)
        monitor_ts = (self.source / "views" / "monitor.ts").read_text(encoding="utf-8")
        history_ts = (self.source / "views" / "history.ts").read_text(encoding="utf-8")
        self.assertIn("isSchemaOnlyHandoffFallback", monitor_ts)
        self.assertIn("isSchemaOnlyHandoffFallback", history_ts)

    def test_trace_diff_counts_live_fallback_and_read_only_empty_state(self) -> None:
        handoff = (self.source / "views" / "handoff_cards.ts").read_text(encoding="utf-8")
        for marker in ('countUnifiedDiffLines', 'line.startsWith("diff --git ")', 'stats.added++', 'stats.deleted++'):
            self.assertIn(marker, handoff)
        for marker in ('handoff?.source === "observed_git"', 'observed ? added : live?.added',
                       'observed ? deleted : live?.deleted', 'observed ? observedFiles : live?.files || reportedFiles', 'run.status === "running" || !hasDiffPatch(run)',
                       'renderDiffLines(liveDiff)', 'diff-stat-add', 'diff-stat-del',
                       '只读模式，暂无实测 Diff。'):
            self.assertIn(marker, self.trace)

    def test_private_oauth_card_is_gated_and_uses_https(self) -> None:
        for marker in ('为插件独立登录', '私有独立登录已就绪', '刷新状态', '取消登录', '退出私有登录',
                       'start_private_oauth_login', 'get_private_oauth_status', 'cancel_private_oauth_login', 'logout_private_oauth'):
            self.assertIn(marker, self.app)
        self.assertIn('data.private_eligible ?? data.private_persist_eligible', self.models)
        self.assertIn('eligible === false', self.models)
        self.assertIn('!personalOnly && state !== "running" && state !== "ready" && !canReset', self.models)
        self.assertIn('oauth.auth_exists === true', self.models)
        self.assertIn('state === "error" || state === "cancelled" || state === "verification_required"', self.models)
        self.assertIn('url.protocol === "https:" && !url.username && !url.password', self.models)
        self.assertIn('rel="noopener noreferrer"', self.models)
        self.assertIn('payload?.private_oauth ?? payload', self.settings)

    def test_option_c_navigation_popovers_and_zero_flicker_slots(self) -> None:
        for marker in (
            "overview-card",
            "data-open-detail-run",
            "data-monitor-view",
            "detail-tablist",
            "until-found",
            "trace-info-popover",
            "trace-more-popover",
            "data-trace-slot",
            "content-visibility: auto",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, self.app)
        self.assertIn("renderTraceSlots", self.main)
        self.assertIn("traceSlotHtmlCache", self.main)
        self.assertNotIn("Math.floor((r.duration_sec", self.main)
        self.assertNotIn("formatDuration(run.total_tokens)", (self.source / "views" / "monitor.ts").read_text(encoding="utf-8"))

    def test_catalog_sync_static_contract(self) -> None:
        types = (self.source / "types.ts").read_text(encoding="utf-8")
        css = (self.source / "styles.css").read_text(encoding="utf-8")
        self.assertIn('| "sync_provider_models"', types)
        self.assertIn('| "apply_catalog_sync"', types)
        for marker in (
            'id="manage-models-btn"',
            'id="model-manager-panel"',
            'id="sync-provider-models-btn"',
            'id="close-model-manager-btn"',
            'id="manager-search-input"',
            'id="manager-add-box"',
            'id="manager-add-submit"',
            'data-hide-model',
            'data-manager-switch',
            'data-manager-group-toggle',
            'data-manager-edit-toggle',
            'data-manager-save-params',
            'name="catalog-sync-target"',
        ):
            self.assertIn(marker, self.models + self.model_manager)
            self.assertIn(marker, self.app)
        self.assertIn("当前 Provider 未配置自定义网关地址", self.models + self.model_manager)
        self.assertNotIn("add-custom-model-btn", self.models)
        self.assertNotIn("data-toggle-exclude", self.models)
        self.assertLess(self.models.index('id="batch-probe-btn"'), self.models.index('id="manage-models-btn"'))
        self.assertLess(self.models.index("renderModelManagerPanel("), self.models.index('class="catalog-list"'))
        self.assertIn("export function renderModelManagerPanel(", self.model_manager)
        self.assertIn('qId("manage-models-btn")?.addEventListener("click"', self.main)
        self.assertIn('accent-color: var(--agy-accent-strong)', css)
        self.assertIn('.manager-fields input:user-invalid', css)

    def test_v182_frontend_targeted_regression_contracts(self) -> None:
        jump = self.main.split('qAll<HTMLElement>("[data-jump-anchor]")', 1)[1].split("  paintManualRefreshButton();", 1)[0]
        rail = self.main.split('qAll<HTMLElement>(".prompt-jump-rail")', 1)[1].split('qAll<HTMLElement>("[data-private-oauth-action]")', 1)[0]
        for marker in ("jumpScrollSeq", "box.scrollTo({ top", "scrollMarginTop", "requestAnimationFrame", "setTimeout"):
            self.assertIn(marker, jump)
        self.assertNotIn("scrollIntoView", jump)
        self.assertNotIn("void target.offsetWidth", jump)
        self.assertNotIn('classList.add("is-dismissed")', rail)
        self.assertIn('if (target === "workbench_only")', self.model_manager_settings)
        self.assertIn("createModelManagerController", self.settings)
        self.assertIn('if (!ctx.workbenchData || modelManager.pendingSlugs.size > 0) return;', self.model_manager_settings)
        self.assertIn('state.pendingSlugs.size > 0', self.model_manager)
        self.assertIn('hiddenCatalogSlugs.has(model.slug)', self.model_manager)
        self.assertIn('const tablistObservers = new Map<HTMLElement, IntersectionObserver>();', (self.source / "popover.ts").read_text(encoding="utf-8"))
        keep_draft = self.settings.split("function applyWorkbenchSnapshot", 1)[1].split("const modelManagerController", 1)[0]
        self.assertIn("const keepDraft = isWorkbenchDirty();", keep_draft)
        self.assertIn("if (keepDraft && ctx.workbenchDraft)", keep_draft)

    def test_popover_tablist_observers_are_instance_keyed_runtime(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable for popover behavioral test")
        script = r"""
import assert from 'node:assert/strict';
import path from 'node:path';
import { createRequire } from 'node:module';
const ui = process.argv[1];
const require = createRequire(path.join(ui, 'build.mjs'));
const esbuild = require('esbuild');
const built = await esbuild.build({ absWorkingDir: ui, entryPoints: ['popover.ts'], bundle: true, format: 'esm', write: false });
const mod = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));
const observers = [];
globalThis.CSS = { supports: () => false };
globalThis.IntersectionObserver = class {
  disconnected = false;
  constructor() { observers.push(this); }
  observe() {}
  disconnect() { this.disconnected = true; }
};
const tablist = () => ({
  id: '',
  firstElementChild: {},
  lastElementChild: {},
  classList: { remove() {}, toggle() {} },
});
const controller = mod.createPopoverController({});
const first = tablist();
const second = tablist();
controller.attachTablistOverflowHints(first);
controller.attachTablistOverflowHints(second);
assert.equal(observers.length, 2);
assert.equal(observers[0].disconnected, false);
assert.equal(observers[1].disconnected, false);
controller.disconnectAllTablistObservers();
assert.equal(observers[0].disconnected, true);
assert.equal(observers[1].disconnected, true);
console.log('POPOVER_TABLIST_RUNTIME_OK');
"""
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script, str(self.source)],
            cwd=self.source, capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("POPOVER_TABLIST_RUNTIME_OK", proc.stdout)

    def test_catalog_sync_preview_and_apply_runtime(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable for catalog sync behavioral test")
        script = r"""
import assert from 'node:assert/strict';
import path from 'node:path';
import { createRequire } from 'node:module';
const ui = process.argv[1];
const require = createRequire(path.join(ui, 'build.mjs'));
const esbuild = require('esbuild');
const built = await esbuild.build({ absWorkingDir: ui, stdin: {
  contents: `export * from './views/models'; export * from './controllers/settings';`,
  resolveDir: ui,
}, bundle: true, format: 'esm', write: false });
const api = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));
const config = () => ({
  defaults: { model: 'axon/default', provider: null, effort: null, config_mode: 'isolated' },
  mapping: { catalog_mode: 'auto', forwarded_mcp_servers: [], extra_whitelist_keys: [] },
  custom_models: [{ slug: 'agy/stale', display_name: 'agy/stale', provider: 'gateway', default_reasoning_level: 'medium', supported_reasoning_levels: ['low', 'medium'], context_window: 1000000 }],
  excluded_models: ['axon/excluded-one'],
  presets: {},
  disabled_presets: [],
});
const makeModel = (slug, extra = {}) => ({
  slug, display_name: slug, visibility: 'list', source: 'catalog',
  context_window: 200000, default_reasoning_level: 'medium',
  supported_reasoning_levels: ['low', 'medium', 'high'],
  excluded: false, orchestrator_excluded: false, ...extra,
});
const baseData = () => ({
  effective_defaults: { model: 'axon/default', provider: 'gateway' },
  providers: [{ id: 'gateway', base_url: 'http://127.0.0.1:4002/v1' }, { id: 'openai', base_url: null }],
  models: [
    makeModel('axon/default'),
    makeModel('axon/excluded-one', { excluded: true }),
    makeModel('agy/stale', { source: 'custom', context_window: 1000000 }),
  ],
  hidden_models: [makeModel('axon/was-hidden', { visibility: 'hide' })],
  catalog_writable: true,
  catalog_filename: 'models-catelog.local.json',
  workbench_config: config(),
  all_models_count: 4, visible_models_count: 3, hidden_models_count: 1,
  excluded_models: ['axon/excluded-one'],
  standard_efforts: ['low', 'medium', 'high', 'xhigh'],
  presets: {},
});
const preview = {
  ok: true, provider: 'gateway', catalog_writable: true, catalog_filename: 'models-catelog.local.json',
  endpoint: 'https://user:password@example.test/private-secret/v1/models?key=secret#token',
  remote_count: 3, unchanged_count: 1,
  added: [makeModel('axon/new-remote', { context_window: 400000 })],
  unhidden: [], missing_upstream: [],
  remote_models: [
    makeModel('axon/default'),
    makeModel('axon/new-remote', { context_window: 400000 }),
    makeModel('go/new-flash', { context_window: 1000000 }),
  ],
};

// 1. Main active list MUST exclude excluded/hidden models and offer 1-click hide/remove
const data = baseData();
const draft = config();
const closedMgr = api.createModelManagerState();
let html = api.renderModelsView({ isSidecarSurface: true, data, draft, modelManager: closedMgr, searchQuery: '', update: {}, enabled: true, excludeOrchestratorModels: true });
assert.match(html, /可用模型 \(2\)/);
assert.match(html, /data-hide-model="axon\/default"[^>]*disabled/);
assert.match(html, /data-hide-model="agy\/stale"[^>]*>移除<\/button>/);
assert.doesNotMatch(html, /axon\/excluded-one/);
assert.doesNotMatch(html, /已排除/);
assert.match(html, /另有 2 个模型未启用/);
assert.match(html, /data-open-model-manager="off"/);

// 2. Unified manager merges visible + hidden + remote; newly scanned gateway models start OFF by default
const openMgr = { ...api.createModelManagerState(), open: true, provider: 'gateway', preview };
const unified = api.buildUnifiedManagerModels(data, draft, openMgr, true);
const bySlug = Object.fromEntries(unified.map((r) => [r.slug, r]));
assert.equal(bySlug['axon/default'].enabled, true);
assert.equal(bySlug['agy/stale'].enabled, true);
assert.equal(bySlug['axon/was-hidden'].enabled, false);
assert.equal(bySlug['axon/excluded-one'].enabled, false);
assert.equal(bySlug['axon/new-remote'].enabled, false);
assert.equal(bySlug['axon/new-remote'].isNewRemote, true);
assert.equal(bySlug['go/new-flash'].enabled, false);
assert.equal(bySlug['agy/stale'].missingUpstream, true);

// Row & group order must remain 100% invariant when a remote model is promoted into local models (prevents misclicks on rapid toggles)
const beforeOrder = unified.map((r) => r.slug);
const promotedData = structuredClone(data);
promotedData.models.push(makeModel('axon/new-remote', { context_window: 400000 }));
assert.deepEqual(
  api.buildUnifiedManagerModels(promotedData, draft, openMgr, true).map((r) => r.slug),
  beforeOrder,
);

html = api.renderModelsView({ isSidecarSurface: true, data, draft, modelManager: openMgr, searchQuery: '', update: {}, enabled: true, excludeOrchestratorModels: true });
assert.ok(html.indexOf('id="model-manager-panel"') < html.indexOf('class="catalog-list"'));
assert.match(html, /https:\/\/example\.test\/v1\/models/);
assert.doesNotMatch(html, /private-secret|password|key=secret/);
assert.match(html, /data-manager-filter="prefix:axon"/);
assert.match(html, /data-manager-filter="prefix:agy"/);
assert.match(html, /data-manager-filter="prefix:go"/);
assert.match(html, /data-manager-switch="axon\/new-remote"/);
assert.doesNotMatch(html, /data-manager-switch="axon\/new-remote"[^>]*\bchecked\b/);
assert.match(html, /data-manager-switch="axon\/default"[^>]*disabled/);
assert.equal(api.redactedSyncEndpoint('http://127.0.0.1:4002/models'), 'http://127.0.0.1:4002/models');

// 3. Controller 1-click toggle, serialized queue, inline param update, group bulk, and manual add
const calls = [], toasts = [];
globalThis.document = { getElementById: () => null, querySelectorAll: () => [], hidden: false };
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { onLine: true } });
let wbState = baseData();
const ctx = {
  isSidecarSurface: true, workbenchData: wbState, workbenchDraft: config(), resourcesActive: true, activeTab: 'models', viewMode: 'panel',
  configMutationSeq: 0, excludeOrchestratorModels: true, render() {}, errorText: String,
  showToast: (m) => toasts.push(m), extractToolErrorMessage: (_r, fb) => fb,
  callTool: async (tool, args) => {
    calls.push([tool, args]);
    if (tool === 'sync_provider_models') return { structuredContent: preview };
    if (tool === 'apply_catalog_sync') {
      const next = structuredClone(ctx.workbenchData);
      for (const rm of args.remove_custom || []) {
        next.models = next.models.filter((m) => m.slug !== rm);
        next.workbench_config.custom_models = next.workbench_config.custom_models.filter((m) => m.slug !== rm);
      }
      for (const add of args.add || []) {
        next.models.push(makeModel(add.slug, { context_window: add.context_window, supported_reasoning_levels: add.supported_reasoning_levels }));
      }
      for (const un of args.unhide || []) {
        const hit = next.hidden_models.find((m) => m.slug === un);
        if (hit) {
          next.hidden_models = next.hidden_models.filter((m) => m.slug !== un);
          next.models.push({ ...hit, visibility: 'list' });
        }
        next.workbench_config.excluded_models = next.workbench_config.excluded_models.filter((s) => s !== un);
      }
      return { structuredContent: { ok: true, target: args.target, added_count: (args.add || []).length, unhidden_count: (args.unhide || []).length, hidden_count: (args.hide || []).length, updated_count: (args.update || []).length, removed_custom_count: (args.remove_custom || []).length, workbench: next } };
    }
    return { structuredContent: {} };
  },
};
const ctrl = api.createSettingsController(ctx);
ctrl.openModelManager();
await new Promise((r) => setTimeout(r, 10));
assert.equal(calls[0][0], 'sync_provider_models');
assert.equal(ctrl.getModelManager().preview.remote_count, 3);

// Rapid parallel 1-click toggles execute sequentially without losing any click
ctx.workbenchDraft.presets.unsaved = { label: 'keep-me' };
const p1 = ctrl.toggleModelEnabled('agy/stale', false);
const p2 = ctrl.toggleModelEnabled('axon/new-remote', true);
const p3 = ctrl.toggleModelEnabled('axon/was-hidden', true);
await Promise.all([p1, p2, p3]);
assert.deepEqual(calls.slice(1).map(([, a]) => ({ remove_custom: a.remove_custom, hide: a.hide, add: a.add?.map((x) => x.slug), unhide: a.unhide })), [
  { remove_custom: ['agy/stale'], hide: ['agy/stale'], add: [], unhide: [] },
  { remove_custom: undefined, hide: [], add: ['axon/new-remote'], unhide: [] },
  { remove_custom: undefined, hide: [], add: [], unhide: ['axon/was-hidden'] },
]);
assert.equal(ctx.workbenchDraft.presets.unsaved.label, 'keep-me');

// Custom-only workbench toggles remain reversible, while catalog-backed custom rows send both operations.
const savedWorkbench = ctx.workbenchData;
const savedDraft = ctx.workbenchDraft;
ctrl.setModelManagerTarget('workbench_only');
ctx.workbenchData = baseData();
ctx.workbenchDraft = config();
await ctrl.toggleModelEnabled('agy/stale', false);
assert.deepEqual(calls.at(-1)[1].hide, ['agy/stale']);
assert.equal(calls.at(-1)[1].remove_custom, undefined);
ctx.workbenchData = baseData();
ctx.workbenchData.hidden_models.push(makeModel('agy/stale', { visibility: 'hide' }));
ctx.workbenchDraft = config();
await ctrl.toggleModelEnabled('agy/stale', false);
assert.deepEqual(calls.at(-1)[1].hide, ['agy/stale']);
assert.deepEqual(calls.at(-1)[1].remove_custom, ['agy/stale']);
ctx.workbenchData = savedWorkbench;
ctx.workbenchDraft = savedDraft;

// Pending writes lock both sync-target radios and reject target mutation.
ctrl.setModelManagerTarget('codex_catalog');
const managerState = ctrl.getModelManager();
managerState.pendingSlugs.add('agy/stale');
const pendingHtml = api.renderModelManagerPanel(ctx.workbenchData, ctx.workbenchDraft, managerState, true);
assert.equal((pendingHtml.match(/name="catalog-sync-target"[^>]*disabled/g) || []).length, 2);
ctrl.setModelManagerTarget('workbench_only');
assert.equal(managerState.target, 'codex_catalog');
managerState.pendingSlugs.clear();

// Inline parameter update on existing model sends lossless update
ctrl.toggleManagerRowEdit('axon/default');
ctrl.setManagerRowDraft('axon/default', { contextWindow: '512000', effort: 'extended' });
await ctrl.saveManagerRowParams('axon/default');
assert.deepEqual(calls.at(-1)[1].update, [{
  slug: 'axon/default', context_window: 512000,
  default_reasoning_level: 'medium', supported_reasoning_levels: ['low', 'medium', 'high', 'xhigh'],
}]);

// Group bulk OFF skips active default model
await ctrl.toggleManagerGroup('axon', false);
const bulkArgs = calls.at(-1)[1];
assert.ok(!bulkArgs.hide.includes('axon/default'));
assert.ok(bulkArgs.hide.includes('axon/new-remote'));
assert.match(toasts.at(-1), /已保留默认模型/);

ctx.workbenchData = baseData();
ctx.workbenchDraft = config();
ctrl.setModelManagerTarget('codex_catalog');
await ctrl.toggleManagerGroup('agy', false);
const customBulkArgs = calls.at(-1)[1];
assert.deepEqual(customBulkArgs.remove_custom, ['agy/stale']);
assert.deepEqual(customBulkArgs.hide, ['agy/stale']);

// Manual add creates and enables immediately
ctrl.setManagerManualDraft({ slug: 'manual/test-1', contextWindow: '272000', effort: 'full' });
await ctrl.addManualModel();
assert.equal(calls.at(-1)[1].add[0].slug, 'manual/test-1');
assert.equal(calls.at(-1)[1].add[0].context_window, 272000);
assert.equal(ctrl.getModelManager().manual.slug, '');
"""
        result = subprocess.run(
            [node, "--input-type=module", "-e", script, str(self.source)],
            cwd=self.source, capture_output=True, encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_ui_build_static_undeclared_symbol_gate(self) -> None:
        build = subprocess.run(
            ["node", str(self.source / "build.mjs"), "--check"],
            cwd=self.source,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(build.returncode, 0, build.stderr or build.stdout)

    def test_build_rejects_stale_assets_and_versions(self) -> None:
        node = shutil.which("node")
        if not node or not (self.source / "node_modules/esbuild").is_dir():
            self.skipTest("Node and esbuild required")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = shutil.copytree(self.source, root / "ui-src")
            shutil.copy2(self.plugin / "plugin.json", root)

            def check(*args, error=None):
                result = subprocess.run([node, "build.mjs", *args], cwd=src, capture_output=True,
                                        encoding="utf-8", errors="replace", timeout=30)
                if error:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(error, result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)

            check()
            check("--check")
            for asset in ("app.html", "progress.html"):
                path = root / "assets" / asset
                actual = path.read_bytes()
                self.assertNotIn(bytes([13]), actual)
                path.write_bytes(actual + b" ")
                check("--check", error="Stale UI asset")
                path.write_bytes(actual)
            for manifest in (root / "plugin.json", src / "package.json"):
                original = manifest.read_bytes()
                manifest.write_bytes(b'{"version":"0.0.0","type":"module"}')
                check("--check", error="Version mismatch")
                manifest.write_bytes(original)

    def test_live_trace_activity_in_bundled_workbench(self) -> None:
        self.assertIn("data-trace-elapsed data-started-at=", self.app)
        self.assertIn("[data-started-at]:not(#metric-elapsed-timer)", self.app)
        self.assertIn("rail-live-status", self.app)
        self.assertRegex(self.app, r'\.status\s*===\s*"inProgress"')
        self.assertNotIn(chr(0xB7), self.app)

    def test_host_mcp_diagnostic_banner_contract_is_in_source(self) -> None:
        for target, text in (("main.ts", self.main), ("app.html", self.app)):
            with self.subTest(target=target):
                self.assertIn("host_mcp_status", text)
                self.assertIn("MCP_SERVER_STATUS_DISABLED_BY_ADMIN", text)
                self.assertIn("agy-codex MCP 未成功拉起或当前已被禁用", text)
                self.assertIn("若未主动禁用该 MCP，请重启 Antigravity 重新加载", text)
                self.assertIn("agy-codex MCP 当前未连接", text)
                self.assertIn("自动派发暂不可用；请刷新 MCP 或重启 Antigravity", text)
                self.assertIn("当前仍可在工作台查看历史与直连对话。", text)

    def test_no_unicode_middle_dot_in_workbench(self) -> None:
        source = self.plugin / "ui-src"
        assets = self.plugin / "assets"
        for path in (*source.glob("*.ts"), *source.glob("controllers/*.ts"), *source.glob("views/*.ts"), *source.glob("*.css"), *source.glob("*.html"),
                     assets / "app.html", assets / "progress.html", Path(__file__)):
            with self.subTest(path=path.name):
                self.assertNotIn(chr(0xB7), path.read_text(encoding="utf-8"))
        self.assertNotIn(chr(0xB7), self.app)


class TestSidecar(unittest.TestCase):
    def setUp(self) -> None:
        if str(SERVER.parent) not in sys.path:
            sys.path.insert(0, str(SERVER.parent))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "plugin data"
        self.data.mkdir()
        self.marker = self.data / ".agy-codex-data.json"
        write_json(self.marker, {"product": "agy-codex", "schema_version": 1, "created_at": "2026-01-01T00:00:00Z"})
        self.ready = self.data / "sidecar-ready.json"
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir()
        self.env = {k: v for k, v in os.environ.items() if k not in {PORT_ENV, TOKEN_ENV, "AGY_CODEX_DATA_DIR", *LS_ENV}}

    def _request(self, method: str, path: str, headers: dict | None = None,
                 body: bytes | None = None) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        try:
            conn.request(method, path, headers=headers or {}, body=body)
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read()
        finally:
            conn.close()

    def _stop(self, proc: subprocess.Popen) -> tuple[str, str]:
        try:
            out, err = proc.communicate(input=b"x", timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5)
            self.fail("Sidecar did not stop after interrupt")

        return out.decode("utf-8"), err.decode("utf-8")

    def test_snapshot_projection_filters_prompt_and_control_event_preview(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("tested_sidecar_projection", SERVER)
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)
        self.assertIsNotNone(spec.loader)
        spec.loader.exec_module(module)
        projected = module._project({
            "run_id": "turn-two", "thread_group_id": "group", "turn_index": 2,
            "status": "running", "control_events": [{
                "seq": 1, "kind": "steer", "actor": "agent", "disposition": "accepted",
                "reason_code": None, "summary": "steer", "prompt_preview": "secret prompt",
            }], "steer_count": 2,
        }, "turn-two")
        encoded = json.dumps(projected, ensure_ascii=False).encode("utf-8").lower()
        self.assertNotIn(b"prompt", encoded)
        self.assertEqual(projected["steer_count"], 2)
        self.assertNotIn("prompt_preview", projected["control_events"][0])

    def test_snapshot_projects_native_review_and_missing_run_metrics(self) -> None:
        import sidecar_server

        projected = sidecar_server._project({"review_result": {
            "verdict": "findings", "findings": [
                {"message": "no location", "title": "title", "severity": "P1", "line": 0},
                {"message": "has location", "path": "a.py", "line": 3},
            ],
        }}, "turn-one")
        self.assertEqual(projected["status"], "unknown")
        for field in ("turn_index", "completed_commands", "control_seq", "started_at", "elapsed_sec"):
            self.assertIsNone(projected[field], field)
        review = projected["review_result"]
        self.assertEqual(review["kind"], "review")
        first, second = review["findings"]
        self.assertEqual((first["title"], first["severity"], first["line"]), ("title", "P1", None))
        self.assertEqual((second["path"], second["line"]), ("a.py", 3))

    def test_iter_runs_filters_group_control_events_by_turn(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("tested_sidecar_runs", SERVER)
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)
        self.assertIsNotNone(spec.loader)
        spec.loader.exec_module(module)
        group = "20261203-group"
        write_json(self.data / "runs" / "turn-one" / "state.json", {
            "run_id": "turn-one", "thread_group_id": group, "turn_index": 1, "status": "done",
        })
        write_json(self.data / "runs" / "turn-two" / "state.json", {
            "run_id": "turn-two", "thread_group_id": group, "turn_index": 2, "status": "done",
        })
        write_json(self.data / "broker-control" / f"{group}.json", {
            "control_seq": 2,
            "events": [
                {"seq": 1, "kind": "steer", "actor": "agent", "disposition": "accepted",
                 "reason_code": None, "run_id": "turn-one"},
                {"seq": 2, "kind": "steer", "actor": "agent", "disposition": "accepted",
                 "reason_code": None, "run_id": "turn-two"},
            ],
        })
        runs = {run["run_id"]: run for run in module._iter_runs(self.data)}
        self.assertEqual([event["run_id"] for event in runs["turn-one"]["control_events"]], ["turn-one"])
        self.assertEqual([event["run_id"] for event in runs["turn-two"]["control_events"]], ["turn-two"])
        self.assertEqual(runs["turn-two"]["steer_count"], 1)

    def _cleanup_process(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            self._stop(proc)
        else:
            proc.communicate(timeout=5)

    def _launch(self, *, interval: str = "60", ttl: str = "30", use_env: bool = False,
                server: Path = SERVER) -> subprocess.Popen:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        env = {**self.env, PORT_ENV: str(self.port), TOKEN_ENV: TOKEN, "CODEX_HOME": str(self.codex_home)}
        args = ["--heartbeat-interval", interval, "--heartbeat-ttl", ttl]
        if use_env:
            env["AGY_CODEX_DATA_DIR"] = str(self.data)
        else:
            args += ["--data-dir", str(self.data)]
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", RUN_WITH_INTERRUPT, str(server), *args],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(self._cleanup_process, proc)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                code, _, _ = self._request("GET", "/healthz", {"x-sidecar-token": TOKEN})
                if code == 200:
                    return proc
            except OSError:
                time.sleep(0.03)
        self.fail(f"Sidecar did not reach healthy state; process poll={proc.poll()}")

    def _copy_sidecar_server(self) -> Path:
        server_dir = self.root / "agy-codex" / "server"
        shutil.copytree(SERVER.parent, server_dir, ignore=shutil.ignore_patterns("__pycache__"))
        return server_dir / SERVER.name

    def test_workbench_asset_and_running_version_snapshot_after_disk_update(self) -> None:
        from codex_version import SERVER_VERSION

        installed_server = self._copy_sidecar_server()
        plugin = installed_server.parent.parent
        receipt = plugin / ".agy-codex-install.json"
        asset = plugin / "assets" / "app.html"
        asset.parent.mkdir()
        asset.write_text("<!doctype html><html><head><title>Fixture</title></head><body>FULL WORKBENCH</body></html>", encoding="utf-8")
        write_json(receipt, {"product": "agy-codex", "commitSha": "a" * 40})
        # 旧进程仍在服务，升级只替换磁盘文件，不能让快照误报已重启。
        previous = "1.8.2"
        version_module = installed_server.with_name("codex_version.py")
        version_module.write_text(f'SERVER_VERSION = "{previous}"\n', encoding="utf-8", newline="\n")
        write_json(plugin / "plugin.json", {"version": previous})
        self._launch(server=installed_server)
        write_json(receipt, {"product": "agy-codex", "commitSha": "b" * 40})
        shutil.copyfile(SERVER.with_name("codex_version.py"), version_module)
        write_json(plugin / "plugin.json", {"version": SERVER_VERSION})
        status, _, html = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'<meta name="agy-codex-surface" content="sidecar">\n</head>', html)
        self.assertIn(b"FULL WORKBENCH", html)
        status, _, body = self._request("GET", "/api/snapshot", {"x-sidecar-token": TOKEN})
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual((payload["server_version"], payload["server_commit"]), (previous, "a" * 40))
        self.assertEqual((payload["disk_version"], payload["disk_commit"]), (SERVER_VERSION, "b" * 40))
        self.assertNotEqual(payload["server_version"], payload["disk_version"])

    def test_sidecar_alone_syncs_native_titles_for_snapshots_tools_and_mcp_starts(self) -> None:
        if str(SERVER.parent) not in sys.path:
            sys.path.insert(0, str(SERVER.parent))
        import codex_scope
        import mcp_server
        import routing_hook

        cid, archived, active_only = "native-conv", "archived-conv", "active-only-conv"
        titles = {cid: "Native conversation", archived: "Archived conversation", active_only: "Active conversation"}
        ls_calls = []

        class ConversationService(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                if not self.path.startswith("/product.v1.ConversationService/"):
                    self.send_response(404)
                    self.end_headers()
                    return
                method = self.path.removeprefix("/product.v1.ConversationService/")
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                ls_calls.append((method, body, self.headers.get("Connect-Protocol-Version"),
                                 self.headers.get("x-antigravity-csrf-token")))
                if method == "ListConversations":
                    payload = {"conversations": [
                        {"id": cid, "annotations": {"title": titles[cid]}, "state": {"summary": "Not the title"}},
                    ]}
                else:
                    payload = {"conversation": {"annotations": {"title": titles.get(body.get("conversationId"))}}}
                encoded = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        ls = HTTPServer(("127.0.0.1", 0), ConversationService)
        self.addCleanup(ls.server_close)
        threading.Thread(target=ls.serve_forever, daemon=True).start()
        self.addCleanup(ls.shutdown)
        self.env.update({LS_ENV[0]: f"http://127.0.0.1:{ls.server_port}", LS_ENV[1]: "fixture-ls-token"})

        def run_hook(conversation_id):
            with mock.patch.dict(os.environ):
                for key in LS_ENV:
                    os.environ.pop(key, None)
                routing_hook.handle_pre_invocation({
                    "conversationId": conversation_id, "conversationTitle": "Hook fallback",
                }, self.data)

        run_hook(cid)
        cache_path = self.data / codex_scope.TITLE_CACHE_FILENAME
        self.assertFalse(cache_path.exists())
        self.assertEqual(codex_scope.read_active_scope(self.data), (cid, "Hook fallback"))
        for run_id, session in (("old-native-run", cid), ("old-archived-run", archived)):
            write_json(self.data / "runs" / run_id / "state.json", {
                "run_id": run_id, "thread_group_id": run_id, "turn_index": 1, "status": "done",
                "started_at": time.time(), "cwd": str(self.root),
                "parent_session_id": session, "parent_session_title": "Old run title",
            })

        self._launch()
        deadline = time.monotonic() + 5
        while not cache_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(codex_scope.read_cached_titles(self.data), {cid: titles[cid]})

        code, _, raw = self._request("GET", "/api/snapshot", {"x-sidecar-token": TOKEN})
        self.assertEqual(code, 200, raw)
        snapshot = json.loads(raw)
        self.assertEqual({s["id"]: s["title"] for s in snapshot["sessions"]}, {sid: titles[sid] for sid in (cid, archived)})
        self.assertEqual({r["parent_session_id"]: r["parent_session_title"]
                          for g in snapshot["groups"] for r in g["turns"]}, {sid: titles[sid] for sid in (cid, archived)})

        run_hook(active_only)  # Still uncached: the tool request must use the Sidecar's active-scope candidate.
        headers = {"Authorization": "Bearer " + TOKEN, "Origin": f"http://127.0.0.1:{self.port}",
                   "Content-Type": "application/json"}

        def tool(name, **arguments):
            raw = json.dumps({"name": name, "arguments": arguments}).encode()
            code, _, body = self._request("POST", "/api/tool", headers, raw)
            self.assertEqual(code, 200, body)
            response = json.loads(body)
            self.assertFalse(response.get("isError"), response)
            return response["structuredContent"]

        def check_projection(payload):
            for key in ("runs", "groups"):
                self.assertTrue(payload[key], key)
                for item in payload[key]:
                    self.assertEqual(item["parent_session_title"], titles[item["parent_session_id"]])
            for group in payload["groups"]:
                for run in group["runs"]:
                    self.assertEqual(run["parent_session_title"], group["parent_session_title"])

        listed = tool("list_runs")
        # /api/tool triggers title sync in the background so hot session switches never block on LS.
        sync_deadline = time.monotonic() + 3.0
        while listed.get("latest_session_title") != titles[active_only] and time.monotonic() < sync_deadline:
            time.sleep(0.03)
            listed = tool("list_runs")
        check_projection(listed)
        self.assertEqual({s["session_id"]: s["title"] for s in listed["active_sessions"]}, titles)
        self.assertEqual(listed["latest_session_title"], titles[active_only])
        panel = tool("open_codex_panel", run_id="old-native-run")
        self.assertEqual(panel["scope_session_title"], titles[cid])
        self.assertEqual({s["session_id"]: s["title"] for s in panel["active_sessions"]}, titles)
        self.assertEqual(tool("get_run_events", run_id="old-native-run")["parent_session_title"], titles[cid])
        history = tool("get_history")
        check_projection(history)
        self.assertEqual({s["session_id"]: s["title"] for s in history["sessions"]}, {sid: titles[sid] for sid in (cid, archived)})
        for session in history["sessions"]:
            check_projection(session)

        def launch_stub(state, *_args):
            state.launch_confirmed = True
            state.status = "done"
            state.done_event.set()
            state.launch_event.set()

        manager = mcp_server.RunManager(self.data, self.codex_home, enable_broker=False)
        self.addCleanup(manager.shutdown)
        with (mock.patch.dict(os.environ),
              mock.patch.object(mcp_server.codex_run, "find_codex_bin", return_value=sys.executable),
              mock.patch.object(mcp_server.codex_run, "probe_cli_capabilities", return_value={
                  "probed": True, "flags": {"sandbox", "ignore_user_config", "json", "ephemeral", "thread_source"},
              }), mock.patch.object(manager, "_execute_worker", side_effect=launch_stub)):
            for key in LS_ENV:
                os.environ.pop(key, None)
            started = mcp_server.McpServer(manager)._call_tool("start_codex_task", {
                "cwd": str(self.root), "prompt": "Inspect the workspace", "conversation_id": cid,
                "conversation_title": "MCP fallback", "mode": "read-only", "raw": True, "persist": False,
            })["structuredContent"]
        self.assertEqual(started["parent_session_title"], titles[cid])
        self.assertEqual(manager.get_run_events(started["run_id"])["parent_session_title"], titles[cid])
        self.assertEqual(codex_scope.read_active_scope(self.data), (cid, titles[cid]))
        self.assertEqual(codex_scope.read_cached_titles(self.data), titles)
        self.assertEqual(ls_calls, [
            ("ListConversations", {"pageSize": 50, "includeArchived": False}, "1", "fixture-ls-token"),
            ("GetConversation", {"conversationId": archived}, "1", "fixture-ls-token"),
            ("GetConversation", {"conversationId": active_only}, "1", "fixture-ls-token"),
        ])

    def test_authenticated_sidecar_can_pin_and_destroy_runs(self) -> None:
        run_dir = self.data / "runs" / "retained-run"
        write_json(run_dir / "state.json", {"run_id": run_dir.name, "status": "done", "started_at": time.time()})
        self._launch()
        headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                   "Origin": f"http://127.0.0.1:{self.port}"}

        def call(name, **arguments):
            code, _, body = self._request("POST", "/api/tool", headers, json.dumps({
                "name": name, "arguments": {"run_id": run_dir.name, **arguments},
            }).encode())
            self.assertEqual(code, 200, body)
            payload = json.loads(body)
            self.assertFalse(payload.get("isError"), payload)
            return payload["structuredContent"]

        self.assertTrue(call("pin_run")["pinned"])
        self.assertFalse(call("pin_run", pinned=False)["pinned"])
        result = call("destroy_run")
        self.assertEqual(result["destroyed_ids"], [run_dir.name])
        self.assertEqual(result["runs"], [])
        self.assertFalse(run_dir.exists())
        self.assertTrue((self.data / "stats-ledger.jsonl").is_file())

    def test_sidecar_destroy_evicts_cached_mcp_state_from_all_read_paths(self) -> None:
        if str(SERVER.parent) not in sys.path:
            sys.path.insert(0, str(SERVER.parent))
        import mcp_server

        seed = mcp_server.RunManager(self.data, self.codex_home)
        rid = "cached-completed-run"
        state = mcp_server.RunState(
            run_id=rid, cwd=str(self.root), mode="read-only", config_mode="isolated", model=None,
            provider=None, effort=None, preset=None, prompt="sensitive prompt", status="done",
        )
        seed._append_event(state, {"kind": "commentary", "text": "sensitive event"})
        seed._persist_state(state, force=True)
        readers = []
        for method in ("get_run_events", "_get_summary", "get_status", "wait_runs", "list_runs"):
            reader = mcp_server.RunManager(self.data, self.codex_home)
            reader._runs[rid] = state
            before = reader.get_run_events(rid)
            self.assertEqual(before["prompt"], "sensitive prompt")
            self.assertEqual(before["events"][0]["text"], "sensitive event")
            self.assertIn(rid, reader._summary_cache)
            readers.append((method, reader))

        self._launch()
        headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                   "Origin": f"http://127.0.0.1:{self.port}"}
        status, _, body = self._request("POST", "/api/tool", headers,
                                        json.dumps({"name": "destroy_run", "arguments": {"run_id": rid}}).encode())
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["structuredContent"]["destroyed_ids"], [rid])
        for method, reader in readers:
            with self.subTest(method=method):
                read = getattr(reader, method)
                if method == "list_runs":
                    self.assertEqual(read(_prune=False), [])
                else:
                    arg = [rid] if method in ("get_status", "wait_runs") else rid
                    with self.assertRaisesRegex(ValueError, f"Unknown run_id: {rid}"):
                        read(arg)
                self.assertNotIn(rid, reader._runs)
                self.assertNotIn(rid, reader._summary_cache)

    def test_authenticated_sidecar_exposes_probe_and_cli_install_tools(self) -> None:
        self._launch()
        headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                   "Origin": f"http://127.0.0.1:{self.port}"}

        def call_raw(name, arguments):
            code, _, body = self._request("POST", "/api/tool", headers, json.dumps({
                "name": name, "arguments": arguments,
            }).encode())
            self.assertEqual(code, 200, body)
            return json.loads(body)

        cfg = call_raw("get_workbench_config", {})
        self.assertFalse(cfg.get("isError"), cfg)
        sc = cfg["structuredContent"]
        self.assertIn("onboarding", sc["doctor"])
        self.assertIn("npm", sc["doctor"]["checks"])
        self.assertEqual(sc["cli_install"]["status"], "idle")
        for model in sc.get("models") or []:
            self.assertIn("probe", model)
            self.assertIn(model["probe"]["status"], ("untested", "verified", "failed"))

        install_status = call_raw("get_cli_install_status", {})
        self.assertFalse(install_status.get("isError"), install_status)
        self.assertEqual(install_status["structuredContent"]["status"], "idle")

        rejected = call_raw("start_cli_install", {"confirm": False})
        self.assertTrue(rejected.get("isError"), rejected)

        bad_probe = call_raw("probe_model_connectivity", {"model": "", "timeout": 10})
        self.assertTrue(bad_probe.get("isError"), bad_probe)

    def test_tool_endpoint_checks_auth_origin_content_size_and_exact_allowlist(self) -> None:
        proc = self._launch()
        _, redirect, _ = self._request("GET", "/?token=" + quote(TOKEN, safe="") + "&conversationId=conv-123")
        sid = redirect["Location"].partition("=")[2]
        headers = {"Authorization": "Bearer " + sid, "Origin": f"http://127.0.0.1:{self.port}",
                   "Content-Type": "application/json; charset=utf-8"}

        def tool(name, arguments=None):
            body = json.dumps({"name": name, "arguments": arguments if arguments is not None else {}}).encode()
            code, _, result = self._request("POST", "/api/tool", headers, body)
            return code, json.loads(result) if code == 200 else result

        valid = b'{"name":"list_runs"}'
        # Antigravity hosts Sidecar webviews via direct loopback, host proxy (plugin:// / loopback proxy), or remote same-origin gateway.
        for patch in (
            {"Origin": f"http://localhost:{self.port}"},
            {"Origin": f"http://localhost:{self.port}", "Sec-Fetch-Site": "same-origin"},
            {"Origin": f"http://[::1]:{self.port}", "Sec-Fetch-Site": "same-origin"},
            {"Origin": "plugin://agy-codex-workbench"},
            {"Origin": "vscode-webview://12345abc", "Sec-Fetch-Site": "same-origin"},
            {"Origin": "null"},
            {"Origin": "null", "Sec-Fetch-Site": "none"},
            {"Origin": "http://127.0.0.1:43210"},
            {"Origin": "http://localhost:43210", "Sec-Fetch-Site": "same-origin"},
            {"Origin": "https://gw.example.test", "Sec-Fetch-Site": "same-origin"},
        ):
            with self.subTest(allowed=patch):
                self.assertEqual(self._request("POST", "/api/tool", {**headers, **patch}, valid)[0], 200)
        # Proxy-stripped Origin with valid Bearer credential is also accepted when not cross-site.
        self.assertEqual(self._request("POST", "/api/tool", {k: v for k, v in headers.items() if k != "Origin"}, valid)[0], 200)
        for patch, expected, reason in (
            ({"Authorization": "Bearer wrong"}, 401, None),
            ({"Origin": "null", "Sec-Fetch-Site": "cross-site"}, 403, b"origin_cross_site"),
            ({"Origin": "http://localhost:1", "Sec-Fetch-Site": "same-site"}, 403, b"origin_cross_site"),
            ({"Origin": f"http://localhost:{self.port}", "Sec-Fetch-Site": "cross-site"}, 403, b"origin_cross_site"),
            ({"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}, 403, b"origin_cross_site"),
            ({"Origin": "https://evil.example"}, 403, b"origin_untrusted"),
            ({"Origin": "file://local"}, 403, b"origin_malformed"),
            ({"Origin": "data:text/html"}, 403, b"origin_malformed"),
            ({"Origin": "javascript:alert(1)"}, 403, b"origin_malformed"),
            ({"Origin": "plugin://bad/path"}, 403, b"origin_malformed"),
            ({"Origin": f"http://user@localhost:{self.port}"}, 403, b"origin_malformed"),
            ({"Origin": "http://localhost:99999"}, 403, b"origin_malformed"),
            ({"Origin": "http://localhost:abc"}, 403, b"origin_malformed"),
            ({"Content-Type": "text/plain"}, 415, None),
        ):
            with self.subTest(rejected=patch):
                code, _, resp_body = self._request("POST", "/api/tool", {**headers, **patch}, valid)
                self.assertEqual(code, expected)
                if reason is not None:
                    self.assertIn(reason, resp_body)
        self.assertEqual(self._request("POST", "/api/tool", {**headers, "Content-Length": "262145"}, b"")[0], 413)
        self.assertEqual(self._request("POST", "/api/tool", headers, valid.ljust(262144, b" "))[0], 200)
        for body in (b"{broken", b"[]", b'{"name":"list_runs","arguments":NaN}'):
            self.assertEqual(self._request("POST", "/api/tool", headers, body)[0], 400)
        for name in (None, [], "start_codex_task", "reply_codex_task", "wait_codex_task", "stop_codex_task",
                     "close_codex_task", "list_codex_models", "show_codex_progress", "List_Runs", "list_runs "):
            with self.subTest(name=name):
                code, resp_body = tool(name)
                self.assertEqual(code, 403)
                self.assertIn(b"tool_not_allowed", resp_body)
        code, error = tool("start_user_task", {"prompt": "Missing cwd"})
        self.assertEqual(code, 200)
        self.assertIs(error["isError"], True)
        self.assertIn("'cwd' is required", error["structuredContent"]["error"])
        code, toggle = tool("toggle_codex_enabled", {"enabled": False})
        self.assertEqual(code, 200)
        self.assertIs(toggle["structuredContent"]["enabled"], False)
        code, panel = tool("open_codex_panel")
        self.assertEqual(code, 200)
        self.assertIs(panel["structuredContent"]["enabled"], False)
        from codex_version import SERVER_VERSION
        self.assertEqual(panel["structuredContent"]["server_version"], SERVER_VERSION)
        code, _, body = self._request("GET", "/api/snapshot", {"x-sidecar-token": TOKEN})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["server_version"], panel["structuredContent"]["server_version"])
        out, err = self._stop(proc)
        self.assertEqual(proc.returncode, 0, err)
        self.assertNotIn(sid, out + err)
        self.assertNotIn(TOKEN, out + err)

    def test_sidecar_cancel_reaches_mcp_worker_and_shutdown_reaps_its_own_worker(self) -> None:
        if str(SERVER.parent) not in sys.path:
            sys.path.insert(0, str(SERVER.parent))
        import codex_run
        import mcp_server

        fake = self.root / "fake_codex.py"
        fake.write_text(
            'import sys, time\n'
            'if "--help" in sys.argv:\n'
            '    print("Usage: codex exec [OPTIONS]\\n  --ignore-user-config\\n  --sandbox <MODE>\\n  --json\\n  --ephemeral")\n'
            'elif "--version" in sys.argv:\n'
            '    print("codex-cli 0.172.0")\n'
            'else:\n'
            '    sys.stdin.read()\n'
            '    time.sleep(25)\n', encoding="utf-8",
        )
        launcher = self.root / ("fake_codex.cmd" if os.name == "nt" else "fake_codex")
        if os.name == "nt":
            launcher.write_text(f'@echo off\r\n"{sys.executable}" "{fake}" %*\r\n', encoding="utf-8", newline="")
        else:
            launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n', encoding="utf-8")
            launcher.chmod(0o755)
        self.env["CODEX_BIN"] = str(launcher)
        sidecar_process = self._launch()
        headers = {"Authorization": "Bearer " + TOKEN, "Origin": f"http://127.0.0.1:{self.port}",
                   "Content-Type": "application/json"}

        def tool(name, **arguments):
            raw = json.dumps({"name": name, "arguments": arguments}).encode()
            code, _, result = self._request("POST", "/api/tool", headers, raw)
            self.assertEqual(code, 200)
            result = json.loads(result)
            self.assertFalse(result.get("isError"), result)
            return result["structuredContent"]

        manager = mcp_server.RunManager(self.data, self.codex_home)
        self.addCleanup(manager.shutdown)
        params = {"prompt": "Hold until cancellation", "cwd": str(self.root), "raw": True, "persist": False}
        with mock.patch.dict(os.environ, {"CODEX_BIN": str(launcher)}):
            state = manager.start_run(params)
        owned_process = state.process
        self.assertIsNotNone(owned_process)
        with mock.patch.object(codex_run, "terminate_process_tree", wraps=codex_run.terminate_process_tree) as reclaim:
            self.assertEqual(tool("cancel_run", run_id=state.run_id)["status"], "cancelled")
            self.assertTrue(state.done_event.wait(5))
            self.assertTrue(any(call.args[0] is owned_process for call in reclaim.call_args_list))
        self.assertIsNotNone(owned_process.poll())
        self.assertEqual(state.status, "cancelled")

        own = tool("start_user_task", **params)
        path = self.data / "runs" / own["run_id"] / "state.json"
        child = json.loads(path.read_bytes())
        self.assertTrue(codex_run.has_process_identity(child["pid"], child["process_create_time"]))
        self._stop(sidecar_process)
        self.assertEqual(sidecar_process.returncode, 0)
        self.assertFalse(codex_run.has_process_identity(child["pid"], child["process_create_time"]))
        self.assertEqual(json.loads(path.read_bytes())["status"], "cancelled")

    def test_missing_and_invalid_host_credentials_exit_without_files(self) -> None:
        for port, token in [(None, TOKEN), ("12345", None), ("12345", ""), ("invalid", TOKEN), ("0", TOKEN),
                            ("65536", TOKEN), ("-1", TOKEN), ("1.5", TOKEN)]:
            with self.subTest(port=port, token_present=bool(token)):
                env = self.env.copy()
                if port is not None:
                    env[PORT_ENV] = port
                if token is not None:
                    env[TOKEN_ENV] = token
                proc = subprocess.run([sys.executable, "-B", str(SERVER)], env=env, capture_output=True, timeout=4)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(b"not starting", proc.stderr)
                self.assertNotIn(TOKEN.encode(), proc.stderr + proc.stdout)
                self.assertFalse(self.ready.exists())

    def test_token_match_uses_constant_time_comparison(self) -> None:
        spec = importlib.util.spec_from_file_location("tested_sidecar", SERVER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        handler = module.Handler.__new__(module.Handler)
        handler.server = SimpleNamespace(token=TOKEN.encode())
        with mock.patch.object(module.hmac, "compare_digest", wraps=hmac.compare_digest) as compare:
            self.assertTrue(handler._matches_token(TOKEN))
            compare.assert_called_once_with(TOKEN.encode(), TOKEN.encode())
            compare.reset_mock()
            self.assertFalse(handler._matches_token("wrong", header=True))
            self.assertTrue(compare.called)

    def test_origin_session_auth_and_security_headers_never_log_credentials(self) -> None:
        proc = self._launch()
        bad = "BAD-TOKEN-DO-NOT-LOG"
        for path, headers in [("/healthz", {"x-sidecar-token": bad}), ("/?token=" + bad, {}),
                              ("/api/snapshot?token=" + quote(TOKEN), {}), ("/api/snapshot", {})]:
            with self.subTest(path=path, headers=headers):
                self.assertEqual(self._request("GET", path, headers)[0], 401)
        self.assertEqual(self._request("GET", "/healthz", {"x-sidecar-token": TOKEN})[0], 200)
        self.assertEqual(self._request("GET", "/healthz", {"Authorization": "Bearer " + TOKEN})[0], 200)
        code, redirect, body = self._request("GET", "/?token=" + quote(TOKEN, safe=""))
        self.assertEqual((code, body), (302, b""))
        self.assertRegex(redirect["Location"], r"^/#sid=[a-f0-9]{64}$")
        sid = redirect["Location"].split("=", 1)[1]
        self.assertNotIn(TOKEN, redirect["Location"])
        code, page_headers, page = self._request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b'<meta name="agy-codex-surface" content="sidecar">', page)
        self.assertNotIn(TOKEN.encode(), page)
        self.assertNotIn(sid.encode(), page)
        self.assertEqual(self._request("GET", "/healthz", {"x-sidecar-token": sid})[0], 200)
        code, snapshot_headers, body = self._request("GET", "/api/snapshot", {"Authorization": "Bearer " + sid})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["groups"], [])
        denied = self._request("GET", "/healthz", {"Cookie": f"agy_codex_sidecar_session={sid}"})[1]
        with socket.create_connection(("127.0.0.1", self.port), timeout=2) as conn:
            conn.sendall(b"GET /healthz\r\n\r\n")
            with conn.makefile("rb") as raw:
                response = raw.read()
        self.assertIn(b"401 Unauthorized", response)
        self.assertIn(b"Cache-Control: no-store", response)
        for headers in (redirect, page_headers, snapshot_headers, denied):
            self.assertNotIn("Set-Cookie", headers)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(headers["Pragma"], "no-cache")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Content-Security-Policy"], "default-src 'none'; style-src 'unsafe-inline'; "
                             "script-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'")
        out, err = self._stop(proc)
        self.assertEqual(proc.returncode, 0, err)
        for secret in (bad, TOKEN, quote(TOKEN, safe=""), sid):
            self.assertNotIn(secret, out + err)

    def test_host_configured_external_origin_and_default_port_normalization(self) -> None:
        spec = importlib.util.spec_from_file_location("tested_sidecar_origin", SERVER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module._normalize_origin("http://localhost"), ("http", "localhost", 80))
        self.assertEqual(module._normalize_origin("HTTPS://GW.Example.Test"), ("https", "gw.example.test", 443))
        self.assertIsNone(module._normalize_origin("http://localhost:99999"))
        self.assertIsNone(module._normalize_origin("http://localhost:abc"))
        self.assertIsNone(module._normalize_origin("http://localhost:80/path"))

        self.env["ANTIGRAVITY_SIDECAR_ALLOWED_ORIGINS"] = "https://gw.example.test, http://127.0.0.1:43210"
        proc = self._launch()
        _, redirect, _ = self._request("GET", "/?token=" + quote(TOKEN, safe=""))
        sid = redirect["Location"].partition("=")[2]
        base_headers = {"Authorization": "Bearer " + sid, "Content-Type": "application/json"}
        valid = b'{"name":"list_runs"}'
        self.assertEqual(self._request("POST", "/api/tool", {**base_headers, "Origin": "https://gw.example.test"}, valid)[0], 200)
        self.assertEqual(self._request("POST", "/api/tool", {**base_headers, "Origin": "http://127.0.0.1:43210"}, valid)[0], 200)
        self.assertEqual(
            self._request("POST", "/api/tool", {**base_headers, "Origin": "https://gw.example.test", "Sec-Fetch-Site": "cross-site"}, valid)[0],
            403,
        )
        self.assertEqual(self._request("POST", "/api/tool", {**base_headers, "Origin": "https://other.example.test"}, valid)[0], 403)
        self._stop(proc)

    @staticmethod
    def _should_skip_windows_browser_smoke() -> bool:
        if os.name != "nt":
            return False
        if os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") == "1" or bool(os.environ.get("CODEX_SANDBOX")):
            return True
        return os.environ.get("AGY_CODEX_RUN_BROWSER_TESTS") != "1"

    def test_headless_chromium_smoke_skips_on_windows_by_default_and_in_sandbox(self) -> None:
        for env_patch in (
            {},
            {"CODEX_SANDBOX_NETWORK_DISABLED": "1"},
            {"AGY_CODEX_RUN_BROWSER_TESTS": "1", "CODEX_SANDBOX_NETWORK_DISABLED": "1"},
        ):
            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in {"AGY_CODEX_RUN_BROWSER_TESTS", "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_SANDBOX"}
            }
            clean_env.update(env_patch)
            with (
                self.subTest(env_patch=env_patch),
                mock.patch.object(os, "name", "nt"),
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("Must not launch browser on Windows")),
            ):
                with self.assertRaises(unittest.SkipTest):
                    self.test_headless_chromium_isolates_session_storage_between_ports_in_same_tab()

    def test_headless_chromium_isolates_session_storage_between_ports_in_same_tab(self) -> None:
        if self._should_skip_windows_browser_smoke():
            self.skipTest(
                "Skipping headless Chromium smoke test on Windows by default "
                "(set AGY_CODEX_RUN_BROWSER_TESTS=1 on a trusted non-sandbox host to enable)"
            )
        chrome = next((exe for name in ("msedge", "chromium", "chromium-browser", "google-chrome", "chrome")
                       if (exe := shutil.which(name))), None)
        if not chrome and os.name == "nt":
            chrome = next((str(path) for relative in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe")
                           for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
                           if (base := os.environ.get(env))
                           if (path := Path(base) / relative).is_file()), None)
        node = shutil.which("node")
        if not chrome or not node or subprocess.run([node, "-e", "process.exit(typeof WebSocket!=='function'?1:0)"],
                                                    timeout=5, capture_output=True).returncode:
            self.skipTest("Chromium and Node with built-in WebSocket are required for browser smoke coverage")
        fallback_server = self._copy_sidecar_server()
        origins, sids = [], []
        for _ in range(2):
            self._launch(server=fallback_server)
            origins.append(f"http://127.0.0.1:{self.port}")
            _, headers, _ = self._request("GET", "/?token=" + quote(TOKEN, safe=""))
            self.assertNotIn("Set-Cookie", headers)
            sids.append(headers["Location"].split("=", 1)[1])
        self.assertNotEqual(*sids)
        self.assertEqual(self._request("GET", "/api/snapshot", {"Authorization": "Bearer " + sids[0]})[0], 401)
        profile = self.root / "chromium-profile"
        browser = subprocess.Popen([
            chrome, "--headless", "--disable-gpu", "--disable-background-networking", "--disable-component-update",
            "--no-first-run", "--no-default-browser-check", "--disable-sync", "--remote-debugging-port=0",
            f"--user-data-dir={profile}", "about:blank",
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._stop_browser, browser)
        port_file = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 10
        port = None
        while time.monotonic() < deadline and browser.poll() is None:
            if port_file.is_file():
                if lines := port_file.read_text(encoding="utf-8").splitlines():
                    port = lines[0]
                    break
            time.sleep(.05)
        self.assertIsNotNone(port, f"Chromium did not publish its debugging port: {browser.poll()}")
        program = r"""
const [port,a,b,query,sidA,sidB]=process.argv.slice(1);
(async()=>{
  const tabs=await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const ws=new WebSocket(tabs.find(tab=>tab.type==='page').webSocketDebuggerUrl);
  await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject;});
  let next=0;
  const pending=new Map();
  ws.onmessage=({data})=>{const msg=JSON.parse(data);if(pending.has(msg.id))pending.get(msg.id)(msg);};
  const call=(method,params)=>new Promise((resolve,reject)=>{
    const id=++next;pending.set(id,msg=>{pending.delete(id);msg.error?reject(msg.error):resolve(msg.result);});
    ws.send(JSON.stringify({id,method,params}));
  });
  async function verify(url,origin,sid,notice){
    await call('Page.navigate',{url});
    for(let i=0;i<100;i++){
      await new Promise(resolve=>setTimeout(resolve,50));
      const r=await call('Runtime.evaluate',{returnByValue:true,expression:`({origin:location.origin,
        url:location.href,sid:sessionStorage.getItem('agy_codex_sidecar_sid'),
        notice:document.querySelector('#notice')?.textContent||''})`});
      const data=r.result.value;
      if(data?.origin===origin&&data.url===origin+'/'&&data.sid===sid&&data.notice.includes(notice))return;
    }
    throw new Error('Unexpected sessionStorage or snapshot state after navigation');
  }
  try{
    await verify(a+query,a,sidA,'当前范围没有任务');
    await verify(b+'/',b,null,'认证已失效');
    await verify(b+query,b,sidB,'当前范围没有任务');
    await verify(a+'/',a,sidA,'当前范围没有任务');
    await verify(b+'/',b,sidB,'当前范围没有任务');
  }finally{ws.close();}
})().catch(error=>{console.error(error);process.exit(1);});
"""
        result = subprocess.run([node, "-e", program, port, *origins, "/?token=" + quote(TOKEN, safe=""), *sids],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))

    @staticmethod
    def _stop_browser(browser: subprocess.Popen) -> None:
        if browser.poll() is None:
            browser.terminate()
        try:
            browser.wait(timeout=8)
        except subprocess.TimeoutExpired:
            browser.kill()
            browser.wait(timeout=5)

    def test_restart_requests_main_loop_cleanup_before_exiting(self) -> None:
        import sidecar_server

        cleanup = []
        with mock.patch.object(sidecar_server.mcp_server, "RunManager") as manager_cls:
            server = sidecar_server.SidecarHTTPServer(0, TOKEN, self.data)
        manager = manager_cls.return_value
        manager.shutdown.side_effect = lambda: cleanup.append("shutdown")
        manager.detach_ui.side_effect = lambda: cleanup.append("detach")
        self.assertFalse(server.stopped.is_set())
        self.assertEqual(server.requested_exit_code, 0)

        def request():
            self.assertTrue(server.schedule_restart(delay_sec=0))
            self.assertFalse(server.schedule_restart(delay_sec=0))
            self.assertTrue(server.stopped.wait(2))
            self.assertEqual(cleanup, [])

        with mock.patch.dict(os.environ, {PORT_ENV: str(server.server_port), TOKEN_ENV: TOKEN}),                 mock.patch.object(sidecar_server, "SidecarHTTPServer", return_value=server),                 mock.patch.object(server, "handle_request", side_effect=request),                 mock.patch.object(sidecar_server, "Heartbeat") as heartbeat_cls:
            heartbeat_cls.return_value.close.side_effect = lambda: cleanup.append("heartbeat")
            self.assertEqual(sidecar_server.main(["--data-dir", str(self.data)]), 75)
        self.assertEqual(cleanup, ["shutdown", "heartbeat", "detach"])
        self.assertEqual(server.socket.fileno(), -1)

    def test_restart_subprocess_removes_heartbeat_and_fallback_stops_on_401(self) -> None:
        proc = self._launch(server=self._copy_sidecar_server())
        self.assertTrue(self.ready.is_file())
        code, _, html = self._request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"document.hidden", html)
        self.assertRegex(html, rb"response.status===401\)\{\s*clearInterval\(")
        self.assertIn("重新打开 Sidecar".encode(), html)
        code, _, body = self._request("POST", "/api/tool", {
            "x-sidecar-token": TOKEN, "Content-Type": "application/json",
        }, b'{"name":"restart_sidecar"}')
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["structuredContent"]["restarting"])
        proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 75)
        self.assertFalse(self.ready.exists())

    def test_host_probe_only_accepts_known_states_and_survives_bad_status_line(self) -> None:
        import sidecar_server

        env = {LS_ENV[0]: "127.0.0.1:12345"}
        spec = {"serverName": "agy-codex_codex"}
        with mock.patch.object(sidecar_server.urllib.request, "build_opener") as build:
            opened = build.return_value.open
            response = opened.return_value.__enter__.return_value
            for states, expected, ready in (
                ([{"spec": spec}], "UNKNOWN", None),
                ([{"spec": spec, "status": "MCP_SERVER_STATUS_STARTING"}], "UNKNOWN", None),
                ([{"spec": spec, "status": {"code": "MCP_SERVER_STATUS_READY"}}], "READY", True),
                ([{"spec": spec, "status": "MCP_SERVER_STATUS_DISABLED_BY_ADMIN"}], "DISABLED_BY_ADMIN", False),
                ([{"spec": spec, "status": "MCP_SERVER_STATUS_CONNECTED", "error": "synthetic"}], "ERROR", False),
                ([{"spec": {"serverName": "other_codex", "pluginName": "agy-codex"},
                   "status": "MCP_SERVER_STATUS_READY"}], "NOT_REGISTERED", False),
                ([None], "UNKNOWN", None), ([], "NOT_REGISTERED", False),
            ):
                with self.subTest(expected=expected):
                    response.read.return_value = json.dumps({"states": states}).encode()
                    sample = sidecar_server._probe_host_mcp_status(environment=env)
                    self.assertIs(sample["ready"], ready)
                    self.assertEqual(sample["status"], "MCP_SERVER_STATUS_" + expected)
                    self.assertNotIn("error", sample)
            opened.side_effect = http.client.BadStatusLine("invalid")
            self.assertIsNone(sidecar_server._probe_host_mcp_status(environment=env)["ready"])

    def test_heartbeat_records_host_mcp_status_and_snapshot_exposes_cache(self) -> None:
        import sidecar_server
        import codex_storage
        status = {
            "server_name": "agy-codex_codex",
            "status": "MCP_SERVER_STATUS_DISABLED_BY_ADMIN",
            "ready": False,
            "checked_at": time.time(),
        }
        with mock.patch.object(sidecar_server, "_probe_host_mcp_status", return_value=status):
            heartbeat = sidecar_server.Heartbeat(self.data, 60.0, 30.0)
            heartbeat.publish()
        ready = json.loads(self.ready.read_text(encoding="utf-8"))
        self.assertEqual(ready["host_mcp_status"], status)
        checked = codex_storage.check_sidecar_ready(self.data, pid_alive_fn=lambda pid: True)
        self.assertEqual(checked["host_mcp_status"], status)
        snapshot = sidecar_server.snapshot(self.data, None, False, host_mcp_status=status)
        self.assertEqual(snapshot["host_mcp_status"], status)

    def test_heartbeat_refresh_thread_recovers_after_probe_raises(self) -> None:
        import codex_storage
        import sidecar_server

        recovered = threading.Event()
        def observe(sample):
            if sample and sample["ready"] is True:
                recovered.set()

        heartbeat = sidecar_server.Heartbeat(self.data, 0.02, 30, status_callback=observe)
        with mock.patch.object(sidecar_server, "_probe_host_mcp_status", side_effect=[
            RuntimeError("start"), http.client.BadStatusLine("refresh"),
            codex_storage.host_mcp_sample("MCP_SERVER_STATUS_READY"),
        ]):
            try:
                heartbeat.start()
                self.assertTrue(recovered.wait(2))
                self.assertTrue(heartbeat.thread.is_alive())
            finally:
                heartbeat.close()
        self.assertFalse(self.ready.exists())

    def test_host_diagnostics_survive_probe_failure_without_extending_sample_ttl(self) -> None:
        import codex_storage
        import sidecar_server

        callbacks = []
        heartbeat = sidecar_server.Heartbeat(self.data, 60, 30, status_callback=callbacks.append)
        expected = {"server_name": "agy-codex_codex", "status": "MCP_SERVER_STATUS_ERROR",
                    "ready": False, "checked_at": 1000.0}
        with mock.patch.object(sidecar_server.time, "time", return_value=1000.0) as now, mock.patch.object(
            sidecar_server, "_probe_host_mcp_status", side_effect=[
                RuntimeError("probe"), {**expected, "error": "synthetic", "detail": "extra"},
                http.client.BadStatusLine("invalid"), None, RuntimeError("probe"),
            ],
        ):
            heartbeat.publish()
            self.assertIsNone(callbacks[-1]["ready"])
            for current in (1000.0, 1010.0, 1029.99):
                now.return_value = current
                heartbeat.publish()
                self.assertEqual(callbacks[-1], expected)
                self.assertEqual(json.loads(self.ready.read_bytes())["host_mcp_status"], expected)
            now.return_value = 1030.0
            ready = codex_storage.check_sidecar_ready(self.data)
            self.assertTrue(ready["ready"])
            self.assertIsNone(ready["host_mcp_status"])
            heartbeat.publish()
            self.assertIsNone(callbacks[-1]["ready"])
            self.assertEqual(callbacks[-1]["checked_at"], 1030.0)

    def test_host_status_rejects_wrong_server_invalid_timestamp_and_forced_readiness(self) -> None:
        import codex_storage
        import sidecar_server

        heartbeat = sidecar_server.Heartbeat(self.data, 60, 30)
        with mock.patch.object(sidecar_server, "_probe_host_mcp_status", return_value=None):
            heartbeat.publish()
        data = json.loads(self.ready.read_bytes())
        now = data["updated_at"]
        status = {"ready": True, "server_name": "agy-codex_codex", "checked_at": now,
                  "status": "MCP_SERVER_STATUS_READY"}
        for changes in (
            {"server_name": "other"}, {"status": "UNKNOWN\nINJECTED"}, {"ready": 1}, {"error": "synthetic"},
            {"checked_at": True}, {"checked_at": now + 1}, {"checked_at": now - 31}, {"checked_at": 10 ** 400},
        ):
            with self.subTest(changes=changes):
                write_json(self.ready, {**data, "host_mcp_status": {**status, **changes}})
                checked = codex_storage.check_sidecar_ready(self.data, now=now)
                self.assertTrue(checked["ready"])
                self.assertIsNone(checked["host_mcp_status"])
        self.assertIsNone(sidecar_server.snapshot(
            self.data, None, False, host_mcp_status={**status, "checked_at": now - 31},
        )["host_mcp_status"])

    def test_first_panel_and_snapshot_share_only_sanitized_host_status(self) -> None:
        marker = "synthetic-probe-marker"
        raw = json.dumps({"states": [{
            "spec": {"serverName": "agy-codex_codex"}, "status": "MCP_SERVER_STATUS_READY",
            "error": "Authorization: Bearer " + marker + "\n\x00",
        }]}).encode()

        class Registry(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        registry = HTTPServer(("127.0.0.1", 0), Registry)
        self.addCleanup(registry.server_close)
        threading.Thread(target=registry.serve_forever, daemon=True).start()
        self.addCleanup(registry.shutdown)
        self.env[LS_ENV[0]] = f"127.0.0.1:{registry.server_port}"
        self._launch()
        ready = self.ready.read_bytes()
        sample = json.loads(ready)["host_mcp_status"]
        self.assertNotIn(marker.encode(), ready)
        self.assertEqual(set(sample), {"server_name", "status", "ready", "checked_at"})
        self.assertIs(sample["ready"], False)
        self.assertEqual(sample["status"], "MCP_SERVER_STATUS_ERROR")
        headers = {"x-sidecar-token": TOKEN, "Content-Type": "application/json"}
        for tool in ("open_codex_panel", "list_runs", "get_workbench_config", None):
            if tool:
                code, _, body = self._request("POST", "/api/tool", headers, json.dumps({"name": tool}).encode())
            else:
                code, _, body = self._request("GET", "/api/snapshot", headers)
            self.assertEqual(code, 200)
            self.assertNotIn(marker.encode(), body)
            payload = json.loads(body)
            self.assertEqual((payload["structuredContent"] if tool else payload)["host_mcp_status"], sample)

    def test_heartbeat_is_refreshed_secret_free_and_owned_by_this_instance(self) -> None:
        proc = self._launch(interval="0.07", ttl="2", use_env=True)
        ready = json.loads(self.ready.read_bytes())
        self.assertEqual(set(ready), {"product", "layout", "instance_id", "data_dir_hash", "pid", "updated_at", "ttl_sec"})
        self.assertEqual(ready["layout"], "sidecar-capsule")
        self.assertEqual(ready["product"], "agy-codex")
        self.assertEqual(ready["pid"], proc.pid)
        self.assertEqual(ready["ttl_sec"], 2)
        self.assertEqual(ready["data_dir_hash"], hashlib.sha256(str(self.data.resolve()).encode()).hexdigest()[:16])
        self.assertEqual(str(uuid.UUID(ready["instance_id"])), ready["instance_id"])
        self.assertNotIn(TOKEN.encode(), self.ready.read_bytes())
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            next_ready = json.loads(self.ready.read_bytes())
            if next_ready["updated_at"] > ready["updated_at"]:
                break
            time.sleep(0.02)
        self.assertGreater(next_ready["updated_at"], ready["updated_at"])
        self.assertEqual(next_ready["instance_id"], ready["instance_id"])
        marker_before = self.marker.read_bytes()
        self._stop(proc)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(set(self.data.iterdir()), {self.marker, self.data / "runs"})
        self.assertEqual(list((self.data / "runs").iterdir()), [])
        self.assertEqual(self.marker.read_bytes(), marker_before)

        proc = self._launch()
        other = {**ready, "instance_id": str(uuid.uuid4())}
        write_json(self.ready, other)
        self._stop(proc)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(self.ready.read_bytes()), other)

    def test_unowned_and_missing_roots_are_not_modified(self) -> None:
        self.marker.unlink()
        proc = self._launch()
        self._stop(proc)
        self.assertEqual(list(self.data.iterdir()), [])
        self.data.rmdir()
        proc = self._launch()
        self._stop(proc)
        self.assertFalse(self.data.exists())

    def test_snapshot_projects_only_allowed_fields_and_filters_grouped_runs(self) -> None:
        raw = {
            "run_id": "one", "thread_group_id": "thread", "turn_index": 1, "title": "Read only", "status": "done",
            "parent_session_id": "parent-a", "parent_session_title": "Session A", "started_at": 1,
            "completed_commands": 4, "work_digest": "first summary", "health_reason": {"secret": "hidden"},
            "prompt": "raw prompt secret", "result": {"summary": "raw result secret"},
            "log_file": "raw log path", "output_file": "raw output path", "cwd": "raw cwd path",
        }
        state1, state2, state3 = (self.data / "runs" / name / "state.json" for name in ("one", "two", "three"))
        write_json(state1, raw)
        write_json(state2, {**raw, "run_id": "two", "turn_index": 2, "status": "running", "started_at": 2,
                            "work_digest": "X" * 200, "closed": True})
        write_json(state3, {"run_id": "three", "parent_session_id": "parent-b", "status": "running"})
        config = self.data / "workbench-config.json"
        ledger = self.data / "stats-ledger.jsonl"
        write_json(config, {"ssh_key": "private-config"})
        ledger.write_bytes(b"ledger is not a source\n")
        checked = (state1, state2, state3, config, ledger)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in checked}
        self._launch()
        auth = {"x-sidecar-token": TOKEN}
        status, headers, body = self._request("GET", "/api/snapshot", auth)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual({group["thread_group_id"] for group in json.loads(body)["groups"]}, {"thread", "three"})
        status, _, body = self._request("GET", "/api/snapshot?parent_session_id=parent-a&include_closed=1", auth)
        self.assertEqual(status, 200)
        self.assertEqual(len(groups := json.loads(body)["groups"]), 1)
        group = groups[0]
        self.assertEqual(group["thread_group_id"], "thread")
        self.assertEqual(group["turn_count"], 2)
        self.assertEqual(group["status"], "running")
        self.assertEqual(group["latest_summary"], "X" * 140)
        first = group["turns"][0]
        self.assertEqual(first["completed_commands"], 4)
        self.assertEqual(first["health_reason"], "")
        self.assertEqual([turn["run_id"] for turn in group["turns"]], ["one", "two"])
        for omitted in (b"prompt", b"log_file", b"output_file", b"result", b"cwd", b"secret", b"raw ",
                        b"private-config", b"parent-b", b"ledger"):
            self.assertNotIn(omitted, body)
        for filters in ("parent_session_id=", "parent_session_id=%00a", "parent_session_id=%C2%85", "parent_session_id=%FF",
                        "parent_session_id=" + "x" * 257, "include_closed=2", "include_closed=0&include_closed=1"):
            with self.subTest(filters=filters):
                self.assertEqual(self._request("GET", "/api/snapshot?" + filters, auth)[0], 400)
        for method in ("POST", "HEAD", "OPTIONS", "PATCH", "CUSTOM"):
            code, headers, _ = self._request(method, "/api/snapshot", auth)
            self.assertEqual((code, headers["Allow"]), (405, "GET, POST"))
        for path in ("/workbench-config.json", "/../api/snapshot", "/%2E%2E/workbench-config.json", "//api/snapshot"):
            self.assertEqual(self._request("GET", path, auth)[0], 404)
        for path, (content, mtime) in before.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (content, mtime))

    def test_v180_sidecar_diff_preview_and_projection_fields(self) -> None:
        run_dir = self.data / "runs" / "20261206-010000-v18001"
        art_dir = run_dir / "artifacts"
        art_dir.mkdir(parents=True)
        (art_dir / "diff.patch").write_text("diff --git a/a.py b/a.py\n+++ b/a.py\n+x = 1\n", encoding="utf-8")
        write_json(run_dir / "state.json", {
            "run_id": run_dir.name, "status": "running", "started_at": time.time(),
            "backend": "broker", "ephemeral_broker": True, "live_phase": "thinking",
            "steer_unavailable_reason": "正在等待当前轮次就绪...",
        })
        run_dir_persisted = self.data / "runs" / "20261206-010001-v18002"
        run_dir_persisted.mkdir(parents=True)
        write_json(run_dir_persisted / "state.json", {
            "run_id": run_dir_persisted.name, "status": "running", "started_at": time.time(),
            "backend": "broker", "ephemeral_broker": False, "live_phase": "thinking",
        })
        self._launch()
        status, _, body = self._request("GET", "/api/snapshot", {"x-sidecar-token": TOKEN})
        self.assertEqual(status, 200)
        turns_by_id = {
            t["run_id"]: t
            for g in json.loads(body)["groups"]
            for t in g["turns"]
        }
        eph_turn = turns_by_id[run_dir.name]
        self.assertEqual(eph_turn["backend"], "broker")
        self.assertTrue(eph_turn["ephemeral_broker"])
        self.assertEqual(eph_turn["live_phase"], "thinking")
        # Orphan ephemeral broker run fails closed to non-recoverable error when broker is gone.
        self.assertEqual(eph_turn["status"], "error")
        self.assertEqual(eph_turn["next_action"], "none")
        persisted_turn = turns_by_id[run_dir_persisted.name]
        self.assertEqual(persisted_turn["backend"], "broker")
        self.assertFalse(persisted_turn["ephemeral_broker"])
        self.assertEqual(persisted_turn["steer_unavailable_reason"], "实时通道已断开，暂不可实时插话")

        headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                   "Origin": f"http://127.0.0.1:{self.port}"}
        code, _, body = self._request("POST", "/api/tool", headers, json.dumps({
            "name": "get_run_diff_preview", "arguments": {"run_id": run_dir.name},
        }).encode())
        self.assertEqual(code, 200, body)
        diff_res = json.loads(body)["structuredContent"]
        self.assertTrue(diff_res["available"])
        self.assertIn("+x = 1", diff_res["diff"])

        code, _, body = self._request("POST", "/api/tool", headers, json.dumps({
            "name": "cleanup_worktree", "arguments": {"run_id": run_dir.name},
        }).encode())
        self.assertEqual(code, 403)
        self.assertIn(b"tool_not_allowed", body)

    def test_api_tool_does_not_block_on_slow_title_service_and_snapshot_reads_groups_once(self) -> None:
        now = time.time()
        groups: dict[str, dict[str, object]] = {}
        for idx in range(18):
            rid = f"20261209-1100{idx:02d}-{idx:06x}"
            rdir = self.data / "runs" / rid
            rdir.mkdir(parents=True, exist_ok=True)
            write_json(rdir / "state.json", {
                "run_id": rid, "thread_group_id": rid, "turn_index": 1, "origin": "agent",
                "turn_origin": "user" if idx == 0 else "agent",
                "status": "done", "backend": "broker", "cwd": str(self.root),
                "parent_session_id": "conv-slow-ls", "parent_session_title": "Fallback",
                "started_at": now - idx * 5, "finished_at": now - idx * 5 + 1, "closed": idx >= 2,
            })
            groups[rid] = {
                "thread_group_id": rid, "head_run_id": rid, "turns": [rid],
                "parent_session_id": "conv-slow-ls", "parent_session_title": "Fallback",
                "origin": "agent", "closed": idx >= 2, "pinned": False, "status": "done",
            }
        write_json(self.data / "thread-groups.json", groups)

        if str(SERVER.parent) not in sys.path:
            sys.path.insert(0, str(SERVER.parent))
        import http.server
        import mcp_server
        import sidecar_server

        class _SlowLS(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                time.sleep(0.45)
                payload = json.dumps({"conversations": [{"id": "conv-slow-ls", "annotations": {"title": "慢速原生标题"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except OSError:
                    pass

        slow_ls = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowLS)
        self.addCleanup(slow_ls.server_close)
        self.addCleanup(slow_ls.shutdown)
        threading.Thread(target=slow_ls.serve_forever, daemon=True).start()

        with mock.patch.dict(os.environ, {
            "ANTIGRAVITY_LS_ADDRESS": f"http://127.0.0.1:{slow_ls.server_address[1]}",
            "ANTIGRAVITY_CSRF_TOKEN": "slow-ls-csrf",
        }):
            self._launch()
            headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                       "Origin": f"http://127.0.0.1:{self.port}"}
            body = json.dumps({"name": "list_runs", "arguments": {"parent_session_id": "conv-slow-ls"}}).encode()
            t0 = time.perf_counter()
            code, _, resp_body = self._request("POST", "/api/tool", headers, body)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(code, 200, resp_body)
            self.assertLess(elapsed_ms, 250.0, f"/api/tool blocked on slow LS: {elapsed_ms:.1f}ms")
            structured = json.loads(resp_body)["structuredContent"]
            self.assertEqual(structured["runs"][0]["turn_origin"], "user")

        # snapshot() must read thread-groups.json only once across all 18 broker runs.
        manager = mcp_server.RunManager(self.data, self.codex_home, enable_broker=False)
        self.addCleanup(manager.shutdown)
        orig_read_groups = manager._read_groups
        with mock.patch.object(manager, "_read_groups", wraps=orig_read_groups) as read_spy:
            snap = sidecar_server.snapshot(self.data, None, False, manager=manager)
            self.assertEqual(read_spy.call_count, 1)
            self.assertEqual(len(snap["groups"]), 2)
            self.assertEqual(snap["groups"][0]["turns"][0]["turn_origin"], "user")

    def test_v181_frontend_ux_contracts_present_in_built_app(self) -> None:
        plugin_dir = SERVER.parent.parent
        html = (plugin_dir / "assets" / "app.html").read_text(encoding="utf-8")
        main_ts = (plugin_dir / "ui-src" / "main.ts").read_text(encoding="utf-8")
        trace_ts = (plugin_dir / "ui-src" / "views" / "trace.ts").read_text(encoding="utf-8")
        for required in (
            "data-resume-auto-follow",
            "data-dismiss-turn-ended",
            "trace-turn-ended-notice",
            "turn_origin",
        ):
            self.assertIn(required, html)
        for source_marker in (
            "hasActiveComposerInputOrDraft",
            "deferredAutoFollowSessionId",
            "flushDeferredAutoFollow",
            "noteTurnEnded",
        ):
            self.assertIn(source_marker, main_ts)
        self.assertIn("run.turn_origin ?? run.origin", trace_ts)
        self.assertNotIn("data-toggle-auto-follow", html)
        self.assertNotIn("\u00b7", html)


if __name__ == "__main__":
    unittest.main()
