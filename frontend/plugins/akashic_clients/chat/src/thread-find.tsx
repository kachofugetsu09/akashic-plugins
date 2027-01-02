import React, { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore, type RefObject } from "react";
import { ChevronDown, ChevronUp, Search, X } from "lucide-react";
import { useConversationScroll } from "./components/ai-elements/conversation";
import { keyForChat } from "./chat-host";
import { chatSearchResult, fetchChatJson, type ChatSearchHit } from "./web-chat-data";

// 会话内查找（Ctrl/⌘F）：窗口右上角一张卡片。服务端按完整历史匹配正文，卡片列出命中消息的预览，
// 选中一条就把它读进来（近处连续补齐，远处只读前后一段）并跳过去；这条消息里的每一处用 CSS Highlight 标出，不改 DOM。
// 收起时内容不在 DOM 里的折叠（过程摘要、更早步骤、工具详情、思考）登记成区域，
// 区域用数据文本计数并排在原位；跳到区域里的命中时先展开它，离开后再收回。

const MATCH_LIMIT = 1000;
const QUERY_DELAY_MS = 120;
const RESULT_LIMIT = 200;
const HIT_HIGHLIGHT = "thread-find";
const ACTIVE_HIGHLIGHT = "thread-find-active";

interface FindRegion {
  container: HTMLElement;
  conceal: () => void;
}

export interface FindSnapshot {
  open: boolean;
  draft: string;
  tools: boolean;
  expanded: boolean;
  loading: boolean;
  query: string;
  hits: ChatSearchHit[];
  total: number;
  capped: boolean;
  /** 当前消息在 hits 里的位置；-1 表示还没选。 */
  active: number;
  /** 当前消息里第几处、共几处（按页面上实际渲染的文字计）。 */
  local: number;
  localCount: number;
  error: string;
}

// 查找跳转需要的宿主能力：确保某条消息已渲染，以及把并进别的轮次的消息展开定位。
export interface FindHost {
  sessionId: string;
  reveal: (seq: number) => Promise<void>;
}

// 同一文档只有一个聊天：区域、查询与时间线定位放在模块里，折叠组件不必穿过整棵消息树拿上下文。
const regions = new Map<HTMLElement, FindRegion>();
let navigateTimeline: ((messageId: string, partIndex?: number) => void) | null = null;

// 时间线登记自己的定位：并进别的轮次、收在过程里的消息由持有它的那一轮展开定位。
export function registerFindNavigation(navigate: ((messageId: string, partIndex?: number) => void) | null): void {
  navigateTimeline = navigate;
}
let appliedQuery = "";
const queryListeners = new Set<() => void>();

function publishQuery(query: string): void {
  if (query === appliedQuery) return;
  appliedQuery = query;
  for (const listener of queryListeners) listener();
}

function subscribeQuery(listener: () => void): () => void {
  queryListeners.add(listener);
  return () => queryListeners.delete(listener);
}

function countIn(text: string, needle: string, limit = MATCH_LIMIT): number {
  if (!needle) return 0;
  const haystack = text.toLowerCase();
  let count = 0;
  for (let at = haystack.indexOf(needle); at >= 0 && count < limit; at = haystack.indexOf(needle, at + needle.length)) count += 1;
  return count;
}

// 折叠组件登记自己：收起期间用数据文本计数，返回的命中数显示在摘要行上。
export function useFindRegion(rowRef: RefObject<HTMLElement | null>, open: boolean, text: () => string,
  setOpen: (open: boolean) => void): number {
  const query = useSyncExternalStore(subscribeQuery, () => appliedQuery, () => "");
  const latest = useRef(setOpen);
  latest.current = setOpen;
  useEffect(() => {
    const container = rowRef.current?.parentElement;
    if (open || !container) return;
    regions.set(container, {
      container,
      conceal: () => latest.current(false),
    });
    return () => { regions.delete(container); };
  }, [open, rowRef]);
  return useMemo(() => open || !query ? 0 : countIn(text(), query), [open, query, text]);
}

export function FindRegionCount({ count }: { count: number }) {
  return count ? <span className="find-region-count" data-find-skip="">· {count} 处匹配</span> : null;
}

