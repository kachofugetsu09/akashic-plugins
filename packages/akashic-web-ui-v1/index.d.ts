/** 领域合同包在此声明可注入的有版本组件。宿主不依赖具体应用。 */
export interface WebFactories {}

import type { ComponentType, MouseEvent, ReactNode } from "react";

export type WebUiDisposer = () => void;
export type WebMountCardinality = "single" | "list";

/** 明暗偏好：固定亮、固定暗，或随系统外观切换。 */
export type ThemeMode = "light" | "dark" | "system";

export interface ThemeDefinition {
  readonly id: string;
  readonly label: string;
  readonly family: string;
  readonly status: "stable" | "experimental";
  readonly colorScheme: "light" | "dark";
  readonly material: Readonly<Record<string, string>>;
}

/** 外部插件提交的单面主题定义；domain 与 chart 可省略或按角色覆写，其余沿用同明暗默认色。 */
export interface ThemeDefinitionInput {
  readonly id: string;
  readonly label: string;
  readonly family: string;
  readonly status?: "stable" | "experimental";
  readonly colorScheme: "light" | "dark";
  readonly material: Readonly<Record<string, string>>;
  readonly domain?: Readonly<Record<string, string>>;
  readonly chart?: Readonly<Record<string, string>>;
}

/** 一套配色：同一组色相关系下的一个亮色主题和一个暗色主题。 */
export interface ThemeFamily {
  readonly id: string;
  readonly label: string;
  readonly light: ThemeDefinition;
  readonly dark: ThemeDefinition;
}

/** 供外部插件登记的一套完整配色（亮暗成对）。 */
export interface ThemeFamilyRegistration {
  readonly id: string;
  readonly label: string;
  readonly light: ThemeDefinitionInput;
  readonly dark: ThemeDefinitionInput;
}

export interface ThemeSelection {
  readonly requestedThemeId: string;
  readonly effectiveThemeId: string;
  readonly family: string;
  readonly mode: ThemeMode;
  readonly unavailable: boolean;
}

export function currentTheme(): ThemeDefinition;
export function subscribeTheme(listener: () => void): WebUiDisposer;
export function themes(): readonly ThemeDefinition[];
/** 在当前配色里切换亮与暗。 */
export function cycleTheme(): ThemeSelection;
export function themeFamilies(): readonly ThemeFamily[];
export function themeSelection(): ThemeSelection;
export function setThemePreference(familyId: string, mode: ThemeMode): ThemeSelection;
export function useTheme(): ThemeDefinition;
export function useThemeFamilies(): readonly ThemeFamily[];
export function useThemeSelection(): ThemeSelection;

export interface MaterialButtonProps {
  children: ReactNode;
  variant?: "filled" | "tonal" | "outlined" | "text" | "danger";
  disabled?: boolean;
  loading?: boolean;
  className?: string;
  type?: "button" | "submit" | "reset";
  onClick?: (event: MouseEvent<HTMLElement>) => void;
}

export interface MaterialIconButtonProps {
  children: ReactNode;
  variant?: "filled" | "tonal" | "standard" | "danger";
  disabled?: boolean;
  className?: string;
  label: string;
  onClick?: (event: MouseEvent<HTMLElement>) => void;
}

export interface MaterialFilterChipProps {
  children: ReactNode;
  selected?: boolean;
  disabled?: boolean;
  className?: string;
  onClick?: (event: MouseEvent<HTMLElement>) => void;
}

export const MaterialButton: ComponentType<MaterialButtonProps>;
export const MaterialIconButton: ComponentType<MaterialIconButtonProps>;
export const MaterialFilterChip: ComponentType<MaterialFilterChipProps>;

/** The one definition of a foreground overlay: modal or open dialogs, dialog and menu roles. */
export const overlaySelector: string;
/** Topmost overlay actually visible in `doc`; hidden placeholders do not count. */
export function foregroundOverlay(doc?: Document): HTMLElement | null;

