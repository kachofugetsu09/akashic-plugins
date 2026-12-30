import { hostLink } from "./chat-host";
import type {
  ComposerSuggestProvider,
  DestinationControls,
  DestinationForm,
  HeaderMetaControls,
  NavigationControls,
  NavigationDestinationView,
  NavigationDestinationsProvider,
  NavigationForm,
  NavigationFormControls,
  NavigationGroupView,
  NavigationGroupsProvider,
  NavigationNotice,
  PluginUiHostContext,
  PluginUiSlotFacts,
  ScopeMetaProvider,
  SidebarPanelControls,
  SidebarPanelProvider,
  ToolIconFacts,
  ToolIconSpec,
  ToolSummaryFacts,
  ToolTaskSummary,
} from "@akashic/chat-ui-v1";
import { catalog, catalogQuarantined, queryPlugin, queryWebPluginUi, slotWaiting, useRegistryVersion } from "./plugin-ui-catalog";
import { definitions } from "./plugin-ui-definitions";
import { readToolIcon } from "./message-timeline";
import React, { useEffect, useMemo, useState } from "react";
import type { HostMountContext, HostMountFacts, HostRenderer, InlineSlotName, PluginMountExtra, PluginUiCatalogItem } from "./plugin-ui-contract";
import type { ScopeFields } from "./scope-fields";
import { useChatFactories } from "./chat-factories";
import { createOwnerId, releaseQueryOwner } from "./plugin-ui-queries";
import { shownSubscriptions } from "./plugin-ui-visibility";
import { composerControls } from "./composer-contributions";
import { openInWorkbench, subscribeWorkbenchIntents, workbenchAccepts } from "./shell-workbench";
import { subscribePush } from "./plugin-ui-events";
import { selectMessages } from "./message-selection";

// 插槽合同由 @akashic/chat-ui-v1 发布，宿主与插件共用同一份类型。
export type { ComposerSuggestProvider, ComposerSuggestion, PluginUiContext, PluginUiDefinition, PluginUiQueryOptions, PluginUiRenderer, PluginUiSlotName } from "@akashic/chat-ui-v1";

// 工具图标只问工具 owner；插件未加载、返回无效值或抛错时退回后端静态声明或默认图标。调用方需随目录版本重新渲染。
export function pluginToolIcon(facts: ToolIconFacts, owner: string | undefined): ToolIconSpec | null {
  if (!owner) return null;
  const plugin = catalog.plugins.find((item) => item.id === owner);
  const loaded = plugin ? definitions.get(plugin.id) : undefined;
  const provider = plugin && loaded?.revision === plugin.revision ? loaded.definition.slots["tool.icon"] : undefined;
  if (!provider) return null;
  try {
    return readToolIcon(provider.resolve(facts)) ?? null;
  } catch {
    return null;
  }
}

// 工具调用的时间线摘要只问工具 owner；插件未加载、返回无效值或抛错时退回通用工具行。调用方需随目录版本重新渲染。
export function pluginToolSummary(facts: ToolSummaryFacts, owner: string | undefined): ToolTaskSummary | null {
  if (!owner) return null;
  const plugin = catalog.plugins.find((item) => item.id === owner);
  const loaded = plugin ? definitions.get(plugin.id) : undefined;
  const provider = plugin && loaded?.revision === plugin.revision ? loaded.definition.slots["tool.summary"] : undefined;
  if (!provider) return null;
  try {
    const summary = provider.describe(facts);
    return summary && summary.kind === "task" && typeof summary.title === "string" && summary.title.trim() ? summary : null;
  } catch {
    return null;
  }
}

/** 已加载的侧栏面板，按目录顺序；宿主不按插件名挑选。 */
export interface SidebarPanelSource {
  /** 插件身份加版本；目录更新后变化。 */
  key: string;
  pluginId: string;
  pluginRevision: string;
  provider: SidebarPanelProvider;
  context(signal: AbortSignal, sessionId: string | undefined): Pick<PluginUiHostContext, "query">;
}

let panelSources: SidebarPanelSource[] = [];

