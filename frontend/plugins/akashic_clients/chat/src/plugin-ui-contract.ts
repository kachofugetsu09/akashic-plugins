import type {
  ChatKernelDisposer,
  ChatPluginRuntimeContext,
  ComposerControls,
  ComposerSuggestProvider,
  DestinationControls,
  DestinationForm,
  HeaderMetaControls,
  MessageMenuControls,
  MessageMetaControls,
  NavigationControls,
  NavigationDestinationView,
  NavigationDestinationsProvider,
  NavigationFormControls,
  NavigationGroupView,
  NavigationGroupsProvider,
  PluginUiDefinition,
  PluginUiHostContext,
  PluginUiMountSlotName,
  PluginUiSlotName,
  ScopeFieldControls,
  ScopeMetaProvider,
  SidebarPanelControls,
  SidebarPanelProvider,
  ToolIconProvider,
  ToolSummaryProvider,
} from "@akashic/chat-ui-v1";

export interface PluginUiCatalog {
  catalogRevision: string;
  updating: boolean;
  error?: string;
  plugins: PluginUiCatalogItem[];
}

export interface PluginUiCatalogItem {
  id: string;
  revision: string;
  moduleUrl: string;
  stylesheetUrl?: string;
  slots: PluginUiSlotName[];
  clientKernel?: boolean;
}
const SLOT_NAMES = new Set<PluginUiSlotName>([
  "turn.before_reasoning",
  "turn.after_answer",
  "message.actions",
  "message.meta",
  "drawer.panel",
  "tool.icon",
  "tool.result",
  "tool.summary",
  "message.attachment",
  "message.part",
  "chat.notice",
  "header.end",
  "header.meta",
  "composer.toolbar",
  "composer.status",
  "composer.suggest",
  "scope.fields",
  "scope.badge",
  "scope.meta",
  "navigation.groups",
  "navigation.destinations",
  "sidebar.panels",
]);

export function parseWebPluginCatalog(value: unknown): PluginUiCatalog {
  const raw = requireRecord(value, "plugin catalog");
  const revision = requireString(raw.catalog_revision, "catalog_revision");
  if (!/^[0-9a-f]{64}$/.test(revision)) throw new Error("插件目录版本无效");
  const rawItems = raw.items;
  if (!Array.isArray(rawItems)) throw new Error("插件目录列表无效");
  const plugins = rawItems.map((value, index) => {
    const item = requireRecord(value, `plugins[${index}]`);
    const id = requireString(item.id, `plugins[${index}].id`);
    const pluginRevision = requireString(item.revision, `plugins[${index}].revision`);
    const moduleSha256 = requireDigest(item.module_sha256, `plugins[${index}].module_sha256`);
    const stylesheetSha256 = item.stylesheet_sha256 === null
      ? undefined
      : requireDigest(item.stylesheet_sha256, `plugins[${index}].stylesheet_sha256`);
    const bundleSha256 = typeof item.bundle_sha256 === "string" && /^[0-9a-f]{64}$/.test(item.bundle_sha256)
      ? item.bundle_sha256
      : undefined;
    const modulePath = typeof item.module_path === "string" && item.module_path ? item.module_path : undefined;
    const stylesheetPath = typeof item.stylesheet_path === "string" && item.stylesheet_path ? item.stylesheet_path : undefined;
    const hasFiles = item.has_files === true && Boolean(bundleSha256 && modulePath);
    const slots = requireSlots(item.slots, index);
    const clientKernel = item.client_kernel === true;
    return {
      id,
      revision: pluginRevision,
      moduleUrl: hasFiles
        ? webPluginFileUrl(id, pluginRevision, bundleSha256!, modulePath!)
        : webPluginAssetUrl(id, pluginRevision, "module", moduleSha256),
      stylesheetUrl: stylesheetSha256
        ? (hasFiles && stylesheetPath
          ? webPluginFileUrl(id, pluginRevision, bundleSha256!, stylesheetPath)
          : webPluginAssetUrl(id, pluginRevision, "stylesheet", stylesheetSha256))
        : undefined,
      slots,
      clientKernel,
    } satisfies PluginUiCatalogItem;
  });
  if (new Set(plugins.map((plugin) => plugin.id)).size !== plugins.length) {
    throw new Error("插件目录包含重复 ID");
  }
  return { catalogRevision: revision, updating: false, plugins };
}

