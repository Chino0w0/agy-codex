// MCP App and sidecar HTTP transport helpers plus file and error utilities.
import type { App } from "@modelcontextprotocol/ext-apps";
import type { ServerToolName } from "./types";
import { z } from "zod";

// 与 run_state._SIDECAR_PRIVATE_TOOLS 对齐；重载也只存在于 Sidecar HTTP 通道。
const SIDECAR_ONLY = new Set<string>([
  "steer_run", "force_stop_broker", "sync_provider_models", "apply_catalog_sync", "restart_sidecar",
  "start_private_oauth_login", "get_private_oauth_status", "cancel_private_oauth_login", "logout_private_oauth",
]);
export const SIDECAR_REQUIRED = "请在 Antigravity 中点击「打开 Agy Codex」胶囊，打开 Sidecar 工作台后操作。";

const SID_STORAGE_KEY = "agy_codex_sidecar_sid";
const SID_PATTERN = /^[a-f0-9]{64}$/;
// 控制请求可能等待 65s IPC，启动新轮次最长 110s。超时并不代表写操作未送达。
const LONG_SIDECAR_TOOLS = new Set<string>(["steer_run", "cancel_run", "send_followup", "retry_run"]);
const MAINTENANCE_TOOLS = new Set<string>(["probe_model_connectivity", "run_doctor", "start_cli_install", "start_plugin_update"]);

export class SidecarHttpError extends Error {
  constructor(public readonly status: number, name: string) {
    super(`工作台请求失败（${name}，HTTP ${status}）`);
  }
}
const SIDECAR_AUTH_NOTICE = "认证已失效，请关闭并在 Antigravity 中重新点击「打开 Agy Codex」胶囊。";
const AuxPaneResponseSchema = z.object({ isError: z.boolean().optional() }).passthrough();

export interface TransportContext {
  app: App;
  isSidecarSurface: boolean;
  cleanupUiResources: () => void;
  showToast: (message: string) => void;
  getActiveTab: () => string;
  getHistorySelectedRunDetail: () => { cwd?: string } | null;
  getCurrentRun: () => { cwd?: string } | null;
}