export function sidebarPanelSources(): SidebarPanelSource[] {
  const next = catalog.updating ? [] : catalog.plugins.flatMap((plugin) => {
    const loaded = definitions.get(plugin.id);
    const provider = loaded?.revision === plugin.revision ? loaded.definition.slots["sidebar.panels"] : undefined;
    return provider ? [{ key: `${plugin.id}:${plugin.revision}`, pluginId: plugin.id, pluginRevision: plugin.revision, provider,
      context: (signal: AbortSignal, sessionId: string | undefined) => ({
        query: (method: string, payload: Record<string, unknown> = {}) => queryWebPluginUi({
          pluginId: plugin.id, pluginRevision: plugin.revision, method, payload, slot: "sidebar.panels", sessionId, signal,
        }),
      }) }] : [];
  });
  // 无关插件激活也会通知目录；面板没变时不能因此取消并重启状态读取。
  if (next.length !== panelSources.length || next.some((source, index) =>
    source.key !== panelSources[index].key || source.provider !== panelSources[index].provider)) {
    panelSources = next;
  }
  return panelSources;
}

/** 在宿主外框里挂侧栏面板；size 变化经 refreshToken 通知插件，不重新挂载。 */
export function SidebarPanelMount({ source, sessionId, panel, size }: {
  source: SidebarPanelSource;
  sessionId?: string;
  panel: SidebarPanelControls;
  size: string;
}) {
  // extra 进挂载 effect 的依赖：每次渲染给新对象会拆掉重挂，插件页内状态随之丢失。
  const extra = React.useMemo(() => ({ panel }), [panel]);
  return <MountedPlugin pluginId={source.pluginId} pluginRevision={source.pluginRevision}
    renderer={source.provider as HostRenderer} extra={extra} refreshToken={size}
    context={{ slot: "sidebar.panels", sessionId }} />;
}

/** 已加载的说明行数据源，按目录顺序；宿主不按插件名挑选。 */
export interface HeaderMetaSource {
  /** 插件身份加版本；目录更新后变化。 */
  key: string;
  pluginId: string;
  pluginRevision: string;
  renderer: HostRenderer;
}

export function headerMetaSources(): HeaderMetaSource[] {
  if (catalog.updating) return [];
  return catalog.plugins.flatMap((plugin) => {
    const loaded = definitions.get(plugin.id);
    const renderer = loaded?.revision === plugin.revision ? loaded.definition.slots["header.meta"] as HostRenderer | undefined : undefined;
    return renderer ? [{ key: `${plugin.id}:${plugin.revision}`, pluginId: plugin.id, pluginRevision: plugin.revision, renderer }] : [];
  });
}

/** 挂一个说明行数据源：插件只经 meta 登记说明项，挂载元素不显示。 */
export function HeaderMetaSourceMount({ source, sessionId, meta, refreshToken }: {
  source: HeaderMetaSource;
  sessionId: string;
  /** 身份变化即重新挂载，调用方需保持稳定。 */
  meta: HeaderMetaControls;
  refreshToken?: string | number;
}) {
  const extra = React.useMemo(() => ({ meta }), [meta]);
  return <MountedPlugin pluginId={source.pluginId} pluginRevision={source.pluginRevision} renderer={source.renderer}
    extra={extra} refreshToken={refreshToken} context={{ slot: "header.meta", sessionId }} />;
}

/** 已加载的侧栏分组数据源，按目录顺序；宿主不按插件名挑选。 */
export interface NavigationGroupSource {
  /** 插件身份加版本；目录更新后变化。 */
  key: string;
  pluginId: string;
  pluginRevision: string;
  provider: NavigationGroupsProvider;
  view?: NavigationGroupView;
  context(signal: AbortSignal): Pick<PluginUiHostContext, "query">;
}

/** 已加载的 scope.meta 结构化元信息数据源，按目录顺序；宿主不按插件名挑选。 */
export interface ScopeMetaSource {
  key: string;
  pluginId: string;
  pluginRevision: string;
  provider: ScopeMetaProvider;
  context(signal: AbortSignal): Pick<PluginUiHostContext, "query">;
}

export function scopeMetaSources(): ScopeMetaSource[] {
  if (catalog.updating) return [];
  return catalog.plugins.flatMap((plugin) => {
    const loaded = definitions.get(plugin.id);
    const provider = loaded?.revision === plugin.revision ? loaded.definition.slots["scope.meta"] : undefined;
    return provider ? [{
      key: `${plugin.id}:${plugin.revision}`,
      pluginId: plugin.id,
      pluginRevision: plugin.revision,
      provider,
      context: (signal) => ({
        query: (method, payload = {}) => queryWebPluginUi({
          pluginId: plugin.id, pluginRevision: plugin.revision, method, payload, slot: "scope.meta", signal,
        }),
      }),
    }] : [];
  });
}

