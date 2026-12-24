// Run lifecycle, steering, follow-up, and retry actions.
import { buildThreadGroups, createClientRequestId, getRunShortTitle, groupHead, groupRunning, MAX_RUN_IMAGES, runThreadId } from "../utils";
import type { CloseRunPayload, RetryRunPayload, RunSnapshot, RunTransitionError, SendFollowupPayload, SteerRunReceipt, ThreadGroupSummary } from "../types";
import { visibleHistorySessions } from "../views/history";
import { canFollowup, canRetry, type FollowupDraft, type TransitionFeedback } from "../views/trace";

export interface RunActionsContext { [key: string]: any; }

// 启动被拒时没有 run_id；使用准入层的模型计数，不拿当前会话的任务数代替。
export function modelCapacityMessage(result: unknown): string | null {
  const data = result as Partial<RunTransitionError> | undefined;
  if (data?.reason_code !== "model_capacity_exhausted") return null;
  const { model, active_for_model: active, model_limit: limit, active_run_ids: ids } = data;
  const name = typeof model === "string" && model.trim() ? `模型 ${model.trim()} ` : "该模型";
  const usage = Number.isSafeInteger(active) && active >= 0 && Number.isSafeInteger(limit) && limit > 0
    ? `（当前占用 ${active}/${limit}）` : "";
  const runs = Array.isArray(ids) ? ids.filter(id => typeof id === "string" && id.trim()) : [];
  const detail = !usage && typeof data.error === "string" ? data.error : runs.length ? `占用任务：${runs.join("、")}` : "";
  return `${name}已达并发上限${usage}。请等待任务结束或改用其他模型。${detail}`;
}

