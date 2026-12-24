// Plugin update checks, status polling, update actions, and update rendering.
import { PollBackoff } from "../polling";
import { isUpdateRunning, MCP_REFRESH_GUIDANCE, remoteUpdateLabel, renderUpdateCard, updateBlockReason, updateComparisonWarning, updatePresentation } from "../views/models";
import { escapeHtml } from "../utils";
import { UI_VERSION } from "../version";
import type { UpdateCheckPayload, UpdateStatusPayload } from "../types";

export interface UpdaterContext { [key: string]: any; }

type UpdateCheckArgs = { force?: boolean; channel?: "auto" | "release" | "main"; dismiss_version?: string };

export function createUpdaterController(ctx: UpdaterContext) {
  const updateBackoff = new PollBackoff(ctx.updateConnectionBanner);

  function getUpdateViewState() {
    return {
      check: ctx.updateCheck,
      status: ctx.updateStatus,
      pluginVersion: ctx.workbenchData?.server_version ?? UI_VERSION,
      pluginCommit: ctx.workbenchData?.server_commit,
      checking: ctx.updateChecking,
      starting: ctx.updateStarting,
      error: ctx.updateStartError || ctx.updateCheckError || ctx.updateStatusError,
    };
  }

  async function checkForUpdates(args: UpdateCheckArgs, announce = false): Promise<void> {
    if (!ctx.resourcesActive || ctx.viewMode !== "panel") return;
    const seq = ++ctx.updateCheckSeq;
    ctx.updateChecking = true;
    ctx.updateCheckError = null;
    renderUpdateUi();
    try {
      const res = await ctx.callTool("check_for_updates", { ...args, respect_auto_check: args.force === false });
      if (seq !== ctx.updateCheckSeq || !ctx.resourcesActive || ctx.viewMode !== "panel") return;
      const data = res?.structuredContent as UpdateCheckPayload | undefined;
      if (res?.isError || !data?.ok) throw new Error(data?.error || ctx.extractToolErrorMessage(res, "更新检查未返回有效结果"));
      ctx.updateCheck = data;
      if (announce) {
        const label = remoteUpdateLabel(data);
        ctx.showToast(updateComparisonWarning(data) ?? (args.dismiss_version ? "已忽略此版本" : updatePresentation(getUpdateViewState()).available
          ? `发现更新${label ? `: ${label}` : ""}` : "当前已是最新版本"));
      }
    } catch (err) {
      if (seq !== ctx.updateCheckSeq || !ctx.resourcesActive || ctx.viewMode !== "panel") return;
      ctx.updateCheckError = `${args.dismiss_version ? "忽略版本失败" : "检查更新失败"}: ${ctx.errorText(err)}`;
      if (announce) ctx.showToast(ctx.updateCheckError);
    } finally {
      if (seq === ctx.updateCheckSeq) {
        ctx.updateChecking = false;
        renderUpdateUi();
      }
    }
  }

  function stopUpdatePolling(): void {
    if (ctx.updatePollTimer !== null) window.clearTimeout(ctx.updatePollTimer);
    ctx.updatePollTimer = null;
  }

  function scheduleUpdatePolling(): void {
    if (!ctx.resourcesActive || ctx.offline || ctx.viewMode !== "panel" || document.hidden || !isUpdateRunning(ctx.updateStatus)) {
      stopUpdatePolling();
      return;
    }
    if (ctx.updatePollTimer !== null || ctx.updateStarting || ctx.updateStatusRequest) return;
    ctx.updatePollTimer = window.setTimeout(() => {
      ctx.updatePollTimer = null;
      if (!ctx.resourcesActive || ctx.offline || ctx.viewMode !== "panel" || document.hidden || !isUpdateRunning(ctx.updateStatus)) return;
      void refreshUpdateStatus().catch(() => { /* 状态卡显示错误，下一次轮询重试。 */ });
    }, updateBackoff.delay(1500));
  }

  function applyUpdateStatus(status: UpdateStatusPayload, fromStart = false): void {
    const wasRunning = isUpdateRunning(ctx.updateStatus);
    ctx.updateStatus = status;
    updateBackoff.reset();
    if (status.check?.ok && (!ctx.updateCheck || (status.check.checked_at ?? 0) > (ctx.updateCheck.checked_at ?? 0) ||
        (fromStart && status.check.latest_id === ctx.updateCheck.latest_id))) ctx.updateCheck = status.check;
    if (!isUpdateRunning(status)) stopUpdatePolling();
    if ((wasRunning || fromStart) && (status.status === "completed" || status.status === "failed")) {
      ctx.showToast(status.status === "completed"
        ? `插件更新完成。${MCP_REFRESH_GUIDANCE}`
        : `插件更新失败: ${status.error || status.message || status.phase_label}`);
      void checkForUpdates({ force: true, channel: status.channel ?? ctx.updateCheck?.channel ?? "auto" });
    }
    renderUpdateUi();
  }

  function refreshUpdateStatus(): Promise<void> {
    if (!ctx.resourcesActive || ctx.offline || ctx.viewMode !== "panel") return Promise.resolve();
    if (ctx.updateStatusRequest) return ctx.updateStatusRequest;
    stopUpdatePolling();
    const seq = ctx.updateStatusSeq;
    const request = Promise.resolve().then(async () => {
      if (seq !== ctx.updateStatusSeq || ctx.offline || !ctx.resourcesActive) return;
      const res = await ctx.callTool("get_update_status", {});
      const data = res?.structuredContent as UpdateStatusPayload | undefined;
      if (res?.isError || !data?.status) throw new Error(ctx.extractToolErrorMessage(res, "更新状态接口返回空数据"));
      if (seq !== ctx.updateStatusSeq || !ctx.resourcesActive || ctx.viewMode !== "panel" || ctx.updateStarting) return;
      ctx.checkVersionMismatch(data);
      ctx.updateStatusError = null;
      applyUpdateStatus(data);
    }).catch((err) => {
      if (seq === ctx.updateStatusSeq && ctx.resourcesActive && ctx.viewMode === "panel" && !ctx.updateStarting) {
        if (isUpdateRunning(ctx.updateStatus)) updateBackoff.fail();
        ctx.updateStatusError = `获取更新状态失败: ${ctx.errorText(err)}`;
        renderUpdateUi();
      }
      throw err;
    }).finally(() => {
      if (ctx.updateStatusRequest === request) ctx.updateStatusRequest = null;
      scheduleUpdatePolling();
    });
    ctx.updateStatusRequest = request;
    return request;
  }

  async function startPluginUpdate(): Promise<void> {
    const view = getUpdateViewState();
    if (!ctx.resourcesActive || ctx.updateStarting || ctx.updateChecking || isUpdateRunning(ctx.updateStatus) ||
        !updatePresentation(view).available || updateBlockReason(view)) return;
    const lifecycle = ctx.updateLifecycleSeq;
    ctx.updateStarting = true;
    ctx.updateStatusSeq++;
    stopUpdatePolling();
    ctx.updateStartError = ctx.updateStatusError = null;
    renderUpdateUi();
    try {
      const channel = ctx.updateCheck?.channel ?? "auto";
      const expectedVersion = ctx.updateCheck?.latest_id || ctx.updateCheck?.remote_version;
      const res = await ctx.callTool("start_plugin_update", { channel, ...(expectedVersion ? { expected_version: expectedVersion } : {}) });
      if (lifecycle !== ctx.updateLifecycleSeq || !ctx.resourcesActive || ctx.viewMode !== "panel") return;
      const data = res?.structuredContent as UpdateStatusPayload | undefined;
      if (res?.isError || !data?.status) throw new Error(data?.error || ctx.extractToolErrorMessage(res, "服务端未返回更新阶段"));
      applyUpdateStatus(data, true);
    } catch (err) {
      if (lifecycle !== ctx.updateLifecycleSeq || !ctx.resourcesActive || ctx.viewMode !== "panel") return;
      ctx.updateStartError = `启动更新失败: ${ctx.errorText(err)}`;
      ctx.showToast(ctx.updateStartError);
    } finally {
      if (lifecycle === ctx.updateLifecycleSeq) {
        ctx.updateStarting = false;
        ctx.updateStatusSeq++;
        renderUpdateUi();
        scheduleUpdatePolling();
      }
    }
  }

  function hasUpdateNotice(): boolean {
    return updatePresentation(getUpdateViewState()).available && !ctx.updateCheck?.is_dismissed;
  }

  function renderUpdateBanner(): string {
    if (!hasUpdateNotice() || !ctx.updateCheck) return "";
    const label = remoteUpdateLabel(ctx.updateCheck);
    const blocked = updateBlockReason(getUpdateViewState());
    const busy = ctx.updateChecking || ctx.updateStarting || isUpdateRunning(ctx.updateStatus);
    return `<div class="update-banner">
      <span>发现新版本${label ? ` ${escapeHtml(label)}` : ""}</span>
      <div class="update-banner-actions">
        <button type="button" id="banner-update-now-btn" class="btn btn-primary btn-sm"${busy || blocked ? " disabled" : ""}${blocked ? ` title="${escapeHtml(blocked)}"` : ""}>立即更新</button>
        <button type="button" id="banner-update-detail-btn" class="btn btn-sm">查看详情</button>
        <button type="button" id="banner-update-dismiss-btn" class="link-btn"${!ctx.updateCheck.latest_id || busy ? " disabled" : ""}>忽略</button>
      </div>
    </div>`;
  }

  function bindUpdateActions(container: ParentNode): void {
    container.querySelectorAll<HTMLAnchorElement>("#plugin-update-release-link").forEach((link) => {
      link.addEventListener("click", (event) => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
        void ctx.openExternalUrl(link.href).catch((err) => ctx.showToast(`打开 GitHub 链接失败: ${ctx.errorText(err)}`));
      });
    });
    container.querySelector("#check-updates-btn")?.addEventListener("click", () => {
      void checkForUpdates({ force: true, channel: "auto" }, true);
    });
    container.querySelector("#check-main-updates-btn")?.addEventListener("click", () => {
      void checkForUpdates({ force: true, channel: "main" }, true);
    });
    for (const button of container.querySelectorAll("#start-update-btn, #banner-update-now-btn")) {
      button.addEventListener("click", () => void startPluginUpdate());
    }
    container.querySelector("#banner-update-detail-btn")?.addEventListener("click", () => {
      if (ctx.activeTab !== "models") ctx.switchTab("models");
      document.getElementById("plugin-update-card")?.scrollIntoView({ block: "nearest" });
    });
    container.querySelector("#banner-update-dismiss-btn")?.addEventListener("click", () => {
      const latestId = ctx.updateCheck?.latest_id;
      if (latestId) void checkForUpdates({ dismiss_version: latestId }, true);
    });
  }

  const updateMarkup = new WeakMap<Element, string>();

  function renderUpdateUi(): void {
    if (!ctx.resourcesActive || ctx.viewMode !== "panel") return;
    // 仅替换更新区域，不打断正在编辑的配置或对话草稿。
    const focused = document.activeElement as HTMLElement | null;
    const notice = hasUpdateNotice();
    const slots = ctx.slotHtmlCache as Map<string, string>;
    document.querySelectorAll<HTMLElement>(".badge-dot.is-update").forEach((dot) => {
      if (dot.hidden !== !notice) {
        dot.hidden = !notice;
        slots.delete("topbar");
      }
    });
    const bannerRegion = document.getElementById("panel-update-region");
    if (bannerRegion) {
      const html = renderUpdateBanner();
      if (html !== slots.get("update")) {
        bannerRegion.innerHTML = html;
        slots.set("update", html);
        bindUpdateActions(bannerRegion);
      }
    }
    const card = document.getElementById("plugin-update-card");
    if (card) {
      const autoCheckUpdates = ctx.workbenchDraft ? ctx.workbenchDraft.mapping.auto_check_updates !== false : undefined;
      const html = renderUpdateCard(getUpdateViewState(), autoCheckUpdates);
      if (html !== updateMarkup.get(card)) {
        const previousOptions = card.querySelector<HTMLDetailsElement>("#plugin-update-options");
        const optionsOpen = Boolean(previousOptions?.open);
        card.outerHTML = html;
        // 新卡片只占 body 的一部分，不能继续沿用替换前的整槽模板。
        slots.delete("body");
        const newCard = document.getElementById("plugin-update-card");
        if (newCard) {
          updateMarkup.set(newCard, html);
          bindUpdateActions(newCard);
          const options = newCard.querySelector<HTMLDetailsElement>("#plugin-update-options");
          if (options) options.open = optionsOpen;
        }
      }
    }
    if (focused?.id && !focused.isConnected) document.getElementById(focused.id)?.focus({ preventScroll: true });
  }
  return { updateBackoff, applyUpdateStatus, bindUpdateActions, checkForUpdates, getUpdateViewState, hasUpdateNotice, refreshUpdateStatus, renderUpdateBanner, renderUpdateUi, scheduleUpdatePolling, startPluginUpdate, stopUpdatePolling };
}