export function navigationGroupSources(): NavigationGroupSource[] {
  if (catalog.updating) return [];
  return catalog.plugins.flatMap((plugin) => {
    const loaded = definitions.get(plugin.id);
    const provider = loaded?.revision === plugin.revision ? loaded.definition.slots["navigation.groups"] : undefined;
    const view = loaded?.revision === plugin.revision ? loaded.definition.navigationViews?.groups : undefined;
    return provider ? [groupSource(plugin, provider, view)] : [];
  });
}

function groupSource(
  plugin: PluginUiCatalogItem,
  provider: NavigationGroupsProvider,
  view?: NavigationGroupView,
): NavigationGroupSource {
  return { key: `${plugin.id}:${plugin.revision}`, pluginId: plugin.id, pluginRevision: plugin.revision, provider, view,
    context: (signal) => ({
      query: (method, payload = {}) => queryWebPluginUi({
        pluginId: plugin.id, pluginRevision: plugin.revision, method, payload, slot: "navigation.groups", signal,
      }),
    }) };
}

/** 目录未定或声明了侧栏分组的插件还没激活：分组数据源还会再出现。定义无效被隔离的目录不再重试，不算等待。 */
export function navigationGroupsPending(): boolean {
  if (catalogQuarantined()) return false;
  return catalog.updating || catalog.plugins.some((plugin) => plugin.slots.includes("navigation.groups")
    && definitions.get(plugin.id)?.revision !== plugin.revision);
}

/** 在宿主外框里挂分组数据源的表单或提示：表单配表单控制，提示配导航能力，类型上不能混用。 */
export function NavigationGroupMount({ source, renderer, extra, scope, refreshToken }: {
  source: NavigationGroupSource;
  /** 变化时通知插件重新读取宿主状态（例如表单 busy）。 */
  refreshToken?: string | number;
} & (
  | { renderer: NavigationForm; extra: { form: NavigationFormControls }; scope: { dimension: string; value?: string } }
  | { renderer: NavigationNotice; extra: { navigation: NavigationControls }; scope: { dimension: string } }
)) {
  return <MountedPlugin pluginId={source.pluginId} pluginRevision={source.pluginRevision} renderer={renderer as HostRenderer}
    extra={extra} refreshToken={refreshToken} context={{ slot: "navigation.groups", scope }} />;
}

/** 目录里第一个 identity 目的地数据源；宿主不按插件名挑选。 */
export interface DestinationSource {
  /** 插件身份加版本；目录更新后变化。 */
  key: string;
  pluginId: string;
  pluginRevision: string;
  provider: NavigationDestinationsProvider;
  view?: NavigationDestinationView;
  context(signal: AbortSignal): Pick<PluginUiHostContext, "query">;
}

export function identityDestinationSource(): DestinationSource | null {
  if (catalog.updating) return null;
  for (const plugin of catalog.plugins) {
    const loaded = definitions.get(plugin.id);
    const provider = loaded?.revision === plugin.revision ? loaded.definition.slots["navigation.destinations"] : undefined;
    if (provider?.placement !== "identity") continue;
    const view = loaded?.revision === plugin.revision ? loaded.definition.navigationViews?.destinations : undefined;
    return { key: `${plugin.id}:${plugin.revision}`, pluginId: plugin.id, pluginRevision: plugin.revision, provider, view,
      context: (signal) => ({
        query: (method, payload = {}) => queryWebPluginUi({
          pluginId: plugin.id, pluginRevision: plugin.revision, method, payload, slot: "navigation.destinations", signal,
        }),
      }) };
  }
  return null;
}

/** 目录未定或声明了目的地的插件还没激活：品牌行先保持上次的样子。 */
export function destinationsPending(): boolean {
  return catalog.updating || catalog.plugins.some((plugin) => plugin.slots.includes("navigation.destinations")
    && definitions.get(plugin.id)?.revision !== plugin.revision);
}

