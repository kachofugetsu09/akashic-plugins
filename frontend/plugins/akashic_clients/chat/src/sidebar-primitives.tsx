import "./space-dock.css";
import type { ShellSpaceRect } from "./shell-spaces";
import type { SidebarBrandCardProps, SidebarDisclosureProps, SidebarFooterProps, SidebarScrollAreaProps, SidebarSearchBarProps, SidebarSpaceDockProps, SidebarToolbarProps } from "@akashic/space-ui-v1";
import { Search, X } from "lucide-react";
import { NewChatIcon } from "./new-chat-icon";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { followingInView, motionTiming, settle, slideClose, slideOpen } from "./motion";
import { keepAt } from "./tool-result-view";

function toSpaceRect(node: Element | null | undefined): ShellSpaceRect | undefined {
  if (!node) return undefined;
  const rect = node.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0
    ? { left: rect.left, top: rect.top, width: rect.width, height: rect.height }
    : undefined;
}

/** 侧栏顶部工具区（与 Akashic DesktopSidebar 共享 --chat-rail-inline 轴线）。 */
export function SidebarToolbar({ children }: SidebarToolbarProps) {
  return <div className="chat-sidebar__toolbar">{children}</div>;
}

/** 侧栏 54px 品牌顶卡（共享 .chat-sidebar__brand-row 与 .destination-row 几何与边框）。 */
export function SidebarBrandCard({
  heroRef,
  iconSvg,
  icon,
  title,
  subtitle,
  trailing,
}: SidebarBrandCardProps) {
  return (
    <div ref={heroRef} className="chat-sidebar__brand-row chat-sidebar__brand-row--destination" data-space-hero="">
      <div className="navigation-menu-row destination-row">
        <div className="destination-row__open destination-row__open--static">
          {iconSvg === undefined ? <span className="destination-row__avatar" aria-hidden="true">{icon}</span> : <span
            className="destination-row__avatar"
            aria-hidden="true"
            dangerouslySetInnerHTML={{ __html: iconSvg }}
          />}
          <span className="destination-row__copy">
            <span className="destination-row__name"><strong>{title}</strong></span>
            <span className="destination-row__preview" aria-hidden={!subtitle || undefined}>
              {subtitle || "\u00a0"}
            </span>
          </span>
          {trailing}
        </div>
      </div>
    </div>
  );
}

/** 侧栏空间切换格阵（复用 Akashic .chat-space-dock 样式与 3D 翻页几何测量）。 */
export function SidebarSpaceDock({
  activeId,
  items,
  heroRef,
  onActivate,
}: SidebarSpaceDockProps) {
  const dormant = items.filter((item) => item.id !== activeId);
  if (!dormant.length) return null;
  return (
    <nav className="chat-space-dock" aria-label="切换工作空间">
      {dormant.map((item) => (
        <button
          key={item.id}
          type="button"
          data-perf="chat.space.switch" className="chat-space-dock__tile"
          data-space-id={item.id}
          data-alert={item.alert || undefined}
          data-live={item.live || undefined}
          title={item.summary ? `${item.label} · ${item.summary}` : item.label}
          aria-label={item.alert ? `${item.label}，有待处理提醒` : `切换至 ${item.label}`}
          onClick={(event) => {
            onActivate(item.id, event.currentTarget.closest(".compact-navigation-dialog") ? {} : {
              heroRect: toSpaceRect(heroRef?.current),
              tileRect: toSpaceRect(event.currentTarget.querySelector(".chat-space-dock__icon")),
            });
          }}
        >
          <span
            className="chat-space-dock__icon"
            aria-hidden="true"
            dangerouslySetInnerHTML={{ __html: item.iconSvg }}
          />
          {(item.alert || item.live) && (
            <span
              className={`chat-space-dock__dot${item.alert ? " is-alert" : " is-live"}`}
              aria-hidden="true"
            />
          )}
        </button>
      ))}
    </nav>
  );
}

