// 面板的 DOM：按 Chrome 操作习惯与 ego(lite) 轻盈视觉呈现标签条、标签切换器、地址栏和画面层。
import { describeAction, type ActionId, type ActionView, type Icon, type PanelView } from "./panel-state";

/** 浏览器里的一个标签；front 是屏幕最前、正在画面里的那个。 */
export interface Target {
  readonly id: string;
  readonly title: string;
  readonly url: string;
  readonly favicon: string;
  readonly anonymous: boolean;
  readonly agent: boolean;
  readonly operating: boolean;
  readonly inFlight?: boolean;
  readonly action: string;
  readonly turn: string | null;
  readonly front: boolean;
  readonly frozen?: boolean;
}

export type ToolId = "shot" | "fullscreen" | "copy-url" | "open-url";
/** 人工导航：地址栏打开、后退、前进、刷新，以及新开、关闭和清理标签。 */
export type NavAction = "go" | "back" | "forward" | "reload" | "open" | "close" | "cleanup-idle" | "cleanup-others";

const ICONS: Record<Icon | "mask" | "clipboard" | "expand" | "more" | "copy" | "external"
  | "back" | "forward" | "plus" | "close" | "chevronDown" | "globe" | "tune" | "search" | "check", string> = {
  moon: `<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>`,
  spinner: `<path d="M12 3a9 9 0 1 0 9 9"/>`,
  alert: `<path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17.5v.01"/>`,
  refresh: `<path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7"/>`,
  unplug: `<path d="M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4M4 4l16 16"/>`,
  mask: `<path d="M3 10c3-1.5 6-1.5 9 0 3-1.5 6-1.5 9 0-.5 4-2.5 6-5 6-2 0-3-1.5-4-3-1 1.5-2 3-4 3-2.5 0-4.5-2-5-6z"/><path d="M7.5 12h1.5M15 12h1.5"/>`,
  clipboard: `<rect x="6" y="4" width="12" height="17" rx="2"/><path d="M9 4h6v3H9z"/>`,
  expand: `<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/>`,
  more: `<circle cx="12" cy="5.5" r="1.75" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.75" fill="currentColor" stroke="none"/><circle cx="12" cy="18.5" r="1.75" fill="currentColor" stroke="none"/>`,
  copy: `<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V5a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h3"/>`,
  external: `<path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>`,
  back: `<path d="M19 12H5M11 6l-6 6 6 6"/>`,
  forward: `<path d="M5 12h14M13 6l6 6-6 6"/>`,
  plus: `<path d="M12 5v14M5 12h14"/>`,
  close: `<path d="M7 7l10 10M17 7L7 17"/>`,
  chevronDown: `<path d="M6 9l6 6 6-6"/>`,
  globe: `<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>`,
  tune: `<path d="M4 8h6M16 8h4M4 16h9M19 16h1"/><circle cx="13" cy="8" r="2.4"/><circle cx="16" cy="16" r="2.4"/>`,
  search: `<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>`,
  check: `<path d="M5 12.5l4.5 4.5L19 7.5"/>`,
};

export function icon(name: keyof typeof ICONS): string {
  return `<svg class="computer-icon" viewBox="0 0 24 24" aria-hidden="true">${ICONS[name]}</svg>`;
}

function element<K extends keyof HTMLElementTagNameMap>(tag: K, className: string): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  node.className = className;
  return node;
}

function iconButton(label: string, name: keyof typeof ICONS, className = ""): HTMLButtonElement {
  const node = element("button", `computer-icon-button ${className}`.trim());
  node.type = "button";
  node.setAttribute("aria-label", label);
  node.title = label;
  node.innerHTML = icon(name);
  return node;
}

function isBlankUrl(url = ""): boolean {
  return !url || url === "about:blank";
}

function hostOf(url = ""): string {
  if (isBlankUrl(url)) return "";
  try {
    const parsed = new URL(url);
    if (parsed.protocol === "file:") return parsed.pathname.split("/").filter(Boolean).at(-1) ?? "本地文件";
    return parsed.host.replace(/^www\./i, "");
  } catch {
    return shortUrl(url);
  }
}

function shortPathOf(url = ""): string {
  if (isBlankUrl(url)) return "";
  try {
    const parsed = new URL(url);
    if (parsed.protocol === "file:") return "";
    const segs = parsed.pathname.split("/").filter(Boolean);
    if (!segs.length) return "";
    return `/${segs.slice(0, 2).join("/")}`;
  } catch {
    return "";
  }
}

export function tabTitle(target: Pick<Target, "title" | "url">): string {
  if (isBlankUrl(target.url)) return "新标签页";
  if (target.title) return target.title;
  const host = hostOf(target.url);
  const path = shortPathOf(target.url);
  return host ? `${host}${path}` : shortUrl(target.url);
}

function disambiguatedTitle(target: Target, duplicateBaseTitles: ReadonlySet<string>): string {
  const base = tabTitle(target);
  if (!duplicateBaseTitles.has(base) || isBlankUrl(target.url)) return base;
  const path = shortPathOf(target.url);
  if (path && !base.includes(path)) return `${base} · ${path.slice(1)}`;
  return base;
}

function monogramFor(host: string): { letter: string; tone: string } {
  const clean = host.replace(/^www\./i, "").trim();
  const match = /[a-z0-9\u4e00-\u9fff]/i.exec(clean);
  const letter = match ? match[0].toUpperCase() : "";
  let hash = 0;
  for (let i = 0; i < clean.length; i++) hash = (hash * 31 + clean.charCodeAt(i)) >>> 0;
  return { letter, tone: String(hash % 6) };
}

