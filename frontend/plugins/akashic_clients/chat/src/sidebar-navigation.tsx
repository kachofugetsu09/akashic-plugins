import { type RefObject, useCallback, useEffect, useRef, useState } from "react";
import { groupKey, type GroupFormRequest } from "./navigation-groups";

const SEARCH_HIGHLIGHT = "sidebar-search";

const NAVIGATION_ROW = "button.conversation-session, button.group-session, button.navigation-group__open";

function isUsableNavigationRow(row: HTMLButtonElement): boolean {
  // 用纯 DOM 属性判定可见/可用，避免 offsetParent 在挂载和 MutationObserver 回调里触发强制同步布局（#2239）。
  return !row.disabled && !row.closest("[hidden], [inert], [aria-hidden='true']");
}

// 侧栏里可见、可用的导航行主按钮，按文档顺序：置顶、插件分组（含组内会话）、最近会话。
export function sessionRows(root: HTMLElement | null): HTMLButtonElement[] {
  return Array.from(root?.querySelector(".chat-sidebar__navigation")?.querySelectorAll<HTMLButtonElement>(NAVIGATION_ROW) ?? [])
    .filter(isUsableNavigationRow);
}

// 会话列表只占一个 Tab 停靠点：键盘上次停过的行；它被搜索过滤或项目折叠卸掉后回退到当前会话，再回退到首个可用行。
// 停靠点按 DOM 统一维护（行组件不写 tabIndex，免得和重渲染互相覆盖）；切换当前会话后停靠点跟到新会话。
export function useRovingTabStop(sidebarRef: RefObject<HTMLElement | null>) {
  // 必要 effect：列表增删、当前会话变化与焦点移动都在 DOM 上发生，只能在这里观测。
  useEffect(() => {
    const navigation = sidebarRef.current?.querySelector<HTMLElement>(".chat-sidebar__navigation");
    if (!navigation) return;
    let last: HTMLButtonElement | null = null;
    const sync = () => {
      const rows = [...navigation.querySelectorAll<HTMLButtonElement>(NAVIGATION_ROW)];
      // 搜索隐藏（hidden 属性）或正在收起（inert/aria-hidden）的行不可聚焦，不能继续持 tabindex="0"，否则列表掉出 Tab 序列。
      const usable = rows.filter(isUsableNavigationRow);
      const stop = (last && usable.includes(last) ? last : null)
        ?? usable.find((row) => row.getAttribute("aria-current") === "true") ?? usable[0];
      // 显式写属性：没写 tabindex 的按钮本身就是 0，按属性比较才不会漏掉。
      for (const row of rows) {
        const value = row === stop ? "0" : "-1";
        if (row.getAttribute("tabindex") !== value) row.setAttribute("tabindex", value);
      }
    };
    const observer = new MutationObserver((records) => {
      if (records.some((record) => record.attributeName === "aria-current")) last = null;
      sync();
    });
    const onFocus = (event: FocusEvent) => {
      if (!(event.target instanceof HTMLButtonElement) || !event.target.matches(NAVIGATION_ROW)) return;
      last = event.target;
      sync();
    };
    observer.observe(navigation, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["aria-current", "disabled", "hidden", "inert", "aria-hidden"],
    });
    navigation.addEventListener("focusin", onFocus);
    sync();
    return () => {
      observer.disconnect();
      navigation.removeEventListener("focusin", onFocus);
    };
  }, [sidebarRef]);
}

// 大目录分批挂载最近会话：首批立即渲染，其余逐个宏任务补齐，启动不再一次同步挂载上千行（#1563）。
// 补齐一次就不再回退：搜索（靠 hidden 收窄，要求全部行已挂载）与 End 键都会立即补齐。
const FIRST_SESSION_ROWS = 120;
const SESSION_ROW_BATCH = 200;
export function useProgressiveRows(total: number, searching: boolean, initialRows?: number) {
  const tail = useRef<HTMLDivElement>(null);
  const [mounted, setMounted] = useState(initialRows ?? FIRST_SESSION_ROWS);
  if (searching && Number.isFinite(mounted)) setMounted(Number.POSITIVE_INFINITY);
  useEffect(() => {
    if (mounted >= total) return;
    // 靠近尾部才追加，避免打开导航或切换分屏时对整个目录重新布局。
    const marker = tail.current;
    if (initialRows && marker && typeof IntersectionObserver !== "undefined") {
      const observer = new IntersectionObserver(([entry]) => {
        if (entry?.isIntersecting) setMounted((count) => count === mounted ? count + initialRows : count);
      }, { root: marker.parentElement, rootMargin: "0px 0px 240px" });
      observer.observe(marker);
      return () => observer.disconnect();
    }
    const timer = window.setTimeout(() => setMounted((count) => count + SESSION_ROW_BATCH), 30);
    return () => window.clearTimeout(timer);
  }, [mounted, total, initialRows]);
  const completeNow = useCallback(() => setMounted(Number.POSITIVE_INFINITY), []);
  return { tail, count: searching ? total : Math.min(mounted, total), completeNow };
}