/** 新会话 + 原地搜索切换行（共享 .chat-sidebar__search-row / .chat-sidebar__search / superellipse 圆角与 44px 触屏热区）。 */
export function SidebarSearchBar({
  open,
  query,
  placeholder = "搜索会话",
  newLabel = "新会话",
  inputRef,
  triggerRef,
  onOpen,
  onClose,
  onChange,
  onNew,
  onSubmitFirst,
  onNavigate,
}: SidebarSearchBarProps) {
  const showSearch = open || Boolean(query.trim());
  return (
    <div className="chat-sidebar__search-row">
      {showSearch ? (
        <label
          className="chat-sidebar__search"
          onBlur={(event) => {
            if (!query && !event.currentTarget.contains(event.relatedTarget as Node | null)) onClose(false);
          }}
        >
          <Search size={14} aria-hidden="true" />
          <input
            ref={inputRef}
            type="text"
            value={query}
            placeholder={placeholder}
            aria-label={placeholder}
            autoFocus
            onChange={(event) => onChange(event.target.value)}
            onKeyDown={(event) => {
              if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
              if (event.key === "Escape") {
                event.preventDefault();
                if (query) onChange("");
                else onClose(true);
              } else if (event.key === "Enter" && onSubmitFirst) {
                event.preventDefault();
                onSubmitFirst();
              } else if (event.key === "Enter" || event.key === "ArrowDown") {
                onNavigate?.(event);
              }
            }}
          />
          <button
            type="button"
            className="chat-sidebar__search-clear"
            aria-label={query ? "清除搜索" : "收起搜索"}
            title={query ? "清除搜索" : "收起搜索"}
            onMouseDown={(event) => event.preventDefault()}
            onClick={() => {
              if (query) {
                onChange("");
                inputRef?.current?.focus();
              } else {
                onClose(true);
              }
            }}
          >
            <X size={14} aria-hidden="true" />
          </button>
        </label>
      ) : (
        <>
          <button
            type="button"
            className="chat-sidebar__new chat-sidebar__new-row"
            aria-label={newLabel}
            title={newLabel}
            onClick={onNew}
          >
            <NewChatIcon size={16} strokeWidth={1.5} />
            <span>{newLabel}</span>
          </button>
          <button
            ref={triggerRef}
            type="button"
            className="chat-sidebar__search-trigger"
            aria-label={placeholder}
            title={`${placeholder} (⌘K)`}
            onClick={onOpen}
          >
            <Search size={15} strokeWidth={1.75} aria-hidden="true" />
          </button>
        </>
      )}
    </div>
  );
}

/** 侧栏列表滚动面（共享 .chat-sidebar__navigation 与 24px 滚动驱动上下渐隐遮罩）。 */
export function SidebarScrollArea({
  onKeyDown,
  searching,
  hasStickyGroup,
  children,
}: SidebarScrollAreaProps) {
  return (
    <div
      className="chat-sidebar__navigation"
      onKeyDown={onKeyDown}
      data-searching={searching || undefined}
      data-has-sticky-group={hasStickyGroup || undefined}
    >
      {children}
    </div>
  );
}