function buildSiteIcon(target: Target): HTMLElement {
  const slot = element("span", "computer-site-icon");
  slot.setAttribute("aria-hidden", "true");
  if (target.anonymous) {
    slot.dataset.kind = "anonymous";
    slot.innerHTML = icon("mask");
    return slot;
  }
  if (isBlankUrl(target.url)) {
    slot.dataset.kind = "blank";
    slot.innerHTML = icon("globe");
    return slot;
  }
  const host = hostOf(target.url);
  const { letter, tone } = monogramFor(host);
  const fallback = element("span", "computer-monogram");
  fallback.dataset.tone = tone;
  fallback.textContent = letter || "•";
  slot.append(fallback);
  if (target.favicon) {
    const img = document.createElement("img");
    img.className = "computer-favicon";
    img.alt = "";
    img.decoding = "async";
    img.referrerPolicy = "no-referrer";
    img.src = target.favicon;
    img.addEventListener("load", () => { slot.dataset.loaded = "1"; });
    img.addEventListener("error", () => { img.remove(); delete slot.dataset.loaded; });
    slot.append(img);
  }
  return slot;
}

const MENU: readonly { readonly id: ToolId; readonly label: string; readonly link?: boolean }[] = [
  { id: "shot", label: "保存截图" },
  { id: "copy-url", label: "复制链接", link: true },
  { id: "open-url", label: "在你的浏览器打开", link: true },
  { id: "fullscreen", label: "全屏显示" },
];

interface TabEntry {
  readonly root: HTMLDivElement;
  readonly iconHost: HTMLSpanElement;
  readonly liveDot: HTMLSpanElement;
  readonly label: HTMLSpanElement;
  readonly close: HTMLButtonElement;
  iconKey: string;
  pulse: Animation | null;
}

interface SwitcherEntry {
  readonly item: HTMLDivElement;
  readonly row: HTMLButtonElement;
  readonly iconHost: HTMLSpanElement;
  readonly titleEl: HTMLSpanElement;
  readonly subEl: HTMLSpanElement;
  readonly checkEl: HTMLSpanElement;
  readonly close: HTMLButtonElement;
  iconKey: string;
}

export class PanelSurface {
  readonly root = element("div", "computer-view");
  readonly screen = element("div", "computer-screen");
  readonly stage = element("div", "computer-stage");
  readonly clipboardToggle = iconButton("剪贴板", "clipboard");
  private readonly tabStrip = element("div", "computer-tabstrip");
  private readonly tabs = element("div", "computer-tabs");
  private readonly newTab = iconButton("新建标签页（Ctrl+T）", "plus", "computer-new-tab");
  private readonly switcherToggle = element("button", "computer-switcher-toggle");
  private readonly switcherCount = element("span", "computer-switcher-count");
  private readonly switcherDot = element("span", "computer-switcher-dot");
  private readonly switcher = element("section", "computer-switcher");
  private readonly switcherSearch = element("input", "computer-switcher-search");
  private readonly switcherList = element("div", "computer-switcher-list");
  private readonly switcherFooter = element("div", "computer-switcher-footer");
  private readonly switcherCleanIdle = element("button", "computer-switcher-clear");
  private readonly switcherCloseOthers = element("button", "computer-switcher-clear");
  private readonly back = iconButton("后退（Alt+←）", "back");
  private readonly forward = iconButton("前进（Alt+→）", "forward");
  private readonly reload = iconButton("刷新（Ctrl+R）", "refresh");
  private readonly address = element("form", "computer-address");
  private readonly addressBadge = element("span", "computer-address-badge");
  private readonly addressInput = element("input", "computer-address-input");
  // 没在编辑时盖在输入框上：协议和路径淡、主机亮，一眼认出是哪个站。
  private readonly addressShown = element("span", "computer-address-shown");
  private readonly moreToggle = iconButton("更多操作", "more", "computer-more");
  private readonly menu = element("div", "computer-menu");
  private readonly status = element("div", "computer-status");
  private readonly statusDot = element("span", "computer-status-dot");
  private readonly title = element("strong", "computer-status-title");
  private readonly detail = element("span", "computer-status-detail");
  private readonly action = element("button", "computer-action");
  private readonly frame = element("div", "computer-frame");
  private readonly agentAura = element("div", "computer-agent-aura");
  private readonly overlay = element("div", "computer-connection-state");
  private readonly blank = element("div", "computer-blank");
  private readonly toast = element("div", "computer-toast");
  private readonly tabNodes = new Map<string, TabEntry>();
  private readonly switcherNodes = new Map<string, SwitcherEntry>();
  private readonly switcherHeadings = new Map<string, HTMLDivElement>();
  private readonly switcherEmpty = element("div", "computer-switcher-empty");
  private readonly reduced = matchMedia("(prefers-reduced-motion: reduce)");
  private readonly tabResize: ResizeObserver;
  private allTargets: readonly Target[] = [];
  private selectedId = "";
  private lastSelected = "";
  private pendingScrollId = "";
  private current: Target | undefined;
  private navEnabled = true;
  private spins = 0;
  private nudgeTimer = 0;
  private actionId: ActionId | null = null;
  private restoreAction = false;
  private toastTimer = 0;
  private switcherQuery = "";
  private statusPulse: Animation | null = null;