export function createWorkbenchTransport(ctx: TransportContext) {
  let sidecarSid: string | null = null;
  let sidecarAuthLost = false;

  const transport = ctx.isSidecarSurface ? {
    async callTool(name: ServerToolName | "open_codex_panel", args: Record<string, unknown>) {
      if (sidecarAuthLost) throw new Error(SIDECAR_AUTH_NOTICE);
      const controller = new AbortController();
      const timeoutMs = LONG_SIDECAR_TOOLS.has(name) ? 120_000 : MAINTENANCE_TOOLS.has(name) ? 60_000 : 20_000;
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const response = await fetch("/api/tool", {
          method: "POST", cache: "no-store", credentials: "omit", signal: controller.signal,
          headers: { "Content-Type": "application/json", ...(sidecarSid ? { Authorization: `Bearer ${sidecarSid}` } : {}) },
          body: JSON.stringify({ name, arguments: args }),
        });
        if (response.status === 401) handleSidecarAuthLoss();
        if (sidecarAuthLost) throw new Error(SIDECAR_AUTH_NOTICE);
        if (!response.ok) throw new SidecarHttpError(response.status, name);
        const result = await response.json();
        if (sidecarAuthLost) throw new Error(SIDECAR_AUTH_NOTICE);
        return result;
      } catch (err) {
        if (controller.signal.aborted) {
          const advice = LONG_SIDECAR_TOOLS.has(name) ? "结果未知，请先刷新确认。" : "请重试。";
          throw new Error(`工作台请求超时（${name}，${timeoutMs / 1000} 秒），${advice}`);
        }
        throw err;
      } finally {
        clearTimeout(timer);
      }
    },
  } : {
    async callTool(name: ServerToolName | "open_codex_panel", args: Record<string, unknown>) {
      // 已知不支持的能力没有发出 RPC，应按明确拒绝展示，而不是报告投递未知。
      if (SIDECAR_ONLY.has(name)) return {
        isError: true, content: [{ type: "text", text: SIDECAR_REQUIRED }],
        structuredContent: { ok: false, reason_code: "sidecar_required", error: SIDECAR_REQUIRED },
      };
      return ctx.app.callServerTool({ name, arguments: args });
    },
  };

  function loadSidecarSid(): string | null {
    const fromHash = /^#sid=([a-f0-9]{64})$/.exec(location.hash)?.[1];
    if (fromHash) {
      history.replaceState(null, "", "/");
      try { sessionStorage.setItem(SID_STORAGE_KEY, fromHash); } catch { /* 内存中仍可使用本次凭据。 */ }
      sidecarSid = fromHash;
      return fromHash;
    }
    try {
      const saved = sessionStorage.getItem(SID_STORAGE_KEY);
      sidecarSid = saved && SID_PATTERN.test(saved) ? saved : sidecarSid;
      return sidecarSid;
    } catch { return sidecarSid; }
  }

  async function readSidecarInstance(timeoutMs: number, signal: AbortSignal, checkHealth = false): Promise<string | null> {
    if (!ctx.isSidecarSurface || timeoutMs <= 0 || signal.aborted || sidecarAuthLost) return null;
    const controller = new AbortController();
    const abort = () => controller.abort();
    const timer = window.setTimeout(abort, timeoutMs);
    signal.addEventListener("abort", abort, { once: true });
    const options: RequestInit = { cache: "no-store", credentials: "omit", signal: controller.signal };
    const headers: Record<string, string> = sidecarSid ? { Authorization: `Bearer ${sidecarSid}` } : {};
    const accepted = (response: Response) => {
      if (controller.signal.aborted || sidecarAuthLost) return false;
      if (response.status === 401) handleSidecarAuthLoss();
      return response.ok && !sidecarAuthLost;
    };
    try {
      // 旧进程退出前仍能返回 200。共用一个超时预算，额外确认进程身份，不重放写操作。
      if (checkHealth && !accepted(await fetch("/healthz", { ...options, headers }))) return null;
      const response = await fetch("/api/tool", {
        ...options, method: "POST", headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({ name: "get_update_status", arguments: {} }),
      });
      if (!accepted(response)) return null;
      const result = await response.json();
      const status = result?.structuredContent;
      if (controller.signal.aborted || sidecarAuthLost || result?.isError || typeof status?.instance_id !== "string") return null;
      if (checkHealth && ((status.disk_version && status.server_version !== status.disk_version) ||
          (status.disk_commit && status.server_commit?.toLowerCase() !== status.disk_commit.toLowerCase()))) return null;
      return status.instance_id.trim() || null;
    } catch {
      return null; // 进程切换期间允许短暂拒绝连接，调用方负责总时限。
    } finally {
      window.clearTimeout(timer);
      signal.removeEventListener("abort", abort);
    }
  }

  async function probeSidecarHealth(timeoutMs: number, signal: AbortSignal, previous: string): Promise<boolean> {
    if (!previous) return false;
    const current = await readSidecarInstance(timeoutMs, signal, true);
    return Boolean(current && current !== previous && !signal.aborted && !sidecarAuthLost);
  }

  function handleSidecarAuthLoss(): void {
    if (sidecarAuthLost) return;
    sidecarAuthLost = true; sidecarSid = null;
    try { sessionStorage.removeItem(SID_STORAGE_KEY); } catch { /* 受限存储。 */ }
    ctx.cleanupUiResources();
    const root = document.getElementById("root");
    if (root) root.innerHTML = `<div class="load-error-card sidecar-auth-notice" role="alert">${SIDECAR_AUTH_NOTICE}</div>`;
  }

  function openExternalUrl(url: string): Promise<void> {
    if (ctx.isSidecarSurface) { window.open(url, "_blank", "noopener,noreferrer"); return Promise.resolve(); }
    return ctx.app.openLink({ url }).then((result) => { if (result?.isError) throw new Error("主机未能打开链接"); });
  }

  return {
    callTool: transport.callTool, loadSidecarSid, handleSidecarAuthLoss, readSidecarInstance, probeSidecarHealth, openExternalUrl,
    isAuthLost: () => sidecarAuthLost,
    createRefreshQueue, errorText, extractToolErrorMessage, buildFileUri, openFileInAuxPane: (filePath: string) => openFileInAuxPane(ctx, filePath),
  };
}

