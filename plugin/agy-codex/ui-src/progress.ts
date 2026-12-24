import { App, applyDocumentTheme, applyHostStyleVariables } from "@modelcontextprotocol/ext-apps/app-with-deps";
import { UI_VERSION } from "./version";

interface ProgressSnapshotItem {
  run_id: string;
  thread_group_id: string;
  head_run_id: string;
  turn_index: number;
  turn_count: number;
  title: string;
  role: string;
  attention_kind?: string | null;
  status: "starting" | "interrupting" | "running" | "done" | "blocked" | "partial" | "error" | "cancelled";
  health?: "healthy" | "stalled" | "loop_warning" | "error";
  health_reason?: string | null;
  elapsed_sec: number;
  completed_commands: number;
  latest_step?: string | null;
  model?: string | null;
}

interface ProgressSnapshotPayload {
  conversation_id?: string | null;
  requested_run_ids: string[];
  items: ProgressSnapshotItem[];
  running_count: number;
  done_count: number;
  attention_count: number;
  sidecar_ready?: boolean;
  updated_at: number;
}

const statusLabels = {
  starting: "启动中", interrupting: "停止中", running: "运行中", done: "完成", blocked: "已阻塞",
  partial: "部分完成", error: "错误", cancelled: "已取消",
} satisfies Record<ProgressSnapshotItem["status"], string>;
const healthNames = ["healthy", "stalled", "loop_warning", "error"];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function isNullableText(value: unknown): boolean {
  return value == null || typeof value === "string";
}

function isRunIds(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((id: unknown) => typeof id === "string");
}

function isItem(value: unknown): value is ProgressSnapshotItem {
  return isRecord(value) &&
    [value.run_id, value.thread_group_id, value.head_run_id, value.title, value.role]
      .every((field) => typeof field === "string") &&
    [value.turn_index, value.turn_count, value.elapsed_sec, value.completed_commands].every(isNumber) &&
    typeof value.status === "string" && Object.prototype.hasOwnProperty.call(statusLabels, value.status) &&
    (value.health === undefined || (typeof value.health === "string" && healthNames.includes(value.health))) &&
    [value.health_reason, value.latest_step, value.model, value.attention_kind].every(isNullableText);
}

function isSnapshot(value: unknown): value is ProgressSnapshotPayload {
  return isRecord(value) && isNullableText(value.conversation_id) && isRunIds(value.requested_run_ids) &&
    Array.isArray(value.items) && value.items.every(isItem) &&
    [value.running_count, value.done_count, value.attention_count, value.updated_at].every(isNumber) &&
    (value.sidecar_ready === undefined || typeof value.sidecar_ready === "boolean");
}

const app = new App({ name: "Agy Codex Progress", version: UI_VERSION }, {}, { autoResize: false });
const card = document.getElementById("progress")!;
const rows = document.getElementById("rows")!;
const message = document.getElementById("message")!;
const refresh = document.getElementById("refresh") as HTMLButtonElement;
const running = document.getElementById("running")!;
const done = document.getElementById("done")!;
const attention = document.getElementById("attention")!;

let snapshot: ProgressSnapshotPayload | undefined;
let requestArgs: { run_ids: string[]; conversation_id?: string | null } | undefined;
let connected = false;
let pageActive = true;
let disposed = false;
let inFlight = false;
let refreshQueued = false;
let generation = 0;
let pollTimer: number | undefined;
let tickTimer: number | undefined;
let lastHeight = 0;
let error = "";
let clocks = new Map<string, { node: HTMLElement; seconds: number; measuredAt: number }>();

function visible(): boolean {
  return !disposed && pageActive && !document.hidden;
}

function reportSize(): void {
  if (!connected || !visible()) return;
  const height = Math.ceil(card.getBoundingClientRect().height);
  if (!height || height === lastHeight) return;
  lastHeight = height;
  void app.sendSizeChanged({ height }).catch(() => {
    if (lastHeight === height) lastHeight = 0;
  });
}

const sizeObserver = typeof ResizeObserver === "undefined" ? undefined : new ResizeObserver(reportSize);

