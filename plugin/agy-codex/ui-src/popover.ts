// Popover interest polyfills, help tips, and tablist overflow observers.

export interface PopoverContext { [key: string]: any; }

let popoverHintFallbackBound = false;
let popoverAbortController: AbortController | null = null;
let interestPolyfillActiveTip: HTMLElement | null = null;
let interestCloseTimer: number | null = null;
let interestOpenTimer: number | null = null;
const tablistObservers = new Map<HTMLElement, IntersectionObserver>();

export function createPopoverController(ctx: PopoverContext) {
  function setupPopoverAndInterestSupport(): void {
    if (popoverHintFallbackBound) return;
    popoverHintFallbackBound = true;
    popoverAbortController?.abort();
    popoverAbortController = new AbortController();
    const { signal } = popoverAbortController;

    const supportsNativePopover = typeof HTMLElement !== "undefined" && "popover" in HTMLElement.prototype;
    let supportsHint = false;
    if (supportsNativePopover) {
      const probe = document.createElement("div");
      probe.popover = "hint";
      supportsHint = probe.popover === "hint";
    }
    if (supportsNativePopover && !supportsHint) {
      document.addEventListener(
        "beforetoggle",
        (ev) => {
          const target = ev.target as HTMLElement | null;
          if (!target || !target.getAttribute) return;
          const isToggletip =
            target.getAttribute("popover") === "hint" &&
            document.querySelector(`[popovertarget="${CSS.escape(target.id)}"]`);
          if ((ev as ToggleEvent).newState === "open" && isToggletip) {
            target.popover = "auto";
          }
        },
        { capture: true, signal },
      );
    }

    document.addEventListener("click", (ev) => {
      const targetEl = ev.target as HTMLElement | null;
      const inMorePopover = targetEl?.closest<HTMLElement>(".trace-more-popover");
      if (inMorePopover && targetEl?.closest("button")) {
        const pop = inMorePopover as HTMLElement & { hidePopover?: () => void };
        window.setTimeout(() => {
          try {
            if (supportsNativePopover && typeof pop.hidePopover === "function") pop.hidePopover();
            else pop.classList.remove(":popover-open");
          } catch {
            // Ignore already-closed popover
          }
        }, 0);
      }
      const trigger = targetEl?.closest<HTMLElement>("[popovertarget]");
      if (!trigger) return;
      const targetId = trigger.getAttribute("popovertarget");
      if (!targetId) return;
      const pop = document.getElementById(targetId) as (HTMLElement & { showPopover?: () => void; hidePopover?: () => void }) | null;
      if (!pop) return;
      if (supportsNativePopover && typeof pop.showPopover === "function" && typeof pop.hidePopover === "function") {
        return;
      }
      ev.preventDefault();
      const open = pop.classList.contains(":popover-open");
      if (open) {
        pop.classList.remove(":popover-open");
        trigger.setAttribute("aria-expanded", "false");
        return;
      }
      document.querySelectorAll<HTMLElement>("[popover].\\:popover-open").forEach((other) => {
        if (other !== pop) other.classList.remove(":popover-open");
      });
      pop.classList.add(":popover-open");
      trigger.setAttribute("aria-expanded", "true");
      positionTipFallback(trigger, pop);
    }, { capture: true, signal });

    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape") return;
      document.querySelectorAll<HTMLElement>("[popover].\\:popover-open").forEach((pop) => {
        pop.classList.remove(":popover-open");
        if (pop.id) {
          document.querySelectorAll<HTMLElement>(`[popovertarget="${CSS.escape(pop.id)}"]`).forEach((btn) => {
            btn.setAttribute("aria-expanded", "false");
          });
        }
      });
    }, { signal });

    if (supportsNativePopover) {
      document.addEventListener(
        "beforetoggle",
        (ev) => {
          const pop = ev.target as HTMLElement | null;
          if (!pop || !pop.id || (ev as ToggleEvent).newState !== "open") return;
          const triggers = document.querySelectorAll<HTMLElement>(
            `[popovertarget="${CSS.escape(pop.id)}"]`,
          );
          if (!triggers.length) return;
          // 在进入顶层绘制前同步预定位，消除左上角 (0, 0) 首帧闪烁与点击命中漂移；toggle 事件再按实测尺寸微调。
          triggers.forEach((btn) => btn.setAttribute("aria-expanded", "true"));
          positionTipFallback(triggers[0], pop);
        },
        { capture: true, signal },
      );
    }

    document.addEventListener(
      "toggle",
      (ev) => {
        const pop = ev.target as HTMLElement | null;
        if (!pop || !pop.id) return;
        const triggers = document.querySelectorAll<HTMLElement>(
          `[popovertarget="${CSS.escape(pop.id)}"]`,
        );
        const isOpen = (ev as ToggleEvent).newState === "open";
        triggers.forEach((btn) => {
          btn.setAttribute("aria-expanded", isOpen ? "true" : "false");
        });
        if (isOpen && triggers.length > 0) positionTipFallback(triggers[0], pop);
      },
      { capture: true, signal },
    );
  }

  function positionTipFallback(trigger: HTMLElement, tip: HTMLElement): void {
    const isAnchoredMenu = tip.matches(".trace-info-popover, .trace-more-popover") || trigger.hasAttribute("data-popover-anchor");
    if (!isAnchoredMenu && typeof CSS !== "undefined" && CSS.supports && CSS.supports("position-area: block-end")) {
      return;
    }
    const rect = trigger.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const maxW = Math.min(isAnchoredMenu ? 400 : 280, vw - 16);
    tip.style.position = "fixed";
    tip.style.margin = "0";
    tip.style.inset = "auto";
    tip.style.maxWidth = `${maxW}px`;
    const measured = tip.getBoundingClientRect();
    const defaultW = tip.matches?.(".trace-more-popover") ? 152 : 280;
    const tipW = measured.width > 0 ? Math.min(measured.width, maxW) : Math.min(defaultW, maxW);
    const tipH = measured.height > 0 ? measured.height : 140;
    const alignRight = isAnchoredMenu && (rect.right >= vw / 2);
    const rawLeft = alignRight ? rect.right - tipW : rect.left;
    const left = Math.min(Math.max(8, rawLeft), Math.max(8, vw - tipW - 8));
    const preferUp = (trigger.getAttribute("popovertarget") || tip.id || "").includes("trace-more-pop-");
    let top = preferUp ? rect.top - tipH - 6 : rect.bottom + 6;
    if (preferUp && top < 8) {
      top = Math.min(vh - tipH - 8, rect.bottom + 6);
    } else if (!preferUp && top + tipH > vh - 8) {
      top = Math.max(8, rect.top - tipH - 6);
    }
    top = Math.min(Math.max(8, top), Math.max(8, vh - tipH - 8));
    tip.style.left = `${Math.round(left)}px`;
    tip.style.top = `${Math.round(top)}px`;
  }

  function wireHelpTips(container: HTMLElement): void {
    const supportsInterest = "interestForElement" in HTMLButtonElement.prototype;
    container.querySelectorAll<HTMLElement>("[interestfor]").forEach((trigger) => {
      const tipId = trigger.getAttribute("interestfor");
      if (!tipId) return;
      const tip = document.getElementById(tipId) as (HTMLElement & {
        showPopover?: () => void;
        hidePopover?: () => void;
        _hoverWired?: boolean;
      }) | null;
      if (!tip) return;
      if (!trigger.hasAttribute("aria-expanded")) {
        trigger.setAttribute("aria-expanded", "false");
      }
      if (supportsInterest) return;

      const openTip = () => {
        if (!ctx.resourcesActive) return;
        if (interestCloseTimer !== null) {
          window.clearTimeout(interestCloseTimer);
          interestCloseTimer = null;
        }
        if (interestOpenTimer !== null) window.clearTimeout(interestOpenTimer);
        const delay = interestPolyfillActiveTip ? 0 : 120;
        interestOpenTimer = window.setTimeout(() => {
          interestOpenTimer = null;
          if (!trigger.isConnected || !tip.isConnected || !ctx.resourcesActive) return;
          if (interestPolyfillActiveTip && interestPolyfillActiveTip !== tip) {
            try {
              (interestPolyfillActiveTip as { hidePopover?: () => void }).hidePopover?.();
            } catch {
              // Ignore
            }
          }
          positionTipFallback(trigger, tip);
          try {
            if (typeof tip.showPopover === "function") tip.showPopover();
            else tip.classList.add(":popover-open");
          } catch {
            // Ignore
          }
          trigger.classList.add("interest-source");
          tip.classList.add("interest-target");
          interestPolyfillActiveTip = tip;
        }, delay);
      };

      const scheduleClose = () => {
        if (!ctx.resourcesActive) return;
        if (interestOpenTimer !== null) {
          window.clearTimeout(interestOpenTimer);
          interestOpenTimer = null;
        }
        if (interestCloseTimer !== null) window.clearTimeout(interestCloseTimer);
        interestCloseTimer = window.setTimeout(() => {
          try {
            if (typeof tip.hidePopover === "function") tip.hidePopover();
            else tip.classList.remove(":popover-open");
          } catch {
            // Ignore
          }
          trigger.classList.remove("interest-source");
          tip.classList.remove("interest-target");
          if (interestPolyfillActiveTip === tip) interestPolyfillActiveTip = null;
        }, 160);
      };

      trigger.addEventListener("mouseenter", openTip);
      trigger.addEventListener("focus", openTip);
      trigger.addEventListener("mouseleave", scheduleClose);
      trigger.addEventListener("blur", scheduleClose);
      trigger.addEventListener("click", () => {
        // 点击交由 toggle 处理；取消悬停延迟，避免再次点击关闭后又自动弹开。
        if (interestOpenTimer !== null) window.clearTimeout(interestOpenTimer);
        interestOpenTimer = null;
      });

      if (!tip._hoverWired) {
        tip._hoverWired = true;
        tip.addEventListener("mouseenter", () => {
          if (interestCloseTimer !== null) {
            window.clearTimeout(interestCloseTimer);
            interestCloseTimer = null;
          }
        });
        tip.addEventListener("mouseleave", scheduleClose);
      }
    });
  }

  function disconnectAllTablistObservers(): void {
    // 增量重绘可能继续使用原 tablist；彻底释放只在 cleanupPopoverResources 中执行。
    for (const [el, obs] of tablistObservers) {
      if (el.isConnected) continue;
      obs.disconnect();
      tablistObservers.delete(el);
    }
  }

  function attachTablistOverflowHints(tablist: HTMLElement | null): void {
    if (!tablist) return;
    const prev = tablistObservers.get(tablist);
    if (prev) {
      prev.disconnect();
      tablistObservers.delete(tablist);
    }
    if (typeof CSS !== "undefined" && CSS.supports && CSS.supports("animation-timeline", "scroll(self inline)")) {
      return;
    }
    const first = tablist.firstElementChild;
    const last = tablist.lastElementChild;
    if (!first || !last) {
      tablist.classList.remove("more-start", "more-end");
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.target === first) {
            tablist.classList.toggle("more-start", entry.intersectionRatio < 1);
          }
          if (entry.target === last) {
            tablist.classList.toggle("more-end", entry.intersectionRatio < 1);
          }
        }
      },
      { root: tablist, threshold: 1, rootMargin: "1px" },
    );
    observer.observe(first);
    observer.observe(last);
    tablistObservers.set(tablist, observer);
  }
  return { setupPopoverAndInterestSupport, positionTipFallback, wireHelpTips, disconnectAllTablistObservers, attachTablistOverflowHints };
}

export function cleanupPopoverResources(): void {
  if (interestCloseTimer !== null) window.clearTimeout(interestCloseTimer);
  if (interestOpenTimer !== null) window.clearTimeout(interestOpenTimer);
  interestCloseTimer = interestOpenTimer = null;
  try { interestPolyfillActiveTip?.hidePopover?.(); } catch { /* 提示节点可能已经被重绘移除。 */ }
  interestPolyfillActiveTip = null;
  for (const obs of tablistObservers.values()) obs.disconnect();
  tablistObservers.clear();
  popoverAbortController?.abort();
  popoverAbortController = null;
  popoverHintFallbackBound = false;
}
