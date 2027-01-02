import type { ChatSpaceShellProps } from "@akashic/space-ui-v1";
import {
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  startTransition,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useSidebarRail } from "./use-sidebar-rail";
import { useExitPresence } from "./presence";
import { ChatPortalContext, observeChatLayout } from "./chat-layout";
import { afterLayout } from "./after-layout";
import { Menu } from "lucide-react";
import { SidebarEdgePull, SidebarExpandButton, SidebarRailResizer } from "./sidebar-rail-controls";

const SHORT_COARSE_QUERY = "(max-height: 30rem) and (pointer: coarse)";

/** 空间外壳：与 Akashic 主聊天共享同一套 .akashic-chat 样式根、磁吸弹簧侧栏轨道与 820px/横屏矮屏移动抽屉。 */
export function ChatSpaceShell({
  className,
  sidebarLabel = "导航",
  renderSidebar,
  children,
}: ChatSpaceShellProps) {
  const [portalEl, setPortalEl] = useState<HTMLDivElement | null>(null);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const setRootNode = useCallback((node: HTMLDivElement | null) => {
    rootRef.current = node;
    setPortalEl(node);
  }, []);
  const bodyRef = useRef<HTMLDivElement>(null);
  const asideRef = useRef<HTMLElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const rail = useSidebarRail(bodyRef);
  const [compact, setCompact] = useState(() => (
    typeof window !== "undefined"
    && (window.innerWidth <= 820 || window.matchMedia(SHORT_COARSE_QUERY).matches)
  ));
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [pendingAfterClose, setPendingAfterClose] = useState<(() => void) | null>(null);
  const drawer = useExitPresence(drawerOpen, 260);
  const swipeRef = useRef<{ id: number; x0: number; y0: number; locked: boolean } | null>(null);
  const swipedCloseRef = useRef(false);
  const scrimDownRef = useRef(false);
  const wasDrawerPresentRef = useRef(false);

  const closeDrawer = useCallback(() => {
    const active = document.activeElement;
    if (active instanceof HTMLElement && dialogRef.current?.contains(active)) active.blur();
    startTransition(() => setDrawerOpen(false));
  }, []);

  // 同步宿主断点属性到空间根，并在离开紧凑断点时自动收起抽屉（对齐 CompactNavigation）。
  useEffect(() => {
    const root = rootRef.current;
    if (!root) return;
    return observeChatLayout(root, false, next => {
      setCompact(next);
      if (!next) closeDrawer();
    });
  }, [closeDrawer]);

  // 抽屉布局完成后聚焦（不阻塞点击当帧）；退场卸载后执行排队弹窗或归还焦点（对齐 CompactNavigation）。
  useEffect(() => {
    if (drawerOpen) {
      swipedCloseRef.current = false;
      scrimDownRef.current = false;
      const dlg = dialogRef.current;
      if (!dlg) return;
      return afterLayout(dlg, () => {
        (dlg.querySelector<HTMLElement>(".chat-sidebar__new") ?? dlg).focus({ preventScroll: true });
      });
    }
    return undefined;
  }, [drawerOpen]);

  useEffect(() => {
    const wasPresent = wasDrawerPresentRef.current;
    wasDrawerPresentRef.current = drawer.present;
    if (wasPresent && !drawer.present) {
      swipedCloseRef.current = false;
      if (pendingAfterClose) {
        const run = pendingAfterClose;
        setPendingAfterClose(null);
        run();
      } else {
        const trigger = rootRef.current?.querySelector<HTMLElement>(".compact-navigation-trigger");
        trigger?.focus({ preventScroll: true });
      }
    }
  }, [drawer.present, pendingAfterClose]);

  // Esc 关闭移动端抽屉。
  useEffect(() => {
    if (!drawerOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) {
        event.preventDefault();
        closeDrawer();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [closeDrawer, drawerOpen]);

  const openDrawer = useCallback(() => startTransition(() => setDrawerOpen(true)), []);
  const afterCloseDesktop = useCallback((action: () => void) => {
    action();
  }, []);
  const afterCloseDrawer = useCallback((action: () => void) => {
    setPendingAfterClose(() => action);
    closeDrawer();
  }, [closeDrawer]);

  const drawerTrigger = useMemo(() => (
    <button
      type="button"
      data-perf="chat.nav.toggle" className="compact-navigation-trigger"
      aria-label="打开导航"
      onClick={openDrawer}
    >
      <Menu size={20} aria-hidden="true" />
    </button>
  ), [openDrawer]);
  const navigationTrigger = compact ? drawerTrigger : <SidebarExpandButton rail={rail} />;

  const onDrawerPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!event.isPrimary || event.pointerType === "mouse") return;
    const target = event.target instanceof Element ? event.target : null;
    if (target?.closest("input, textarea, [contenteditable='true']")) return;
    swipeRef.current = { id: event.pointerId, x0: event.clientX, y0: event.clientY, locked: false };
  };
  const onDrawerPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const swipe = swipeRef.current;
    if (!swipe || swipe.id !== event.pointerId) return;
    const dx = event.clientX - swipe.x0;
    const dy = event.clientY - swipe.y0;
    if (!swipe.locked) {
      if (Math.abs(dy) > Math.abs(dx) && Math.abs(dy) > 12) {
        swipeRef.current = null;
        return;
      }
      if (dx < -16) swipe.locked = true;
    }
    if (swipe.locked && dx <= -56) {
      swipeRef.current = null;
      swipedCloseRef.current = true;
      closeDrawer();
    }
  };
  const onDrawerPointerEnd = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (swipeRef.current?.id === event.pointerId) swipeRef.current = null;
  };
  const onDrawerClickCapture = (event: ReactMouseEvent<HTMLDivElement>) => {
    // 左滑关闭后吞掉残余 click，防止误点抽屉内的会话行。
    if (!swipedCloseRef.current) return;
    event.preventDefault();
    event.stopPropagation();
    swipedCloseRef.current = false;
  };

  return (
    <ChatPortalContext.Provider value={portalEl}>
      <div
        ref={setRootNode}
        className="akashic-chat"
        data-akashic-own-selection=""
      >
        <div className={className ? `chat-shell ${className}` : "chat-shell"}>
          {!compact && <SidebarEdgePull rail={rail} />}
          {/* 遮罩拦截指针，aria-modal 限定读屏范围，键盘焦点不能进入背景。 */}
          <div
            ref={bodyRef}
            className="chat-shell-body"
            style={rail.style}
            data-rail-collapsed={rail.collapsed || undefined}
            onFocusCapture={drawerOpen ? () => dialogRef.current?.focus({ preventScroll: true }) : undefined}
          >
            {!compact && (
              <aside
                ref={asideRef}
                className="chat-sidebar chat-sidebar--entry"
                data-space-region="sidebar"
                aria-label={sidebarLabel}
              >
                {renderSidebar({ inDrawer: false, closeDrawer, afterClose: afterCloseDesktop })}
                <SidebarRailResizer rail={rail} sidebarRef={asideRef} />
              </aside>
            )}
            {children({ rail, compact, drawerOpen, openDrawer, closeDrawer, navigationTrigger })}
          </div>

          {compact && drawer.present ? (
            <>
              <div
                data-perf="chat.nav.toggle" className="compact-navigation-overlay"
                data-chat-modal=""
                data-state={drawerOpen ? "open" : "closed"}
                aria-hidden="true"
                onPointerDown={(event) => {
                  if (event.target === event.currentTarget) scrimDownRef.current = true;
                }}
                onPointerUp={(event) => {
                  if (scrimDownRef.current && event.target === event.currentTarget) {
                    scrimDownRef.current = false;
                    closeDrawer();
                  } else {
                    scrimDownRef.current = false;
                  }
                }}
                onPointerCancel={() => { scrimDownRef.current = false; }}
              />
              <div
                ref={dialogRef}
                className="compact-navigation-dialog"
                role="dialog"
                aria-modal="true"
                aria-label={sidebarLabel}
                tabIndex={-1}
                data-state={drawerOpen ? "open" : "closed"}
                aria-hidden={!drawerOpen || undefined}
                onFocusCapture={!drawerOpen ? event => event.target.blur() : undefined}
                onTransitionEnd={drawer.onTransitionEnd}
                onPointerDown={onDrawerPointerDown}
                onPointerMove={onDrawerPointerMove}
                onPointerUp={onDrawerPointerEnd}
                onPointerCancel={onDrawerPointerEnd}
                onClickCapture={onDrawerClickCapture}
              >
                <aside
                  className="chat-sidebar chat-sidebar--entry"
                  data-space-region="sidebar"
                  aria-label={sidebarLabel}
                >
                  {renderSidebar({ inDrawer: true, closeDrawer, afterClose: afterCloseDrawer })}
                </aside>
              </div>
            </>
          ) : null}
        </div>
      </div>
    </ChatPortalContext.Provider>
  );
}