function webPluginFileUrl(
  pluginId: string,
  pluginRevision: string,
  bundleSha256: string,
  relPath: string,
): string {
  const safePath = relPath.split("/").map((seg) => encodeURIComponent(seg)).join("/");
  return `/api/chat/plugin-ui/files/${encodeURIComponent(pluginId)}/${encodeURIComponent(pluginRevision)}/${bundleSha256}/${safePath}`;
}

function webPluginAssetUrl(
  pluginId: string,
  pluginRevision: string,
  kind: "module" | "stylesheet",
  sha256: string,
): string {
  const query = new URLSearchParams({ plugin_id: pluginId, plugin_revision: pluginRevision, kind, sha256 });
  // 远端对 asset URL 发 immutable 年缓存；dev 下插件资源可能被本地中间件替换，
  // 需要让 URL 每次加载都不同，否则浏览器直接命中远端旧缓存、本地改动不可见。
  if (import.meta.env.DEV) query.set("_dev", String(Date.now()));
  return `/api/chat/plugin-ui/asset?${query}`;
}

export function requireRecord(value: unknown, label: string): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error(`${label} 无效`);
  return value as Record<string, unknown>;
}

function requireString(value: unknown, label: string): string {
  if (typeof value !== "string" || !value) throw new Error(`${label} 无效`);
  return value;
}

function requireDigest(value: unknown, label: string): string {
  const digest = requireString(value, label);
  if (!/^[0-9a-f]{64}$/.test(digest)) throw new Error(`${label} 无效`);
  return digest;
}

function requireSlots(
  value: unknown,
  pluginIndex: number,
): PluginUiSlotName[] {
  if (!Array.isArray(value)) throw new Error(`plugins[${pluginIndex}].slots 无效`);
  return value.flatMap((slot, slotIndex) => {
    if (typeof slot !== "string") throw new Error(`plugins[${pluginIndex}].slots[${slotIndex}] 无效`);
    // 服务端比页面新时会出现本页不认识的插槽：只跳过这一项，不拒收整份目录（已打开的页面跨部署仍能核对目录）。
    return SLOT_NAMES.has(slot as PluginUiSlotName) ? [slot as PluginUiSlotName] : [];
  });
}

export type LoadedPluginModule = {
  default?: unknown;
  activate?: (ctx: ChatPluginRuntimeContext) => void | ChatKernelDisposer;
};

export class PluginDefinitionError extends Error {}