export function createRunActionsController(ctx: RunActionsContext) {
  let generation = 0;
  const live = (token: number) => generation === token && ctx.resourcesActive;
  const inPanel = (token: number) => live(token) && ctx.viewMode === "panel";
  const sending = (id: string) => ctx.steerSending.has(id) || ctx.followupSending.has(id) || ctx.retrySending.has(id);
  const feedback = new Map<string, TransitionFeedback>();
  const unconfirmedStops = new Map<string, boolean>();
  const stopping = new Set<string>();
  let brokerBusy = false;
  let confirmation: { runId: string; scope?: string; until: number; ownerEpoch?: number } | null = null;
  let confirmTimer: ReturnType<typeof setTimeout> | undefined;
  let confirmationSeq = 0;

  function remember<T>(map: Map<string, T>, id: string, value: T): void {
    map.delete(id);
    map.set(id, value);
    if (map.size > 128) map.delete(map.keys().next().value!);
  }

  function getTransitionFeedback(runId?: string | null): TransitionFeedback | null {
    if (!runId) return null;
    return feedback.get(runId) ?? (ctx.transitionFeedback?.runId === runId ? ctx.transitionFeedback : null);
  }

  function setFeedback(id: string, receipt: TransitionFeedback | null): void {
    if (receipt) remember(feedback, id, receipt);
    else feedback.delete(id);
    const visible = ctx.activeTab === "history" ? ctx.historySelectedRunId : ctx.activeRunId;
    if (visible === id || ctx.transitionFeedback?.runId === id) ctx.transitionFeedback = receipt;
  }

  // 只认当前作用域内实际可见的组头，不接受切换前残留的表单或按钮。
  function monitorTarget(id: string): { run: RunSnapshot; group?: ThreadGroupSummary } | null {
    const run: RunSnapshot | null = ctx.currentRun;
    if (!ctx.resourcesActive || ctx.offline || !id || ctx.activeRunId !== id || run?.run_id !== id || run.closed || run.expired) return null;
    if (ctx.viewMode === "inline") return { run };
    if (ctx.viewMode !== "panel" || ctx.activeTab !== "subagents") return null;
    const scope = ctx.activeScopeParentSessionId();
    if (scope && scope !== run.parent_session_id) return null;
    const group = ctx.getMonitorGroups().find((g: ThreadGroupSummary) => g.head_run_id === id && !g.closed &&
      g.thread_group_id === runThreadId(run) && (!g.parent_session_id || g.parent_session_id === run.parent_session_id) &&
      g.runs.some(item => item.run_id === id && !item.closed && !item.expired &&
        (!item.parent_session_id || item.parent_session_id === run.parent_session_id) &&
        (run.status !== "running" || item.status === "running")));
    return group ? { run, group } : null;
  }

  function refreshMonitor(token: number): void {
    if (!inPanel(token)) return;
    void ctx.refreshMonitorRuns(true).catch((err) => {
      if (inPanel(token)) ctx.showToast(`任务列表刷新失败，请手动刷新：${ctx.errorText(err)}`);
    });
  }

  function cancelStopConfirmation(render = true): void {
    ++confirmationSeq; // 也使尚未返回的强停预览失效。
    clearTimeout(confirmTimer);
    confirmTimer = undefined;
    const changed = confirmation !== null;
    confirmation = null;
    if (render && changed && ctx.resourcesActive) ctx.render();
  }

  function armStop(runId: string, until: number, ownerEpoch?: number): void {
    cancelStopConfirmation(false);
    confirmation = { runId, scope: ctx.activeScopeParentSessionId(), until, ownerEpoch };
    const seq = confirmationSeq;
    confirmTimer = setTimeout(() => {
      if (seq === confirmationSeq) cancelStopConfirmation();
    }, Math.max(0, until - Date.now()));
  }

  function getStopState(runId?: string | null) {
    const id = runId ?? "";
    const armed = confirmation?.runId === id && confirmation.scope === ctx.activeScopeParentSessionId() && confirmation.until > Date.now();
    const unconfirmed = unconfirmedStops.has(id) && ctx.currentRun?.run_id === id && ctx.currentRun.status === "running";
    return {
      stopPending: stopping.has(id),
      stopConfirm: armed && confirmation?.ownerEpoch === undefined,
      stopUnconfirmed: unconfirmed,
      canForceStop: unconfirmed && unconfirmedStops.get(id) === true && ctx.isSidecarSurface === true,
      forceStopConfirm: armed && confirmation?.ownerEpoch !== undefined,
    };
  }

  function cleanupRunActions(): void {
    ++generation;
    cancelStopConfirmation(false);
    brokerBusy = false;
    for (const state of [feedback, unconfirmedStops, stopping, ctx.steerSending, ctx.followupSending, ctx.retrySending]) state.clear();
    ctx.transitionFeedback = ctx.pendingWriteRetryRunId = null;
  }

  async function handleStopRun(runId: string): Promise<void> {
    const target = monitorTarget(runId);
    if (target?.run.status !== "running" || stopping.has(runId)) return;
    if (!getStopState(runId).stopConfirm) {
      armStop(runId, Date.now() + 4000);
      ctx.render();
      return;
    }
    const token = generation;
    cancelStopConfirmation(false);
    stopping.add(runId);
    unconfirmedStops.delete(runId);
    ctx.render();
    let message = "停止未确认，请刷新核对或重试。";
    try {
      const res = await ctx.callTool("cancel_run", { run_id: runId });
      if (!live(token)) return;
      const data = res?.structuredContent;
      const matches = !res?.isError && data?.run_id === runId &&
        (!data.thread_group_id || data.thread_group_id === runThreadId(target.run));
      // ok 描述任务结果，不是取消是否送达；已取消快照的 ok 通常为 false。
      if (!matches || data.cancel_unconfirmed === true) {
        const canForce = matches && data.can_force_stop_broker === true && target.run.backend !== "exec";
        remember(unconfirmedStops, runId, canForce);
      } else if (data.status === "cancelled") {
        message = "任务已取消。";
      } else if (["done", "partial", "error", "blocked"].includes(data.status)) {
        message = "任务已经结束，请核对最终状态。";
      } else if (["running", "starting", "interrupting"].includes(data.status) &&
          !["delivery_unknown", "transport_lost"].includes(data.reason_code) &&
          (data.reason_code !== "timeout" || data.cancel_actor === "timeout")) {
        message = "停止请求已受理，正在等待任务结束。";
      } else {
        remember(unconfirmedStops, runId, false);
      }
    } catch {
      if (live(token)) remember(unconfirmedStops, runId, false);
    } finally {
      if (generation === token) stopping.delete(runId);
      if (live(token) && monitorTarget(runId)) {
        ctx.showToast(message);
        ctx.render();
        void ctx.selectRun(runId, true).catch(() => { /* 保留停止回执，允许手动核对。 */ });
      }
    }
  }

  async function handleForceStopBroker(runId: string): Promise<void> {
    const state = getStopState(runId);
    if (!state.canForceStop || state.stopPending || brokerBusy || monitorTarget(runId)?.run.status !== "running") return;
    const token = generation;
    const owner = state.forceStopConfirm ? confirmation?.ownerEpoch : undefined;
    // 预览属于整个 Sidecar，确认只允许消费一次；超时、断线或切任务后必须重新预览。
    cancelStopConfirmation(false);
    const seq = confirmationSeq;
    const until = Date.now() + 60_000;
    brokerBusy = true;
    stopping.add(runId);
    ctx.render();
    try {
      const res = await ctx.callTool("force_stop_broker", owner === undefined ? {} : { confirm: true, expected_owner_epoch: owner });
      if (!live(token)) return;
      const data = res?.structuredContent;
      const stopped = owner !== undefined && !res?.isError && data?.ok === true &&
        data.reason_code === "broker_stopped" && data.broker_stopped === true;
      if (stopped) {
        // 不把旧实例的许可带到新 Broker，也不宣称其子进程已全部停止。
        for (const id of unconfirmedStops.keys()) unconfirmedStops.set(id, false);
      }
      if (monitorTarget(runId)?.run.status !== "running") return;
      if (owner === undefined) {
        if (seq !== confirmationSeq || !getStopState(runId).canForceStop) return;
        const epoch = data?.expected_owner_epoch;
        if (!res?.isError && data?.reason_code === "confirmation_required" && Number.isSafeInteger(epoch) && epoch > 0 && Date.now() < until) {
          armStop(runId, until, epoch);
          ctx.showToast("强制结束 Broker 会中断所有会话的其他运行任务，不能保证子进程退出。请再次确认。");
          return;
        }
      }
      ctx.showToast(stopped ? "Broker 已终止，未确认子进程全部停止，请刷新核对。" :
        data?.message || "无法确认 Broker 状态，请刷新核对并重新预览。");
    } catch {
      if (live(token) && monitorTarget(runId)) ctx.showToast("未确认 Broker 状态，请刷新核对并重新预览。");
    } finally {
      if (generation === token) {
        brokerBusy = false;
        stopping.delete(runId);
        if (monitorTarget(runId)) ctx.render();
        if (owner !== undefined) refreshMonitor(token);
      }
    }
  }

  async function handleCloseRun(runId: string): Promise<void> {
    if (ctx.scopeSwitching) return;
    const run = ctx.panelRuns.find((r) => r.run_id === runId);
    const scope = ctx.activeScopeParentSessionId();
    if (run && (!scope || run.parent_session_id === scope)) await closeRuns(run);
  }

  async function handleCloseAllFinished(): Promise<void> {
    if (ctx.scopeSwitching) return;
    if (!ctx.getMonitorGroups().some((group) => !groupRunning(group))) {
      ctx.showToast("当前没有已完成的子 Agent 需要关闭");
      return;
    }
    await closeRuns();
  }

  async function closeRuns(run?: RunSnapshot): Promise<void> {
    const token = generation;
    if (!inPanel(token) || ctx.offline) return;
    const parentSid = ctx.activeScopeParentSessionId();
    const target = run ? { run_id: run.run_id } : { close_all_finished: true };
    try {
      const res = await ctx.callTool("close_run", { ...target, ...(parentSid ? { parent_session_id: parentSid } : {}) });
      if (!inPanel(token)) return;
      const data = res?.structuredContent as CloseRunPayload | undefined;
      if (res?.isError || !Array.isArray(data?.closed_ids) || !data.closed_ids.length || (run && !data.closed_ids.includes(run.run_id))) {
        throw new Error(ctx.extractToolErrorMessage(res, "服务端未确认关闭任务"));
      }
      if (parentSid !== ctx.activeScopeParentSessionId()) {
        if (Array.isArray(data.active_sessions)) ctx.activeSessions = data.active_sessions;
        if (typeof data.closed_24h_count === "number") ctx.closed24hCount = data.closed_24h_count;
        ctx.newArchiveBadge = true;
        refreshMonitor(token);
      } else if (ctx.applyArchiveResult(data, data.closed_ids)) {
        ctx.syncPollingTimers();
        ctx.render();
        refreshMonitor(token);
      } else if (ctx.panelRuns.length && !ctx.panelRuns.some((r) => r.run_id === ctx.activeRunId)) {
        await ctx.selectRun(groupHead(ctx.getMonitorGroups()[0]).run_id);
      } else {
        if (!ctx.panelRuns.length) ctx.resetMonitorSelection(null, null);
        ctx.syncPollingTimers();
        ctx.render();
      }
      const label = run ? `已关闭「${getRunShortTitle(run)}」` : `已关闭 ${data.closed_ids.length} 个已完成任务，仍可查看历史`;
      if (inPanel(token)) ctx.showToast(label, "去历史对话", () => ctx.switchTab("history", run?.run_id));
    } catch (err) {
      if (inPanel(token)) ctx.showToast(`${run ? "关闭标签" : "批量关闭"}失败: ${ctx.errorText(err)}`);
    }
  }

  // 允许完成后从设置等页面切回监控，但不能抢走用户后来选中的另一会话。
  function captureDestination() {
    const scope = ctx.activeScopeParentSessionId();
    const active = ctx.activeRunId;
    const history = ctx.activeTab === "history" ? ctx.historySelectedRunId : null;
    return () => scope === ctx.activeScopeParentSessionId() && active === ctx.activeRunId &&
      (!history || ctx.activeTab !== "history" || ctx.historySelectedRunId === history);
  }

  async function handleReopenRun(runId: string): Promise<void> {
    const token = generation;
    if (!inPanel(token) || ctx.offline || !runId) return;
    const sameDestination = captureDestination();
    try {
      const res = await ctx.callTool("reopen_run", { run_id: runId });
      if (!inPanel(token)) return;
      const run = res?.structuredContent as RunSnapshot | undefined;
      if (res?.isError || run?.run_id !== runId) throw new Error(ctx.extractToolErrorMessage(res, "服务端未确认恢复"));
      if (!sameDestination()) return refreshMonitor(token);
      if (ctx.activeTab !== "subagents") ctx.switchTab("subagents");
      ctx.monitorRunMutationSeq++;
      ctx.revealMonitorRunScope(run);
      ctx.panelRuns = [run, ...ctx.panelRuns.filter((r) => r.run_id !== runId)];
      const id = runThreadId(run);
      const otherGroups = (ctx.monitorServerGroups ?? []).filter((item) => item.thread_group_id !== id);
      const group = buildThreadGroups(ctx.panelRuns).find(item => item.thread_group_id === id)!;
      ctx.monitorServerGroups = [...otherGroups, { ...group, turn_count: Math.max(group.turn_count, run.turn_index ?? 1) }];
      ctx.activeRunsCount = ctx.panelRuns.filter((r) => r.status === "running").length;
      await ctx.selectRun(runId);
      if (!inPanel(token)) return;
      if (ctx.activeRunId === runId) ctx.showToast(`已将「${getRunShortTitle(run)}」恢复到活跃监控标签栏`);
      refreshMonitor(token);
    } catch (err) {
      if (inPanel(token)) ctx.showToast(`恢复失败: ${ctx.errorText(err)}`);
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

  async function submitSteer(source: RunSnapshot, draft: FollowupDraft): Promise<void> {
    const token = generation;
    const id = source.run_id;
    const run = monitorTarget(id)?.run;
    const prompt = draft.prompt.trim();
    if (!inPanel(token) || !run || sending(id) || stopping.has(id) || !prompt || run.status !== "running" ||
        !run.active_turn_id || run.active_turn_id !== source.active_turn_id || run.can_steer_live !== true ||
        getTransitionFeedback(id)?.reasonCode === "turn_already_completed") return;
    const unavailable = { runId: id, error: "当前通道不支持实时插话，请打开 Sidecar 工作台。", disposition: "rejected" } as const;
    if (!ctx.isSidecarSurface) {
      setFeedback(id, unavailable);
      ctx.render();
      return;
    }
    const sig = JSON.stringify([run.active_turn_id, prompt]);
    const pending = ctx.pendingSteerRequestIds.get(id);
    const reuse = pending?.sig === sig ? pending : null;
    const requestId = reuse ? reuse.requestId : createClientRequestId();
    const expectedControlSeq = reuse ? reuse.expectedControlSeq : (run.control_seq ?? 0);
    ctx.pendingSteerRequestIds.set(id, { sig, requestId, expectedControlSeq });
    ctx.steerSending.add(id);
    setFeedback(id, null);
    ctx.render();
    try {
      const res = await ctx.callTool("steer_run", {
        run_id: id, expected_turn_id: run.active_turn_id, prompt,
        request_id: requestId, expected_control_seq: expectedControlSeq,
      });
      if (!inPanel(token)) return;
      const result = res?.structuredContent as SteerRunReceipt | undefined;
      const reason = result?.reason_code;
      if (reason === "sidecar_required") {
        ctx.pendingSteerRequestIds.delete(id);
        setFeedback(id, unavailable);
        return;
      }
      if ((result?.run_id && result.run_id !== id) || (result?.request_id && result.request_id !== requestId) ||
          (result?.turn_id && result.turn_id !== run.active_turn_id)) throw new Error("插话回执与请求不匹配，请刷新核对。");
      // 两份快照共同决定水位。低序号或未带游标的迟到冲突回执不能回滚事件。
      const seq = result?.control_seq;
      const current = ctx.currentRun?.run_id === id ? ctx.currentRun : null;
      const listed = ctx.panelRuns.find(item => item.run_id === id);
      if (typeof seq === "number" && Number.isSafeInteger(seq) && seq >= Math.max(current?.control_seq ?? 0, listed?.control_seq ?? 0)) {
        const updateControl = (snapshot: RunSnapshot): RunSnapshot => {
          const events = result?.control_events;
          const replace = Array.isArray(events) && events.length && (seq > (snapshot.control_seq ?? 0) || !snapshot.control_events?.length);
          return { ...snapshot, control_seq: seq, ...(replace ? { control_events: events } : {}) };
        };
        if (listed) ctx.panelRuns = ctx.panelRuns.map(item => item.run_id === id ? updateControl(item) : item);
        if (current) ctx.currentRun = updateControl(current);
      }
      if (result?.disposition === "unknown" || reason === "delivery_unknown") {
        setFeedback(id, { runId: id, error: "投递状态未知，请刷新核对。", disposition: "unknown" });
        return;
      }
      if (reason === "turn_already_completed") {
        setFeedback(id, { runId: id, error: "已拒绝 (本轮已结束)", disposition: "rejected", reasonCode: reason });
      } else if (reason === "control_conflict") {
        setFeedback(id, { runId: id, error: "已拒绝：控制序号已更新，请核对最新事件后重试", disposition: "rejected" });
      } else if (result?.disposition === "rejected") {
        setFeedback(id, { runId: id, error: result.error ? `已拒绝：${result.error}` : "已拒绝", disposition: "rejected" });
      } else if (!res?.isError && result?.disposition === "accepted" && result.ok === true && result.run_id === id) {
        clearSentPrompt(run, draft, true);
        setFeedback(id, { runId: id, error: "已送达", disposition: "accepted" });
        if (ctx.activeRunId === id) ctx.flushDeferredAutoFollow();
      } else {
        throw new Error(ctx.extractToolErrorMessage(res, "服务端未返回有效回执，请刷新核对。"));
      }
      ctx.pendingSteerRequestIds.delete(id);
    } catch (err) {
      if (inPanel(token)) setFeedback(id, { runId: id, error: `投递状态未知：${ctx.errorText(err)}`, disposition: "unknown" });
    } finally {
      if (generation === token) ctx.steerSending.delete(id);
      if (inPanel(token) && ctx.activeRunId === id && ctx.activeTab === "subagents") {
        ctx.render();
        if (monitorTarget(id)) void ctx.selectRun(id, true).catch(() => { /* 保留本地回执，等待轮询核对。 */ });
      }
    }
  }

  function clearSentPrompt(run: RunSnapshot, draft: FollowupDraft, keepImages: boolean): void {
    const key = runThreadId(run);
    const stored: FollowupDraft | undefined = ctx.followupDrafts.get(key);
    if (stored && stored.prompt !== draft.prompt) return;
    // 聚焦期间 footer 不会被替换。回执只能清空自己实际发送的内容，不能覆盖新输入或组字。
    for (const field of document.querySelectorAll<HTMLInputElement>("[data-steer-input], [data-followup-input]")) {
      if ((field.dataset.steerInput ?? field.dataset.followupInput) !== run.run_id) continue;
      if (ctx.isComposingInput(field) || (field.value && field.value !== draft.prompt)) return;
      field.value = "";
    }
    if (stored && (keepImages || stored.imageInput || JSON.stringify(stored.images) !== JSON.stringify(draft.images)) &&
        (stored.images.length || stored.imageInput)) {
      ctx.followupDrafts.set(key, { ...stored, prompt: "", images: keepImages || stored.images !== draft.images ? stored.images : [] });
    } else {
      ctx.followupDrafts.delete(key);
    }
    ctx.clearTurnEndedNotice(key);
  }

  async function submitFollowup(source: RunSnapshot, draft: FollowupDraft, fromLateSteer = false): Promise<void> {
    const token = generation;
    const id = source.run_id;
    const target = monitorTarget(id);
    if (!inPanel(token) || !target || sending(id) || stopping.has(id)) return;
    const { run, group } = target;
    const prompt = draft.prompt.trim();
    const lateReceipt = getTransitionFeedback(id)?.reasonCode === "turn_already_completed";
    if (!prompt || runThreadId(source) !== runThreadId(run) ||
        (fromLateSteer ? !lateReceipt : !canFollowup(run, group))) return;
    const sameDestination = captureDestination();
    const images = fromLateSteer ? [] : draft.images;
    const sig = JSON.stringify([prompt, images]);
    const pending = ctx.pendingFollowupRequestIds.get(id);
    const requestId = pending?.sig === sig ? pending.requestId : createClientRequestId();
    ctx.pendingFollowupRequestIds.set(id, { sig, requestId });
    ctx.followupSending.add(id);
    if (!fromLateSteer) setFeedback(id, null);
    ctx.render();
    try {
      const res = await ctx.callTool("send_followup", {
        run_id: id, prompt, request_id: requestId, ...(images.length ? { images } : {}),
      });
      if (!inPanel(token)) return;
      const result = res?.structuredContent as SendFollowupPayload | undefined;
      const capacity = modelCapacityMessage(result);
      if (result?.ok === false || capacity) ctx.pendingFollowupRequestIds.delete(id);
      if (capacity) throw new Error(capacity);
      if (result?.ok === false && result.reason_code === "idempotency_conflict") {
        throw new Error(`${result.error} 请再次点击「同线程继续」。`);
      }
      if (res?.isError || result?.ok !== true || !result.run_id || result.run_id === id ||
          (result.thread_group_id && result.thread_group_id !== runThreadId(run)) ||
          (result.parent_run_id && result.parent_run_id !== id) ||
          (result.parent_session_id && run.parent_session_id && result.parent_session_id !== run.parent_session_id)) {
        throw new Error(ctx.extractToolErrorMessage(res, "服务端未返回匹配的新轮次"));
      }
      ctx.pendingFollowupRequestIds.delete(id);
      clearSentPrompt(run, draft, fromLateSteer);
      setFeedback(id, null);
      if (!sameDestination()) return refreshMonitor(token);
      if (ctx.activeTab !== "subagents") ctx.switchTab("subagents");
      const { ok: _ok, active_runs, max_concurrent_runs, ...snapshot } = result;
      if (typeof active_runs === "number") ctx.globalActiveRuns = active_runs;
      if (typeof max_concurrent_runs === "number") ctx.maxConcurrentRuns = max_concurrent_runs;
      ctx.focusTransitionRun({
        origin: run.origin,
        turn_origin: "user",
        task_prompt: prompt,
        prompt,
        prompt_preview: prompt.slice(0, 180),
        started_at: Date.now() / 1000,
        turn_index: (run.turn_index ?? 1) + 1,
        thread_group_id: runThreadId(run),
        parent_session_id: run.parent_session_id,
        raw: run.raw,
        ...snapshot,
      });
      ctx.flushDeferredAutoFollow();
      ctx.showToast("已发送消息，正在同线程继续对话");
    } catch (err) {
      if (inPanel(token)) setFeedback(id, { runId: id, error: `同线程继续失败: ${ctx.errorText(err)}`,
        reasonCode: fromLateSteer ? "turn_already_completed" : undefined });
    } finally {
      if (generation === token) ctx.followupSending.delete(id);
      if (inPanel(token)) ctx.render();
    }
  }

  async function submitRetry(runId: string, confirmed: boolean): Promise<void> {
    const token = generation;
    if (!inPanel(token) || ctx.offline || sending(runId)) return;
    const history = ctx.activeTab === "history";
    const run = ctx.findActionRun(runId);
    if (!run || run.run_id !== runId || (history ? ctx.historySelectedRunId !== runId : !monitorTarget(runId))) return;
    const groups = history
      ? visibleHistorySessions(ctx.historyPayload, ctx.historyFilter).flatMap((session) => session.groups)
      : ctx.getMonitorGroups();
    const group = groups.find((item) => item.thread_group_id === runThreadId(run) && item.runs.some((turn) => turn.run_id === runId));
    if (!group || !canRetry(run, group)) return;
    if (run.mode !== "read-only" && (!confirmed || ctx.pendingWriteRetryRunId !== runId)) {
      ctx.pendingWriteRetryRunId = runId;
      setFeedback(runId, null);
      ctx.render();
      return;
    }
    const sameDestination = captureDestination();
    const requestId = ctx.pendingRetryRequestIds.get(runId) ?? createClientRequestId();
    ctx.pendingRetryRequestIds.set(runId, requestId);
    ctx.pendingWriteRetryRunId = null;
    setFeedback(runId, null);
    ctx.retrySending.add(runId);
    ctx.render();
    try {
      const res = await ctx.callTool("retry_run", { run_id: runId, request_id: requestId });
      if (!inPanel(token)) return;
      const result = res?.structuredContent as RetryRunPayload | undefined;
      const capacity = modelCapacityMessage(result);
      if (result?.ok === false || capacity) ctx.pendingRetryRequestIds.delete(runId);
      if (capacity) throw new Error(capacity);
      if (result?.ok === false && result.reason_code === "idempotency_conflict") {
        throw new Error(`${result.error} 请再次点击「新任务重试」。`);
      }
      if (res?.isError || result?.ok !== true || !result.run_id || result.run_id === runId ||
          (result.retry_of_run_id && result.retry_of_run_id !== runId) ||
          (result.parent_session_id && run.parent_session_id && result.parent_session_id !== run.parent_session_id)) {
        throw new Error(ctx.extractToolErrorMessage(res, "服务端未返回匹配的重试轮次"));
      }
      ctx.pendingRetryRequestIds.delete(runId);
      if (!sameDestination()) return refreshMonitor(token);
      if (ctx.activeTab !== "subagents") ctx.switchTab("subagents");
      ctx.focusTransitionRun(result);
      ctx.showToast("已发起新任务重试");
    } catch (err) {
      if (inPanel(token)) setFeedback(runId, { runId, error: `新任务重试失败: ${ctx.errorText(err)}` });
    } finally {
      if (generation === token) ctx.retrySending.delete(runId);
      if (inPanel(token)) ctx.render();
    }
  }

  function bindDraftInput(field: HTMLInputElement, value: string, update: () => void): void {
    if (!ctx.isComposingInput(field) && field !== document.activeElement) field.value = value;
    field.addEventListener("input", (event) => {
      if (!(event as InputEvent).isComposing && !ctx.isComposingInput(field)) update();
    });
    field.addEventListener("focusout", () => {
      const token = generation;
      setTimeout(() => { if (inPanel(token)) ctx.flushDeferredAutoFollow(); }, 0);
    });
  }

  function bindSteer(scope: ParentNode = document): void {
    const form = scope.querySelector<HTMLFormElement>("[data-steer-form]");
    const runId = form?.dataset.steerForm;
    const run = runId ? ctx.findActionRun(runId) : undefined;
    if (!form || !runId || !run) return;
    const key = runThreadId(run);
    const prompt = form.querySelector<HTMLInputElement>("[data-steer-input]");
    if (!prompt) return;
    bindDraftInput(prompt, ctx.followupDrafts.get(key)?.prompt ?? "", () => {
      const draft = ctx.followupDrafts.get(key) ?? { prompt: "", images: [] };
      ctx.followupDrafts.set(key, { ...draft, prompt: prompt.value });
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (ctx.isComposingInput(prompt) || sending(runId) || !monitorTarget(runId)) return;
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
    const prompt = form.querySelector<HTMLInputElement>("[data-followup-input]");
    if (!prompt) return;
    const imageInput = form.querySelector<HTMLInputElement>("#followup-image-input");
    const composing = () => ctx.isComposingInput(prompt) || Boolean(imageInput && ctx.isComposingInput(imageInput));
    bindDraftInput(prompt, ctx.followupDrafts.get(key)?.prompt ?? "", () => {
      saveDraft({ prompt: prompt.value });
      if (!prompt.value.trim()) ctx.clearTurnEndedNotice(key);
    });
    if (imageInput) bindDraftInput(imageInput, ctx.followupDrafts.get(key)?.imageInput ?? "", () => saveDraft({ imageInput: imageInput.value }));
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (composing() || sending(runId) || !monitorTarget(runId)) return;
      const latest = ctx.findActionRun(runId) ?? run;
      void submitFollowup(latest, saveDraft({ prompt: prompt.value }));
    });
    const refreshAttachments = (focusSelector: "#followup-image-input" | "#followup-toggle-images") => {
      if (ctx.requestFooterRefresh) {
        ctx.requestFooterRefresh(focusSelector);
      } else {
        ctx.render();
        if (focusSelector === "#followup-image-input") document.getElementById("followup-image-input")?.focus();
      }
    };
    form.querySelector<HTMLButtonElement>("#followup-toggle-images")?.addEventListener("click", () => {
      if (composing() || sending(runId) || !monitorTarget(runId)) return;
      const draft = saveDraft({ imagesOpen: !ctx.followupDrafts.get(key)?.imagesOpen });
      refreshAttachments(draft.imagesOpen ? "#followup-image-input" : "#followup-toggle-images");
    });
    const addImage = () => {
      if (composing() || sending(runId) || !monitorTarget(runId) || !imageInput?.value.trim()) return;
      try {
        saveDraft({ images: addRunImage(ctx.followupDrafts.get(key)?.images ?? [], imageInput.value), imageInput: "" });
        imageInput.value = "";
        setFeedback(runId, null);
      } catch (err) {
        const latest = ctx.findActionRun(runId) ?? run;
        setFeedback(runId, { runId: latest.run_id, error: ctx.errorText(err) });
      }
      refreshAttachments("#followup-image-input");
    };
    form.querySelector<HTMLButtonElement>("#followup-add-image")?.addEventListener("click", addImage);
    imageInput?.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.isComposing || composing()) return;
      event.preventDefault();
      addImage();
    });
    form.querySelectorAll<HTMLElement>("[data-followup-del-image]").forEach((button) => {
      button.addEventListener("click", () => {
        if (composing() || sending(runId) || !monitorTarget(runId)) return;
        saveDraft({ images: (ctx.followupDrafts.get(key)?.images ?? []).filter((_, index) => index !== Number(button.dataset.followupDelImage)) });
        refreshAttachments("#followup-image-input");
      });
    });
  }

  return {
    addRunImage,
    cancelStopConfirmation,
    cleanupRunActions,
    getStopState,
    getTransitionFeedback,
    handleForceStopBroker,
    handleStopRun,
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