function label(className: string, text = ""): HTMLSpanElement {
  const span = document.createElement("span");
  span.className = className;
  span.textContent = text;
  return span;
}

function duration(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(s / 60);
  if (!minutes) return `${s}秒`;
  if (minutes < 60) return `${minutes}分${s % 60}秒`;
  return `${Math.floor(minutes / 60)}时${minutes % 60}分${s % 60}秒`;
}

function clockSeconds(clock: { seconds: number; measuredAt: number }, now: number): number {
  return clock.seconds + Math.floor((now - clock.measuredAt) / 1000);
}

function tick(): void {
  const now = performance.now();
  for (const clock of clocks.values()) clock.node.textContent = duration(clockSeconds(clock, now));
}

function render(): void {
  const setCount = (node: HTMLElement, text: string) => {
    if (node.textContent !== text) node.textContent = text;
  };
  setCount(running, `运行中 ${snapshot?.running_count ?? 0}`);
  setCount(done, `完成 ${snapshot?.done_count ?? 0}`);
  setCount(attention, `待处理 ${snapshot?.attention_count ?? 0}`);
  refresh.disabled = !connected || !requestArgs || disposed;

  const previousClocks = clocks;
  clocks = new Map();
  const now = performance.now();
  const scrollTop = rows.scrollTop;
  const existing = new Map(Array.from(rows.children, (el: HTMLElement) => [el.dataset.headRunId, el] as const));
  let position = 0;
  for (const item of snapshot?.items ?? []) {
    const row = existing.get(item.head_run_id) ?? document.createElement("li");
    existing.delete(item.head_run_id);
    const before = rows.children.item(position++);
    if (row !== before) rows.insertBefore(row, before);
    row.className = "row";
    row.dataset.headRunId = item.head_run_id;
    const next: HTMLElement[] = [];
    const dot = label(`dot ${item.status}`);
    dot.setAttribute("role", "img");
    dot.setAttribute("aria-label", statusLabels[item.status]);
    dot.title = statusLabels[item.status];
    const title = label("task-title ellipsis", item.title || item.role || item.run_id);
    title.title = title.textContent ?? "";
    next.push(dot, title);
    if (item.turn_count > 1) next.push(label("turn", `第 ${item.turn_index} 轮`));

    const elapsed = row.querySelector<HTMLElement>(".elapsed") ?? label("elapsed");
    next.push(elapsed);
    if (["running", "starting", "interrupting"].includes(item.status)) {
      const previous = previousClocks.get(item.head_run_id);
      // 同一 head 保留本地秒表相位，避免快照到达时倒跳或重置整秒节奏。
      const clock = previous && clockSeconds(previous, now) >= item.elapsed_sec
        ? { ...previous, node: elapsed }
        : { node: elapsed, seconds: item.elapsed_sec, measuredAt: now };
      elapsed.textContent = duration(clockSeconds(clock, now));
      clocks.set(item.head_run_id, clock);
    } else setCount(elapsed, duration(item.elapsed_sec));
    if (item.latest_step) {
      const step = label("step ellipsis", item.latest_step);
      step.title = item.latest_step;
      next.push(step);
    }
    const warningText = item.attention_kind === "question_pending" ? "待回答" :
      item.attention_kind === "transport_lost" ? "连接中断" : item.health === "stalled" ? "停滞" :
      item.health === "loop_warning" ? "疑似循环" : "";
    if (warningText) {
      const warning = label("warning", warningText);
      warning.title = item.health_reason || warningText;
      next.push(warning);
    }
    // 保留未改变的标题和步骤节点，避免定时刷新清除用户选区。
    next.forEach((node, i) => {
      const old = row.children.item(i);
      if (!old) row.append(node);
      else if (!old.isEqualNode(node)) row.replaceChild(node, old);
    });
    while (row.childElementCount > next.length) row.lastElementChild!.remove();
  }
  for (const stale of existing.values()) stale.remove();
  rows.hidden = position === 0;
  rows.scrollTop = scrollTop;
  message.hidden = !rows.hidden;
  message.classList.toggle("error", Boolean(error));
  message.textContent = error || (snapshot ? "暂无任务进度" : "等待进度数据…");
  reportSize();
}