export function parseDefinition(value: unknown, plugin: PluginUiCatalogItem): PluginUiDefinition {
  if (!value || typeof value !== "object") {
    throw new Error(`插件界面必须默认导出定义对象: ${plugin.id}`);
  }
  const raw = value as { slots?: unknown; providers?: unknown };
  const rawSlots = raw.slots ?? {};
  if (!rawSlots || typeof rawSlots !== "object" || Array.isArray(rawSlots)) {
    throw new Error(`插件界面 slots 无效: ${plugin.id}`);
  }
  const rawProviders = raw.providers;
  if (rawProviders !== undefined && (!rawProviders || typeof rawProviders !== "object" || Array.isArray(rawProviders))) {
    throw new Error(`插件界面 providers 无效: ${plugin.id}`);
  }
  // 合并 slots 与 providers（providers 用于同时兼容仅校验 v1 slots 的旧浏览器），禁止同名键重复。
  const merged: Record<string, unknown> = { ...(rawSlots as Record<string, unknown>) };
  if (rawProviders) {
    for (const [name, provider] of Object.entries(rawProviders as Record<string, unknown>)) {
      if (name in merged) {
        throw new Error(`插件界面 slot 与 provider 重复定义: ${plugin.id}.${name}`);
      }
      if (name !== "scope.meta") {
        throw new Error(`插件界面 provider 仅支持 scope.meta: ${plugin.id}.${name}`);
      }
      merged[name] = provider;
    }
  }
  for (const [name, renderer] of Object.entries(merged)) {
    if (!SLOT_NAMES.has(name as PluginUiSlotName)) {
      throw new Error(`插件界面 slot 无效: ${plugin.id}.${name}`);
    }
    const valid = name === "composer.suggest" ? isSuggestProvider(renderer)
      : name === "tool.icon" ? isToolIconProvider(renderer)
      : name === "tool.summary" ? isSummaryProvider(renderer)
      : name === "scope.meta" ? isScopeMetaProvider(renderer)
      : name === "navigation.groups" ? isGroupsProvider(renderer)
      : name === "navigation.destinations" ? isDestinationsProvider(renderer)
      : name === "sidebar.panels" ? isPanelProvider(renderer) : isRenderer(renderer);
    if (!valid) {
      throw new Error(`插件界面 renderer 无效: ${plugin.id}.${name}`);
    }
  }
  const declaredSlots = Object.keys(merged).sort().join("|");
  if (declaredSlots !== [...plugin.slots].sort().join("|")) {
    throw new Error(`插件界面 slots 与 catalog 不一致: ${plugin.id}`);
  }
  const rawNavViews = (value as { navigationViews?: unknown }).navigationViews;
  const navigationViews = parseNavigationViews(rawNavViews);
  return {
    slots: merged as PluginUiDefinition["slots"],
    ...(navigationViews ? { navigationViews } : {}),
  };
}

function parseNavigationViews(value: unknown): PluginUiDefinition["navigationViews"] | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const raw = value as { groups?: unknown; destinations?: unknown };
  const out: NonNullable<PluginUiDefinition["navigationViews"]> = {};
  if (raw.groups && typeof raw.groups === "object" && !Array.isArray(raw.groups)) {
    const g = raw.groups as Partial<Record<keyof NavigationGroupView, unknown>>;
    const groupView: NavigationGroupView = {};
    if (typeof g.renderLeading === "function") groupView.renderLeading = g.renderLeading as NavigationGroupView["renderLeading"];
    if (typeof g.renderHoverCard === "function") groupView.renderHoverCard = g.renderHoverCard as NavigationGroupView["renderHoverCard"];
    if (groupView.renderLeading || groupView.renderHoverCard) out.groups = groupView;
  }
  if (raw.destinations && typeof raw.destinations === "object" && !Array.isArray(raw.destinations)) {
    const d = raw.destinations as Partial<Record<keyof NavigationDestinationView, unknown>>;
    const destView: NavigationDestinationView = {};
    if (typeof d.renderLeading === "function") destView.renderLeading = d.renderLeading as NavigationDestinationView["renderLeading"];
    if (typeof d.renderContent === "function") destView.renderContent = d.renderContent as NavigationDestinationView["renderContent"];
    if (destView.renderLeading || destView.renderContent) out.destinations = destView;
  }
  return out.groups || out.destinations ? out : undefined;
}

function isScopeMetaProvider(value: unknown): value is ScopeMetaProvider {
  if (typeof value !== "object" || value === null) return false;
  const provider = value as Partial<Record<keyof ScopeMetaProvider, unknown>>;
  return typeof provider.load === "function"
    && (provider.peek === undefined || typeof provider.peek === "function");
}

function isRenderer(value: unknown): value is HostRenderer {
  if (!value || typeof value !== "object") return false;
  const renderer = value as { mount?: unknown; prefetch?: unknown; accepts?: unknown };
  return typeof renderer.mount === "function"
    && (renderer.accepts === undefined || typeof renderer.accepts === "function")
    && (renderer.prefetch === undefined || typeof renderer.prefetch === "function");
}

function isSuggestProvider(value: unknown): value is ComposerSuggestProvider {
  if (!value || typeof value !== "object") return false;
  const provider = value as Partial<Record<keyof ComposerSuggestProvider, unknown>>;
  return typeof provider.label === "string" && typeof provider.empty === "string" && typeof provider.load === "function"
    && (provider.keepOpenOnMatch === undefined || typeof provider.keepOpenOnMatch === "boolean")
    && (provider.prefix === "/" || provider.prefix === "@") && Array.isArray(provider.sigils)
    && provider.sigils.every((sigil) => sigil === "/" || sigil === "@");
}