/** 在宿主外框里挂目的地的提示或对话框表单。 */
export function DestinationMount({ source, renderer, destination, close, refreshToken }: {
  source: DestinationSource;
  renderer: { mount: DestinationForm["mount"] } | NonNullable<NavigationDestinationsProvider["notice"]>;
  destination: DestinationControls;
  /** 对话框才有；提示区不给。 */
  close?: () => void;
  refreshToken?: string | number;
}) {
  const extra = React.useMemo(() => ({ destination, ...(close ? { close } : {}) }), [destination, close]);
  return <MountedPlugin pluginId={source.pluginId} pluginRevision={source.pluginRevision} renderer={renderer as HostRenderer}
    extra={extra} refreshToken={refreshToken} context={{ slot: "navigation.destinations" }} />;
}

export interface ComposerSuggestSource {
  /** 插件身份加版本；目录更新后变化。 */
  key: string;
  provider: ComposerSuggestProvider;
  /** 每次加载一个上下文；宿主撤下数据源或超时时经 signal 中止它的查询。 */
  context(signal: AbortSignal): Pick<PluginUiHostContext, "query">;
}

/** 已加载的输入框建议数据源，按目录顺序；宿主不按插件名挑选。 */
export function composerSuggestSources(): ComposerSuggestSource[] {
  if (catalog.updating) return [];
  return catalog.plugins.flatMap((plugin) => {
    const loaded = definitions.get(plugin.id);
    const provider = loaded?.revision === plugin.revision ? loaded.definition.slots["composer.suggest"] : undefined;
    return provider ? [{ key: `${plugin.id}:${plugin.revision}`, provider, context: (signal) => ({
      query: (method, payload = {}) => queryWebPluginUi({
        pluginId: plugin.id, pluginRevision: plugin.revision, method, payload, slot: "composer.suggest", signal,
      }),
    }) }] : [];
  });
}

// 挂载点按插槽给出的事实：插件合同里的事实去掉宿主自己构造的输入框与表单控制。
type HostSlotFacts<S extends InlineSlotName> = Omit<PluginUiSlotFacts[S], "composer" | "fields" | "meta" | "menu">
  & (S extends "scope.fields" ? { fields: ScopeFields } : unknown);

interface SlotMatch {
  plugin: PluginUiCatalogItem;
  renderer: HostRenderer;
  error?: string;
}

// 选出已加载且认领该 block 的 renderer；accepts 抛错只成为该插件的局部错误。
// 只属于某个 owner 的插槽（工具结果）只问该插件；没有 owner 时谁也不认领。
const OWNED_SLOTS = new Set<InlineSlotName>(["tool.result"]);

// 同一插槽按渲染器声明的 order 升序（默认 0），相同时保持目录顺序。
function slotMatches(name: InlineSlotName, block: unknown, prefetch: boolean, owner?: string): SlotMatch[] {
  if (OWNED_SLOTS.has(name) && !owner) return [];
  return catalog.plugins.flatMap((plugin): SlotMatch[] => {
    if (owner !== undefined && plugin.id !== owner) return [];
    const loaded = definitions.get(plugin.id);
    // 同一个插件同时提供 scope.meta 与旧 scope.badge 时，新界面只走结构化 scope.meta，避免双重展示；
    // 仍只提供旧 scope.badge 的插件照常挂载，确保向下兼容。
    if (name === "scope.badge" && loaded?.revision === plugin.revision && loaded.definition.slots["scope.meta"]) {
      return [];
    }
    const renderer = loaded?.revision === plugin.revision
      ? loaded.definition.slots[name] as HostRenderer | undefined
      : undefined;
    let accepted = true;
    let error: string | undefined;
    try { accepted = !renderer?.accepts || renderer.accepts(block); }
    catch (cause) { error = cause instanceof Error ? cause.message : String(cause); }
    return renderer && accepted && (!prefetch || renderer.prefetch) ? [{ plugin, renderer, error }] : [];
  }).sort((a, b) => (a.renderer.order ?? 0) - (b.renderer.order ?? 0));
}

/** 宿主据此决定附件交给插件插槽还是普通附件条；调用方需随目录版本重新渲染。 */
export function pluginSlotAccepts(name: InlineSlotName, block: unknown, owner?: string): boolean {
  return slotMatches(name, block, false, owner).length > 0;
}