export interface WebMountDefinition {
  id: string;
  cardinality: WebMountCardinality;
}

export interface WebEntry {
  id: string;
  order?: number;
  children?: WebMountDefinition[];
  render?(host: HTMLElement, view: WebEntryView, props?: unknown): void | WebUiDisposer;
  [key: string]: unknown;
}

export interface WebChildRenderOptions {
  onError?(error: Error): void;
}

export interface WebMountView {
  readonly entries: readonly WebEntry[];
  /**
   * Render one child entry into a parent-owned host. When the child's render throws, the host shows
   * the error in `host` and calls `options.onError`, so the parent can revoke what it handed over in `props`.
   */
  render(entryId: string, host: HTMLElement, props?: unknown, options?: WebChildRenderOptions): WebUiDisposer;
  /** Apply the entry owner's isolated stylesheet to a parent-owned child host. */
  style(entryId: string, host: HTMLElement): WebUiDisposer;
}

export interface WebEntryView {
  child(mountId: string): WebMountView;
}

export interface WebMountRegistration {
  register(entry: WebEntry): WebUiDisposer;
}

export interface WebResourceOptions {
  /** The host reads it once while idle after startup, so the first page open already has a value. */
  warm?: boolean;
}

export interface WebRefreshOptions {
  /**
   * Start a new read instead of joining one already in flight. Use it after a write: a read that began
   * before the write could return the old state. Superseded reads never replace `current`.
   */
  fresh?: boolean;
}

/**
 * Data owned by a web module rather than by one rendered page: create it in `activate(ctx)`,
 * read `current` synchronously in `render`, and call `refresh()` to revalidate in the background.
 * Values are kept in memory only; a read whose JSON equals the current value keeps the old object and does not notify.
 */
export interface WebResource<T> {
  /** Last successful value; undefined before the first read. */
  readonly current: T | undefined;
  /** Error of the latest failed read; cleared by the next success. `current` keeps the previous value. */
  readonly error: Error | undefined;
  /** Notified when `current` or `error` changes. */
  subscribe(listener: () => void): WebUiDisposer;
  /** Joins a read already in flight unless `fresh`; `current` keeps its value until a read succeeds. */
  refresh(options?: WebRefreshOptions): Promise<T>;
  /** Accept a value the module already holds (for example a write's response); it supersedes reads in flight. */
  set(value: T): void;
}

/**
 * Page-wide DOM conventions owned by the Web Host:
 * - `data-akashic-own-selection` on a subtree root: the subtree paints its own `::selection`, so the
 *   host's page-wide selection colors skip it.
 */
export type WebHostDomAttribute = "data-akashic-own-selection";

/** "catalog": the host is about to swap in a newer plugin catalog; "page": a shell page or settings section change. */
export type WebNavigationReason = "catalog" | "page";

export interface WebNavigationRequest {
  readonly reason: WebNavigationReason;
  /** Runs the navigation. A guard that held it may call this later, for example after the user confirms leaving. */
  readonly go: () => void;
  /** True once an earlier guard held this navigation. */
  readonly held: boolean;
  /** Stop this navigation for now. `resume: true` promises this guard calls `go()` itself once ready, so the host shows no notice. */
  hold(options?: { resume?: boolean }): void;
}

/** "proceeded": `go` already ran; "held": a guard stopped it; "deferred": a guard will call `go` itself. */
export type WebNavigationOutcome = "proceeded" | "held" | "deferred";

export interface WebBranding {
  readonly assistantName: string;
  subscribe(listener: () => void): WebUiDisposer;
}

/** 只覆盖已有主题的公开颜色角色。目标未安装时休眠，优先级高的同名角色胜出。 */
export interface ThemeOverride {
  readonly themeId: string;
  readonly priority: number;
  readonly material?: Readonly<Record<string, string>>;
  readonly domain?: Readonly<Record<string, string>>;
  readonly chart?: Readonly<Record<string, string>>;
}