function isToolIconProvider(value: unknown): value is ToolIconProvider {
  return typeof value === "object" && value !== null && typeof (value as { resolve?: unknown }).resolve === "function";
}

function isSummaryProvider(value: unknown): value is ToolSummaryProvider {
  return typeof value === "object" && value !== null && typeof (value as { describe?: unknown }).describe === "function";
}

function isGroupsProvider(value: unknown): value is NavigationGroupsProvider {
  if (!value || typeof value !== "object") return false;
  const provider = value as Partial<Record<keyof NavigationGroupsProvider, unknown>>;
  const form = (item: unknown) => item === undefined || (typeof item === "object" && item !== null
    && typeof (item as { title?: unknown }).title === "string" && typeof (item as { mount?: unknown }).mount === "function");
  return typeof provider.dimension === "string" && typeof provider.label === "string" && typeof provider.load === "function"
    && form(provider.create) && (provider.actions === undefined || typeof provider.actions === "function")
    && (provider.notice === undefined || isRenderer(provider.notice));
}

function isDestinationsProvider(value: unknown): value is NavigationDestinationsProvider {
  if (!value || typeof value !== "object") return false;
  const provider = value as Partial<Record<keyof NavigationDestinationsProvider, unknown>>;
  const forms = provider.actions === undefined || (Array.isArray(provider.actions) && provider.actions.every((item: unknown) =>
    typeof item === "object" && item !== null && typeof (item as { label?: unknown }).label === "string"
    && isDestinationForm((item as { form?: unknown }).form)));
  return provider.placement === "identity" && typeof provider.load === "function" && forms
    && (provider.adopt === undefined || typeof provider.adopt === "function")
    && (provider.sessionActions === undefined || typeof provider.sessionActions === "function")
    && (provider.notice === undefined || isRenderer(provider.notice));
}

function isDestinationForm(value: unknown): value is DestinationForm {
  return typeof value === "object" && value !== null && typeof (value as { title?: unknown }).title === "string"
    && typeof (value as { mount?: unknown }).mount === "function";
}

function isPanelProvider(value: unknown): value is SidebarPanelProvider {
  if (!value || typeof value !== "object") return false;
  const provider = value as Partial<Record<keyof SidebarPanelProvider, unknown>>;
  return typeof provider.label === "string" && typeof provider.iconSvg === "string" && typeof provider.mount === "function"
    && (provider.status === undefined || typeof provider.status === "function");
}

export type InlineSlotName = PluginUiMountSlotName;

// 宿主内部组装挂载上下文用的松散形状；各挂载点必须给出的事实由 PluginUiSlot 的属性类型保证。
export type HostMountContext = PluginUiHostContext & {
  slot: InlineSlotName | "navigation.groups" | "navigation.destinations" | "sidebar.panels";
  sessionId?: string;
  messageId?: string;
  block?: unknown;
  scope?: { dimension: string; value?: string };
  composer?: ComposerControls;
  factories?: import("@akashic/web-ui-v1").WebFactoryReader;
  fields?: ScopeFieldControls;
  form?: NavigationFormControls;
  navigation?: NavigationControls;
  panel?: SidebarPanelControls;
  meta?: HeaderMetaControls | MessageMetaControls;
  menu?: MessageMenuControls;
  destination?: DestinationControls;
  close?: () => void;
};
export type HostMountFacts = Pick<HostMountContext, "slot" | "sessionId" | "messageId" | "block" | "scope">;
export type PluginMountExtra = Pick<HostMountContext, "form" | "navigation" | "panel" | "meta" | "menu" | "destination" | "close">;

export interface HostRenderer {
  order?: number;
  accepts?(block: unknown): boolean;
  prefetch?(context: HostMountContext): Promise<void>;
  mount(host: HTMLElement, context: HostMountContext): void | (() => void);
}