/** 侧栏项目树 FLIP 合成线程展开/收起容器（与 Akashic GroupNavigationRow 使用完全相同的 motion.ts 动画与 .is-motion-cover 遮罩）。 */
export function SidebarDisclosure({
  open,
  instant = false,
  groupKey,
  header,
  children,
  className,
}: SidebarDisclosureProps) {
  const [wasOpen, setWasOpen] = useState(open);
  const [closing, setClosing] = useState(false);
  if (instant && closing) setClosing(false);
  if (open !== wasOpen) {
    setWasOpen(open);
    if (!instant && !open) {
      setClosing(true);
    } else if (closing) {
      setClosing(false);
    }
  }
  const hostRef = useRef<HTMLDivElement>(null);
  const disclosureRef = useRef<HTMLDivElement>(null);
  const collapseAnchorRef = useRef<number | null>(null);
  const motionRef = useRef<Animation[]>([]);
  const previousOpen = useRef(open);
  const previousInstant = useRef(instant);

  useLayoutEffect(() => {
    const before = previousOpen.current;
    previousOpen.current = open;
    // 搜索开始或结束时整批改变可见项，取消未结束的折叠动画。
    const skipMotion = instant || previousInstant.current;
    previousInstant.current = instant;
    if (skipMotion) {
      if (!open) setClosing(false);
      collapseAnchorRef.current = null;
      settle(motionRef.current);
      motionRef.current = [];
      return;
    }
    if (before === open) return;
    settle(motionRef.current);
    motionRef.current = [];
    const host = hostRef.current;
    const disclosure = disclosureRef.current;
    const content = disclosure?.firstElementChild;
    if (!host || !disclosure || !(content instanceof HTMLElement)) {
      if (!open) setClosing(false);
      return;
    }
    const height = disclosure.getBoundingClientRect().height;
    const boundary = host.closest(".chat-sidebar__navigation") ?? document.body;
    const followers = followingInView(host, boundary, height);
    if (open) {
      collapseAnchorRef.current = null;
      motionRef.current = slideOpen(host, followers, content, height, motionTiming(host, "open"));
      return;
    }
    // 吸顶或已滚过项目头部时记录当前屏幕位置，收起后由 keepAt 保位防跳屏（对齐 GroupNavigationRow）。
    const headerRow = host.firstElementChild instanceof HTMLElement ? host.firstElementChild : null;
    if (headerRow) {
      const top = headerRow.getBoundingClientRect().top;
      const boundaryTop = boundary.getBoundingClientRect().top;
      if (top - host.getBoundingClientRect().top > 1 || (top <= boundaryTop + 4 && boundary.scrollTop > 2)) {
        collapseAnchorRef.current = top;
      } else {
        collapseAnchorRef.current = null;
      }
    }
    const clamped = collapseAnchorRef.current !== null
      || boundary.scrollTop > Math.max(0, boundary.scrollHeight - height - boundary.clientHeight) + 1;
    const animations = clamped ? [] : slideClose(host, followers, content, height, motionTiming(host, "close"));
    motionRef.current = animations;
    if (!animations.length) setClosing(false);
    else void animations[0].finished.then(() => { if (motionRef.current === animations) setClosing(false); }, () => undefined);
  }, [open, instant]);

  useLayoutEffect(() => {
    if (open || closing) return;
    settle(motionRef.current);
    motionRef.current = [];
    const anchor = collapseAnchorRef.current;
    collapseAnchorRef.current = null;
    if (anchor !== null) {
      const headerRow = hostRef.current?.firstElementChild instanceof HTMLElement ? hostRef.current.firstElementChild : null;
      keepAt(headerRow, anchor);
    }
  }, [open, closing]);

  useEffect(() => () => settle(motionRef.current), []);

  const showChildren = open || closing;
  return (
    <div
      ref={hostRef}
      data-group-key={groupKey}
      className={`navigation-group${open || closing ? " is-open" : ""}${className ? ` ${className}` : ""}`}
    >
      {header}
      {showChildren ? (
        <div
          ref={disclosureRef}
          className={`navigation-group__disclosure${open ? " open" : ""}`}
          inert={closing ? true : undefined}
          aria-hidden={closing || undefined}
        >
          <div className="navigation-group__disclosure-inner">{children}</div>
        </div>
      ) : null}
    </div>
  );
}

/** 侧栏底部操作栏（共享 .chat-sidebar__footer 与 safe-area-inset-bottom）。 */
export function SidebarFooter({ children }: SidebarFooterProps) {
  return <footer className="chat-sidebar__footer">{children}</footer>;
}