  constructor(private readonly onAction: (id: ActionId) => void, private readonly onSelect: (id: string) => void,
    private readonly onTool: (id: ToolId) => void, private readonly onNav: (action: NavAction, value?: string) => void) {
    // 1. 头部两行（Chrome 形态）：上行标签条 + 新建 + 全部标签页切换 + 全屏；下行导航 + 胶囊地址栏 + 剪贴板 + 更多。
    const head = element("div", "computer-head");
    this.tabs.setAttribute("role", "tablist");
    this.tabs.setAttribute("aria-label", "浏览器标签");
    this.tabs.addEventListener("keydown", event => this.moveTab(event));
    this.tabs.addEventListener("scroll", () => this.syncTabOverflow(), { passive: true });
    this.tabs.addEventListener("wheel", event => {
      if (this.tabs.scrollWidth <= this.tabs.clientWidth) return;
      if (Math.abs(event.deltaY) > Math.abs(event.deltaX)) {
        this.tabs.scrollLeft += event.deltaY;
        event.preventDefault();
      }
    }, { passive: false });
    this.newTab.addEventListener("click", () => this.onNav("open"));
    this.tabResize = new ResizeObserver(() => this.syncTabOverflow());
    this.tabResize.observe(this.tabs);

    const tabRight = element("div", "computer-tabstrip-end");
    const fullscreen = this.tool("fullscreen", "全屏", "expand", "computer-wide computer-fullscreen");
    tabRight.append(this.buildSwitcherToggle(), fullscreen);
    this.tabStrip.append(this.tabs, this.newTab, tabRight);

    const tools = element("div", "computer-actions");
    tools.append(this.clipboardToggle, this.moreToggle);
    const bar = element("div", "computer-bar");
    this.back.addEventListener("click", () => this.onNav("back"));
    this.forward.addEventListener("click", () => this.onNav("forward"));
    this.reload.addEventListener("click", () => {
      const svg = this.reload.querySelector<SVGElement>(".computer-icon");
      if (svg) svg.style.transform = `rotate(${++this.spins * 360}deg)`;
      this.onNav("reload");
    });
    bar.append(this.back, this.forward, this.reload, this.buildAddress(), tools);
    head.append(this.tabStrip, this.buildSwitcher(), this.buildMenu(), bar);

    // 2. 画面贴边铺满；ego(lite) 风格蓝框与底缘晕影仅在 Agent 操作当前页时柔和浮现；胶囊贴底不挡网页导航栏。
    this.status.setAttribute("role", "status");
    this.action.type = "button";
    this.action.addEventListener("click", () => { if (this.actionId) this.onAction(this.actionId); });
    this.status.append(this.statusDot, this.title, this.detail, this.action);
    this.screen.tabIndex = 0;
    this.screen.setAttribute("role", "region");
    this.screen.setAttribute("aria-label", "浏览器画面");
    this.toast.setAttribute("aria-live", "polite");
    this.agentAura.className = "computer-agent-aura";
    this.agentAura.setAttribute("aria-hidden", "true");
    this.blank.setAttribute("aria-hidden", "true");
    this.blank.innerHTML = `${icon("globe")}<strong>新标签页</strong>`
      + `<span>在上方输入网址或搜索</span>`;
    this.frame.append(this.screen, this.blank, this.agentAura, this.overlay);
    this.stage.append(this.frame, this.status, this.toast);
    this.root.append(head, this.stage);

    document.addEventListener("pointerdown", this.onDocPointerDown);
  }

  destroy() {
    document.removeEventListener("pointerdown", this.onDocPointerDown);
    this.tabResize.disconnect();
    for (const entry of this.tabNodes.values()) entry.pulse?.cancel();
    this.statusPulse?.cancel();
    window.clearTimeout(this.nudgeTimer);
    window.clearTimeout(this.toastTimer);
  }

  private readonly onDocPointerDown = (event: PointerEvent) => {
    const target = event.target as Node | null;
    if (!this.switcher.hidden && target && !this.switcher.contains(target) && !this.switcherToggle.contains(target)) {
      this.closeSwitcher(false);
    }
    if (!this.menu.hidden && target && !this.menu.contains(target) && !this.moreToggle.contains(target)) {
      this.closeMenu(false);
    }
  };

  private tool(id: ToolId, label: string, name: keyof typeof ICONS, className = ""): HTMLButtonElement {
    const node = iconButton(label, name, className);
    node.addEventListener("click", () => this.onTool(id));
    return node;
  }

  private buildSwitcherToggle(): HTMLButtonElement {
    this.switcherToggle.type = "button";
    this.switcherToggle.setAttribute("aria-label", "全部标签页");
    this.switcherToggle.title = "全部标签页（Ctrl+Shift+A）";
    this.switcherToggle.setAttribute("aria-haspopup", "dialog");
    this.switcherToggle.setAttribute("aria-expanded", "false");
    this.switcherDot.hidden = true;
    this.switcherCount.hidden = true;
    this.switcherToggle.innerHTML = icon("chevronDown");
    this.switcherToggle.append(this.switcherCount, this.switcherDot);
    this.switcherToggle.addEventListener("click", () => this.toggleSwitcher());
    return this.switcherToggle;
  }

  private buildSwitcher(): HTMLElement {
    const id = `computer-switcher-${safeId()}`;
    this.switcher.id = id;
    this.switcher.hidden = true;
    this.switcher.setAttribute("role", "dialog");
    this.switcher.setAttribute("aria-label", "全部标签页");
    this.switcherToggle.setAttribute("aria-controls", id);

    this.switcherSearch.type = "search";
    this.switcherSearch.placeholder = "搜索标签页…";
    this.switcherSearch.setAttribute("aria-label", "搜索标签页");
    this.switcherSearch.addEventListener("input", () => {
      this.switcherQuery = this.switcherSearch.value.trim().toLowerCase();
      this.renderSwitcherList();
    });
    this.switcher.addEventListener("keydown", event => this.onSwitcherKey(event));
    this.switcher.addEventListener("focusout", event => {
      const next = event.relatedTarget as Node | null;
      if (next && !this.switcher.contains(next) && next !== this.switcherToggle) {
        this.closeSwitcher(false);
      }
    });
    this.switcherList.className = "computer-switcher-list";
    this.switcherCleanIdle.type = "button";
    this.switcherCleanIdle.textContent = "清理多余标签";
    this.switcherCleanIdle.title = "关闭重复、空白和空闲的后台标签";
    this.switcherCleanIdle.addEventListener("click", () => {
      this.onNav("cleanup-idle");
      this.closeSwitcher(false);
    });
    this.switcherCloseOthers.type = "button";
    this.switcherCloseOthers.textContent = "关闭其他标签";
    this.switcherCloseOthers.title = "仅保留当前页与运行中的标签";
    this.switcherCloseOthers.addEventListener("click", () => {
      this.onNav("cleanup-others");
      this.closeSwitcher(false);
    });
    this.switcherFooter.hidden = true;
    this.switcherFooter.append(this.switcherCleanIdle, this.switcherCloseOthers);
    this.switcher.append(this.switcherSearch, this.switcherList, this.switcherFooter);
    return this.switcher;
  }

