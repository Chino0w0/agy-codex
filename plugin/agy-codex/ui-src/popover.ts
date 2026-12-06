// Popover interest polyfills, help tips, and tablist overflow observers.

export interface PopoverContext { [key: string]: any; }

let popoverHintFallbackBound = false;
let interestPolyfillActiveTip: HTMLElement | null = null;
let interestCloseTimer: number | null = null;
let interestOpenTimer: number | null = null;
const tablistObservers = new Map<string, IntersectionObserver>();

export function createPopoverController(ctx: PopoverContext) {
  function setupPopoverAndInterestSupport(): void {
    if (popoverHintFallbackBound) return;
    popoverHintFallbackBound = true;
    const probe = document.createElement("div");
    probe.popover = "hint";
    if (probe.popover !== "hint") {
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
        true,
      );
    }

    document.addEventListener(
      "toggle",
      (ev) => {
        const pop = ev.target as HTMLElement | null;
        if (!pop || !pop.id) return;
        const triggers = document.querySelectorAll(
          `[interestfor="${CSS.escape(pop.id)}"][popovertarget]`,
        );
        const isOpen = (ev as ToggleEvent).newState === "open";
        triggers.forEach((btn) => {
          btn.setAttribute("aria-expanded", isOpen ? "true" : "false");
        });
      },
      true,
    );
  }

  function positionTipFallback(trigger: HTMLElement, tip: HTMLElement): void {
    if (typeof CSS !== "undefined" && CSS.supports && CSS.supports("position-area: block-end")) {
      return;
    }
    const rect = trigger.getBoundingClientRect();
    const tipW = Math.min(280, window.innerWidth - 24);
    tip.style.position = "fixed";
    tip.style.margin = "0";
    tip.style.inset = "auto";
    tip.style.maxWidth = `${tipW}px`;
    const left = Math.min(Math.max(12, rect.left - 8), window.innerWidth - tipW - 12);
    let top = rect.bottom + 6;
    if (top + 120 > window.innerHeight) {
      top = Math.max(12, rect.top - 116);
    }
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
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
        positionTipFallback(trigger, tip);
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
    for (const obs of tablistObservers.values()) {
      obs.disconnect();
    }
    tablistObservers.clear();
  }

  function attachTablistOverflowHints(tablist: HTMLElement | null): void {
    if (!tablist) return;
    const key = tablist.id || "__default__";
    const prev = tablistObservers.get(key);
    if (prev) {
      prev.disconnect();
      tablistObservers.delete(key);
    }
    if (typeof CSS !== "undefined" && CSS.supports && CSS.supports("animation-timeline", "scroll()")) {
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
    tablistObservers.set(key, observer);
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
  popoverHintFallbackBound = false;
}
