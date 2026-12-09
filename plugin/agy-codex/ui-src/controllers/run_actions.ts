// Run lifecycle, steering, follow-up, and retry actions.
import { createClientRequestId, getRunShortTitle, groupHead, groupRunning, MAX_RUN_IMAGES, runThreadId } from "../utils";
import type { CloseRunPayload, RetryRunPayload, RunSnapshot, SendFollowupPayload, SteerRunReceipt, ThreadGroupSummary } from "../types";
import { visibleHistorySessions } from "../views/history";
import { canFollowup, canRetry, type FollowupDraft, type TransitionFeedback } from "../views/trace";

export interface RunActionsContext { [key: string]: any; }

export function createRunActionsController(ctx: RunActionsContext) {
  async function handleCloseRun(runId: string): Promise<void> {
    const closingRun = ctx.panelRuns.find((r) => r.run_id === runId);
    const parentSid = ctx.activeScopeParentSessionId();
    try {
      const res = await ctx.callTool("close_run", { run_id: runId, ...(parentSid ? { parent_session_id: parentSid } : {}) });
      const data = res?.structuredContent as CloseRunPayload | undefined;
      if (res?.isError || !Array.isArray(data?.closed_ids) || !data.closed_ids.includes(runId)) {
        throw new Error(ctx.extractToolErrorMessage(res, "服务端未确认关闭任务"));
      }
      if (parentSid !== ctx.activeScopeParentSessionId()) {
        if (Array.isArray(data.active_sessions)) ctx.activeSessions = data.active_sessions;
        if (typeof data.closed_24h_count === "number") ctx.closed24hCount = data.closed_24h_count;
        ctx.newArchiveBadge = true;
        void ctx.refreshMonitorRuns(true);
      } else if (ctx.applyArchiveResult(data, data.closed_ids)) {
        ctx.syncPollingTimers();
        ctx.render();
        void ctx.refreshMonitorRuns(true);
      } else if (!ctx.panelRuns.some((r) => r.run_id === ctx.activeRunId)) {
        if (ctx.panelRuns.length > 0) {
          await ctx.selectRun(groupHead(ctx.getMonitorGroups()[0]).run_id);
        } else {
          ctx.resetMonitorSelection(null, null);
          ctx.syncPollingTimers();
          ctx.render();
        }
      } else {
        ctx.syncPollingTimers();
        ctx.render();
      }
      const label = closingRun ? getRunShortTitle(closingRun) : runId;
      ctx.showToast(`已关闭「${label}」`, "去历史对话", () => {
        ctx.switchTab("history", runId);
      });
    } catch (err) {
      ctx.showToast(`关闭标签失败: ${String(err)}`);
    }
  }

  async function handleCloseAllFinished(): Promise<void> {
    const finishedCount = ctx.getMonitorGroups().filter((group) => !groupRunning(group)).length;
    if (finishedCount === 0) {
      ctx.showToast("当前没有已完成的子 Agent 需要关闭");
      return;
    }
    const parentSid = ctx.activeScopeParentSessionId();
    try {
      const res = await ctx.callTool("close_run", { close_all_finished: true, ...(parentSid ? { parent_session_id: parentSid } : {}) });
      const data = res?.structuredContent as CloseRunPayload | undefined;
      if (res?.isError || !Array.isArray(data?.closed_ids) || data.closed_ids.length === 0) {
        throw new Error(ctx.extractToolErrorMessage(res, "服务端未确认关闭任何任务"));
      }
      const closedCount = data.closed_ids.length;
      if (parentSid !== ctx.activeScopeParentSessionId()) {
        if (Array.isArray(data.active_sessions)) ctx.activeSessions = data.active_sessions;
        if (typeof data.closed_24h_count === "number") ctx.closed24hCount = data.closed_24h_count;
        ctx.newArchiveBadge = true;
        void ctx.refreshMonitorRuns(true);
      } else if (ctx.applyArchiveResult(data, data.closed_ids)) {
        ctx.syncPollingTimers();
        ctx.render();
        void ctx.refreshMonitorRuns(true);
      } else if (!ctx.panelRuns.some((r) => r.run_id === ctx.activeRunId)) {
        if (ctx.panelRuns.length > 0) {
          await ctx.selectRun(groupHead(ctx.getMonitorGroups()[0]).run_id);
        } else {
          ctx.resetMonitorSelection(null, null);
          ctx.syncPollingTimers();
          ctx.render();
        }
      } else {
        ctx.syncPollingTimers();
        ctx.render();
      }
      ctx.showToast(`已关闭 ${closedCount} 个已完成任务，仍可查看历史`, "去历史对话", () => {
        ctx.switchTab("history");
      });
    } catch (err) {
      ctx.showToast(`批量关闭失败: ${String(err)}`);
    }
  }

  async function handleReopenRun(runId: string): Promise<void> {
    try {
      const res = await ctx.callTool("reopen_run", { run_id: runId });
      const run = res?.structuredContent as RunSnapshot | undefined;
      if (res?.isError) throw new Error(ctx.extractToolErrorMessage(res, "服务端未确认恢复"));
      ctx.activeTab = "subagents";
      if (run?.run_id) {
        ctx.monitorRunMutationSeq++;
        ctx.revealMonitorRunScope(run);
        ctx.panelRuns = [run, ...ctx.panelRuns.filter((r) => r.run_id !== run.run_id)];
        ctx.activeRunsCount = ctx.panelRuns.filter((r) => r.status === "running").length;
        await ctx.selectRun(run.run_id);
        ctx.showToast(`已将「${getRunShortTitle(run)}」恢复到活跃监控标签栏`);
        void ctx.refreshMonitorRuns();
      } else {
        await ctx.refreshMonitorRuns();
        await ctx.selectRun(runId);
      }
    } catch (err) {
      ctx.showToast(`恢复失败: ${String(err)}`);
    }
  }

  function addRunImage(images: string[], value: string): string[] {
    const path = value.trim();
    if (!path || /^(?:https?:|data:|file:)/i.test(path)) throw new Error("请输入本地图片路径，而不是 URL。");
    if (images.length >= MAX_RUN_IMAGES) throw new Error(`最多只能添加 ${MAX_RUN_IMAGES} 张图片。`);
    if (images.includes(path)) throw new Error("此图片路径已添加。");
    return [...images, path];
  }

  async function mutateRunLifecycle(runId: string, pinned?: boolean): Promise<void> {
    const destroy = pinned === undefined;
    if (!ctx.resourcesActive || ctx.lifecycleBusy || (destroy && ctx.pendingDestroyRunId !== runId)) return;
    const scopeAtRequest = ctx.activeScopeParentSessionId();
    ctx.lifecycleBusy = true;
    ctx.render();
    try {
      const res = destroy
        ? await ctx.callTool("destroy_run", { run_id: runId, ...(scopeAtRequest ? { parent_session_id: scopeAtRequest } : {}) })
        : await ctx.callTool("pin_run", { run_id: runId, pinned });
      const result = res?.structuredContent as (CloseRunPayload & {
        ok: boolean;
        destroyed_ids?: string[];
        group?: ThreadGroupSummary | null;
      }) | undefined;
      if (res?.isError || !result?.ok) throw new Error(ctx.extractToolErrorMessage(res, "未能更新会话状态"));
      if (!ctx.resourcesActive || ctx.viewMode !== "panel") return;
      ctx.monitorRunMutationSeq++;
      ctx.historyMutationSeq++;
      if (destroy) {
        const removed = new Set(result.destroyed_ids ?? [runId]);
        if (scopeAtRequest === ctx.activeScopeParentSessionId()) ctx.applyRunListMetadata(result);
        ctx.panelRuns = ctx.panelRuns.filter((run) => !removed.has(run.run_id));
        if (ctx.activeRunId && removed.has(ctx.activeRunId)) ctx.resetMonitorSelection(null, null);
        if (ctx.historyPayload) {
          ctx.historyPayload = { ...ctx.historyPayload, sessions: ctx.historyPayload.sessions.map((session) => ({
            ...session, runs: session.runs.filter((run) => !removed.has(run.run_id)),
          })), total_runs: Math.max(0, ctx.historyPayload.total_runs - removed.size) };
        }
        if (ctx.historySelectedRunId && removed.has(ctx.historySelectedRunId)) {
          ctx.historyDetailSeq++;
          ctx.historySelectedRunId = ctx.historySelectedRunDetail = null;
          ctx.historyInspecting = false;
          ctx.populateHistoryTimelineFromRun(null);
        }
        ctx.pendingDestroyRunId = null;
      }
      const historyFocus = ctx.historySelectedRunId ?? undefined;
      ctx.render();
      const [monitorResult] = await Promise.allSettled([
        ctx.refreshMonitorRuns(true), ctx.refreshHistory(ctx.historyInspecting ? historyFocus : undefined, true),
      ]);
      const message = destroy ? "会话已销毁，统计数据已保留" : pinned ? "会话已归档保留" : "已取消归档，恢复自动销毁";
      ctx.showToast(monitorResult.status === "rejected" || ctx.historyLoadError ? `${message}；列表刷新失败，请手动刷新。` : message);
    } catch (err) {
      ctx.showToast(`${destroy ? "销毁失败" : "更新归档状态失败"}：${ctx.errorText(err)}`);
    } finally {
      ctx.lifecycleBusy = false;
      if (ctx.activeTab === "history" || ctx.activeTab === "subagents") ctx.render();
    }
  }

  function bindRunLifecycle(scope: ParentNode = document): void {
    scope.querySelectorAll<HTMLButtonElement>("[data-pin-run], [data-destroy-run], [data-confirm-destroy-run], [data-cancel-destroy-run]").forEach((button) => {
      button.addEventListener("click", () => {
        const { pinRun, pinNext, destroyRun, confirmDestroyRun, cancelDestroyRun } = button.dataset;
        if (ctx.lifecycleBusy) return;
        if (pinRun) void mutateRunLifecycle(pinRun, pinNext === "1");
        else if (confirmDestroyRun) void mutateRunLifecycle(confirmDestroyRun);
        else {
          ctx.pendingDestroyRunId = destroyRun ?? null;
          ctx.destroyFromList = button.dataset.destroyFromList === "true";
          ctx.render();
          const action = destroyRun ? "confirm-destroy-run" : "destroy-run";
          const id = destroyRun ?? cancelDestroyRun;
          const buttons = Array.from(document.querySelectorAll<HTMLButtonElement>(`[data-${action}]`));
          buttons.find((candidate) => candidate.getAttribute(`data-${action}`) === id && candidate.getClientRects().length)?.focus();
        }
      });
    });
  }

  async function submitSteer(run: RunSnapshot, draft: FollowupDraft): Promise<void> {
    const prompt = draft.prompt.trim();
    if (ctx.steerSending || ctx.followupSending || !prompt || ctx.activeRunId !== run.run_id || run.status !== "running" || run.can_steer_live !== true || !run.active_turn_id ||
        (ctx.transitionFeedback?.runId === run.run_id && ctx.transitionFeedback.reasonCode === "turn_already_completed")) return;
    const sig = JSON.stringify([run.active_turn_id, prompt]);
    const pending = ctx.pendingSteerRequestIds.get(run.run_id);
    const reuse = pending?.sig === sig ? pending : null;
    const requestId = reuse ? reuse.requestId : createClientRequestId();
    const expectedControlSeq = reuse ? reuse.expectedControlSeq : (run.control_seq ?? 0);
    ctx.pendingSteerRequestIds.set(run.run_id, { sig, requestId, expectedControlSeq });
    ctx.steerSending = true;
    ctx.transitionFeedback = null;
    ctx.render();
    try {
      const res = await ctx.callTool("steer_run", {
        run_id: run.run_id, expected_turn_id: run.active_turn_id, prompt,
        request_id: requestId, expected_control_seq: expectedControlSeq,
      });
      const result = res?.structuredContent as SteerRunReceipt | undefined;
      const reason = result?.reason_code;
      const updateControl = (snapshot: RunSnapshot): RunSnapshot => {
        const seq = result?.control_seq;
        const nextEvents = Array.isArray(result?.control_events) ? { control_events: result.control_events } : {};
        if (typeof seq !== "number" || seq < (snapshot.control_seq ?? 0)) return { ...snapshot, ...nextEvents };
        return { ...snapshot, control_seq: seq, ...nextEvents };
      };
      if (result) {
        ctx.panelRuns = ctx.panelRuns.map((snapshot) => snapshot.run_id === run.run_id ? updateControl(snapshot) : snapshot);
        if (ctx.currentRun?.run_id === run.run_id) ctx.currentRun = updateControl(ctx.currentRun);
      }
      if (result?.disposition === "unknown" || reason === "delivery_unknown") {
        ctx.transitionFeedback = { runId: run.run_id, error: "投递状态未知", disposition: "unknown" };
      } else if (reason === "turn_already_completed") {
        ctx.pendingSteerRequestIds.delete(run.run_id);
        ctx.transitionFeedback = { runId: run.run_id, error: "已拒绝 (本轮已结束)", disposition: "rejected", reasonCode: reason };
      } else if (reason === "control_conflict") {
        ctx.pendingSteerRequestIds.delete(run.run_id);
        ctx.transitionFeedback = { runId: run.run_id, error: "已拒绝：控制序号已更新，请核对最新事件后重试", disposition: "rejected", reasonCode: reason };
      } else if (result?.disposition === "rejected") {
        ctx.pendingSteerRequestIds.delete(run.run_id);
        ctx.transitionFeedback = { runId: run.run_id, error: result.error ? `已拒绝：${result.error}` : "已拒绝", disposition: "rejected" };
      } else if (!res?.isError && result?.disposition === "accepted" && result.ok !== false) {
        ctx.pendingSteerRequestIds.delete(run.run_id);
        const key = runThreadId(run);
        const stored = ctx.followupDrafts.get(key);
        if (stored?.images.length || stored?.imageInput) ctx.followupDrafts.set(key, { ...stored, prompt: "" });
        else ctx.followupDrafts.delete(key);
      ctx.clearTurnEndedNotice(runThreadId(run));
      ctx.flushDeferredAutoFollow();
        ctx.transitionFeedback = { runId: run.run_id, error: "已送达", disposition: "accepted" };
      } else {
        ctx.transitionFeedback = { runId: run.run_id, error: "投递状态未知", disposition: "unknown" };
      }
    } catch {
      ctx.transitionFeedback = { runId: run.run_id, error: "投递状态未知", disposition: "unknown" };
    } finally {
      ctx.steerSending = false;
      ctx.render();
      if (ctx.activeRunId === run.run_id) void ctx.selectRun(run.run_id, true).catch(() => { /* 保留本地回执，等待轮询核对。 */ });
    }
  }

  async function submitFollowup(run: RunSnapshot, draft: FollowupDraft, fromLateSteer = false): Promise<void> {
    const group = ctx.getMonitorGroups().find((item) => item.runs.some((turn) => turn.run_id === run.run_id));
    const prompt = draft.prompt.trim();
    const lateReceipt = ctx.transitionFeedback?.runId === run.run_id && ctx.transitionFeedback.reasonCode === "turn_already_completed";
    if (ctx.followupSending || ctx.steerSending || !prompt || ctx.activeRunId !== run.run_id ||
        (fromLateSteer ? !lateReceipt : !canFollowup(run, group))) return;
    const images = fromLateSteer ? [] : draft.images;
    const sig = JSON.stringify([prompt, images]);
    const pending = ctx.pendingFollowupRequestIds.get(run.run_id);
    const requestId = pending?.sig === sig ? pending.requestId : createClientRequestId();
    ctx.pendingFollowupRequestIds.set(run.run_id, { sig, requestId });
    ctx.followupSending = true;
    if (!fromLateSteer) ctx.transitionFeedback = null;
    ctx.render();
    try {
      const res = await ctx.callTool("send_followup", {
        run_id: run.run_id, prompt, request_id: requestId,
        ...(images.length ? { images } : {}),
      });
      if (fromLateSteer && ctx.activeRunId === run.run_id) await ctx.selectRun(run.run_id, true).catch(() => { /* The follow-up receipt is authoritative. */ });
      const result = res?.structuredContent as SendFollowupPayload | undefined;
      if (typeof result?.ok === "boolean") ctx.pendingFollowupRequestIds.delete(run.run_id);
      if (result?.ok === false && result.reason_code === "idempotency_conflict") {
        throw new Error(`${result.error} 请再次点击「同线程继续」。`);
      }
      if (res?.isError || result?.ok !== true || !result.run_id) {
        throw new Error(ctx.extractToolErrorMessage(res, "服务端未返回新轮次"));
      }
      if (!ctx.resourcesActive || ctx.viewMode !== "panel") return;
      const { ok: _ok, active_runs, max_concurrent_runs, ...snapshot } = result;
      if (typeof active_runs === "number") ctx.globalActiveRuns = active_runs;
      if (typeof max_concurrent_runs === "number") ctx.maxConcurrentRuns = max_concurrent_runs;
      const threadKey = runThreadId(run);
      ctx.followupDrafts.delete(threadKey);
      ctx.clearTurnEndedNotice(threadKey);
      ctx.flushDeferredAutoFollow();
      ctx.transitionFeedback = null;
      ctx.focusTransitionRun({
        origin: run.origin,
        turn_origin: "user",
        task_prompt: prompt,
        prompt,
        prompt_preview: prompt.slice(0, 180),
        started_at: Date.now() / 1000,
        turn_index: (run.turn_index ?? 1) + 1,
        thread_group_id: threadKey,
        raw: run.raw,
        ...snapshot,
      });
      ctx.showToast("已发送消息，正在同线程继续对话");
    } catch (err) {
      ctx.transitionFeedback = { runId: run.run_id, error: `同线程继续失败: ${ctx.errorText(err)}`, reasonCode: fromLateSteer ? "turn_already_completed" : undefined };
    } finally {
      ctx.followupSending = false;
      ctx.render();
    }
  }

  async function submitRetry(runId: string, confirmed: boolean): Promise<void> {
    const run = ctx.findActionRun(runId);
    if (ctx.retrySending || !run) return;
    const groups = ctx.activeTab === "history"
      ? visibleHistorySessions(ctx.historyPayload, ctx.historyFilter).flatMap((session) => session.groups)
      : ctx.getMonitorGroups();
    const group = groups.find((item) => item.runs.some((turn) => turn.run_id === runId));
    if (!canRetry(run, group)) return;
    if (run.mode !== "read-only" && (!confirmed || ctx.pendingWriteRetryRunId !== runId)) {
      ctx.pendingWriteRetryRunId = runId;
      ctx.transitionFeedback = null;
      ctx.render();
      return;
    }
    const requestId = ctx.pendingRetryRequestIds.get(runId) ?? createClientRequestId();
    ctx.pendingRetryRequestIds.set(runId, requestId);
    ctx.pendingWriteRetryRunId = null;
    ctx.transitionFeedback = null;
    ctx.retrySending = true;
    ctx.render();
    try {
      const res = await ctx.callTool("retry_run", { run_id: runId, request_id: requestId });
      const result = res?.structuredContent as RetryRunPayload | undefined;
      if (typeof result?.ok === "boolean") ctx.pendingRetryRequestIds.delete(runId);
      if (result?.ok === false && result.reason_code === "idempotency_conflict") {
        throw new Error(`${result.error} 请再次点击「新任务重试」。`);
      }
      if (res?.isError || result?.ok !== true || !result.run_id) throw new Error(ctx.extractToolErrorMessage(res, "服务端未返回重试轮次"));
      if (!ctx.resourcesActive || ctx.viewMode !== "panel") return;
      ctx.focusTransitionRun(result);
      ctx.showToast("已发起新任务重试");
    } catch (err) {
      ctx.transitionFeedback = { runId, error: `新任务重试失败: ${ctx.errorText(err)}` };
    } finally {
      ctx.retrySending = false;
      ctx.render();
    }
  }

  function bindSteer(scope: ParentNode = document): void {
    const form = scope.querySelector<HTMLFormElement>("[data-steer-form]");
    const runId = form?.dataset.steerForm;
    const run = runId ? ctx.findActionRun(runId) : undefined;
    if (!form || !runId || !run) return;
    const key = runThreadId(run);
    const prompt = form.querySelector<HTMLInputElement>("[data-steer-input]");
    if (!prompt) return;
    prompt.addEventListener("focusout", () => setTimeout(() => ctx.flushDeferredAutoFollow(), 0));
    prompt.addEventListener("input", () => {
      const draft = ctx.followupDrafts.get(key) ?? { prompt: "", images: [] };
      ctx.followupDrafts.set(key, { ...draft, prompt: prompt.value });
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const draft = ctx.followupDrafts.get(key) ?? { prompt: prompt.value, images: [] };
      const next = { ...draft, prompt: prompt.value };
      ctx.followupDrafts.set(key, next);
      const latest = ctx.findActionRun(runId) ?? run;
      void submitSteer(latest, next);
    });
  }

  function bindFollowup(scope: ParentNode = document): void {
    const form = scope.querySelector<HTMLFormElement>("[data-followup-form]");
    const runId = form?.dataset.followupForm;
    const run = runId ? ctx.findActionRun(runId) : undefined;
    if (!form || !runId || !run) return;
    const key = runThreadId(run);
    const saveDraft = (update: Partial<FollowupDraft>) => {
      const draft = ctx.followupDrafts.get(key) ?? { prompt: "", images: [] };
      const next = { ...draft, ...update };
      ctx.followupDrafts.set(key, next);
      return next;
    };
    const prompt = form.querySelector<HTMLInputElement>("[data-followup-input]")!;
    prompt.addEventListener("focusout", () => setTimeout(() => ctx.flushDeferredAutoFollow(), 0));
    prompt.addEventListener("input", () => { saveDraft({ prompt: prompt.value }); if (prompt.value.trim() === "") ctx.clearTurnEndedNotice(key); });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const latest = ctx.findActionRun(runId) ?? run;
      void submitFollowup(latest, saveDraft({ prompt: prompt.value }));
    });
    const imageInput = form.querySelector<HTMLInputElement>("#followup-image-input");
    imageInput?.addEventListener("input", () => saveDraft({ imageInput: imageInput.value }));
    imageInput?.addEventListener("focusout", () => setTimeout(() => ctx.flushDeferredAutoFollow(), 0));
    form.querySelector<HTMLButtonElement>("#followup-toggle-images")?.addEventListener("click", () => {
      const draft = saveDraft({ imagesOpen: !ctx.followupDrafts.get(key)?.imagesOpen });
      ctx.render();
      if (draft.imagesOpen) document.getElementById("followup-image-input")?.focus();
    });
    const addImage = () => {
      if (ctx.followupSending || !imageInput?.value.trim()) return;
      try {
        saveDraft({ images: addRunImage(ctx.followupDrafts.get(key)?.images ?? [], imageInput.value), imageInput: "" });
        ctx.transitionFeedback = null;
      } catch (err) {
        const latest = ctx.findActionRun(runId) ?? run;
        ctx.transitionFeedback = { runId: latest.run_id, error: ctx.errorText(err) };
      }
      ctx.render();
      document.getElementById("followup-image-input")?.focus();
    };
    form.querySelector<HTMLButtonElement>("#followup-add-image")?.addEventListener("click", addImage);
    imageInput?.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.isComposing) return;
      event.preventDefault();
      addImage();
    });
    form.querySelectorAll<HTMLElement>("[data-followup-del-image]").forEach((button) => {
      button.addEventListener("click", () => {
        saveDraft({ images: (ctx.followupDrafts.get(key)?.images ?? []).filter((_, index) => index !== Number(button.dataset.followupDelImage)) });
        ctx.render();
        document.getElementById("followup-image-input")?.focus();
      });
    });
  }

  return {
    addRunImage,
    bindFollowup,
    bindRunLifecycle,
    bindSteer,
    handleCloseAllFinished,
    handleCloseRun,
    handleReopenRun,
    mutateRunLifecycle,
    submitFollowup,
    submitRetry,
    submitSteer,
  };
}