// 不属于消息正文的节点：界面装饰、收起的详情、输入控件。
function skipped(element: Element): boolean {
  return element.hasAttribute("data-find-skip") || element.hasAttribute("inert")
    || element.getAttribute("aria-hidden") === "true"
    || element.matches("svg, style, script, textarea, input, .shared-message-meta");
}

// 同一段里的行内样式只分割 DOM，不分割一句话。保留两端真实节点供 Highlight 使用。
function collectHits(root: HTMLElement, needle: string, hits: Range[]): void {
  const nodes: { node: Text; start: number }[] = [];
  let text = "";
  const walk = (scope: HTMLElement | ShadowRoot) => {
    const walker = document.createTreeWalker(scope, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
      acceptNode: (node) => node instanceof Element && skipped(node) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT,
    });
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (node instanceof Text) {
        nodes.push({ node, start: text.length });
        text += node.data;
      } else if (node instanceof HTMLElement) {
        // 在宿主原位置进入代码树，保留 token 间的连续匹配，行与树之间分隔。
        if (node.localName === "diffs-container" && node.shadowRoot) {
          text += "\n";
          walk(node.shadowRoot);
          text += "\n";
        } else if (node.matches("br,p,pre,li,tr,td,th,h1,h2,h3,h4,h5,h6")
          // boundary-ok: data-line 是本地 diffs-container 高亮器 Shadow DOM 的行标记。
          || (scope instanceof ShadowRoot && node.matches("[data-line]"))) text += "\n";
      }
    }
  };
  walk(root);
  const lower = text.toLowerCase();
  let start = 0, end = 0;
  for (let at = lower.indexOf(needle); at >= 0 && hits.length < MATCH_LIMIT; at = lower.indexOf(needle, at + needle.length)) {
    while (start + 1 < nodes.length && nodes[start + 1].start <= at) start++;
    while (end + 1 < nodes.length && nodes[end + 1].start < at + needle.length) end++;
    const first = nodes[start], last = nodes[end];
    if (!first || !last || at + needle.length > last.start + last.node.length) continue;
    if (first.node.getRootNode() !== last.node.getRootNode()) continue;
    const range = document.createRange();
    range.setStart(first.node, at - first.start);
    range.setEnd(last.node, at + needle.length - last.start);
    hits.push(range);
  }
}

function paint(hits: Range[], active: Range | undefined): void {
  if (typeof CSS === "undefined" || !("highlights" in CSS)) return;
  const ranges = hits.filter((hit) => hit !== active);
  CSS.highlights.set(HIT_HIGHLIGHT, new Highlight(...ranges));
  if (active) CSS.highlights.set(ACTIVE_HIGHLIGHT, new Highlight(active));
  else CSS.highlights.delete(ACTIVE_HIGHLIGHT);
}

function clearPaint(): void {
  if (typeof CSS === "undefined" || !("highlights" in CSS)) return;
  CSS.highlights.delete(HIT_HIGHLIGHT);
  CSS.highlights.delete(ACTIVE_HIGHLIGHT);
}

const nextFrame = () => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));

// 把命中放到「卡片以下、输入区和软键盘以上」那一段的中间。
function scrollToRange(scroller: HTMLElement, range: Range | HTMLElement, card: HTMLElement | null): void {
  const owner = range instanceof HTMLElement ? range : range.startContainer.parentElement;
  owner?.closest(".user-text-clamp[data-state=\"clamped\"]")?.querySelector<HTMLButtonElement>(".user-text-toggle")?.click();
  owner?.scrollIntoView({ block: "center", behavior: "instant" });
  const rect = range.getBoundingClientRect();
  const box = scroller.getBoundingClientRect();
  const viewport = window.visualViewport;
  const composer = document.querySelector(".composer-wrap")?.getClientRects()[0]?.top ?? box.bottom;
  const top = Math.max(box.top, (card?.getBoundingClientRect().bottom ?? box.top) + 8);
  const bottom = Math.min(box.bottom, composer, viewport ? viewport.offsetTop + viewport.height : box.bottom);
  const height = Math.min(rect.height, bottom - top);
  scroller.scrollTop += rect.top + height / 2 - (top + Math.max(bottom, top + height)) / 2;
}