function showError(text: string): void {
  snapshot = undefined;
  stopTimers();
  error = text;
  render();
}

function stopTimers(): void {
  window.clearInterval(pollTimer);
  window.clearInterval(tickTimer);
  pollTimer = tickTimer = undefined;
}

function syncTimers(): void {
  if (!connected || !visible() || !snapshot || snapshot.running_count <= 0) {
    stopTimers();
    return;
  }
  pollTimer ??= window.setInterval(() => void fetchSnapshot(false), 2500);
  tickTimer ??= window.setInterval(tick, 1000);
}

function acceptSnapshot(value: ProgressSnapshotPayload): void {
  snapshot = value;
  // 继续使用最初请求的任务 ID，由服务端解析同一任务组的新 head。
  requestArgs = { run_ids: value.requested_run_ids, conversation_id: value.conversation_id };
  error = "";
  render();
  syncTimers();
}

async function fetchSnapshot(force: boolean): Promise<void> {
  if (!connected || !visible() || !requestArgs || (!force && !snapshot?.running_count)) return;
  if (inFlight) {
    if (force) refreshQueued = true;
    return;
  }
  inFlight = true;
  const requestedGeneration = generation;
  try {
    const result = await app.callServerTool({ name: "get_progress_snapshot", arguments: requestArgs });
    if (requestedGeneration !== generation || !visible()) return;
    if (result.isError || !isSnapshot(result.structuredContent)) throw new Error();
    acceptSnapshot(result.structuredContent);
  } catch {
    if (requestedGeneration === generation && visible()) {
      showError("无法获取任务进度，请刷新重试。");
    }
  } finally {
    inFlight = false;
    if (refreshQueued) {
      refreshQueued = false;
      void fetchSnapshot(true);
    }
  }
}

function suspend(): void {
  // 隐藏前的旧响应不得覆盖恢复后请求的结果；请求锁仍持有到实际结束。
  generation++;
  refreshQueued = false;
  stopTimers();
}

app.ontoolinput = ({ arguments: args }) => {
  if (disposed || snapshot || !args || !isRunIds(args.run_ids)) return;
  const conversationId = args.conversation_id;
  requestArgs = {
    run_ids: args.run_ids,
    conversation_id: typeof conversationId === "string" ? conversationId : undefined,
  };
  render();
};
app.ontoolresult = (result) => {
  if (disposed) return;
  generation++;
  if (!result.isError && isSnapshot(result.structuredContent)) {
    acceptSnapshot(result.structuredContent);
  } else {
    showError("无法获取任务进度，请刷新重试。");
  }
};
app.ontoolcancelled = () => {
  if (disposed) return;
  suspend();
  snapshot = undefined;
  error = "任务进度请求已取消。";
  render();
};
app.onteardown = () => {
  disposed = true;
  suspend();
  sizeObserver?.disconnect();
  refresh.disabled = true;
  return {};
};
function applyHostContext(ctx: ReturnType<typeof app.getHostContext>): void {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  reportSize();
}
app.onhostcontextchanged = applyHostContext;

function resume(): void {
  if (!visible()) return;
  reportSize();
  tick();
  syncTimers();
  void fetchSnapshot(true);
}

refresh.addEventListener("click", () => void fetchSnapshot(true));
document.addEventListener("visibilitychange", () => document.hidden ? suspend() : resume());
window.addEventListener("pagehide", () => {
  pageActive = false;
  suspend();
});
window.addEventListener("pageshow", () => {
  if (pageActive) return;
  pageActive = true;
  resume();
});
window.addEventListener("resize", reportSize);

void app.connect().then(() => {
  if (disposed) return;
  connected = true;
  applyHostContext(app.getHostContext());
  render();
  sizeObserver?.observe(card);
  syncTimers();
}).catch(() => {
  if (disposed) return;
  showError("连接 Agy Codex 主机失败。");
});
