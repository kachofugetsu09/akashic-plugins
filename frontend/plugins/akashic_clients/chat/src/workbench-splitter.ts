import { RAIL_ERGO, RAIL_SNAP_DEFAULTS, favouriteRailWidth, mapErgonomicRailPx, recordRailSample, type RailSample } from "./use-sidebar-rail";
import type { WorkbenchSplitterOptions } from "@akashic/space-ui-v1";
import { type KeyboardEvent as ReactKeyboardEvent, type PointerEvent as ReactPointerEvent, useCallback, useEffect, useRef } from "react";

function prefersReducedMotion(): boolean {
  return typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
}

const TOOLS_WIDTH_KEY = "akashic.conversation.tools.width";
const TOOLS_SAMPLES_KEY = "akashic.conversation.tools.samples";

function readToolsWidth(): number | null {
  try {
    const val = Number.parseInt(window.localStorage.getItem(TOOLS_WIDTH_KEY) ?? "", 10);
    return Number.isFinite(val) && val > 0 ? val : null;
  } catch {
    return null;
  }
}

function saveToolsWidth(val: number | null): void {
  try {
    if (val === null) window.localStorage.removeItem(TOOLS_WIDTH_KEY);
    else window.localStorage.setItem(TOOLS_WIDTH_KEY, String(Math.round(val)));
  } catch {
    /* 忽略受限存储 */
  }
}

function readToolsSamples(): RailSample[] {
  try {
    const raw = JSON.parse(window.localStorage.getItem(TOOLS_SAMPLES_KEY) ?? "[]") as unknown;
    if (!Array.isArray(raw)) return [];
    return raw
      .filter((item): item is RailSample => Boolean(item)
        && typeof item === "object"
        && typeof (item as RailSample).widthPx === "number"
        && Number.isFinite((item as RailSample).widthPx)
        && (item as RailSample).widthPx > 0
        && typeof (item as RailSample).at === "number"
        && Number.isFinite((item as RailSample).at))
      .slice(-RAIL_SNAP_DEFAULTS.keep);
  } catch {
    return [];
  }
}

function saveToolsSamples(samples: readonly RailSample[]): void {
  try {
    window.localStorage.setItem(TOOLS_SAMPLES_KEY, JSON.stringify(samples.slice(-RAIL_SNAP_DEFAULTS.keep)));
  } catch {
    /* 忽略受限存储 */
  }
}



/**
 * 右侧工作台人体工学分隔条（与左侧栏共享 RAIL_ERGO 磁吸势阱、Apple 橡皮筋阻尼、甩手收起与临界阻尼弹簧）。
 * 同时共享 akashic.conversation.tools.width / samples 偏好，保证主聊天与 Herdr 右栏手感与宽度完全一致。
 */
