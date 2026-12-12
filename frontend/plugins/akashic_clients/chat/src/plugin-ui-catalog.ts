import { loadSlot } from "@akashic/chat-ui-v1/loader";
import {
  PluginDefinitionError,
  parseDefinition,
  parseWebPluginCatalog,
  requireRecord,
  type InlineSlotName,
  type LoadedPluginModule,
  type PluginUiCatalog,
  type PluginUiCatalogItem,
} from "./plugin-ui-contract";
import { chatKernel, type ChatKernelLease } from "./chat-kernel";
import { enqueuePluginQuery, invalidateQueries, type PluginQuery } from "./plugin-ui-queries";
import { takeStartupResponse } from "./web-chat-data";
import { definitions } from "./plugin-ui-definitions";
import type { ChatKernelDisposer, ChatPluginRuntimeContext, PluginUiDefinition, PluginUiSlotName } from "@akashic/chat-ui-v1";
import { retirePushes } from "./plugin-ui-events";
import { ChatSlotOutlet, useChatSlotEntries } from "./chat-kernel-react";
import { useSyncExternalStore } from "react";

const styleNodes = new Map<string, HTMLLinkElement>();
const listeners = new Set<() => void>();
export let catalog: PluginUiCatalog = {
  catalogRevision: "",
  updating: true,
  plugins: [],
};
let registryVersion = 0;
let activeRevision = "";
let activation: Promise<void> = Promise.resolve();
let staleCatalogRead: Promise<void> | null = null;
let staleRecoveryAttempted = false;
const quarantinedRevisions = new Map<string, Error>();
const MODULE_ATTEMPTS = 4;
// 弱网冷启动实测（单向 400ms、1Mbit）十来个几 KB 的模块要排队 4–22 秒才到；补发太早只会多占连接。
const MODULE_PATIENCE_MS = 20_000;

const kernelLeases = new Map<string, ChatKernelLease>();

function disposePluginLeases(id: string) {
  const lease = kernelLeases.get(id);
  if (lease) {
    kernelLeases.delete(id);
    lease.dispose();
  }
}

