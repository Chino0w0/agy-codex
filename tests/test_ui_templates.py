"""Exercise the shipped TypeScript templates in memory without touching assets."""
import shutil
import subprocess
import unittest
from pathlib import Path


UI = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "ui-src"
NODE = shutil.which("node")
PRELUDE = r"""
import assert from "node:assert/strict";
import { build } from "esbuild";
const result = await build({
  stdin: { resolveDir: process.cwd(), contents: `
    export * from "./views/trace";
    export * from "./views/monitor";
    export * from "./views/handoff_cards";
    export * from "./views/fleet";
    export * from "./utils";
    export * from "./popover";
  ` }, bundle: true, write: false, format: "esm",
});
const ui = await import("data:text/javascript;base64," + Buffer.from(result.outputFiles[0].contents).toString("base64"));
const state = {
  timelineEntries: [], timelineRunId: "r", expandedCmdIds: new Set(), groupOpenOverrides: new Map(),
  traceExpandedOverrides: new Map(), promptExpandedIds: new Set(), provenanceExpandedIds: new Set(),
  controlEventsCollapsedIds: new Set(), expandedControlPreviewKeys: new Set(), followupDrafts: new Map(),
  isSidecarSurface: true, retentionHours: 24, userPinnedToBottom: true,
};
const run = {
  run_id: "r", thread_group_id: "g", parent_session_id: "s", status: "running", mode: "write",
  started_at: 1700000000, timeout_sec: 350, active_turn_id: "t", can_steer_live: true, title: "任务",
  task_prompt: "同步计划", cwd: "E:/repo", health: "stalled", health_reason: "原因一", events: [],
};
const group = { thread_group_id: "g", head_run_id: "r", turn_count: 1, runs: [run] };
const slots = (patch = {}, extra = {}, options = {}) => ui.renderTraceSlots(
  { ...run, ...patch }, { ...state, ...extra }, { compact: true, ...options },
);
"""