  toggleSwitcher() {
    if (this.switcher.hidden) this.openSwitcher();
    else this.closeSwitcher(true);
  }

  private openSwitcher() {
    this.closeMenu(false);
    this.switcherQuery = "";
    this.switcherSearch.value = "";
    this.switcher.hidden = false;
    this.switcherToggle.setAttribute("aria-expanded", "true");
    this.renderSwitcherList();
    this.switcherSearch.focus();
  }

  private closeSwitcher(returnFocus: boolean) {
    if (this.switcher.hidden) return;
    this.switcher.hidden = true;
    this.switcherToggle.setAttribute("aria-expanded", "false");
    if (returnFocus) this.switcherToggle.focus();
  }

  private onSwitcherKey(event: KeyboardEvent) {
    if (event.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      this.closeSwitcher(true);
      return;
    }
    if (event.key === "Enter" && document.activeElement === this.switcherSearch) {
      const firstRow = this.switcherList.querySelector<HTMLButtonElement>(".computer-switcher-row");
      if (firstRow) {
        event.preventDefault();
        firstRow.click();
      }
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    const rows = [...this.switcherList.querySelectorAll<HTMLElement>(".computer-switcher-row")];
    if (!rows.length) return;
    event.preventDefault();
    const current = rows.indexOf(document.activeElement as HTMLElement);
    const delta = event.key === "ArrowDown" ? 1 : -1;
    const next = current < 0 ? (delta > 0 ? 0 : rows.length - 1) : (current + delta + rows.length) % rows.length;
    rows[next]?.focus();
  }

  private computeDuplicateBaseTitles(): Set<string> {
    const counts = new Map<string, number>();
    for (const target of this.allTargets) {
      const base = tabTitle(target);
      counts.set(base, (counts.get(base) ?? 0) + 1);
    }
    const dups = new Set<string>();
    for (const [base, count] of counts) {
      if (count > 1) dups.add(base);
    }
    return dups;
  }

  private getSwitcherHeading(key: string, label: string): HTMLDivElement {
    let heading = this.switcherHeadings.get(key);
    if (!heading) {
      heading = element("div", "computer-switcher-group");
      this.switcherHeadings.set(key, heading);
    }
    if (heading.textContent !== label) heading.textContent = label;
    return heading;
  }

  private createSwitcherEntry(target: Target): SwitcherEntry {
    const item = element("div", "computer-switcher-item");
    item.dataset.id = target.id;
    const row = element("button", "computer-switcher-row");
    row.type = "button";
    const iconHost = element("span", "computer-switcher-icon");
    const meta = element("span", "computer-switcher-meta");
    const titleEl = element("span", "computer-switcher-title");
    const subEl = element("span", "computer-switcher-sub");
    meta.append(titleEl, subEl);
    const checkEl = element("span", "computer-switcher-check");
    checkEl.innerHTML = icon("check");
    checkEl.setAttribute("aria-label", "当前标签");
    row.append(iconHost, meta, checkEl);
    row.addEventListener("click", () => {
      this.onSelect(target.id);
      this.closeSwitcher(false);
      this.screen.focus();
    });

    const close = iconButton("关闭标签", "close", "computer-switcher-close");
    close.addEventListener("click", event => {
      event.stopPropagation();
      this.onNav("close", target.id);
    });
    item.append(row, close);
    return { item, row, iconHost, titleEl, subEl, checkEl, close, iconKey: "" };
  }

  private updateSwitcherEntry(entry: SwitcherEntry, target: Target, dups: ReadonlySet<string>) {
    const isSelected = target.id === this.selectedId;
    const name = disambiguatedTitle(target, dups);
    const host = hostOf(target.url);
    entry.item.toggleAttribute("data-selected", isSelected);
    entry.item.toggleAttribute("data-operating", target.operating);
    entry.item.toggleAttribute("data-anonymous", target.anonymous);
    entry.item.toggleAttribute("data-frozen", Boolean(target.frozen && !isSelected));

    const iconKey = `${target.anonymous ? "a" : "n"}|${isBlankUrl(target.url) ? "blank" : host}|${target.favicon}`;
    if (entry.iconKey !== iconKey) {
      entry.iconKey = iconKey;
      entry.iconHost.replaceChildren(buildSiteIcon(target));
    }
    if (entry.titleEl.textContent !== name) entry.titleEl.textContent = name;
    if (target.operating) {
      const subText = `${describeAction(target.action)}${host ? ` · ${host}` : ""}`;
      if (entry.subEl.textContent !== subText) entry.subEl.textContent = subText;
      entry.subEl.classList.add("is-operating");
      entry.subEl.hidden = false;
    } else if (target.frozen && !isSelected) {
      const subText = host ? `已省电休眠 · ${host}` : "已省电休眠";
      if (entry.subEl.textContent !== subText) entry.subEl.textContent = subText;
      entry.subEl.classList.remove("is-operating");
      entry.subEl.hidden = false;
    } else if (host && host !== name) {
      if (entry.subEl.textContent !== host) entry.subEl.textContent = host;
      entry.subEl.classList.remove("is-operating");
      entry.subEl.hidden = false;
    } else if (isBlankUrl(target.url)) {
      if (entry.subEl.textContent !== "空白页") entry.subEl.textContent = "空白页";
      entry.subEl.classList.remove("is-operating");
      entry.subEl.hidden = false;
    } else {
      entry.subEl.textContent = "";
      entry.subEl.classList.remove("is-operating");
      entry.subEl.hidden = true;
    }
    entry.checkEl.hidden = !isSelected;
    entry.close.disabled = !this.navEnabled;
    entry.close.setAttribute("aria-label", `关闭 ${name}`);
    entry.close.title = `关闭 ${name}`;
  }

  // 按 ID 差量更新切换器，Agent 实时刷新状态时不破坏搜索输入与当前键盘焦点。
  private renderSwitcherList() {
    const query = this.switcherQuery;
    const dups = this.computeDuplicateBaseTitles();
    const filtered = query
      ? this.allTargets.filter(t => disambiguatedTitle(t, dups).toLowerCase().includes(query) || t.url.toLowerCase().includes(query))
      : this.allTargets;

    const operating = filtered.filter(t => t.operating);
    const normal = filtered.filter(t => !t.operating && !t.anonymous);
    const anonymous = filtered.filter(t => !t.operating && t.anonymous);
    const sections = [
      { key: "operating", label: "Akashic 正在操作", items: operating },
      { key: "normal", label: "打开的标签", items: normal },
      { key: "anonymous", label: "匿名标签", items: anonymous },
    ].filter(section => section.items.length > 0);

    const activeEl = document.activeElement as HTMLElement | null;
    const prevFocused = activeEl && this.switcherList.contains(activeEl) ? activeEl : null;
    const prevScrollTop = this.switcherList.scrollTop;
    const focusedItem = activeEl ? activeEl.closest<HTMLElement>(".computer-switcher-item") : null;
    const focusedId = focusedItem?.dataset.id ?? "";
    const oldRows = [...this.switcherList.querySelectorAll<HTMLElement>(".computer-switcher-item")];
    const focusedOldIndex = focusedItem ? oldRows.indexOf(focusedItem) : -1;

    const desiredNodes: HTMLElement[] = [];
    const desiredIds = new Set<string>();
    const showHeadings = sections.length > 1 || operating.length > 0;
    for (const section of sections) {
      if (showHeadings) {
        desiredNodes.push(this.getSwitcherHeading(section.key, section.label));
      }
      for (const target of section.items) {
        desiredIds.add(target.id);
        let entry = this.switcherNodes.get(target.id);
        if (!entry) {
          entry = this.createSwitcherEntry(target);
          this.switcherNodes.set(target.id, entry);
        }
        this.updateSwitcherEntry(entry, target, dups);
        desiredNodes.push(entry.item);
      }
    }
    if (!desiredNodes.length) {
      this.switcherEmpty.textContent = query ? "没有匹配的标签页" : "当前没有标签页";
      desiredNodes.push(this.switcherEmpty);
    }

    const desiredSet = new Set<ChildNode>(desiredNodes);
    for (const child of [...this.switcherList.childNodes]) {
      if (!desiredSet.has(child)) child.remove();
    }
    for (const id of [...this.switcherNodes.keys()]) {
      if (!this.allTargets.some(t => t.id === id)) this.switcherNodes.delete(id);
    }

    let cursor: ChildNode | null = this.switcherList.firstChild;
    for (const node of desiredNodes) {
      if (node !== cursor) {
        this.switcherList.insertBefore(node, cursor);
      } else {
        cursor = cursor?.nextSibling ?? null;
      }
    }
    this.switcherFooter.hidden = this.allTargets.length <= 1;
    this.switcherCleanIdle.disabled = !this.navEnabled;
    this.switcherCloseOthers.disabled = !this.navEnabled;

    this.switcherList.scrollTop = prevScrollTop;

    // 若之前聚焦的项因跨分组重排（如 Agent 刚接手）被 insertBefore 移位，立刻还原原聚焦控件；
    // 若该项已被关闭，则平滑移到相邻项或搜索框，绝不落到 BODY。
    if (prevFocused && this.switcherList.contains(prevFocused) && document.activeElement !== prevFocused) {
      prevFocused.focus({ preventScroll: true });
    } else if (focusedId && !desiredIds.has(focusedId)) {
      const remaining = [...this.switcherList.querySelectorAll<HTMLElement>(".computer-switcher-row")];
      if (remaining.length) {
        const nextIdx = Math.min(Math.max(focusedOldIndex, 0), remaining.length - 1);
        remaining[nextIdx]?.focus();
      } else {
        this.switcherSearch.focus();
      }
    }
  }

  // 地址栏：Chrome 胶囊态；聚焦全选，回车打开，Esc 放弃修改。没在编辑时随当前标签更新。
  private buildAddress(): HTMLFormElement {
    const input = this.addressInput;
    input.type = "text";
    input.dir = "ltr";
    input.spellcheck = false;
    input.autocomplete = "off";
    input.enterKeyHint = "go";
    input.placeholder = "搜索或输入网址";
    input.setAttribute("aria-label", "地址和搜索栏");
    let selecting = false;
    input.addEventListener("focus", () => { input.select(); selecting = true; });
    input.addEventListener("mouseup", event => { if (selecting) event.preventDefault(); selecting = false; });
    input.addEventListener("blur", () => { input.value = this.addressValue(); selecting = false; });
    input.addEventListener("keydown", event => {
      if (event.isComposing) {
        if (event.key === "Enter") event.preventDefault();
        return;
      }
      if (event.key !== "Escape") return;
      event.preventDefault();
      input.value = this.addressValue();
      this.screen.focus();
    });
    this.address.addEventListener("submit", event => {
      event.preventDefault();
      const value = input.value.trim();
      if (!value) return;
      this.onNav("go", value);
      this.screen.focus();
    });
    this.addressBadge.setAttribute("aria-hidden", "true");
    this.addressShown.setAttribute("aria-hidden", "true");
    const field = element("span", "computer-address-field");
    field.append(input, this.addressShown);
    this.address.append(this.addressBadge, field,
      this.tool("copy-url", "复制链接", "copy"),
      this.tool("open-url", "在你的浏览器打开", "external"));
    return this.address;
  }

  private addressValue(): string {
    const url = this.current?.url ?? "";
    return isBlankUrl(url) ? "" : url;
  }

  focusAddress() {
    this.addressInput.focus();
  }

  // 浏览器没醒时导航不可用：按钮置灰，悬停说明原因。
  renderNav(enabled: boolean) {
    this.navEnabled = enabled;
    const reason = enabled ? "" : "浏览器还没准备好";
    for (const node of [this.back, this.forward, this.reload, this.newTab, this.addressInput]) {
      node.disabled = !enabled;
      if (node !== this.addressInput) node.title = reason || node.getAttribute("aria-label") || "";
    }
    this.addressInput.title = reason;
    for (const entry of this.tabNodes.values()) entry.close.disabled = !enabled;
    for (const close of this.switcher.querySelectorAll<HTMLButtonElement>(".computer-switcher-close, .computer-switcher-clear")) {
      close.disabled = !enabled;
    }
  }

  // Agent 正在执行一步时有人点画面：轻轻弹一下底部胶囊与画面边，说明马上做完。
  nudge() {
    for (const node of [this.status, this.frame]) node.classList.add("computer-nudge");
    window.clearTimeout(this.nudgeTimer);
    this.nudgeTimer = window.setTimeout(() => {
      for (const node of [this.status, this.frame]) node.classList.remove("computer-nudge");
    }, 120);
  }

  // Chrome 风格“⋮”菜单：收起低频工具与重启兜底，让工具栏只留高频项。
  private buildMenu(): HTMLElement {
    this.menu.id = `computer-menu-${safeId()}`;
    this.menu.setAttribute("role", "menu");
    this.menu.hidden = true;
    for (const item of MENU) {
      const node = element("button", "computer-menu-item");
      node.type = "button";
      node.textContent = item.label;
      node.setAttribute("role", "menuitem");
      node.tabIndex = -1;
      if (item.link) node.dataset.link = "";
      node.addEventListener("click", () => { this.closeMenu(true); this.onTool(item.id); });
      this.menu.append(node);
    }
    this.moreToggle.setAttribute("aria-haspopup", "menu");
    this.moreToggle.setAttribute("aria-controls", this.menu.id);
    this.moreToggle.setAttribute("aria-expanded", "false");
    this.moreToggle.addEventListener("click", () => this.menu.hidden ? this.openMenu() : this.closeMenu(true));
    this.menu.addEventListener("keydown", event => {
      const items = [...this.menu.querySelectorAll<HTMLElement>(".computer-menu-item:not([hidden])")];
      const index = items.indexOf(document.activeElement as HTMLElement);
      if (event.key === "Escape") this.closeMenu(true);
      else if (event.key === "ArrowDown" || event.key === "ArrowUp")
        items[(index + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length]?.focus();
      else return;
      event.preventDefault();
    });
    this.menu.addEventListener("focusout", event => {
      if (!this.menu.contains(event.relatedTarget as Node | null) && event.relatedTarget !== this.moreToggle) this.closeMenu(false);
    });
    return this.menu;
  }

  private openMenu() {
    this.closeSwitcher(false);
    this.menu.hidden = false;
    this.moreToggle.setAttribute("aria-expanded", "true");
    this.menu.querySelector<HTMLElement>(".computer-menu-item:not([hidden])")?.focus();
  }

  private closeMenu(returnFocus: boolean) {
    if (this.menu.hidden) return;
    this.menu.hidden = true;
    this.moreToggle.setAttribute("aria-expanded", "false");
    if (returnFocus) this.moreToggle.focus();
  }

  // 截图、复制等一次性结果的短提示；读屏经 aria-live 播报。
  notify(text: string) {
    this.toast.textContent = text;
    window.clearTimeout(this.toastTimer);
    this.toastTimer = window.setTimeout(() => { this.toast.textContent = ""; }, 2400);
  }

  render(view: PanelView) {
    // 胶囊浮在画面底缘，隐藏/出现都不改变画面尺寸，避免触发远端分辨率重协商。
    this.status.hidden = view.direct;
    this.status.dataset.tone = view.tone;
    this.status.classList.toggle("computer-visually-hidden", Boolean(view.overlay));
    this.stage.toggleAttribute("data-has-status", !view.direct && !view.overlay);
    this.title.textContent = view.title;
    this.detail.textContent = view.action?.blockedBy ?? view.detail;
    this.detail.hidden = !this.detail.textContent;
    this.status.title = this.detail.textContent;
    this.renderAction(view.action);
    this.syncPulse(this.statusDot, view.tone === "busy" && !view.overlay && !view.direct);
    this.frame.dataset.frame = view.frame.kind;
    this.frame.toggleAttribute("data-agent", view.agentOnFront && !view.overlay);
    this.overlay.hidden = !view.overlay;
    if (view.overlay) this.renderOverlay(view.overlay);
  }

  private syncPulse(dot: HTMLElement, active: boolean) {
    if (!active || this.reduced.matches) {
      this.statusPulse?.cancel();
      this.statusPulse = null;
      return;
    }
    if (!this.statusPulse) {
      this.statusPulse = dot.animate(
        [{ opacity: 0.45, transform: "scale(0.85)" }, { opacity: 1, transform: "scale(1.12)" }, { opacity: 0.45, transform: "scale(0.85)" }],
        { duration: 1600, iterations: Infinity, easing: "ease-in-out" },
      );
    }
  }

  private renderAction(action: ActionView | null) {
    const hiding = !action && !this.action.hidden && document.activeElement === this.action;
    this.action.hidden = !action;
    this.actionId = action?.id ?? null;
    if (hiding) { this.restoreAction = true; this.screen.focus(); }
    if (!action) return;
    if (this.restoreAction) {
      this.restoreAction = false;
      if (document.activeElement === this.screen) this.action.focus();
    }
    this.action.textContent = action.label;
    this.action.dataset.emphasis = action.emphasis;
    this.action.disabled = Boolean(action.blockedBy);
  }

  private renderOverlay(overlay: NonNullable<PanelView["overlay"]>) {
    const key = JSON.stringify(overlay);
    if (this.overlay.dataset.key === key) return;
    const hadFocus = this.overlay.contains(document.activeElement);
    this.overlay.dataset.key = key;
    const body = element("div", "computer-connection-body");
    const mark = element("span", "computer-connection-icon");
    mark.dataset.icon = overlay.icon;
    mark.innerHTML = icon(overlay.icon);
    const text = element("p", "");
    text.textContent = overlay.text;
    body.append(mark, text);
    if (overlay.actions.length) {
      const row = element("div", "computer-connection-actions");
      for (const action of overlay.actions) {
        const node = element("button", "computer-action");
        node.type = "button";
        node.textContent = action.label;
        node.dataset.emphasis = action.emphasis;
        node.addEventListener("click", () => this.onAction(action.id));
        row.append(node);
      }
      body.append(row);
    }
    if (overlay.details) {
      const details = element("details", "computer-connection-details");
      const summary = element("summary", "");
      summary.textContent = "详情";
      const pre = element("pre", "");
      pre.textContent = overlay.details;
      details.append(summary, pre);
      body.append(details);
    }
    this.overlay.replaceChildren(body);
    if (hadFocus) body.querySelector<HTMLElement>("button")?.focus();
  }

  // 差量更新标签条：不整条销毁重建，保留悬停态、焦点与横向滚动位置；只在 selected 真变化（或新标签到达）时滚入视野。
  renderTargets(targets: readonly Target[], selected: string) {
    this.allTargets = targets;
    this.selectedId = selected;
    const dups = this.computeDuplicateBaseTitles();
    const liveIds = new Set(targets.map(t => t.id));
    let lostTabFocus = false;
    for (const [id, entry] of this.tabNodes) {
      if (!liveIds.has(id)) {
        if (entry.root.contains(document.activeElement)) lostTabFocus = true;
        entry.pulse?.cancel();
        entry.root.remove();
        this.tabNodes.delete(id);
      }
    }

    let cursor: ChildNode | null = this.tabs.firstChild;
    for (const target of targets) {
      let entry = this.tabNodes.get(target.id);
      if (!entry) {
        entry = this.createTabEntry(target);
        this.tabNodes.set(target.id, entry);
      }
      this.updateTabEntry(entry, target, target.id === selected, dups);
      if (entry.root !== cursor) {
        this.tabs.insertBefore(entry.root, cursor);
      } else {
        cursor = cursor?.nextSibling ?? null;
      }
    }

    if (lostTabFocus) {
      const nextFocused = this.tabNodes.get(selected)?.root
        ?? this.tabs.querySelector<HTMLElement>(".computer-tab");
      nextFocused?.focus();
    }

    if (selected !== this.lastSelected) {
      this.lastSelected = selected;
      this.pendingScrollId = selected;
    }
    if (this.pendingScrollId) {
      const targetNode = this.tabNodes.get(this.pendingScrollId)?.root;
      if (targetNode) {
        targetNode.scrollIntoView({ block: "nearest", inline: "nearest" });
        this.pendingScrollId = "";
      }
    }
    this.syncTabOverflow();

    // 更新右上角“全部标签页”切换钮的计数与后台操作提醒点。
    const hasBgOperating = targets.some(t => t.operating && t.id !== selected);
    this.switcherCount.textContent = String(targets.length);
    this.switcherCount.hidden = targets.length <= 1;
    this.switcherDot.hidden = !hasBgOperating;
    this.switcherToggle.toggleAttribute("data-agent-bg", hasBgOperating);
    this.switcherToggle.setAttribute("aria-label", `全部标签页（${targets.length}）`);
    this.switcherToggle.title = hasBgOperating
      ? `全部标签页（${targets.length}）· Akashic 正在后台标签操作`
      : `全部标签页（${targets.length}，Ctrl+Shift+A）`;
    if (!this.switcher.hidden) this.renderSwitcherList();

    this.current = targets.find(target => target.id === selected);
    const blank = !this.addressValue();
    this.blank.hidden = !this.current || !blank;
    this.address.toggleAttribute("data-anonymous", Boolean(this.current?.anonymous));
    this.renderAddressBadge();
    if (document.activeElement !== this.addressInput) this.addressInput.value = this.addressValue();
    this.renderShownAddress();
    for (const node of this.address.querySelectorAll<HTMLElement>(".computer-icon-button")) node.hidden = blank;
    for (const item of this.menu.querySelectorAll<HTMLElement>("[data-link]")) item.hidden = blank;
  }

  private createTabEntry(target: Target): TabEntry {
    const root = element("div", "computer-tab");
    root.dataset.id = target.id;
    root.setAttribute("role", "tab");
    const iconSlot = element("span", "computer-tab-icon-wrap");
    const iconHost = element("span", "computer-tab-icon");
    const liveDot = element("span", "computer-tab-live");
    liveDot.hidden = true;
    liveDot.setAttribute("aria-hidden", "true");
    iconSlot.append(iconHost, liveDot);
    const label = element("span", "computer-tab-label");
    const close = iconButton("关闭标签", "close", "computer-tab-close");
    close.tabIndex = -1;
    close.addEventListener("click", event => {
      event.stopPropagation();
      this.onNav("close", target.id);
    });
    root.append(iconSlot, label, close);
    root.addEventListener("click", () => this.onSelect(target.id));
    root.addEventListener("auxclick", event => {
      if (event.button === 1 && this.navEnabled) this.onNav("close", target.id);
    });
    return { root, iconHost, liveDot, label, close, iconKey: "", pulse: null };
  }

  private updateTabEntry(entry: TabEntry, target: Target, isSelected: boolean, dups: ReadonlySet<string>) {
    const name = disambiguatedTitle(target, dups);
    const host = hostOf(target.url);
    entry.root.setAttribute("aria-selected", String(isSelected));
    entry.root.tabIndex = isSelected ? 0 : -1;
    entry.root.toggleAttribute("data-anonymous", target.anonymous);
    entry.root.toggleAttribute("data-agent", target.agent);
    entry.root.toggleAttribute("data-operating", target.operating);
    entry.root.toggleAttribute("data-frozen", Boolean(target.frozen && !isSelected));
    const statusLine = target.operating
      ? `Akashic ${describeAction(target.action)}\n`
      : target.anonymous ? "匿名 · 不带你的登录\n"
        : target.frozen && !isSelected ? "已省电休眠 · 点击恢复\n" : "";
    entry.root.title = `${statusLine}${name}${host && host !== name ? `\n${host}` : ""}`;

    const iconKey = `${target.anonymous ? "a" : "n"}|${isBlankUrl(target.url) ? "blank" : host}|${target.favicon}`;
    if (entry.iconKey !== iconKey) {
      entry.iconKey = iconKey;
      entry.iconHost.replaceChildren(buildSiteIcon(target));
    }

    entry.liveDot.hidden = !target.operating;
    if (target.operating && !this.reduced.matches) {
      if (!entry.pulse) {
        entry.pulse = entry.liveDot.animate(
          [{ opacity: 0.45, transform: "scale(0.84)" }, { opacity: 1, transform: "scale(1.16)" }, { opacity: 0.45, transform: "scale(0.84)" }],
          { duration: 1500, iterations: Infinity, easing: "ease-in-out" },
        );
      }
    } else if (entry.pulse) {
      entry.pulse.cancel();
      entry.pulse = null;
    }

    if (entry.label.textContent !== name) entry.label.textContent = name;
    entry.close.disabled = !this.navEnabled;
    entry.close.setAttribute("aria-label", `关闭 ${name}`);
    entry.close.title = `关闭 ${name}`;
  }

  private syncTabOverflow() {
    const el = this.tabs;
    const left = el.scrollLeft > 4;
    const right = el.scrollLeft + el.clientWidth < el.scrollWidth - 4;
    el.toggleAttribute("data-overflow-left", left);
    el.toggleAttribute("data-overflow-right", right);
  }

  private renderAddressBadge() {
    const url = this.current?.url ?? "";
    if (this.current?.anonymous) {
      this.addressBadge.dataset.kind = "anonymous";
      this.addressBadge.innerHTML = `${icon("mask")}<span>匿名</span>`;
      return;
    }
    if (isBlankUrl(url)) {
      this.addressBadge.dataset.kind = "search";
      this.addressBadge.innerHTML = icon("search");
      return;
    }
    if (/^https?:\/\//i.test(url)) {
      // 参考新版 Chrome：以中性站点信息图标替代锁形图标，避免将协议前缀误读为证书校验状态。
      this.addressBadge.dataset.kind = "site";
      this.addressBadge.innerHTML = icon("tune");
      return;
    }
    this.addressBadge.dataset.kind = "plain";
    this.addressBadge.innerHTML = icon("globe");
  }

  // 地址拆成协议、主机、其余三段；解析不了的原样显示。
  private renderShownAddress() {
    const value = this.addressValue();
    const match = /^([a-z][a-z0-9+.-]*:\/\/)([^/?#]*)(.*)$/i.exec(value);
    const parts = match ? [["dim", match[1]], ["host", match[2]], ["dim", match[3]]] : [["host", value]];
    this.addressShown.replaceChildren(...parts.filter(([, text]) => text).map(([kind, text]) => {
      const part = element("span", `computer-address-${kind}`);
      part.textContent = text;
      return part;
    }));
  }

  // 标签条是一组 tab：左右键在标签间移动并直接切换，Home/End 到两端，Enter/Space 激活，Delete 关闭。
  private moveTab(event: KeyboardEvent) {
    if (event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return;
    const tabs = [...this.tabs.querySelectorAll<HTMLElement>(".computer-tab")];
    const index = tabs.indexOf(document.activeElement as HTMLElement);
    if (index < 0 || !tabs.length) return;
    if (event.key === "Delete" && this.navEnabled) {
      event.preventDefault();
      this.onNav("close", tabs[index].dataset.id!);
      return;
    }
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      this.onSelect(tabs[index].dataset.id!);
      return;
    }
    const next = { ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: tabs.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    const tab = tabs[(next + tabs.length) % tabs.length];
    tab.focus();
    this.onSelect(tab.dataset.id!);
  }
}

function safeId(): string {
  const randomUUID = globalThis.crypto?.randomUUID?.bind(globalThis.crypto);
  return randomUUID ? randomUUID().slice(0, 8) : Math.random().toString(36).slice(2, 10);
}

// 没有标题的页面显示主机和路径，协议头对辨认页面没有帮助。
function shortUrl(url = ""): string {
  return url.replace(/^[a-z]+:\/\//i, "").replace(/\/$/, "");
}