export function createRefreshQueue() {
  type Job = () => Promise<void>;
  let active: Promise<void> | null = null;
  let queued: { job: Job; result: Promise<void> } | null = null;
  function run(job: Job, whenBusy: "skip" | "join" | "queue" = "skip"): Promise<void> {
    if (active) {
      if (whenBusy === "skip") return Promise.resolve();
      if (whenBusy === "join") return active;
      if (queued) {
        queued.job = job;
        return queued.result;
      }
      const next = { job, result: Promise.resolve() };
      const flush = () => {
        if (queued !== next) return;
        queued = null;
        return run(next.job, "queue");
      };
      next.result = active.then(flush, flush);
      queued = next;
      return next.result;
    }
    active = Promise.resolve().then(job).finally(() => { active = null; });
    return active;
  }
  return { run, cancelPending: () => { queued = null; } };
}

export function errorText(err: unknown): string {
  return (err instanceof Error ? err.message : String(err)) || "未知错误";
}
export function extractToolErrorMessage(res: unknown, fallback: string): string {
  const r = res as { structuredContent?: { error?: unknown }; content?: Array<{ text?: string }> } | undefined;
  const detail = r?.structuredContent?.error;
  if (typeof detail === "string" && detail.trim()) return detail.trim();
  return r?.content?.find((item) => typeof item.text === "string" && item.text.trim())?.text?.trim() || fallback;
}

export function buildFileUri(filePath: string, cwd: string): string {
  const normalizeWindows = (path: string) => path.replace(/\\/g, "/")
    .replace(/^\/\/\?\/UNC\//i, "//")
    .replace(/^\/\/\?\/(?=[A-Za-z]:\/)/, "");
  const isPosix = (path: string) => path.startsWith("/") && !path.startsWith("//");
  const absolute = (path: string) => path.startsWith("/") || /^[A-Za-z]:\//.test(path);
  let path = isPosix(filePath) ? filePath : normalizeWindows(filePath);
  if (!absolute(path)) {
    const base = isPosix(cwd) ? cwd : normalizeWindows(cwd);
    const relative = isPosix(cwd) ? filePath : path;
    path = `${base.replace(/\/+$/, "")}/${relative}`;
  }

  // UNC 的服务名是 URI authority；其余路径按段编码，不编码分隔符。
  const encodePath = (part: string) => part.split("/").map(encodeURIComponent).join("/");
  const unc = /^\/\/([^/]+)(\/[^/]+.*)$/.exec(path);
  if (unc) return `file://${encodeURIComponent(unc[1])}${encodePath(unc[2])}`;
  const drive = /^([A-Za-z]:)(\/.*)$/.exec(path);
  if (drive) return `file:///${drive[1]}${encodePath(drive[2])}`;
  return `file://${path.startsWith("/") ? "" : "/"}${encodePath(path)}`;
}

function openFileInAuxPane(ctx: TransportContext, filePath: string): Promise<void> {
  const cwd = (ctx.getActiveTab() === "history" ? ctx.getHistorySelectedRunDetail()?.cwd : ctx.getCurrentRun()?.cwd) || ".";
  return (async () => {
    try {
      if (!ctx.isSidecarSurface) {
        const uri = buildFileUri(filePath, cwd);
        const request = { method: "com.google.antigravity/toggle-aux-pane", params: { tabType: "fileView", uri } };
        const result = await ctx.app.request(request as unknown as Parameters<typeof ctx.app.request>[0], AuxPaneResponseSchema);
        if (!result?.isError) return;
      }
    } catch { /* 宿主不支持文件面板时，降级为复制原始路径。 */ }
    try { await navigator.clipboard.writeText(filePath); ctx.showToast(`已复制路径: ${filePath}`); }
    catch { ctx.showToast(`复制路径失败: ${filePath}`); }
  })();
}
