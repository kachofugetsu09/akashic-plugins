import { owners, pageContext, telemetryFor } from "./client-diagnostics";
import type { WebChildRenderOptions, WebEntry, WebEntryView, WebHostContextV1, WebMountCardinality, WebMountRegistration } from "@akashic/web-ui-v1";
import {
  activationOrder,
  isRecord,
  parseBootstrap,
  sameStrings,
  type WebModulePayload,
  type WebUiBootstrap,
  verifyModuleDescriptor,
} from "./webBootstrap";
import { disposeReverse, once, type Disposer } from "./webDisposal";
import { resolveThemes, WebThemes } from "./webThemes";
import { WebFactoryTable } from "./webFactories";
import { WebDataRegistry } from "./webData";
import { WebNavigation } from "./webNavigation";
import {
  importModule,
  installStyle,
  prepareBundleStyle,
  loadCachedDigests,
  preloadHostModules,
  rememberCatalogDigests,
  styleScopeId,
  type WebModuleExports,
  warmModuleCache,
} from "./webModules";
import { setExternalThemeFamilies } from "../../../../../packages/akashic-theme/src/theme-runtime";

type MountCardinality = WebMountCardinality;
type LoadedModule = { exports: WebModuleExports; load_ms: number };
let activeThemeOwner: symbol | null = null;

/** 当前宿主运行时支持的最高 WebHostContext 能力版本；服务端要求更高版本时整页刷新而非原地注入不兼容模块。 */
const SUPPORTED_HOST_PROTOCOL_VERSION = 4;

function isThemeCandidate(module: WebModulePayload): boolean {
  return !module.requires.length && !module.provides.length && module.stylesheetSha256 === null;
}

class BrandingStore {
  private readonly listeners = new Set<() => void>();
  private value: string;

  constructor(initial: string) {
    this.value = initial.trim() || "Akashic";
  }

  get current(): string {
    return this.value;
  }

  set(next: unknown): void {
    const clean = typeof next === "string" && next.trim() ? next.trim() : "Akashic";
    if (clean === this.value) return;
    this.value = clean;
    for (const listener of [...this.listeners]) listener();
  }

  subscribe(listener: () => void): Disposer {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  }
}

interface MountedEntry {
  readonly slot: string;
  readonly entry: WebEntry;
  readonly owner: ModuleActivation;
  readonly childMountIds: string[];
}

interface MountNode {
  readonly id: string;
  readonly cardinality: MountCardinality;
  readonly parentEntry: MountedEntry | null;
  readonly entries: Map<string, MountedEntry>;
}

interface Injection {
  readonly mountId: string;
  readonly owner: ModuleActivation;
  readonly connect: (mount: WebMountRegistration) => Disposer;
  connection: Disposer | null;
}

interface ModuleActivation {
  readonly telemetry: ReturnType<typeof telemetryFor>;
  readonly themes: WebThemes;
  style?: ReturnType<typeof prepareBundleStyle>;
  module: WebModulePayload;
  readonly effects: Disposer[];
  admitting: boolean;
  disposed: boolean;
}

export interface WebHostSession {
  close(): void;
}

export class WebHostUnauthorizedError extends Error {
  constructor() {
    super("登录状态已失效，请重新登录。");
    this.name = "WebHostUnauthorizedError";
  }
}

class WebCatalogStaleError extends Error {
  override name = "WebCatalogStaleError";
}

export function loginRedirectUrl(): string {
  const current = `${window.location.pathname}${window.location.search}${window.location.hash}` || "/";
  return `/_auth/login?next=${encodeURIComponent(current)}`;
}

class BrowserCatalogSession implements WebHostSession {
  readonly errors = new Map<string, Error>();
  private readonly mounts = new Map<string, MountNode>();
  private readonly injections: Injection[] = [];
  private readonly activations: ModuleActivation[] = [];
  private retained: ModuleActivation[] | null = null;
  private readonly replacements = new Map<ModuleActivation, {
    module: WebModulePayload; style: ReturnType<typeof prepareBundleStyle>;
  }>();
  private readonly renderEffects: Disposer[] = [];
  private readonly themeOwnerToken = Symbol("web-theme-session");
  private themesApplied = false;
  private admissionOpen = true;
  private closing = false;
  private closed = false;
  private staleCatalog = false;
  private staleNotice: HTMLElement | null = null;
  private readonly factories = new WebFactoryTable();
  private readonly data = new WebDataRegistry();

  constructor(
    public bootstrap: WebUiBootstrap,
    private readonly navigation: WebNavigation,
    private readonly branding: BrandingStore,
    private readonly onStaleResponse: () => void,
  ) {
    this.mounts.set("web.root.v1", {
      id: "web.root.v1",
      cardinality: "single",
      parentEntry: null,
      entries: new Map(),
    });
  }