/** 目录或模块变化时通知；宿主内的数据型扩展点据此对齐自己的缓存。 */
export function subscribePluginUiCatalog(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function emitChange() {
  registryVersion += 1;
  listeners.forEach((listener) => listener());
}

// 最近一次激活失败的目录版本（见 slotFallbackDeferred）。
let failedCatalogRevision = "";

export function receivePluginUiCatalog(next: PluginUiCatalog): Promise<void> {
  const revisionChanged = next.catalogRevision !== catalog.catalogRevision;
  // 核对读到同一份目录：不清缓存、不打断在途查询，也不让订阅目录版本的消息行重渲染。
  if (!revisionChanged && !next.updating && !catalog.updating && next.error === catalog.error) return activation;
  catalog = next;
  if (next.updating || revisionChanged) invalidateQueries(revisionChanged);
  // 目录发布时立即撤销被删除或已换代插件的微内核 lease（先关准入，不等异步 import 队列）。
  if (!next.updating && !next.error) {
    const nextById = new Map(next.plugins.map((item) => [item.id, item.revision]));
    for (const [id, lease] of [...kernelLeases.entries()]) {
      if (nextById.get(id) !== lease.pluginRevision) disposePluginLeases(id);
    }
  }
  emitChange();
  if (next.updating || next.error || next.catalogRevision === activeRevision) {
    return Promise.resolve();
  }
  const quarantined = quarantinedRevisions.get(next.catalogRevision);
  if (quarantined) return Promise.reject(quarantined);
  activation = activation.catch(() => undefined).then(async () => {
    try {
      if (await activateCatalog(next)) activeRevision = next.catalogRevision;
    } catch (error) {
      const normalized = error instanceof Error ? error : new Error("插件界面加载失败");
      failedCatalogRevision = next.catalogRevision;
      if (normalized instanceof PluginDefinitionError) quarantinedRevisions.set(next.catalogRevision, normalized);
      if (catalog.catalogRevision === next.catalogRevision) {
        catalog = { ...catalog, error: normalized.message };
        emitChange();
      }
      throw normalized;
    }
  });
  return activation;
}

// 初始加载、核对与 409 恢复共用读取代次：比已发布读取更早开始的响应不能再发布（旧目录回退）。
let catalogReadGeneration = 0;
let catalogPublishedGeneration = 0;

/** 通过桌面适配器加载同一份内容寻址插件界面（协议 v3 支持开放式浏览器微内核插件激活与路径式分块资产）。 */
const PLUGIN_UI_CATALOG_URL = "/api/chat/plugin-ui/catalog?protocol=3";
const PLUGIN_UI_CATALOG_V2_FALLBACK_URL = "/api/chat/plugin-ui/catalog?protocol=2";

export async function loadWebPluginCatalog(signal?: AbortSignal): Promise<void> {
  const generation = ++catalogReadGeneration;
  let response = await takeStartupResponse(PLUGIN_UI_CATALOG_URL, signal) ?? await fetch(PLUGIN_UI_CATALOG_URL, { signal });
  // 仅当旧版服务端明确拒绝 protocol=3（422 参数校验失败）时降级一次到 v2；不吞认证/网络错误。
  if (response.status === 422) {
    response = await fetch(PLUGIN_UI_CATALOG_V2_FALLBACK_URL, { signal });
  }
  if (!response.ok) throw await webPluginError(response);
  const catalog = parseWebPluginCatalog(await response.json());
  // 预热响应的正文读取不受 signal 约束：失去 owner 的旧目录不能再发布。
  signal?.throwIfAborted();
  if (generation < catalogPublishedGeneration) return;
  catalogPublishedGeneration = generation;
  await receivePluginUiCatalog(catalog);
}

// 首次读取目录：网络失败或模块没加载全就退避重读，直到成功或页面撤下；只报告第一次失败。
// 定义无效的目录已被隔离，重读也只会再拒绝一次，不再重试。
export async function loadWebPluginCatalogPatiently(signal: AbortSignal, report: (error: unknown) => void): Promise<void> {
  initialCatalogLoads += 1;
  try {
    for (let attempt = 0; !signal.aborted; attempt += 1) {
      try {
        await loadWebPluginCatalog(AbortSignal.any([signal, AbortSignal.timeout(20_000)]));
        return;
      } catch (error) {
        if (signal.aborted) return;
        if (attempt === 0) report(error);
        if (error instanceof PluginDefinitionError) return;
        await new Promise((resolve) => {
          const timer = window.setTimeout(resolve, Math.min(30_000, 1_000 * 2 ** attempt));
          signal.addEventListener("abort", () => { window.clearTimeout(timer); resolve(null); }, { once: true });
        });
      }
    }
  } finally {
    initialCatalogLoads -= 1;
  }
}

// 页面重新可见、回复结束时核对一次目录：别处安装或换代的插件不刷新页面也能渲染（#1568）。
// 读取有最短间隔且同一时刻只有一次；触发不丢弃，在途读取或间隔结束后尾随补读一次。
let catalogRecheck: Promise<void> | null = null;
let catalogRecheckPending = false;
let catalogRecheckTimer: number | null = null;
let catalogCheckedAt = 0;
// 启动加载还在进行时，页面第一次拿到焦点之类的核对不再另读一份目录：启动这次读到的就是最新的。
let initialCatalogLoads = 0;
const CATALOG_RECHECK_INTERVAL_MS = 3_000;
export function recheckWebPluginCatalog(): void {
  if (initialCatalogLoads > 0) return;
  catalogRecheckPending = true;
  drainCatalogRecheck();
}

// 1. 有读取在飞（含 409 恢复）时等它结束再判断；它开始于本次触发之前，不能算覆盖。
// 2. 距上次核对不足间隔时排一个尾随 timer；只有真正发起的读取才清掉待处理标志。
function drainCatalogRecheck(): void {
  if (!catalogRecheckPending || catalogRecheck || staleCatalogRead || catalogRecheckTimer !== null) return;
  const wait = catalogCheckedAt + CATALOG_RECHECK_INTERVAL_MS - Date.now();
  if (wait > 0) {
    catalogRecheckTimer = window.setTimeout(() => { catalogRecheckTimer = null; drainCatalogRecheck(); }, wait);
    return;
  }
  catalogRecheckPending = false;
  catalogCheckedAt = Date.now();
  const read = loadWebPluginCatalog(AbortSignal.timeout(10_000));
  catalogRecheck = read;
  read.catch((error: unknown) => console.warn("[plugin-ui] catalog recheck failed", error))
    .finally(() => { if (catalogRecheck === read) catalogRecheck = null; drainCatalogRecheck(); });
}

// 各插件模块各自加载、到一个发布一个：慢的不拖住已到的，一个失败也不连坐整版目录。
// 只有定义无效（确定性错误）才隔离这一版目录；网络失败留给下一次读取目录时补齐。
async function activateCatalog(next: PluginUiCatalog): Promise<boolean> {
  const current = () => catalog.catalogRevision === next.catalogRevision && !catalog.updating;
  const listed = new Set(next.plugins.map((plugin) => plugin.id));
  retirePlugins([...new Set([...definitions.keys(), ...styleNodes.keys(), ...kernelLeases.keys()])]
    .filter((id) => !listed.has(id)));
  const results = await Promise.allSettled(next.plugins.map(async (plugin) => {
    const alreadyLoaded = definitions.get(plugin.id)?.revision === plugin.revision
      && (!plugin.clientKernel || kernelLeases.get(plugin.id)?.pluginRevision === plugin.revision);
    if (alreadyLoaded) return;
    if (!definitions.has(plugin.id)) attachStylesheet(plugin);
    const module = await importPluginModule(plugin, current);
    const isKernelOnly = plugin.clientKernel === true && plugin.slots.length === 0;
    let definition: PluginUiDefinition;
    try {
      if (isKernelOnly) {
        if (typeof module.activate !== "function") {
          throw new Error(`纯微内核插件必须导出同步 activate(ctx) 函数: ${plugin.id}`);
        }
        definition = { slots: {} };
      } else {
        definition = parseDefinition(module.default, plugin);
      }
    } catch (error) {
      throw new PluginDefinitionError(error instanceof Error ? error.message : String(error));
    }
    if (current()) installPlugin(plugin, definition, typeof module.activate === "function" ? module.activate : undefined);
  }));
  if (!current()) return false;
  const failed = results.find((result): result is PromiseRejectedResult => result.status === "rejected");
  if (failed) throw failed.reason;
  return true;
}

// 同一插件换代时先退役旧代的推送、微内核 lease 与样式，再挂新代；其余插件不受影响。
function installPlugin(
  plugin: PluginUiCatalogItem,
  definition: PluginUiDefinition,
  activateFn?: (ctx: ChatPluginRuntimeContext) => void | ChatKernelDisposer,
) {
  const previous = definitions.get(plugin.id);
  if (previous && previous.revision !== plugin.revision) retirePushes(new Set([JSON.stringify([plugin.id, previous.revision])]));
  disposePluginLeases(plugin.id);

  // 若插件导出同步 activate(ctx)，通过微内核事务激活：半途抛错或返回 Promise 时自动回滚不留脏状态。
  if (activateFn) {
    const lease = chatKernel.activate(
      plugin.id,
      plugin.revision,
      (method, payload = {}, options) => queryWebPluginUi({
        pluginId: plugin.id,
        pluginRevision: plugin.revision,
        method,
        payload,
        signal: options?.signal ?? new AbortController().signal,
      }),
      (baseCtx) => activateFn({
        ...baseCtx,
        Outlet: ChatSlotOutlet,
        useSlotEntries: useChatSlotEntries,
      }),
    );
    kernelLeases.set(plugin.id, lease);
  }

  definitions.set(plugin.id, { revision: plugin.revision, definition });
  attachStylesheet(plugin);
  emitChange();
}

// 样式表与模块并行下载：首次加载时就挂上（样式只作用于插件自己的类名，提前生效无害），不再等模块到了再串行取一趟。
// 已挂的是同一份就保留；换代时换成新的。
function attachStylesheet(plugin: PluginUiCatalogItem) {
  const current = styleNodes.get(plugin.id);
  if (current && current.getAttribute("href") === (plugin.stylesheetUrl ?? null)) return;
  current?.remove();
  styleNodes.delete(plugin.id);
  if (!plugin.stylesheetUrl) return;
  const node = document.createElement("link");
  node.rel = "stylesheet";
  node.href = plugin.stylesheetUrl;
  node.dataset.pluginUi = plugin.id;
  document.head.appendChild(node);
  styleNodes.set(plugin.id, node);
}

function retirePlugins(ids: readonly string[]) {
  if (!ids.length) return;
  retirePushes(new Set(ids.map((id) => JSON.stringify([id, definitions.get(id)?.revision]))));
  for (const id of ids) {
    disposePluginLeases(id);
    definitions.delete(id);
    styleNodes.get(id)?.remove();
    styleNodes.delete(id);
  }
  emitChange();
}

// 浏览器模块表记住失败的 URL，重试必须换地址；慢请求不判死，等满期限仍未回来就并行补发下一次，先到为准。
// 全部尝试都失败或最后一次也超期才算失败。
function importPluginModule(plugin: PluginUiCatalogItem, current: () => boolean): Promise<LoadedPluginModule> {
  return new Promise((resolve, reject) => {
    let started = 0;
    let failed = 0;
    let done = false;
    let timer: number | undefined;
    const finish = (settle: () => void) => {
      if (done) return;
      done = true;
      window.clearTimeout(timer);
      settle();
    };
    const start = () => {
      window.clearTimeout(timer);
      if (done) return;
      if (!current()) { finish(() => reject(new Error("插件目录已更新"))); return; }
      const url = started === 0 ? plugin.moduleUrl : withAttemptParam(plugin.moduleUrl, started);
      started += 1;
      timer = window.setTimeout(() => started < MODULE_ATTEMPTS ? start()
        : finish(() => reject(new Error(`插件界面加载超时: ${plugin.id}`))), MODULE_PATIENCE_MS * started);
      loadSlot(url).then(
        (module) => finish(() => resolve(module)),
        (error: unknown) => {
          failed += 1;
          if (done || failed < started) return;
          if (started >= MODULE_ATTEMPTS) { finish(() => reject(error)); return; }
          window.clearTimeout(timer);
          timer = window.setTimeout(start, 1_000 * 2 ** (failed - 1));
        },
      );
    };
    start();
  });
}

function withAttemptParam(url: string, attempt: number): string {
  return `${url}${url.includes("?") ? "&" : "?"}attempt=${attempt}`;
}

/** 宿主据目录变化重读插件数据源；宿主不按插件名挑选插件。 */
export function usePluginUiCatalogVersion(): { version: number; catalogRevision: string } {
  return { version: useRegistryVersion(), catalogRevision: catalog.catalogRevision };
}

export function useRegistryVersion(): number {
  return useSyncExternalStore(subscribePluginUiCatalog, () => registryVersion);
}

export function catalogQuarantined(): boolean {
  return quarantinedRevisions.has(catalog.catalogRevision);
}

// 目录或模块尚未就绪时，已挂载的展示保持原样；宿主的降级展示也据此等一等，不先闪“无法展示”。
export function slotWaiting(name: InlineSlotName): boolean {
  return catalog.updating || catalog.plugins.some(plugin =>
    plugin.slots.includes(name) && definitions.get(plugin.id)?.revision !== plugin.revision);
}

// 宿主的降级展示要不要再等：同一份目录激活失败过一次就不等了。之后的退避重试每轮都会清掉 catalog.error，
// 按它判断会在“加载中”和“失败”之间来回，部件永远留白；重试成功时插件照常认领，降级展示随之让位。
export function slotFallbackDeferred(name: InlineSlotName): boolean {
  return slotWaiting(name) && failedCatalogRevision !== catalog.catalogRevision;
}

export function queryPlugin(request: PluginQuery) {
  const { pluginId, pluginRevision } = request;
  // 1. 已读卡片可暂留；旧上下文不能发送请求或读取新版本缓存。
  const current = catalog.plugins.find(plugin => plugin.id === pluginId);
  if (catalog.updating || current?.revision !== pluginRevision || definitions.get(pluginId)?.revision !== pluginRevision) {
    return Promise.reject(new WebPluginError(409, "插件界面正在更新或暂不可用，请刷新页面。", "plugin_ui_stale_revision"));
  }
  return enqueuePluginQuery(request, (signal) => queryWebPluginUi({ ...request, signal }));
}

export async function queryWebPluginUi({
  pluginId,
  pluginRevision,
  method,
  payload,
  slot,
  sessionId,
  signal,
}: {
  pluginId: string;
  pluginRevision: string;
  method: string;
  payload: Record<string, unknown>;
  slot?: PluginUiSlotName;
  sessionId?: string;
  signal: AbortSignal;
}): Promise<Record<string, unknown>> {
  const response = await fetch("/api/chat/plugin-ui/query", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      plugin_id: pluginId,
      plugin_revision: pluginRevision,
      method,
      payload,
      ...(slot ? { slot } : {}),
      session_id: sessionId ?? null,
    }),
    signal,
  });
  if (!response.ok) {
    const error = await webPluginError(response);
    if (response.status === 409 && error.code === "plugin_ui_stale_revision") {
      await refreshStaleCatalog();
    }
    throw error;
  }
  if (!staleCatalogRead && !catalog.updating && !catalog.error
      && catalog.plugins.some(item => item.id === pluginId && item.revision === pluginRevision)) {
    staleRecoveryAttempted = false;
  }
  return requireRecord(await response.json(), "插件响应");
}