// 聚合后的一个回复可能持有数十条消息。只取原消息的文字段或指定工具的说明。
function messageParts(root: HTMLElement, hit: ChatSearchHit): HTMLElement[] {
  const id = CSS.escape(hit.messageId);
  const selector = hit.partIndex === undefined ? `[data-find-body="${id}"]`
    : `[data-process-message-id="${id}"][data-part-index="${hit.partIndex}"] .tool-step-description`;
  return Array.from(root.querySelectorAll<HTMLElement>(selector));
}

class FindSession {
  snapshot: FindSnapshot = { open: false, tools: false, expanded: true, loading: false, draft: "", query: "", hits: [], total: 0, capped: false,
    active: -1, local: 0, localCount: 0, error: "" };
  private local: Range[] = [];
  private codeChanges: MutationObserver | null = null;
  private scope: HTMLElement[] = [];
  private through = -1;
  private revealed = new Set<FindRegion>();
  private listeners = new Set<() => void>();
  private request: AbortController | null = null;
  private jump = 0;
  host: FindHost | null = null;
  root: HTMLElement | null = null;
  scroller: HTMLElement | null = null;
  card: HTMLElement | null = null;
  stopScroll: () => void = () => {};

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  private emit(next: Partial<FindSnapshot>): void {
    this.snapshot = { ...this.snapshot, ...next };
    for (const listener of this.listeners) listener();
  }