@unittest.skipUnless(NODE, "Node.js unavailable")
class UiTemplateTests(unittest.TestCase):
    def check_js(self, script: str) -> None:
        result = subprocess.run(
            [NODE, "--input-type=module", "-"], cwd=UI, input=PRELUDE + script,
            text=True, encoding="utf-8", capture_output=True, timeout=30, check=False,
        )
        self.assertEqual(0, result.returncode, (result.stdout + result.stderr)[-4000:])

    def test_stable_slot_source_and_draft_independent_input(self) -> None:
        self.check_js(r"""
let mounted;
const shell = ui.renderTraceView(run, { ...state, onTraceSlots: s => { mounted = s; } }, { compact: true });
assert.deepEqual(mounted, slots());
assert.match(shell, /id="jump-latest-btn"/);
assert.equal(Object.keys(mounted).length, 11);
assert.match(mounted.header, /data-timeout-at="1700000350"/);
const draft = { prompt: "正在组字", images: [], imagesOpen: true, imageInput: "未添加的图片" };
state.followupDrafts.set("g", draft);
const updated = slots({ health_reason: "原因二", elapsed_sec: 45, remaining_timeout_sec: 305 });
assert.equal(updated.header, mounted.header);
assert.equal(updated.footer, mounted.footer);
assert.match(updated.footer, /data-copy-action="main-agent"/);
assert.doesNotMatch(updated.footer, /原因一|原因二|正在组字|value=/);
assert.match(ui.buildMainAgentCopyPrompt({ ...run, health_reason: "原因二" }, "troubleshoot"), /原因二/);
assert.match(slots({}, { steerSending: true }).footer, /id="steer-prompt"[^>]* readonly/);
const done = { status: "done", can_resume_next_turn: true };
const followup = slots(done).footer;
assert.match(followup, /id="followup-image-input"/);
assert.doesNotMatch(followup, /正在组字|未添加的图片|value=/);
draft.prompt += "追加";
draft.imageInput += "追加";
assert.equal(slots(done).footer, followup);
""")

    def test_scope_guard_and_attention(self) -> None:
        self.check_js(r"""
const other = { ...run, run_id: "other", parent_session_id: "two", thread_group_id: "g2" };
const options = { group };
for (const stale of [other, { ...run, thread_group_id: "g2" }, { ...run, parent_session_id: "two" }]) {
  assert.equal(ui.belongsToTraceGroup(stale, group), false);
  const view = slots(stale, {}, options);
  assert.equal(view.footer, "");
  assert.equal(view.tabActivity, "");
  assert.equal(ui.orderedThreadTurns(stale, group, state).length, 1);
}
const outdated = slots({}, {}, { group: { ...group, head_run_id: "newer" } });
assert.doesNotMatch(outdated.footer, /data-steer-input/);
assert.match(outdated.footer, /id="stop-run-btn"[^>]* disabled/);
const scope = { mode: "all", sessions: [{ session_id: "s", project_name: "Alpha<repo>" }] };
const monitor = { groups: [group], activeRunId: "other", currentRun: other, traceState: state, scope, monitorView: "detail" };
const fallback = ui.renderMonitorView(monitor);
assert.doesNotMatch(fallback, /data-steer-input|data-stop-run/);
assert.match(fallback, /Alpha&lt;repo&gt;/);
assert.match(fallback, /overview-card-meta-text/);
assert.match(fallback, /data-live-started-at="1700000000"/);
const another = { ...group, runs: [{ ...run, elapsed_sec: 70 }] };
assert.equal(ui.renderMonitorOverview([group], null, scope), ui.renderMonitorOverview([another], null, scope));
assert.equal(ui.renderNarrowAgentSwitcher([group], "r", true, scope), ui.renderNarrowAgentSwitcher([another], "r", true, scope));
const alerts = ["question_pending", "error", "blocked", "unexpected"].map((kind, i) => ({
  kind, run_id: kind, parent_session_id: i ? "other" : "s", title: kind, updated_at: i,
}));
assert.match(ui.renderAttentionQueue(alerts, null), /data-jump-attention-run="question_pending"/);
assert.match(ui.renderAttentionQueue(alerts, "s"), /data-jump-attention-run="error"/);
assert.match(ui.renderAttentionQueue(alerts, "s", "error"), /data-jump-attention-run="blocked"/);
""")

    def test_unknown_snapshot_and_review_without_line_number(self) -> None:
        self.check_js(r"""
const snapshot = { ...run, status: "unknown", started_at: null, elapsed_sec: null,
  completed_commands: null, control_seq: null, turn_index: null };
const overview = ui.renderMonitorOverview([{ ...group, runs: [snapshot] }], null);
assert.match(overview, /状态未知/);
assert.doesNotMatch(overview, /\| unknown|NaN/);
const review_result = { kind: "review", verdict: "findings", findings: [
  { path: "first.py", line: null, message: "no location", severity: "P1" },
  { path: "second.py", line: 3, message: "has location" },
] };
const view = slots({ ...snapshot, status: "done", review_result });
assert.match(view.tabActivity, /<code>first.py<\/code>/);
assert.match(view.tabActivity, /<code>second.py:3<\/code>/);
""")

    def test_steer_stop_and_persistent_question(self) -> None:
        self.check_js(r"""
assert.doesNotMatch(slots({}, { isSidecarSurface: false }).footer, /data-steer-input/);
assert.match(slots({}, { isSidecarSurface: false }).footer, /打开 Sidecar 工作台/);
assert.match(slots({ active_turn_id: null }).footer, /等待当前轮次就绪/);
const footer = slots().footer;
assert.ok(footer.indexOf("steer-prompt") < footer.indexOf("steer-submit-btn"));
assert.ok(footer.indexOf("steer-submit-btn") < footer.indexOf("stop-run-btn"));
assert.match(slots({}, { stopConfirm: true }).footer, /确认停止/);
assert.match(slots({}, { stopPending: true }).footer, /id="stop-run-btn"[^>]* disabled/);
const retry = slots({}, { stopUnconfirmed: true, canForceStop: true, forceStopConfirm: true }).footer;
assert.equal(retry.match(/data-stop-run="r"/g).length, 3);
assert.match(retry, /确认强制结束 Broker/);
const pending_question = { question_id: "id1", question: "采用 A 方案？", deadline_at: 1700000120 };
const blocked = slots({ pending_question }, {}, { activeDetailTab: "diff" });
assert.match(blocked.pendingQ, /待回答 1/);
assert.match(blocked.pendingQ, /data-question-deadline="1700000120"/);
assert.match(blocked.pendingQ, /data-jump-anchor="question-r"/);
assert.match(blocked.tabActivity, /id="question-r"/);
assert.match(blocked.pendingQ, /普通插话不能替代/);
assert.match(ui.buildMainAgentCopyPrompt({ ...run, pending_question }, "question"), /采用 A 方案/);
const decision = slots({ status: "blocked", result: { summary: `待裁决
1. 优先 A
2、优先 B` } });
assert.match(decision.pendingQ, /待裁决 2/);
assert.ok(decision.tabActivity.includes("<li>优先 A</li><li>优先 B</li>"));
""")

    def test_old_turn_receipt_elapsed_and_preview_keys(self) -> None:
        self.check_js(r"""
const old = { ...run, run_id: "old", status: "done", turn_index: 1, live_plan_preview: "先检查" };
const head = { ...run, turn_index: 80, live_plan_preview: "再修复" };
const options = { group: { ...group, runs: [old, head], turn_count: 80 } };
const transitionFeedback = { runId: "r", disposition: "rejected", reasonCode: "turn_already_completed", error: "已结束" };
const active = slots(head, { transitionFeedback, detailInspectTurnId: "old" }, options);
assert.match(active.pendingQ, /已结束/);
assert.match(active.pendingQ, /data-send-next-turn="r"/);
assert.match(active.footer, /id="steer-submit-btn"[^>]* disabled/);
const previous = slots(old, { getTransitionFeedback: id => id === "r" ? transitionFeedback : null }, options);
assert.match(previous.pendingQ, /data-select-turn="r"/);
assert.match(previous.turns, /已加载 2 .*共 80 轮/);
assert.match(previous.tabActivity, /data-trace-elapsed data-started-at="1700000000"/);
assert.match(previous.tabActivity, /data-live-preview="old:plan"/);
assert.match(previous.tabActivity, /data-live-preview="r:plan"/);
assert.doesNotMatch(slots({}, { transitionFeedback: { ...transitionFeedback, runId: "other" } }).pendingQ, /已结束/);
""")

    def test_diff_sources_and_handoff_honesty(self) -> None:
        self.check_js(r"""
const reverse_handoff = {
  source: "model_reported", file_count: 0, added_lines: 0, deleted_lines: 0,
  truncated: false, model_reported_files: ["a", "b"],
};
const done = { status: "done", reverse_handoff };
const live_diff_preview = `diff --git a/a b/a
@@ -0,0 +1 @@
+hello`;
assert.ok(slots(done).tablist.includes("Diff (2)"));
const diff = slots({ ...done, live_diff_preview }).tabDiff;
assert.match(diff, /模型自报改动.*2 个文件/);
assert.ok(diff.includes("+1</span>") && diff.includes("1 个文件"));
const observed = { ...reverse_handoff, source: "observed_git", artifact_ref: "artifacts/diff.patch" };
assert.match(slots({ ...done, reverse_handoff: observed }).tabDiff, /Git 实测无文件改动/);
assert.doesNotMatch(slots({ ...done, reverse_handoff: { ...observed, truncated: true } }).tabDiff, /实测改动|无文件改动/);
const invalid = { status: "error", handoff_failure_reason: "missing_structured_handoff", error: "缺少字段", exit_code: 0 };
assert.equal(ui.getFlatHandoffReply(invalid), "");
const failure = slots({ ...invalid, last_agent_message: "模型说明" });
assert.match(failure.header, /执行失败/);
assert.match(failure.tabActivity, /交接不完整，待核验/);
assert.match(failure.tabActivity, /模型说明/);
assert.match(failure.tabActivity, /交接诊断/);
assert.match(failure.tabActivity, /缺少字段/);
const timelineEntries = [{ kind: "command", command: "test", exit_code: 1, status: "completed", item_id: "cmd" }];
const reported = slots({ ...done, result: { verification: [{ command: "test", passed: true }] } }, { timelineEntries });
assert.match(reported.tabActivity, /模型自报验证/);
assert.match(reported.tabActivity, /实测退出码 1/);
assert.equal(state.groupOpenOverrides.get("grp_item:cmd"), true);
""")

    def test_metrics_and_neutral_log(self) -> None:
        self.check_js(r"""
const unsafe = '<img src=x onerror="bad()">';
for (const value of [unsafe, NaN, Infinity, {}, null]) assert.equal(ui.formatNumber(value), "0");
const metrics = ui.renderMetricStrip({ ...run, context_usage_pct: 25, total_tokens: unsafe, context_tokens: unsafe },
  { ...group, turn_count: 3, total_duration_sec: unsafe, total_tokens: unsafe });
assert.doesNotMatch(metrics, /onerror/);
assert.match(ui.renderStepEvent({ kind: "log", message: unsafe }, 1, ".", new Set()), /log-message.*&lt;img/);
assert.match(ui.renderStepEvent({ kind: "error", message: "bad" }, 1, ".", new Set()), /log-error/);
assert.match(ui.renderHelpTip("a", "帮助", "说明"), /popovertargetaction="toggle"/);
""")

    def test_popover_position_is_synchronous_and_observers_survive_patch(self) -> None:
        self.check_js(r"""
const listeners = {}, observers = [];
const trigger = {
  setAttribute() {}, getAttribute() { return "trace-info-pop-r"; }, hasAttribute() { return true; },
  getBoundingClientRect() { return { left: 320, right: 348, top: 10, bottom: 30 }; },
};
const pop = {
  id: "trace-info-pop-r", style: {}, matches() { return true; },
  getBoundingClientRect() { return { width: 220, height: 130 }; },
};
globalThis.window = { innerWidth: 360, innerHeight: 420 };
globalThis.CSS = { escape: id => id, supports: () => false };
globalThis.document = {
  addEventListener: (type, listener) => { listeners[type] = listener; },
  querySelectorAll: () => [trigger],
};
globalThis.IntersectionObserver = class {
  constructor() { this.disconnected = false; observers.push(this); }
  observe() {}
  disconnect() { this.disconnected = true; }
};
const controller = ui.createPopoverController({ resourcesActive: true });
controller.setupPopoverAndInterestSupport();
listeners.toggle({ target: pop, newState: "open" });
assert.equal(pop.style.left, "128px");
assert.equal(pop.style.top, "36px");
const tablist = () => ({ isConnected: true, firstElementChild: {}, lastElementChild: {} });
const a = tablist(), b = tablist();
// 只支持无参 scroll() 的浏览器仍要启用溢出观察器。
CSS.supports = (property, value) => property === "animation-timeline" && value === "scroll()";
controller.attachTablistOverflowHints(a);
controller.attachTablistOverflowHints(b);
assert.equal(observers.length, 2);
CSS.supports = (property, value) => property === "animation-timeline" && value === "scroll(self inline)";
controller.attachTablistOverflowHints(tablist());
assert.equal(observers.length, 2);
a.isConnected = false;
controller.disconnectAllTablistObservers();
assert.equal(observers[0].disconnected, true);
assert.equal(observers[1].disconnected, false);
ui.cleanupPopoverResources();
assert.equal(observers[1].disconnected, true);
""")


if __name__ == "__main__":
    unittest.main()