export function PluginUiSlot<S extends InlineSlotName>(props: {
  name: S;
  /** 只挂这个插件的渲染器；tool.result 必须提供。 */
  owner?: string;
  prefetch?: boolean;
  refreshToken?: string | number;
  /** 宿主另有降级展示时不显示目录更新和卸载提示。 */
  quiet?: boolean;
  fallback?: React.ReactNode;
  /** Mount failures can use a shorter fallback than an absent renderer. */
  errorFallback?: React.ReactNode;
  /** 宿主按插件给的登记能力（消息信息、菜单）；同一插件要拿到同一身份，变化即重新挂载。 */
  extra?: (pluginId: string) => PluginMountExtra;
} & HostSlotFacts<S>) {
  const { name, owner, refreshToken, prefetch = false, quiet = false, fallback = null, errorFallback = fallback, extra } = props;
  const { sessionId, messageId, block, scope, fields } = props as unknown as Omit<HostMountFacts, "slot"> & { fields?: ScopeFields };
  const version = useRegistryVersion();
  const renderers = slotMatches(name, block, prefetch, owner);
  // 目录加载失败时保留本页已经挂载的卡片；新页面不会执行旧模块。
  const previous = React.useRef<typeof renderers>([]);
  const hadRenderer = React.useRef(false);
  const contextKey = JSON.stringify([name, prefetch, sessionId, messageId, block, scope]);
  const previousContext = React.useRef(contextKey);
  const waiting = slotWaiting(name);
  const keepPrevious = waiting && previousContext.current === contextKey && previous.current.length > 0
    && previous.current.every(({plugin}) => catalog.plugins.some(item => item.id === plugin.id));
  const shown = keepPrevious ? previous.current : renderers;
  if (!keepPrevious) { previous.current = renderers; previousContext.current = contextKey; }
  if (shown.length) hadRenderer.current = true;
  const notice = quiet ? "" : waiting ? catalog.error ? `插件界面暂不可用：${catalog.error}` : "插件界面正在更新…"
    : !shown.length && hadRenderer.current ? "本页插件界面已卸载或不再提供此展示。" : "";
  return shown.length || notice ? (
    <div className={prefetch ? "plugin-ui-prefetch" : "plugin-ui-slot"} data-slot={name} data-version={version}>
      {notice && !prefetch && <p role="status">{notice} <button type="button" onClick={() => window.location.reload()}>刷新页面</button></p>}
      {shown.map(({ plugin, renderer, error }) => error ? (
        <div key={plugin.id}><p role="alert">插件界面错误：{error}</p>{errorFallback}</div>
      ) : (
        <ViewportMountedPlugin
          key={`${plugin.id}:${plugin.revision}:${name}`}
          pluginId={plugin.id}
          pluginRevision={plugin.revision}
          renderer={renderer}
          fallback={errorFallback}
          prefetch={prefetch}
          refreshToken={refreshToken}
          fields={fields}
          extra={extra?.(plugin.id)}
          context={{ slot: name, sessionId, messageId, block, scope }}
        />
      ))}
    </div>
  ) : fallback;
}

function ViewportMountedPlugin(props: React.ComponentProps<typeof MountedPlugin>) {
  const [visible, setVisible] = useState(false);
  const markerRef = React.useRef<HTMLDivElement>(null);
  useEffect(() => {
    const marker = markerRef.current;
    if (!marker || visible) return;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) setVisible(true);
    }, { rootMargin: "100% 0px" });
    observer.observe(marker);
    return () => observer.disconnect();
  }, [visible]);
  if (visible) return <MountedPlugin {...props} />;
  return <div ref={markerRef} className="plugin-ui-host" data-plugin={props.pluginId} />;
}