  watchContent(root: HTMLElement) {
    let timer = 0;
    const schedule = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => this.repaint(), 150);
    };
    this.codeChanges = new MutationObserver(schedule);
    const observer = new MutationObserver(schedule);
    observer.observe(root, { childList: true, subtree: true, characterData: true });
    return () => {
      this.codeChanges?.disconnect();
      this.codeChanges = null;
      observer.disconnect();
      window.clearTimeout(timer);
    };
  }

  private clearLocal(): void {
    this.codeChanges?.disconnect();
    for (const region of this.revealed) region.conceal();
    this.revealed.clear();
    this.local = [];
    this.scope = [];
    clearPaint();
  }

  setOpen(open: boolean): void {
    if (open === this.snapshot.open) return;
    if (!open) {
      this.request?.abort();
      this.jump += 1;
      this.clearLocal();
      publishQuery("");
    } else void this.fetch("").catch(() => undefined);
    this.emit(open ? { open } : { open, tools: false, expanded: true, loading: false, draft: "", query: "", hits: [], total: 0, capped: false, active: -1, local: 0, localCount: 0, error: "" });
  }

  setDraft(draft: string): void {
    this.request?.abort();
    this.jump += 1;
    this.clearLocal();
    publishQuery("");
    this.emit({ draft, query: "", active: -1, hits: [], expanded: true, loading: false, error: "" });
  }

  setTools(tools: boolean): void {
    this.setDraft(this.snapshot.draft);
    this.emit({ tools });
  }

  expand(expanded: boolean): void { this.emit({ expanded }); }

  // 空查询只让服务端建好索引：长会话首建约半秒，打开查找框时发出，输入完成前就绪。
  private async fetch(query: string, offset = 0): Promise<ReturnType<typeof chatSearchResult> | null> {
    const sessionId = this.host?.sessionId;
    if (!sessionId) return null;
    this.request?.abort();
    const controller = new AbortController();
    this.request = controller;
    const endpoint = `/api/chat/sessions/${encodeURIComponent(sessionId)}/search`;
    const params = new URLSearchParams({ q: query, limit: String(RESULT_LIMIT), tools: String(this.snapshot.tools) });
    if (offset) { params.set("offset", String(offset)); params.set("through_seq", String(this.through)); }
    const result = chatSearchResult(await fetchChatJson<unknown>(
      `${endpoint}?${params}`, { signal: controller.signal }), endpoint);
    return controller.signal.aborted || this.host?.sessionId !== sessionId ? null : result;
  }

  // 1. 新查询：取结果，选中最新一条并跳过去
  // 2. 刷新（新消息到达）：保留当前选中的消息，不滚动
  async search(query: string, jump: boolean): Promise<void> {
    const needle = query.trim();
    if (!jump && (this.snapshot.loading || this.snapshot.hits.length > RESULT_LIMIT || this.snapshot.draft.trim() !== needle)) return;
    publishQuery(this.snapshot.tools ? needle.toLowerCase() : "");
    if (!needle) { this.clearLocal(); this.emit({ query, hits: [], total: 0, capped: false, active: -1, local: 0, localCount: 0, error: "" }); return; }
    let result;
    try { result = await this.fetch(needle); }
    catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      this.emit({ query, loading: false, error: error instanceof Error ? error.message : String(error) });
      return;
    }
    if (!result || this.snapshot.draft.trim() !== needle && jump) return;
    this.through = result.throughSeq;
    const previous = this.snapshot.hits[this.snapshot.active];
    const kept = jump ? -1 : result.hits.findIndex((hit) => hit.messageId === previous?.messageId && hit.partIndex === previous.partIndex);
    const active = kept >= 0 ? kept : result.hits.length - 1;
    this.emit({ query, loading: false, hits: result.hits, total: result.total, capped: result.capped, active, error: "",
      ...(kept >= 0 ? {} : { local: 0, localCount: 0 }) });
    if (jump && active >= 0) await this.select(active);
    else if (kept < 0) this.clearLocal();
  }

  /** 固定首次查找的消息上界。分页期间的新回复不挤走已选结果。 */
  async earlier(): Promise<void> {
    const { hits, total, query, loading } = this.snapshot;
    if (loading || hits.length >= total) return;
    this.emit({ loading: true, error: "" });
    try {
      const page = await this.fetch(query.trim(), hits.length);
      if (!page) return;
      if (page.total !== total || !page.hits.length) { await this.search(query, true); return; }
      this.emit({ hits: [...page.hits, ...hits], loading: false });
      await this.select(page.hits.length - 1, -1);
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      this.emit({ loading: false, error: error instanceof Error ? error.message : String(error) });
    }
  }

  // 输入还没落定就按 Enter：先按当前输入查一次。
  advance(delta: number): void {
    if (this.snapshot.draft.trim() === this.snapshot.query.trim() && this.snapshot.hits.length) this.step(delta);
    else void this.search(this.snapshot.draft, true);
  }

  // 1. 让这条消息出现在页面上（可能要读历史），等渲染后找到它的元素
  // 2. 收在别的轮次过程里时交给时间线展开，再找一次
  // 3. 在这条消息里收集命中并定位到第 at 处（-1 为最后一处）；页面文字与正文不完全一致时只把消息放到中间
  async select(index: number, at = 0): Promise<void> {
    const hit = this.snapshot.hits[index];
    if (!hit || !this.host) return;
    const ticket = ++this.jump;
    this.clearLocal();
    this.emit({ active: index, local: 0, localCount: 0, error: "" });
    try { await this.host.reveal(hit.seq); }
    catch (error) { this.emit({ error: error instanceof Error ? error.message : String(error) }); return; }
    await nextFrame();
    if (ticket !== this.jump || !this.root) return;
    let parts = messageParts(this.root, hit);
    if (!parts.length || parts[0].closest(".turn-process:not(.is-open),[inert]")) {
      const input = this.card?.querySelector("input");
      const refocus = input === document.activeElement;
      const closed = [...regions.values()];
      navigateTimeline?.(hit.messageId, hit.partIndex);
      await nextFrame();
      if (ticket !== this.jump) return;
      if (refocus) input?.focus({ preventScroll: true });
      parts = messageParts(this.root, hit);
      for (const region of closed) if (parts.some((part) => region.container.contains(part))) this.revealed.add(region);
    }
    if (!parts.length) { this.emit({ error: "这条记录在当前视图里不显示" }); return; }
    this.scope = parts;
    this.stopScroll();
    this.collect();
    if (!this.local.length) { if (this.scroller) scrollToRange(this.scroller, parts[0], this.card); return; }
    this.go(at < 0 ? this.local.length - 1 : at);
  }

  // 页面重新渲染（窗口两端补读、流式输出、展开收起）后，旧的文字区间会失效：
  // 在当前消息里重新收集并重画当前这一处，不滚动；消息元素被替换时按 ID 重新找。
  repaint(): void {
    const hit = this.snapshot.hits[this.snapshot.active];
    if (!hit || !this.root || !this.scope.length) return;
    this.scope = messageParts(this.root, hit);
    this.collect();
    const local = Math.min(this.snapshot.local, Math.max(0, this.local.length - 1));
    if (local !== this.snapshot.local) this.emit({ local });
    paint(this.local, this.local[local]);
  }

  private collect(): void {
    const hit = this.snapshot.hits[this.snapshot.active];
    const needle = this.snapshot.query.trim().toLowerCase();
    this.local = [];
    if (!hit || !needle) return;
    // 高亮器可在宿主挂载后才写入或替换 token，普通正文的观察器看不到这些变化。
    this.codeChanges?.disconnect();
    for (const part of this.scope) {
      for (const host of part.querySelectorAll("diffs-container")) {
        if (host.shadowRoot) this.codeChanges?.observe(host.shadowRoot, { childList: true, subtree: true, characterData: true });
      }
      collectHits(part, needle, this.local);
    }
    // 先按原样找，代码中的星号不受影响。只有明确的源码命中才尝试映射到显示片段。
    if (!this.local.length && hit.kind === "source") {
      const visible = needle.replace(/\*\*|__|~~|`/gu, "");
      if (visible && visible !== needle) for (const part of this.scope) collectHits(part, visible, this.local);
    }
    this.emit({ localCount: this.local.length });
  }

  private go(index: number): void {
    this.emit({ local: index });
    paint(this.local, this.local[index]);
    this.recenter();
  }

  recenter(): void {
    const range = this.local[this.snapshot.local];
    if (this.scroller && range?.startContainer.isConnected) scrollToRange(this.scroller, range, this.card);
  }

  // 先在当前消息里逐处走，走完再换到相邻的命中消息。
  step(delta: number): void {
    const { hits, active, local } = this.snapshot;
    if (!hits.length) return;
    this.expand(false);
    const next = local + delta;
    if (active >= 0 && next >= 0 && next < this.local.length) { this.go(next); return; }
    const target = active < 0 ? hits.length - 1 : active + delta;
    if (target < 0 && hits.length < this.snapshot.total) { void this.earlier(); return; }
    if (target < 0 || target >= hits.length) return;
    void this.select(target, delta < 0 ? -1 : 0);
  }
}

// 选中的一小段单行文字作为初始查询，与浏览器查找一致。
function selectedQuery(): string {
  const text = window.getSelection()?.toString().trim() ?? "";
  return text && text.length <= 120 && !text.includes("\n") ? text : "";
}

export function useThreadFind(): { session: FindSession; snapshot: FindSnapshot; openFind: (preset?: string) => void } {
  const [session] = useState(() => new FindSession());
  const snapshot = useSyncExternalStore(session.subscribe, () => session.snapshot, () => session.snapshot);
  const openFind = useCallback((preset = selectedQuery()) => {
    session.setOpen(true);
    if (preset) session.setDraft(preset);
    requestAnimationFrame(() => {
      const input = session.card?.querySelector("input");
      input?.focus();
      input?.select();
    });
  }, [session]);
  return { session, snapshot, openFind };
}

function hitTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const now = new Date();
  const time = `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
  if (date.toDateString() === now.toDateString()) return time;
  const day = `${date.getMonth() + 1}月${date.getDate()}日`;
  return date.getFullYear() === now.getFullYear() ? `${day} ${time}` : `${date.getFullYear()}年${day}`;
}

// 摘要里其余几处同样标出（不区分大小写，与服务端匹配一致）。
function marked(text: string, query: string): React.ReactNode[] {
  const needle = query.trim().toLowerCase();
  const lower = text.toLowerCase();
  const nodes: React.ReactNode[] = [];
  let from = 0;
  for (let at = needle && lower.length === text.length ? lower.indexOf(needle) : -1; at >= 0; at = lower.indexOf(needle, from)) {
    nodes.push(text.slice(from, at), <mark key={at}>{text.slice(at, at + needle.length)}</mark>);
    from = at + needle.length;
  }
  nodes.push(text.slice(from));
  return nodes;
}

type ThreadFindProps = ReturnType<typeof useThreadFind> & { host: FindHost; revision: string };

export function ThreadFind({ session, snapshot, openFind, host, revision }: ThreadFindProps) {
  const { scrollRef, contentRef, stopScroll } = useConversationScroll();
  const { draft } = snapshot;
  const pending = draft.trim() !== snapshot.query.trim();
  const listRef = useRef<HTMLOListElement>(null);
  session.root = contentRef.current;
  session.scroller = scrollRef.current;
  session.stopScroll = stopScroll;
  session.host = host;

  // 1. Ctrl/⌘F 打开（已打开时重新选中输入框），⌘G / ⇧⌘G 逐个跳
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!(event.metaKey || event.ctrlKey) || event.altKey || event.isComposing || !keyForChat(event)) return;
      const key = event.key.toLowerCase();
      if (key === "f" && !event.shiftKey) { event.preventDefault(); openFind(); }
      else if (key === "g" && session.snapshot.open) { event.preventDefault(); session.step(event.shiftKey ? -1 : 1); }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [openFind, session]);

  // 2. 输入停 120ms 再查；新查询从最新一条开始并跳过去
  useEffect(() => {
    if (!snapshot.open || !pending) return;
    const timer = window.setTimeout(() => { void session.search(draft, true); }, QUERY_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [draft, pending, session, snapshot.open, snapshot.tools]);

  // 3. 会话有新消息时按原查询重查：保留当前选中的消息，不滚动
  const query = snapshot.query;
  useEffect(() => {
    if (!snapshot.open || !query.trim()) return;
    const timer = window.setTimeout(() => { void session.search(query, false); }, 300);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只随会话内容变化重查，查询变化由第 2 步负责
  }, [revision]);

  // 4. 正文变化后重画当前消息里的高亮（区间随 DOM 失效），不移动位置
  useEffect(() => {
    const root = contentRef.current;
    if (!snapshot.open || !root) return;
    return session.watchContent(root);
  }, [contentRef, session, snapshot.open]);

  // 5. 换会话或关闭时收起
  useEffect(() => () => session.setOpen(false), [session, host.sessionId]);

  // 6. 当前项保持在列表可见范围内
  useEffect(() => {
    listRef.current?.querySelector<HTMLElement>("[aria-selected=\"true\"]")?.scrollIntoView({ block: "nearest" });
  }, [snapshot.active, snapshot.expanded]);

  // 留出首条消息也能滚到的空间。只在查找时随卡片、输入区或视口变化重定位。
  useEffect(() => {
    const card = session.card, root = contentRef.current, scroller = scrollRef.current;
    if (!snapshot.open || !card || !root || !scroller) return;
    let frame = 0;
    const resize = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const gap = card.getBoundingClientRect().bottom - scroller.getBoundingClientRect().top + 12;
        root.style.setProperty("--find-clearance", `${Math.max(0, gap)}px`);
        session.recenter();
      });
    };
    const observer = new ResizeObserver(resize);
    observer.observe(card);
    observer.observe(scroller);
    const composer = document.querySelector(".composer-wrap");
    if (composer) observer.observe(composer);
    const viewportChanged = () => {
      if ((window.visualViewport?.height ?? window.innerHeight) <= 540) session.expand(false);
      resize();
    };
    window.visualViewport?.addEventListener("resize", viewportChanged);
    return () => {
      observer.disconnect();
      window.visualViewport?.removeEventListener("resize", viewportChanged);
      cancelAnimationFrame(frame);
      root.style.removeProperty("--find-clearance");
    };
  }, [contentRef, scrollRef, session, snapshot.open]);

  if (!snapshot.open) return null;
  const hasQuery = draft.trim() !== "";
  const { hits, total, active } = snapshot;
  const position = active >= 0 ? total - hits.length + active + 1 : 0;
  const first = active === 0 && hits.length === total && snapshot.local === 0;
  const last = active === hits.length - 1 && snapshot.local + 1 >= snapshot.localCount;
  const label = snapshot.error || (!hits.length ? "未找到" : `${position}/${total}${snapshot.capped ? "+" : ""} 条`
    + (snapshot.localCount > 1 ? ` · ${snapshot.local + 1}/${snapshot.localCount} 处` : "")
    + (last && total > 1 ? " · 最末" : first && total > 1 ? " · 最早" : ""));
  const selected = hits[active];
  const close = () => session.setOpen(false);
  return (
    <div className="thread-find" role="search" data-has-query={hasQuery} ref={(element) => { session.card = element; }}>
      <div className="thread-find__row">
        {pending && hasQuery ? <span className="thread-find__spin" aria-hidden="true" />
          : <Search className="thread-find__glass" size={16} aria-hidden="true" />}
        <select aria-label="查找范围" value={snapshot.tools ? "tools" : "body"}
          onChange={(event) => session.setTools(event.target.value === "tools")}>
          <option value="body">正文</option><option value="tools">工具说明</option>
        </select>
        <input value={draft} placeholder="在对话中查找…" aria-label="在对话中查找" enterKeyHint="search"
          autoComplete="off" spellCheck={false} onChange={(event) => session.setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) { event.preventDefault(); session.advance(event.shiftKey ? -1 : 1); }
            else if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close(); }
          }} />
      </div>
      <div className="thread-find__close">
        <span className="thread-find__sep" aria-hidden="true" />
        <button type="button" aria-label="关闭查找" data-tip="关闭（Esc）" onClick={close}><X size={16} aria-hidden="true" /></button>
      </div>
      <div className="thread-find__meta-wrap" aria-hidden={!hasQuery}>
        <div className="thread-find__meta">
          <button type="button" aria-label="上一个结果" disabled={!hits.length || first || snapshot.loading} onClick={() => session.step(-1)}>
            <ChevronUp size={14} aria-hidden="true" />
          </button>
          <button type="button" aria-label="下一个结果" disabled={!hits.length || last || snapshot.loading} onClick={() => session.step(1)}>
            <ChevronDown size={14} aria-hidden="true" />
          </button>
          {hits.length ? <button type="button" className="thread-find__toggle" aria-expanded={snapshot.expanded}
            onClick={() => session.expand(!snapshot.expanded)}>{snapshot.expanded ? "收起" : "列表"}</button> : null}
          <span className="thread-find__count" aria-live="polite">{hasQuery && !pending ? label : ""}</span>
        </div>
      </div>
      {hasQuery && !hits.length && !pending && !snapshot.tools && !snapshot.error ?
        <button type="button" className="thread-find__more" onClick={() => session.setTools(true)}>在工具说明中查找</button> : null}
      {selected && !snapshot.expanded && (selected.kind === "source" || !snapshot.localCount) ?
        <div className="thread-find__source">原文 · {selected.before}<mark>{selected.match}</mark>{selected.after}</div> : null}
      {hits.length && snapshot.expanded && total > hits.length ?
        <button type="button" className="thread-find__more" disabled={snapshot.loading} onClick={() => void session.earlier()}>
          已列 {total - hits.length + 1}–{total} · {snapshot.loading ? "读取中…" : "查看更早结果"}
        </button> : null}
      {hasQuery && hits.length && snapshot.expanded ? <ol className="thread-find__results" ref={listRef} role="listbox" aria-label="命中的消息">
        {hits.map((hit, index) => <li key={`${hit.messageId}:${hit.partIndex}`} role="option" aria-selected={index === active}>
          <button type="button" onClick={() => { session.expand(false); void session.select(index); }}>
            <span className="thread-find__who">{hit.kind === "input" ? "你" : hit.kind === "tool" ? "工具说明" : hit.kind === "source" ? "Markdown 原文" : "回复"}<time dateTime={hit.timestamp}>{hitTime(hit.timestamp)}</time>
              {hit.count > 1 ? <span>{hit.count} 处</span> : null}</span>
            <span className="thread-find__snippet">{marked(hit.before, query)}<mark>{hit.match}</mark>{marked(hit.after, query)}</span>
          </button>
        </li>)}
      </ol> : null}
    </div>
  );
}