class WebPluginError extends Error {
  constructor(readonly status: number, message: string, readonly code?: string) { super(message); }
}

/** 同一恢复周期只读取一次正式目录，不重放旧模块查询。 */
async function refreshStaleCatalog(): Promise<void> {
  if (staleCatalogRead) return staleCatalogRead;
  if (staleRecoveryAttempted) {
    throw new WebPluginError(409, "插件界面仍未恢复，请刷新页面。", "plugin_ui_stale_revision");
  }
  staleRecoveryAttempted = true;
  const read = loadWebPluginCatalog(AbortSignal.timeout(10_000));
  staleCatalogRead = read;
  try { await read; }
  catch (error) {
    throw new WebPluginError(409, `插件界面更新失败：${error instanceof Error ? error.message : String(error)}。请刷新页面。`, "plugin_ui_stale_revision");
  }
  finally {
    if (staleCatalogRead === read) staleCatalogRead = null;
    drainCatalogRecheck();
  }
}

async function webPluginError(response: Response): Promise<WebPluginError> {
  const value = await response.json().catch(() => null);
  const detail = value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>).detail : undefined;
  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    const body = detail as Record<string, unknown>;
    if (typeof body.code === "string" && typeof body.message === "string") {
      return new WebPluginError(response.status, body.message, body.code);
    }
  }
  return new WebPluginError(response.status, typeof detail === "string" ? detail : `插件请求失败 (${response.status})`);
}