function MountedPlugin({
  pluginId,
  pluginRevision,
  renderer,
  context,
  refreshToken,
  prefetch = false,
  fallback,
  fields,
  extra,
}: {
  fallback?: React.ReactNode;
  pluginId: string;
  pluginRevision: string;
  renderer: HostRenderer;
  prefetch?: boolean;
  fields?: ScopeFields;
  /** 宿主外框给这次挂载的额外能力（分组表单与提示）；身份变化即重新挂载。 */
  extra?: PluginMountExtra;
  context: HostMountFacts;
  refreshToken?: string | number;
}) {
  const hostRef = React.useRef<HTMLDivElement>(null);
  const [error, setError] = useState<string | null>(null);
  const { reader: factories } = useChatFactories();
  const ownerIdRef = React.useRef(createOwnerId());
  const invalidatorsRef = React.useRef<Set<() => void> | null>(null);
  const previousRefreshToken = React.useRef(refreshToken);
  const { block, messageId, sessionId, slot } = context;
  const dimension = context.scope?.dimension;
  const scopeValue = context.scope?.value;
  const blockRevision = block === undefined ? undefined : JSON.stringify(block);
  const stableBlock = useMemo(
    () => blockRevision === undefined ? undefined : JSON.parse(blockRevision) as unknown,
    [blockRevision],
  );
  // 先通知仍存活的挂载；身份切换已执行 cleanup，新挂载只需自己的首次读取。
  useEffect(() => {
    if (Object.is(previousRefreshToken.current, refreshToken)) return;
    previousRefreshToken.current = refreshToken;
    for (const callback of invalidatorsRef.current ?? []) {
      try { callback(); }
      catch (error) { console.error(`[plugin-ui] invalidation failed: ${pluginId}`, error); }
    }
  }, [pluginId, refreshToken]);
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const ownerId = ownerIdRef.current;
    const invalidators = new Set<() => void>();
    invalidatorsRef.current = invalidators;
    let cleanup: void | (() => void);
    let live = true;
    const stopPushes = new Set<() => void>();
    const shown = shownSubscriptions(() => live);
    const composer = slot === "composer.toolbar" || slot === "composer.actions" ? composerControls() : null;
    const scopeFields = slot === "scope.fields" && fields ? fields.controls() : null;
    setError(null);
    const stopIntents = subscribeWorkbenchIntents(() => {
      for (const callback of invalidators) {
        try { callback(); }
        catch (error) { console.error(`[plugin-ui] invalidation failed: ${pluginId}`, error); }
      }
    });
    try {
      const queryContext: HostMountContext = {
        slot, sessionId, messageId, factories, block: stableBlock,
        onInvalidate: (callback) => {
          invalidators.add(callback);
          return () => { invalidators.delete(callback); };
        },
        reportError: (message) => { if (live) setError(message); },
        onShown: shown.onShown,
        subscribe: (callback) => {
          const stop = subscribePush(pluginId, pluginRevision, sessionId, (value) => { if (live) callback(value); });
          stopPushes.add(stop);
          return () => { stop(); stopPushes.delete(stop); };
        },
        capabilities: { queryCacheModes: ["none", "memory", "immutable"] },
        query: (method, payload = {}, options = {}) => queryPlugin({
          pluginId, pluginRevision, ownerId, slot, sessionId, messageId, method, payload, options, prefetch,
        }),
        workbench: {
          accepts: workbenchAccepts,
          open: (name, payload) => live ? openInWorkbench(name, sessionId ?? "", payload) : Promise.resolve("invalid"),
        },
        selectMessages: (request) => live ? selectMessages(request) : Promise.resolve(null),
        ...(composer ? { composer: composer.controls } : {}),
        ...(dimension ? { scope: { dimension, ...(scopeValue ? { value: scopeValue } : {}) } } : {}),
        ...(scopeFields ? { fields: scopeFields.controls } : {}),
        ...extra,
      };
      if (prefetch) {
        void renderer.prefetch!(queryContext).catch((error: unknown) => {
          console.debug(`[plugin-ui] prefetch failed: ${pluginId}`, error);
        });
      } else {
        const start = performance.now();
        cleanup = renderer.mount(host, queryContext);
        const duration = Math.round(performance.now() - start);
        if (duration >= 16) hostLink()?.telemetry?.track("mount", {
          nested_plugin_id: pluginId, action: "plugin.mount", slot, duration, at: Date.now() - duration,
        });
      }
    } catch (error) {
      hostLink()?.telemetry?.captureError(error, { nested_plugin_id: pluginId, slot, action: "plugin.mount" });
      setError(error instanceof Error ? error.message : String(error));
    }
    return () => {
      live = false;
      stopPushes.forEach((stop) => stop());
      shown.dispose();
      stopIntents();
      invalidators.clear();
      invalidatorsRef.current = null;
      releaseQueryOwner(ownerId);
      composer?.release();
      scopeFields?.release();
      try {
        cleanup?.();
      } catch (error) {
        console.error(`[plugin-ui] cleanup failed: ${pluginId}`, error);
      }
      host.replaceChildren();
    };
  }, [messageId, pluginId, pluginRevision, renderer, sessionId, slot, stableBlock, prefetch, dimension, scopeValue, fields, extra, factories]);
  return <><div ref={hostRef} className="plugin-ui-host" data-plugin={pluginId} data-perf-plugin={pluginId} data-perf-slot={slot} hidden={error !== null} />
    {error !== null && <><p role="status">交互内容暂不可用：{error}</p>{fallback}</>}</>;
}