  async checkCurrent(): Promise<"current" | "stale" | "updating"> {
    this.requireOpen();
    const response = await fetch("/api/chat/web-ui/state", {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    if (response.status === 401) throw new WebHostUnauthorizedError();
    if (!response.ok) throw new Error(`界面状态暂时不可用（${response.status}）`);
    const state = await response.json() as unknown;
    if (!isRecord(state)
      || typeof state.snapshotId !== "string"
      || typeof state.catalogId !== "string" || typeof state.updating !== "boolean") throw new Error("界面状态格式无效");
    // 当前 UI 目录由实际贡献方决定，管理操作进行中不使未变目录失效。
    if (state.snapshotId === this.bootstrap.snapshotId
      && state.catalogId === this.bootstrap.catalogId) {
      if (!state.updating && typeof state.assistantName === "string") {
        this.branding.set(state.assistantName);
      }
      this.clearStale();
      return "current";
    }
    this.markStale();
    return state.updating ? "updating" : "stale";
  }

  private clearStale(): void {
    this.staleCatalog = false;
    this.staleNotice?.remove();
    this.staleNotice = null;
  }

  private markStale(): void {
    this.staleCatalog = true;
    if (!this.staleNotice) {
      const notice = document.createElement("div");
      notice.className = "web-host-stale";
      notice.setAttribute("role", "status");
      notice.textContent = "界面配置已更新，稍后将自动刷新。进行中的操作不受影响。";
      document.body.prepend(notice);
      this.staleNotice = notice;
    }
  }

  /** 配色和外部样式不重建页面。只有代码、挂载契约及作用域样式均未变化时才能移交。 */
  private async prepareAppearance(current: BrowserCatalogSession, ordered: WebModulePayload[]): Promise<WebModulePayload[] | null> {
    if (current.bootstrap.snapshotId !== this.bootstrap.snapshotId) return null;
    const added = new Map(ordered.map((item) => [item.pluginId, item]));
    const retained: ModuleActivation[] = [];
    const changed = new Map<ModuleActivation, WebModulePayload>();
    for (const owner of current.activations) {
      const previous = owner.module;
      const next = added.get(previous.pluginId);
      const unchanged = next && previous.moduleSha256 === next.moduleSha256
        && previous.stylesheetSha256 === next.stylesheetSha256 && previous.contractSha256 === next.contractSha256;
      if (!unchanged || !next) {
        if (!previous.themeOnly) return null;
        continue;
      }
      if (previous.bundleStyleSha256 !== next.bundleStyleSha256) {
        if (!next.bundleStyleSha256 || !owner.style || owner.disposed) return null;
        changed.set(owner, next);
      } else if (previous.generationId !== next.generationId) {
        if (!previous.themeOnly) return null;
        continue;
      }
      retained.push(owner);
      added.delete(previous.pluginId);
    }
    if (![...added.values()].every((item) => item.themeOnly === true)) return null;
    // 任一新样式不可用时，让普通模块错误边界处理；候选链接不污染当前页面。
    try {
      for (const [owner, module] of changed) {
        verifyModuleDescriptor(module);
        const style = prepareBundleStyle(module);
        this.replacements.set(owner, { module, style });
        await style.ready;
      }
    } catch (error) {
      console.warn("[web-host] cannot update styles in place", error);
      this.discardStyles();
      return null;
    }
    this.retained = retained;
    return [...added.values()];
  }

  private discardStyles(): void {
    for (const { style } of this.replacements.values()) style.close();
    this.replacements.clear();
  }

  get appearanceOnly(): boolean { return this.retained !== null; }

  async activateModules(cached: Map<string, string>, current?: BrowserCatalogSession): Promise<void> {
    const all = activationOrder(this.bootstrap.modules);
    const ordered = (current && await this.prepareAppearance(current, all)) ?? all;
    // 两条提交路径共享校验和激活，预取失败也交给对应模块的错误边界。
    const preimported = new Map<string, Promise<LoadedModule>>();
    for (const module of ordered) {
      const imported = (async () => {
        const start = performance.now();
        verifyModuleDescriptor(module);
        const exports = await importModule(module, cached);
        return { exports, load_ms: Math.round(performance.now() - start) };
      })();
      imported.catch(() => undefined);
      preimported.set(module.pluginId, imported);
    }
    for (const module of ordered) {
      const imported = preimported.get(module.pluginId);
      if (imported) await this.activateModule(module, imported);
    }
    if (this.appearanceOnly) { this.admissionOpen = false; return; }
    this.flushInjections();
    this.rejectUnresolvedInjections();
    this.verifyContractUse();
    this.factoryConflicts = this.factories.seal();
    this.admissionOpen = false;
    this.data.warmWhenIdle();
  }

  renderRoot(host: HTMLElement): Disposer {
    this.requireOpen();
    disposeReverse(this.renderEffects);
    for (const owner of this.activations) if (!owner.disposed) owner.style?.apply();
    const root = this.mounts.get("web.root.v1");
    const entry = root ? this.sortedEntries(root)[0] : undefined;
    host.replaceChildren();
    if (!entry) {
      const wrap = document.createElement("main");
      wrap.className = "web-host-fallback";
      const card = document.createElement("div");
      card.className = "web-host-fallback-card";
      const empty = document.createElement("p");
      empty.className = this.errors.size ? "web-host-entry-error" : "web-host-empty";
      if (this.errors.size) empty.setAttribute("role", "alert");
      empty.textContent = this.errors.size
        ? `Web 界面加载失败：${[...this.errors.keys()].join("、")}`
        : "没有插件提供 Web 界面。";
      card.appendChild(empty);
      wrap.appendChild(card);
      host.appendChild(wrap);
      return () => host.replaceChildren();
    }
    const dispose = this.renderEntry(entry, host);
    this.showErrors();
    const close = once(() => { this.partialNotice?.remove(); dispose(); });
    this.renderEffects.push(close);
    return close;
  }

  private partialNotice?: HTMLElement;
  private factoryConflicts: string[] = [];
  private themeConflicts: string[] = [];
  private showErrors(): void {
    this.partialNotice?.remove();
    const messages = [...this.errors].map(([id, error]) => `${id}：${error.message}`);
    messages.push(...this.factoryConflicts, ...this.themeConflicts);
    if (!messages.length) return;
    const notice = document.createElement("div");
    this.partialNotice = notice;
    notice.className = "web-host-partial-error";
    notice.setAttribute("role", "alert");
    const text = document.createElement("p");
    text.className = "web-host-partial-error-text";
    text.textContent = `部分插件界面加载失败：${messages.join("；")}`;
    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.className = "web-host-stale-action";
    dismiss.textContent = "知道了";
    dismiss.onclick = () => notice.remove();
    notice.append(text, dismiss);
    document.body.appendChild(notice);
  }

  themes(): WebThemes[] {
    return [...(this.retained ?? []), ...this.activations].filter((owner) => !owner.disposed).map((owner) => owner.themes);
  }

  /** 纯配色变更不离开页面。未变化的页面继续拥有原来的代次与挂载。 */
  commitAppearance(current: BrowserCatalogSession): boolean {
    if (!this.retained) return false;
    current.requireOpen();
    current.themesApplied = false;
    for (const [owner, { module, style }] of this.replacements) {
      style.apply();
      owner.style!.close();
      owner.style = style;
      owner.module = module;
    }
    this.replacements.clear();
    for (const owner of [...current.activations].reverse()) {
      if (this.retained.includes(owner)) continue;
      current.errors.delete(owner.module.pluginId);
      owner.disposed = true;
      disposeReverse(owner.effects);
      current.activations.splice(current.activations.indexOf(owner), 1);
    }
    for (const owner of this.activations) {
      owner.themes.catalog = current;
      current.activations.push(owner);
    }
    this.activations.length = 0;
    this.close();
    for (const [id, error] of this.errors) current.errors.set(id, error);
    current.bootstrap = this.bootstrap;
    current.clearStale();
    current.applyThemes();
    current.showErrors();
    return true;
  }

  applyThemes(): void {
    this.requireOpen();
    activeThemeOwner = this.themeOwnerToken;
    this.themesApplied = true;
    this.syncThemes();
  }

  syncThemes(): void {
    if (!this.themesApplied || activeThemeOwner !== this.themeOwnerToken) return;
    const { families, overrides, conflicts } = resolveThemes(this.themes());
    this.themeConflicts = conflicts;
    setExternalThemeFamilies(families, { overrides, settled: true });
  }

  close(options: { keepThemes?: boolean } = {}): void {
    if (this.closed || this.closing) return;
    this.closing = true;
    this.admissionOpen = false;
    this.themesApplied = false;
    disposeReverse(this.renderEffects);
    for (const activation of [...this.activations].reverse()) {
      activation.disposed = true;
      disposeReverse(activation.effects);
    }
    this.discardStyles();
    this.retained = null;
    if (activeThemeOwner === this.themeOwnerToken && !options.keepThemes) {
      activeThemeOwner = null;
      // 页面卸载（pagehide）关闭会话不是卸载插件，不改写或删除首屏缓存（避免旧标签页清掉新标签页缓存）。
      setExternalThemeFamilies([], { settled: false, preserveSplash: true });
    }
    this.injections.length = 0;
    this.mounts.clear();
    this.clearStale();
    this.closed = true;
    this.closing = false;
  }

  private async activateModule(module: WebModulePayload, imported: Promise<LoadedModule>): Promise<void> {
    const telemetry = telemetryFor(module.pluginId);
    const op = telemetry.begin("plugin.activate");
    const activation: ModuleActivation = {
      telemetry,
      module,
      themes: new WebThemes(module.pluginId, () => activation.admitting && this.admissionOpen, this),
      effects: [],
      admitting: false,
      disposed: false,
    };
    activation.effects.push(telemetry.dispose, () => activation.themes.close());
    this.activations.push(activation);
    try {
      // 字节已在 activateModules 里统一校验过；这里不重复。
      if (module.stylesheetSha256 !== null) {
        activation.effects.push(installStyle(module));
      }
      if (module.bundleStyleSha256) {
        activation.style = prepareBundleStyle(module);
        activation.effects.push(() => activation.style?.close());
      }
      const [{ exports, load_ms }] = await Promise.all([imported, activation.style?.ready]);
      op.mark("loaded", { load_ms });
      if (typeof exports.activate !== "function") {
        throw new Error("web module does not export activate(ctx)");
      }
      activation.admitting = true;
      if (module.themeOnly && !isThemeCandidate(module)) throw new Error("纯配色模块不能声明挂载点和独立样式");
      const disposer = module.themeOnly
        ? exports.activate({ themes: activation.themes.registry })
        : exports.activate(this.contextFor(activation));
      activation.admitting = false;
      if (typeof disposer !== "function") {
        throw new Error("web module activate(ctx) must return a disposer");
      }
      if (!activation.effects.includes(disposer)) activation.effects.push(once(disposer));
      this.flushInjections();
      op.end();
    } catch (reason) {
      telemetry.captureError(reason, { action: "plugin.activate", op_id: op.id });
      op.end("failed");
      activation.admitting = false;
      activation.disposed = true;
      disposeReverse(activation.effects);
      this.removeOwner(activation);
      const error = asError(reason);
      console.error(`[web-host] failed to activate ${module.pluginId}`, error);
      this.errors.set(module.pluginId, error);
    }
  }

  private contextFor(owner: ModuleActivation): WebHostContextV1 {
    const keys = new Set<string>();
    const branding = this.branding;
    return {
      telemetry: owner.telemetry,
      factories: this.factories.scope(owner.module.pluginId, () => owner.admitting, () => owner.disposed, owner.effects),
      branding: {
        get assistantName() { return branding.current; },
        subscribe: (listener) => this.ownEffect(owner, branding.subscribe(listener)),
      },
      themes: owner.themes.registry,
      data: {
        resource: (key, load, options) => {
          if (owner.disposed) throw new Error("web module is disposed");
          if (keys.has(key)) throw new Error(`duplicate resource ${key}`);
          keys.add(key);
          const created = this.data.create(key, load, options);
          owner.effects.push(once(created.dispose));
          return created.resource;
        },
      },
      http: {
        request: (path, init) => this.request(owner, path, init),
        webSocketUrl: (path) => this.webSocketUrl(owner, path),
      },
      ui: {
        inject: (mountId, connect) => this.inject(owner, mountId, connect),
      },
      navigation: {
        guard: (guard) => this.ownEffect(owner, this.navigation.guard(guard)),
        request: (reason, go) => this.navigation.request(reason, go),
        onLeave: (listener) => this.ownEffect(owner, this.navigation.onLeave(listener)),
        expectCatalogChange: () => this.navigation.expectCatalogChange(),
        reveal: () => this.navigation.reveal(),
        onReveal: (listener) => this.ownEffect(owner, this.navigation.onReveal(listener)),
      },
    };
  }

  // 模块登记的守卫与监听随模块注销一起撤掉；模块自己先撤也只执行一次。
  private ownEffect(owner: ModuleActivation, dispose: Disposer): Disposer {
    if (owner.disposed) { dispose(); throw new Error("web module is disposed"); }
    const disposer = once(dispose);
    owner.effects.push(disposer);
    return disposer;
  }

  private async request(owner: ModuleActivation, path: string, init: RequestInit = {}): Promise<Response> {
    const start = performance.now();
    let response;
    try {
      response = await this.fetchModule(owner, path, init);
      return response;
    } finally {
      const duration = Math.round(performance.now() - start);
      if (!response?.ok || duration >= 1000) owner.telemetry.track("request", {
        action: "plugin.request", duration, at: Date.now() - duration, status: response?.status ?? 0,
      });
    }
  }

  private async fetchModule(owner: ModuleActivation, path: string, init: RequestInit): Promise<Response> {
    const readOnly = (init.method ?? "GET").toUpperCase() === "GET";
    if (this.staleCatalog && readOnly) return this.readCurrent(owner, path, init);
    const url = this.dashboardUrl(owner, path);
    const headers = new Headers(init.headers);
    headers.set("X-Akashic-Web-Snapshot", this.bootstrap.snapshotId);
    headers.set("X-Akashic-Web-Catalog", this.bootstrap.catalogId);
    headers.set("X-Akashic-Web-Module", owner.module.pluginId);
    headers.set("X-Akashic-Web-Generation", owner.module.generationId);
    headers.set("X-Akasic-CSRF", "1");
    const response = await fetch(`${url.pathname}${url.search}`, {...init, headers});
    if (!this.closed && response.headers.get("X-Akashic-Web-Stale") === "1") {
      if (!this.staleCatalog) {
        this.markStale();
        this.onStaleResponse();
      }
      if (readOnly) return this.readCurrent(owner, path, init);
    }
    return response;
  }

  private async readCurrent(owner: ModuleActivation, path: string, init: RequestInit): Promise<Response> {
    // 只读恢复必须仍由同一份已授权代码发起，不能替已卸载或已变更的模块执行。
    this.requireOpen();
    if (owner.disposed) throw new Error("设置界面已关闭");
    const response = await fetch("/api/chat/web-ui/bootstrap", {signal: init.signal, cache: "no-cache"});
    if (!response.ok) throw new Error(`设置界面正在更新或暂不可用（${response.status}）`);
    const next = parseBootstrap(await response.json());
    const module = next.modules.find(item => item.pluginId === owner.module.pluginId);
    if (!module || module.moduleSha256 !== owner.module.moduleSha256 || module.contractSha256 !== owner.module.contractSha256) {
      throw new WebCatalogStaleError("此设置界面已撤回或更换，请重新打开当前设置");
    }
    this.requireOpen();
    if (owner.disposed) throw new Error("设置界面已关闭");
    const url = new URL(path, window.location.origin);
    if (url.origin !== window.location.origin || !url.pathname.startsWith("/api/dashboard/")) throw new Error("设置请求不属于 Dashboard");
    const headers = new Headers(init.headers);
    headers.set("X-Akashic-Web-Snapshot", next.snapshotId);
    headers.set("X-Akashic-Web-Catalog", next.catalogId);
    headers.set("X-Akashic-Web-Module", module.pluginId);
    headers.set("X-Akashic-Web-Generation", module.generationId);
    headers.set("X-Akasic-CSRF", "1");
    const result = await fetch(`${url.pathname}${url.search}`, {...init, headers});
    const output = new Headers(result.headers);
    if (next.snapshotId !== this.bootstrap.snapshotId || next.catalogId !== this.bootstrap.catalogId) output.set("X-Akashic-Web-Rebound", "1");
    return new Response(result.body, {status: result.status, statusText: result.statusText, headers: output});
  }

  private webSocketUrl(owner: ModuleActivation, path: string): string {
    const url = this.dashboardUrl(owner, path);
    url.protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    url.hash = "";
    url.searchParams.set("__akashic_web_snapshot", this.bootstrap.snapshotId);
    url.searchParams.set("__akashic_web_catalog", this.bootstrap.catalogId);
    url.searchParams.set("__akashic_web_module", owner.module.pluginId);
    url.searchParams.set("__akashic_web_generation", owner.module.generationId);
    return url.toString();
  }

  private dashboardUrl(owner: ModuleActivation, path: string): URL {
    if (this.closed) throw new Error("web catalog session is closed");
    if (owner.disposed) throw new Error("web module is disposed");
    if (this.staleCatalog) throw new WebCatalogStaleError("界面刚更新过，这个操作没有发出。请刷新页面后再试。");
    const url = new URL(path, window.location.origin);
    if (url.origin !== window.location.origin || !url.pathname.startsWith("/api/dashboard/")) {
      throw new Error("web modules may only call their own dashboard API");
    }
    return url;
  }

  private inject(
    owner: ModuleActivation,
    mountId: string,
    connect: (mount: WebMountRegistration) => Disposer,
  ): Disposer {
    this.requireAdmission();
    if (!owner.admitting) throw new Error("web registration must be synchronous");
    requireMountId(mountId, "mount");
    if (typeof connect !== "function") throw new Error("mount injector must be a function");
    const injection: Injection = { mountId, owner, connect, connection: null };
    this.injections.push(injection);
    const dispose = once(() => {
      injection.connection?.();
      injection.connection = null;
      const index = this.injections.indexOf(injection);
      if (index >= 0) this.injections.splice(index, 1);
    });
    owner.effects.push(dispose);
    this.connectInjection(injection);
    return dispose;
  }

  private connectInjection(injection: Injection): void {
    if (injection.connection || injection.owner.disposed) return;
    const mount = this.mounts.get(injection.mountId);
    if (!mount) return;
    const previousAdmission = injection.owner.admitting;
    injection.owner.admitting = true;
    let disposer: Disposer;
    try {
      disposer = injection.connect({
        register: (entry) => this.registerEntry(injection.owner, mount, entry),
      });
    } finally {
      injection.owner.admitting = previousAdmission;
    }
    if (typeof disposer !== "function") {
      throw new Error(`mount injector ${injection.mountId} must return a disposer`);
    }
    injection.connection = injection.owner.effects.includes(disposer) ? disposer : once(disposer);
  }

  private flushInjections(): void {
    let connected = -1;
    while (connected !== this.connectedInjectionCount()) {
      connected = this.connectedInjectionCount();
      for (const injection of [...this.injections]) {
        try {
          this.connectInjection(injection);
        } catch (reason) {
          injection.owner.disposed = true;
          disposeReverse(injection.owner.effects);
          this.removeOwner(injection.owner);
          this.errors.set(injection.owner.module.pluginId, asError(reason));
        }
      }
    }
  }

  private connectedInjectionCount(): number {
    return this.injections.filter((item) => item.connection !== null).length;
  }

  private rejectUnresolvedInjections(): void {
    for (const injection of [...this.injections]) {
      if (injection.connection !== null || injection.owner.disposed) continue;
      injection.owner.disposed = true;
      disposeReverse(injection.owner.effects);
      this.removeOwner(injection.owner);
      this.errors.set(
        injection.owner.module.pluginId,
        new Error(`mount is unavailable: ${injection.mountId}`),
      );
    }
  }

  private verifyContractUse(): void {
    for (const owner of this.activations) {
      if (owner.disposed) continue;
      // 同一 list mount 可以登记多个 entry；依赖描述的是 mount 集合。
      const requires = [...new Set(this.injections
        .filter((item) => item.owner === owner)
        .map((item) => item.mountId))].sort();
      const provides = [...this.mounts.values()]
        .filter((mount) => mount.parentEntry?.owner === owner)
        .map((mount) => mount.id)
        .sort();
      if (sameStrings(requires, [...owner.module.requires].sort())
        && sameStrings(provides, [...owner.module.provides].sort())) continue;
      owner.disposed = true;
      disposeReverse(owner.effects);
      this.removeOwner(owner);
      this.errors.set(
        owner.module.pluginId,
        new Error("web module contract does not match its declared mounts"),
      );
    }
  }

  private registerEntry(owner: ModuleActivation, mount: MountNode, raw: WebEntry): Disposer {
    this.requireAdmission();
    if (!owner.admitting) throw new Error("web registration must be synchronous");
    if (!raw || typeof raw !== "object") throw new Error("mount entry must be an object");
    requireEntryId(raw.id);
    if (raw.render !== undefined && typeof raw.render !== "function") {
      throw new Error(`entry ${raw.id} has invalid render`);
    }
    if (mount.entries.has(raw.id)) throw new Error(`duplicate entry ${mount.id}:${raw.id}`);
    if (mount.cardinality === "single" && mount.entries.size > 0) {
      throw new Error(`single mount ${mount.id} already has an entry`);
    }
    if (raw.order !== undefined && !Number.isFinite(raw.order)) {
      throw new Error(`entry ${raw.id} has invalid order`);
    }
    if (raw.children !== undefined && !Array.isArray(raw.children)) {
      throw new Error(`entry ${raw.id} children must be an array`);
    }
    const definitions = raw.children ?? [];
    const childIds = new Set<string>();
    for (const child of definitions) {
      if (!child || typeof child !== "object") throw new Error("child mount must be an object");
      requireMountId(child.id, "child mount");
      if (child.cardinality !== "single" && child.cardinality !== "list") {
        throw new Error(`mount ${child.id} has invalid cardinality`);
      }
      if (childIds.has(child.id) || this.mounts.has(child.id)) {
        throw new Error(`duplicate mount ${child.id}`);
      }
      childIds.add(child.id);
    }
    const childMountIds: string[] = [];
    const mounted: MountedEntry = { slot: mount.id, entry: raw, owner, childMountIds };
    for (const child of definitions) {
      this.mounts.set(child.id, {
        id: child.id,
        cardinality: child.cardinality,
        parentEntry: mounted,
        entries: new Map(),
      });
      childMountIds.push(child.id);
    }
    mount.entries.set(raw.id, mounted);
    const dispose = once(() => this.removeEntry(mount, mounted));
    owner.effects.push(dispose);
    return dispose;
  }

  private removeEntry(mount: MountNode, mounted: MountedEntry): void {
    for (const mountId of [...mounted.childMountIds].reverse()) {
      this.removeMount(mountId);
    }
    if (mount.entries.get(mounted.entry.id) === mounted) {
      mount.entries.delete(mounted.entry.id);
    }
  }

  private removeMount(mountId: string): void {
    const mount = this.mounts.get(mountId);
    if (!mount) return;
    for (const entry of [...mount.entries.values()].reverse()) this.removeEntry(mount, entry);
    this.mounts.delete(mountId);
    for (const injection of [...this.injections]) {
      if (injection.mountId === mountId) {
        injection.connection?.();
        injection.connection = null;
      }
    }
  }

  private removeOwner(owner: ModuleActivation): void {
    for (const mount of [...this.mounts.values()]) {
      for (const entry of [...mount.entries.values()]) {
        if (entry.owner === owner) this.removeEntry(mount, entry);
      }
    }
  }

  private sortedEntries(mount: MountNode): MountedEntry[] {
    return [...mount.entries.values()].sort((left, right) =>
      (left.entry.order ?? 0) - (right.entry.order ?? 0)
      || left.entry.id.localeCompare(right.entry.id),
    );
  }

  // 子挂载失败时通知父插件：props 里的回调是父插件给的，只有它能撤销。
  private renderEntry(
    mounted: MountedEntry, host: HTMLElement, props?: unknown, options?: WebChildRenderOptions,
  ): Disposer {
    if (!mounted.entry.render) throw new Error(`entry ${mounted.entry.id} cannot be rendered`);
    const releaseStyle = installEntryStyle(mounted, host);
    const childIds = new Set(mounted.childMountIds);
    const childRenderEffects: Disposer[] = [];
    const trackChildEffect = (dispose: Disposer): Disposer => {
      const tracked = once(() => {
        dispose();
        const index = childRenderEffects.indexOf(tracked);
        if (index >= 0) childRenderEffects.splice(index, 1);
      });
      childRenderEffects.push(tracked);
      return tracked;
    };
    const view: WebEntryView = {
      child: (mountId) => {
        if (!childIds.has(mountId)) throw new Error(`entry does not own mount ${mountId}`);
        const mount = this.mounts.get(mountId);
        if (!mount) throw new Error(`mount is unavailable: ${mountId}`);
        const entries = this.sortedEntries(mount);
        return {
          entries: entries.map((item) => item.entry),
          render: (entryId, target, childProps, options) => {
            const child = entries.find((item) => item.entry.id === entryId);
            if (!child) throw new Error(`entry is unavailable: ${mountId}:${entryId}`);
            target.replaceChildren();
            return trackChildEffect(this.renderEntry(child, target, childProps, options));
          },
          style: (entryId, target) => {
            const child = entries.find((item) => item.entry.id === entryId);
            if (!child) throw new Error(`entry is unavailable: ${mountId}:${entryId}`);
            return trackChildEffect(installEntryStyle(child, target));
          },
        };
      },
    };
    const { slot, owner: { module, telemetry } } = mounted;
    const entryId = mounted.entry.id;
    const identity = { pluginId: module.pluginId, slot, entryId };
    owners.set(host, identity);
    const op = telemetry.begin("plugin.render", { slot, entry_id: entryId });
    let pluginDispose: void | Disposer;
    try {
      pluginDispose = mounted.entry.render(host, view, props);
      if (pluginDispose !== undefined && typeof pluginDispose !== "function") {
        throw new Error(`entry ${mounted.entry.id} render returned an invalid disposer`);
      }
      op.end();
    } catch (reason) {
      telemetry.captureError(reason, { action: "plugin.render", op_id: op.id, slot });
      op.end("failed");
      host.replaceChildren();
      const error = document.createElement("p");
      error.className = "web-host-entry-error";
      error.setAttribute("role", "alert");
      error.textContent = `界面模块加载失败：${asError(reason).message}`;
      host.appendChild(error);
      pluginDispose = undefined;
      options?.onError?.(asError(reason));
    }
    return once(() => {
      if (owners.get(host) === identity) owners.delete(host);
      disposeReverse(childRenderEffects);
      pluginDispose?.();
      host.replaceChildren();
      releaseStyle();
    });
  }

  private requireAdmission(): void {
    this.requireOpen();
    if (!this.admissionOpen) throw new Error("web mount admission is closed");
  }

  private requireOpen(): void {
    if (this.closed || this.closing) throw new Error("web catalog session is closed");
  }
}

function installEntryStyle(mounted: MountedEntry, host: HTMLElement): Disposer {
  const entryId = mounted.entry.id;
  const moduleId = mounted.owner.module.pluginId;
  const styleScope = styleScopeId(mounted.owner.module);
  if (host.hasAttribute("data-akashic-style")) {
    throw new Error("entry host already has a stylesheet owner");
  }
  host.dataset.akashicEntry = entryId;
  host.dataset.akashicModule = moduleId;
  host.dataset.akashicStyle = styleScope;
  return once(() => {
    if (host.dataset.akashicEntry === entryId) delete host.dataset.akashicEntry;
    if (host.dataset.akashicModule === moduleId) delete host.dataset.akashicModule;
    if (host.dataset.akashicStyle === styleScope) delete host.dataset.akashicStyle;
  });
}

export async function startWebHost(host: HTMLElement): Promise<WebHostSession> {
  const preloads = preloadHostModules();
  // 运行时下载与目录读取彼此独立；插件执行仍等共享运行时发布完成。
  const runtimeReady = import("./design/runtime").then((runtime) => runtime.exposeRuntime());
  const cached = loadCachedDigests();
  const navigation = new WebNavigation();
  const branding = new BrandingStore("Akashic");
  const open = async (applyBranding = false): Promise<BrowserCatalogSession> => {
    // 消费 index.html 内联脚本的预热请求（一次性钩子，取走即删；重试与无钩子的
    // 夹具/桌面页面自行 fetch）。响应体只读一次，不能共享已消费的 Response。
    const windowWithPrefetch = window as { __akashicWebUiBootstrap?: Promise<Response> };
    const prefetched = windowWithPrefetch.__akashicWebUiBootstrap;
    delete windowWithPrefetch.__akashicWebUiBootstrap;
    const [, response] = await Promise.all([
      runtimeReady,
      prefetched ?? fetch("/api/chat/web-ui/bootstrap", {headers: {Accept: "application/json"}, cache: "no-cache"}),
    ]);
    if (response.status === 401) throw new WebHostUnauthorizedError();
    if (!response.ok) throw new Error(`界面目录暂时不可用（${response.status}）`);
    const bootstrap = parseBootstrap(await response.json());
    if (bootstrap.hostProtocolVersion > SUPPORTED_HOST_PROTOCOL_VERSION) {
      const marker = `${SUPPORTED_HOST_PROTOCOL_VERSION}->${bootstrap.hostProtocolVersion}`;
      const reloadKey = "akashic.web-host.protocol-reload";
      let alreadyReloaded = false;
      try { alreadyReloaded = sessionStorage.getItem(reloadKey) === marker; } catch { /* ignore */ }
      if (!alreadyReloaded) {
        const triggerReload = (): void => {
          try { sessionStorage.setItem(reloadKey, marker); } catch { /* ignore */ }
          window.location.reload();
        };
        // 热更新期间走导航守卫（如新手引导未完成时延后刷新）；仅获准真正刷新时再落盘 marker。
        if (!applyBranding) {
          void navigation.request("catalog", triggerReload);
        } else {
          triggerReload();
        }
        throw new Error("宿主前端版本已更新，正在刷新页面");
      }
      throw new Error(`当前页面宿主协议版本（v${SUPPORTED_HOST_PROTOCOL_VERSION}）低于服务端要求（v${bootstrap.hostProtocolVersion}），请强制刷新页面`);
    }
    try { sessionStorage.removeItem("akashic.web-host.protocol-reload"); } catch { /* ignore */ }
    if (applyBranding) branding.set(bootstrap.assistantName);
    const next = new BrowserCatalogSession(bootstrap, navigation, branding, () => {
      // 仅当前目录的首次过期响应触发核对，换代仍由导航守卫决定。
      if (session === next) void check(true);
    });
    try {
      await next.activateModules(cached, applyBranding ? undefined : session);
      rememberCatalogDigests(next.bootstrap);
      // 经内联字节激活的模块还没有 URL 缓存;空闲时补齐,不占用启动关键路径。
      const missed = next.bootstrap.modules.filter(
        (module) => cached.get(module.pluginId) !== module.moduleSha256,
      );
      if (missed.length && !next.errors.size) warmModuleCache(missed);
      return next;
    }
    catch (error) { next.close(); throw error; }
  };
  let session: BrowserCatalogSession;
  function commitContext() {
    const { catalogId, snapshotId, modules } = session.bootstrap;
    host.dataset.akashicCatalog = catalogId;
    pageContext.catalog_id = catalogId;
    pageContext.epoch = snapshotId;
    const chat = modules.find((item) => item.pluginId === "conversation-ui" || item.pluginId.startsWith("conversation-ui@"));
    if (chat) pageContext.chat_build = chat.moduleSha256.slice(0, 12);
    else delete pageContext.chat_build;
  }
  try { session = await open(true); }
  finally { for (const link of preloads) link.remove(); }
  session.applyThemes();
  session.renderRoot(host);
  commitContext();
  let closed = false;
  let checking = false;
  // 核对进行中又来了触发（如关闭设置）：当前这次可能读的是旧目录，结束后补查一次。
  let pending = false;
  let timer: number | undefined;
  let idleTimer: number | undefined;
  let attempts = 0;
  let sawChange = false;
  const clearFastPoll = (): void => {
    if (timer !== undefined) {
      window.clearInterval(timer);
      timer = undefined;
    }
  };
  const notice = document.createElement("div");
  notice.className = "web-host-stale";
  notice.setAttribute("role", "status");
  const message = document.createElement("span");
  const retry = document.createElement("button");
  retry.type = "button";
  retry.className = "web-host-stale-action";
  retry.textContent = "重新核对";
  let unauthorized = false;
  notice.append(message, retry);
  const show = (text: string, signIn = false): void => {
    unauthorized = signIn;
    message.textContent = text;
    retry.textContent = signIn ? "重新登录" : "重新核对";
    if (!notice.isConnected) document.body.prepend(notice);
  };
  const check = async (silent = false): Promise<void> => {
    if (closed) return;
    if (checking) { pending = true; return; }
    checking = true;
    try {
      const state = await session.checkCurrent();
      if (state === "current") { if (sawChange || unauthorized) { unauthorized = false; clearFastPoll(); notice.remove(); } return; }
      if (state === "updating") return;
      sawChange = true;
      const next = await open(false);
      if (closed) { next.close(); return; }
      let applied = false;
      let available = true;
      const go = (): void => {
        if (closed || applied) return;
        if (!available) { window.setTimeout(() => void check(), 0); return; }
        applied = true;
        branding.set(next.bootstrap.assistantName);
        if (!next.commitAppearance(session)) {
          session.close({ keepThemes: true });
          session = next;
          session.applyThemes();
          session.renderRoot(host);
        }
        commitContext();
        clearFastPoll(); notice.remove();
      };
      // 仅在正式目录稳定后更换宿主；保留路由与非敏感回执，不重载浏览器。
      // 拦下换代的一方调 wait() 表示自己会在就绪后调 go()（如安装进行中的引导），这时不弹“暂时阻止切换”。
      if (next.appearanceOnly) { go(); return; }
      const outcome = navigation.request("catalog", go);
      if (!applied) { available = false; next.close(); if (outcome !== "deferred") show("界面已更新，当前页面暂时阻止切换。请等待原操作结果或处理页面提示，再重新核对。"); }
    } catch (error) {
      if (closed) return;
      if (error instanceof WebHostUnauthorizedError) {
        clearFastPoll();
        window.clearInterval(idleTimer);
        show(error.message, true);
      } else if (!silent) {
        show(error instanceof Error ? error.message : String(error));
      }
    }
    finally {
      checking = false;
      if (pending && !closed) { pending = false; void check(); }
    }
  };
  const submitted = (): void => {
    clearFastPoll(); attempts = 0; sawChange = false;
    timer = window.setInterval(() => {
      attempts += 1;
      void check();
      if (attempts >= 60) { clearFastPoll(); show("自动核对已结束；操作不因此取消。请点击重新核对查看实际结果。"); }
    }, 500);
  };
  const focus = (): void => { void check(); };
  // 持续聚焦的标签页也需要在后台（例如 Agent 通过 self CLI 改名）完成换代后同步名称与目录。
  idleTimer = window.setInterval(() => {
    if (!closed && !unauthorized && timer === undefined && document.visibilityState === "visible") {
      void check(true);
    }
  }, 4000);
  retry.onclick = () => {
    if (unauthorized) {
      window.location.assign(loginRedirectUrl());
      return;
    }
    submitted();
    sawChange = true;
  };
  const stopSubmitted = navigation.onCatalogChangeExpected(submitted);
  // 设置面板里的未保存修改会暂缓更换目录；面板关上就立即再核对一次，不必等窗口重新获得焦点。
  const stopReveal = navigation.onReveal(focus);
  window.addEventListener("focus", focus);
  document.addEventListener("visibilitychange", focus);
  return {close: once(() => {
    closed = true; clearFastPoll(); window.clearInterval(idleTimer); notice.remove();
    stopSubmitted(); stopReveal();
    window.removeEventListener("focus", focus);
    document.removeEventListener("visibilitychange", focus);
    session.close();
  })};
}

function requireMountId(value: string, label: string): void {
  if (typeof value !== "string" || !/^[a-z][a-z0-9.-]*\.v[1-9][0-9]*$/.test(value)) {
    throw new Error(`${label} id is invalid: ${String(value)}`);
  }
}

function requireEntryId(value: string): void {
  if (typeof value !== "string" || !/^[a-z][a-z0-9.-]*$/.test(value)) {
    throw new Error(`entry id is invalid: ${String(value)}`);
  }
}

function asError(reason: unknown): Error {
  return reason instanceof Error ? reason : new Error(String(reason));
}