export interface WebThemeRegistry {
  override(patch: ThemeOverride): WebUiDisposer;
  /** Register one paired light/dark theme family for the lifetime of this web module. */
  register(family: ThemeFamilyRegistration): WebUiDisposer;
}

export interface WebFactoryReader {
  has(name: keyof WebFactories): boolean;
  /** 目录激活结束后按版本取实现。缺失时抛出含调用方和组件名的错误。 */
  get<K extends keyof WebFactories>(name: K): WebFactories[K];
}

export interface WebFactoryRegistry extends WebFactoryReader {
  /** 仅在 activate 内登记，随模块卸载。0 为默认，正整数越大越优先。最高分并列时报告冲突并退回唯一默认值。 */
  provide<K extends keyof WebFactories>(name: K, value: WebFactories[K], priority?: number): void;
}

/** Performance diagnostics only. Use stable labels, never message text or request bodies. */
export type WebDimensions = Record<string, string | number | boolean | undefined>;
export interface WebOperation {
  readonly id: string;
  mark(stage: string, extra?: WebDimensions): void;
  end(outcome?: string, extra?: WebDimensions): void;
}
/** 行为事实只传稳定 ID、枚举和数值，不含正文或选区内容。 */
export interface WebUsageEvent extends WebDimensions {
  kind: "view" | "use" | "inspect" | "control";
  session_id: string;
  message_id?: string;
  message_seq?: number;
  action?: string;
}
export interface WebTelemetry {
  /** 与 performance.now() 同一时间基准。 */
  readonly lastInputAt?: number;
  usage?(event: WebUsageEvent): void;
  onUsageLeave?(settle: () => void): () => void;
  begin(action: string, dims?: WebDimensions): WebOperation;
  track(name: string, props?: WebDimensions): void;
  captureError(error: unknown, ctx?: WebDimensions): void;
  flushNow(): void;
}

export interface WebHostContextV1 {
  readonly telemetry?: WebTelemetry;
  readonly factories: WebFactoryRegistry;
  readonly branding: WebBranding;
  readonly themes: WebThemeRegistry;
  readonly navigation: {
    /** Consulted before every page change and catalog swap; removed with the module. */
    guard(guard: (request: WebNavigationRequest) => void): WebUiDisposer;
    /** Ask every guard, then run `go` unless one held it. */
    request(reason: WebNavigationReason, go: () => void): WebNavigationOutcome;
    /** Called once a navigation passed every guard, right before `go` runs; removed with the module. */
    onLeave(listener: (reason: WebNavigationReason) => void): WebUiDisposer;
    /** A configuration or install was submitted: the plugin catalog may change soon, so the host re-checks it. */
    expectCatalogChange(): void;
    /** An overlay covering the pages closed: pages beneath it are visible again and may re-read their data. */
    reveal(): void;
    onReveal(listener: () => void): WebUiDisposer;
  };
  readonly data: {
    /** `key` is unique within the module; `load` receives a signal aborted when the module is disposed. */
    resource<T>(key: string, load: (signal: AbortSignal) => Promise<T>, options?: WebResourceOptions): WebResource<T>;
  };
  readonly http: {
    /**
     * X-Akashic-Web-Stale: 1 means the request was rejected. Only GET may be retried
     * against a new catalog (X-Akashic-Web-Rebound: 1), with unchanged code and contract.
     * This does not rebind writes or sockets. A withdrawn or changed module, or a write
     * blocked by a stale catalog, rejects with error.name === "WebCatalogStaleError".
     */
    request(path: string, init?: RequestInit): Promise<Response>;
    /**
     * Build an exact-generation URL. Handle both headers above before connecting and catch
     * synchronous WebCatalogStaleError even after a successful read (catalog change race).
     */
    webSocketUrl(path: string): string;
  };
  readonly ui: {
    inject(
      mountId: string,
      connect: (mount: WebMountRegistration) => WebUiDisposer,
    ): WebUiDisposer;
  };
}