// 焦点在行上时 ↑↓ 逐行、Home/End 到首末行，从第一行再按 ↑ 回到搜索框。
// End 要到真正的末行：分批挂载未完成时交给 completeRows 补齐并在提交后聚焦（返回 true）。
export function moveSessionFocus(event: React.KeyboardEvent<HTMLElement>, completeRows: () => boolean) {
  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
  const target = event.target;
  if (!(target instanceof HTMLButtonElement) || !target.matches(NAVIGATION_ROW)) return;
  const sidebar = target.closest<HTMLElement>(".chat-sidebar");
  const rows = sessionRows(sidebar);
  const index = rows.indexOf(target);
  event.preventDefault();
  if (event.key === "Home") rows[0]?.focus();
  else if (event.key === "End") {
    if (!completeRows()) rows.at(-1)?.focus();
  }
  else if (event.key === "ArrowDown") rows[Math.min(index + 1, rows.length - 1)]?.focus();
  else if (index > 0) rows[index - 1].focus();
  else {
    const focusTarget = sidebar?.querySelector<HTMLElement>(".chat-sidebar__search input")
      ?? sidebar?.querySelector<HTMLElement>(".chat-sidebar__search-trigger")
      ?? sidebar?.querySelector<HTMLElement>(".chat-sidebar__new");
    focusTarget?.focus();
  }
}

// 搜索时用 CSS Custom Highlight 标出标题里的命中片段：不改行组件的 DOM，不支持的浏览器只是不标。
// 抽屉与常驻侧栏各有一份实例，只清理自己登记的那一份。
export function useSearchHighlight(rootRef: RefObject<HTMLElement | null>, needle: string) {
  useEffect(() => {
    const root = rootRef.current;
    if (!needle || !root || typeof CSS === "undefined" || !("highlights" in CSS)) return;
    const registry = CSS.highlights;
    const mine = new Highlight();
    // 1. 列表随会话推送重渲染，标题文本节点会被替换；观察子树变化后重新取范围。
    const collect = () => {
      mine.clear();
      for (const title of root.querySelectorAll(".conversation-session__title, .group-session__title, .navigation-group__name")) {
        const walker = document.createTreeWalker(title, NodeFilter.SHOW_TEXT);
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
          const text = (node.textContent ?? "").toLowerCase();
          for (let at = text.indexOf(needle); at >= 0; at = text.indexOf(needle, at + needle.length)) {
            const range = new Range();
            range.setStart(node, at);
            range.setEnd(node, at + needle.length);
            mine.add(range);
          }
        }
      }
    };
    collect();
    registry.set(SEARCH_HIGHLIGHT, mine);
    const observer = new MutationObserver(collect);
    observer.observe(root, { subtree: true, childList: true, characterData: true });
    return () => {
      observer.disconnect();
      if (registry.get(SEARCH_HIGHLIGHT) === mine) registry.delete(SEARCH_HIGHLIGHT);
    };
  }, [needle, rootRef]);
}

// 对话框关闭后回到打开它的地方：分组动作回到该行的菜单按钮，新建回到分区的新建按钮。
export function groupFormFocus(root: HTMLElement | null, request: GroupFormRequest) {
  const { dimension, label } = request.source.provider;
  const target = request.group
    ? Array.from(root?.querySelectorAll<HTMLElement>("[data-group-key]") ?? [])
      .find((row) => row.dataset.groupKey === groupKey({ dimension, id: request.group!.id }))?.querySelector<HTMLElement>(".navigation-menu-trigger")
    : root?.querySelector<HTMLElement>(`.navigation-section[aria-label="${CSS.escape(label)}"] .navigation-section__header button`);
  target?.focus();
}