export function useWorkbenchSplitter({
  workspaceRef,
  panelRef,
  splitterRef,
  cssVarName = "--conversation-tools-width",
  minPanelPx = 360,
  minChatPx = 420,
  defaultRatio = 0.42,
  disabled = false,
  onCollapse,
}: WorkbenchSplitterOptions) {
  const dragCleanupRef = useRef<(() => void) | null>(null);
  const springRafRef = useRef(0);
  const onCollapseRef = useRef(onCollapse);
  useEffect(() => {
    onCollapseRef.current = onCollapse;
  }, [onCollapse]);

  const cancelSpring = useCallback(() => {
    if (springRafRef.current) {
      window.cancelAnimationFrame(springRafRef.current);
      springRafRef.current = 0;
    }
  }, []);

  useEffect(() => () => {
    dragCleanupRef.current?.();
    dragCleanupRef.current = null;
    cancelSpring();
  }, [cancelSpring]);

  const applyInitialWidth = useCallback(
    (host: HTMLElement) => {
      const hostW = host.getBoundingClientRect().width;
      if (!Number.isFinite(hostW) || hostW <= 0) return;
      const maxWidth = Math.max(minPanelPx, Math.floor(hostW - minChatPx - 1));
      const saved = readToolsWidth();
      const target = saved ?? Math.round(hostW * defaultRatio);
      const clamped = Math.max(minPanelPx, Math.min(maxWidth, target));
      host.style.setProperty(cssVarName, `${clamped}px`);
    },
    [cssVarName, defaultRatio, minChatPx, minPanelPx],
  );

  const springToPx = useCallback(
    (host: HTMLElement, panel: HTMLElement, fromPx: number, targetPx: number, initVelPxS: number, onDone: () => void) => {
      cancelSpring();
      const clearInline = () => {
        host.style.removeProperty("grid-template-columns");
        panel.style.opacity = "";
      };
      if (prefersReducedMotion() || Math.abs(fromPx - targetPx) < 1) {
        clearInline();
        onDone();
        return;
      }
      let pos = fromPx;
      let vel = initVelPxS;
      let lastT = performance.now();
      const step = (now: number) => {
        const dt = Math.min(0.032, Math.max(0.004, (now - lastT) / 1000));
        lastT = now;
        const force = -RAIL_ERGO.springStiffness * (pos - targetPx) - RAIL_ERGO.springDamping * vel;
        vel += force * dt;
        pos += vel * dt;
        if (Math.abs(pos - targetPx) < 0.8 && Math.abs(vel) < 12) {
          springRafRef.current = 0;
          clearInline();
          onDone();
          return;
        }
        const clamped = Math.max(0, pos);
        const opacity = targetPx === 0 ? Math.min(1, clamped / Math.max(24, fromPx)) : 1;
        host.style.gridTemplateColumns = `minmax(26rem, 1fr) 1px ${clamped.toFixed(1)}px`;
        panel.style.opacity = opacity >= 0.999 ? "" : opacity.toFixed(3);
        springRafRef.current = window.requestAnimationFrame(step);
      };
      springRafRef.current = window.requestAnimationFrame(step);
    },
    [cancelSpring],
  );

  const onPointerDown = useCallback(
    (event: ReactPointerEvent<HTMLDivElement>) => {
      if (!event.isPrimary || event.button !== 0 || disabled) return;
      const host = workspaceRef.current;
      const panel = panelRef.current;
      const splitter = splitterRef.current;
      if (!host || !panel || !splitter) return;
      event.preventDefault();
      dragCleanupRef.current?.();
      cancelSpring();
      try { splitter.setPointerCapture(event.pointerId); } catch { /* 合成事件兜底 */ }

      const pointerId = event.pointerId;
      const hostW = host.getBoundingClientRect().width;
      const maxWidth = Math.max(minPanelPx, hostW - minChatPx - 1);
      const defaultPx = Math.max(minPanelPx, Math.min(maxWidth, Math.round(hostW * defaultRatio)));
      const startX = event.clientX;
      const startWidth = panel.getBoundingClientRect().width;
      const storedSamples = readToolsSamples();
      const fav = favouriteRailWidth(storedSamples);
      const snapTarget = fav?.widthPx ?? defaultPx;

      let moved = false;
      let edgePx = startWidth;
      let lastUnclampedPx = startWidth;
      let lastZone: "normal" | "magnetic" | "rubber" | "collapse" = "normal";
      let holding = false;
      let freeFromPx: number | null = null;
      let stillPx = startWidth;
      let dwellTimer = 0;
      const moveSamples: { x: number; t: number }[] = [{ x: startX, t: performance.now() }];

      const applyInline = (w: number, opacity = 1) => {
        edgePx = Math.max(0, w);
        host.style.gridTemplateColumns = `minmax(26rem, 1fr) 1px ${edgePx.toFixed(1)}px`;
        panel.style.opacity = opacity >= 0.999 ? "" : opacity.toFixed(3);
      };

      const onMove = (mEv: PointerEvent) => {
        if (mEv.pointerId !== pointerId) return;
        const dx = startX - mEv.clientX;
        // 3px 防误触死区：误点 8px 拖拽热区不闪烁光标与磁吸提示。
        if (!moved && Math.abs(dx) < 3) return;
        if (!moved) {
          moved = true;
          host.classList.add("is-resizing");
        }
        const unclampedPx = startWidth + dx;
        lastUnclampedPx = unclampedPx;
        const now = performance.now();
        moveSamples.push({ x: mEv.clientX, t: now });
        while (moveSamples.length > 2 && now - moveSamples[0].t > 80) moveSamples.shift();

        if (freeFromPx !== null && unclampedPx >= minPanelPx) {
          const finePx = Math.min(maxWidth, Math.max(minPanelPx, snapTarget + (unclampedPx - freeFromPx)));
          lastZone = "normal";
          splitter.removeAttribute("data-collapsing");
          applyInline(finePx, 1);
          return;
        }

        const mapped = mapErgonomicRailPx(unclampedPx, minPanelPx, maxWidth, snapTarget);
        const wasHolding = holding;
        const inLock = mapped.zone === "magnetic" && Math.abs(unclampedPx - snapTarget) <= RAIL_ERGO.detentLockPx;
        holding = inLock;
        lastZone = mapped.zone;
        if (mapped.zone === "magnetic") splitter.setAttribute("data-snapped", "");
        else splitter.removeAttribute("data-snapped");
        if (mapped.zone === "collapse" && onCollapseRef.current) splitter.setAttribute("data-collapsing", "");
        else splitter.removeAttribute("data-collapsing");
        applyInline(mapped.widthPx, onCollapseRef.current ? mapped.opacity : 1);

        if (!inLock) {
          window.clearTimeout(dwellTimer);
          dwellTimer = 0;
          return;
        }
        if (!wasHolding || Math.abs(unclampedPx - stillPx) > 2) {
          stillPx = unclampedPx;
          window.clearTimeout(dwellTimer);
          dwellTimer = window.setTimeout(() => {
            if (!holding) return;
            freeFromPx = unclampedPx;
            holding = false;
            dwellTimer = 0;
            splitter.removeAttribute("data-snapped");
          }, RAIL_SNAP_DEFAULTS.dwellMs);
        }
      };

      let finished = false;
      const finish = (commit: boolean) => {
        if (finished) return;
        finished = true;
        window.clearTimeout(dwellTimer);
        splitter.removeAttribute("data-snapped");
        splitter.removeAttribute("data-collapsing");
        host.classList.remove("is-resizing");
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onCancel);
        splitter.removeEventListener("lostpointercapture", onCancel);
        if (splitter.hasPointerCapture(pointerId)) splitter.releasePointerCapture(pointerId);
        dragCleanupRef.current = null;

        if (!commit || !moved) {
          host.style.removeProperty("grid-template-columns");
          panel.style.opacity = "";
          return;
        }

        const now = performance.now();
        const first = moveSamples[0];
        const last = moveSamples[moveSamples.length - 1];
        // 向右甩手（vx > 0）表示缩小/收起右栏。
        const vx = now - last.t > 80 ? 0 : (last.x - first.x) / Math.max(12, last.t - first.t);
        const flickCollapse = vx > RAIL_ERGO.flickVelocityPxMs && lastUnclampedPx < minPanelPx + 24;

        if (onCollapseRef.current && (lastZone === "collapse" || flickCollapse)) {
          springToPx(host, panel, edgePx, 0, Math.min(-180, -vx * 550), () => {
            onCollapseRef.current?.();
          });
          return;
        }

        if (lastZone === "rubber") {
          springToPx(host, panel, edgePx, minPanelPx, 120, () => {
            host.style.setProperty(cssVarName, `${minPanelPx}px`);
            saveToolsWidth(minPanelPx);
            saveToolsSamples(recordRailSample(storedSamples, minPanelPx, Date.now()));
          });
          return;
        }

        host.style.removeProperty("grid-template-columns");
        panel.style.opacity = "";
        const committed = Math.max(minPanelPx, Math.min(maxWidth, Math.round(edgePx)));
        if (Math.abs(committed - startWidth) >= 2) {
          const hitDefault = !fav && Math.abs(committed - defaultPx) <= RAIL_ERGO.detentLockPx;
          if (hitDefault) {
            host.style.setProperty(cssVarName, `${defaultPx}px`);
            saveToolsWidth(null);
          } else {
            host.style.setProperty(cssVarName, `${committed}px`);
            saveToolsWidth(committed);
          }
          saveToolsSamples(recordRailSample(storedSamples, committed, Date.now()));
        }
      };
      const onUp = (ev: PointerEvent) => { if (ev.pointerId === pointerId) finish(true); };
      const onCancel = (ev?: Event) => {
        if (ev instanceof PointerEvent && ev.pointerId !== pointerId) return;
        finish(false);
      };
      dragCleanupRef.current = () => finish(false);

      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onCancel);
      splitter.addEventListener("lostpointercapture", onCancel);
    },
    [cancelSpring, cssVarName, defaultRatio, disabled, minChatPx, minPanelPx, panelRef, splitterRef, springToPx, workspaceRef],
  );

  const onDoubleClick = useCallback(() => {
    const host = workspaceRef.current;
    if (!host) return;
    cancelSpring();
    saveToolsWidth(null);
    applyInitialWidth(host);
  }, [applyInitialWidth, cancelSpring, workspaceRef]);

  const onKeyDown = useCallback(
    (event: ReactKeyboardEvent<HTMLDivElement>) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      const host = workspaceRef.current;
      const panel = panelRef.current;
      if (!host || !panel) return;
      event.preventDefault();
      const hostW = host.getBoundingClientRect().width;
      const maxWidth = Math.max(minPanelPx, hostW - minChatPx - 1);
      const cur = panel.getBoundingClientRect().width || Math.round(hostW * defaultRatio);
      const next = Math.max(minPanelPx, Math.min(maxWidth, Math.round(cur + (event.key === "ArrowLeft" ? 16 : -16))));
      host.style.setProperty(cssVarName, `${next}px`);
      saveToolsWidth(next);
    },
    [cssVarName, defaultRatio, minChatPx, minPanelPx, panelRef, workspaceRef],
  );

  return { applyInitialWidth, onPointerDown, onDoubleClick, onKeyDown };
}
