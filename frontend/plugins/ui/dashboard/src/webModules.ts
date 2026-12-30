import { registerAsset } from "./performance-observers";
import type { WebHostContextV1 } from "@akashic/web-ui-v1";
import { once, type Disposer } from "./webDisposal";
import { isRecord, type WebModulePayload, type WebUiBootstrap, verifyAssetAsync } from "./webBootstrap";

export interface WebModuleExports {
  activate(ctx: WebHostContextV1 | Pick<WebHostContextV1, "themes">): Disposer;
}

/** 提前下载 Host SDK；modulepreload 不执行读取共享 runtime 的模块正文。 */
export function preloadHostModules(): HTMLLinkElement[] {
  // URL 只由页面的 import map 拥有，避免再维护一份 SDK 路径表。
  const map = document.querySelector<HTMLScriptElement>('script[type="importmap"]');
  if (!map) throw new Error("Web Host import map is missing");
  const { imports } = JSON.parse(map.text) as { imports: Record<string, string> };
  return Object.values(imports).filter((href) => href.startsWith("/dashboard/assets/sdk/")).map((href) => {
    const link = document.createElement("link");
    link.rel = "modulepreload";
    link.href = href;
    document.head.appendChild(link);
    return link;
  });
}

// 模块 import 双通道:暖启动按内容寻址 URL import,V8 code cache 以 URL 为身份
// 跨重启复用编译结果;首访、目录换代或缓存失效时回落到 bootstrap 内联字节的
// blob import,冷启动网络量与字节围栏不变。
const cachedCatalogKey = "akashic.webui.modules.v1";
// A URL module is evaluated once per document; later catalogs need fresh instances.
const importedModuleUrls = new Set<string>();

function moduleUrl(pluginId: string, sha256: string): string {
  return `/api/chat/web-ui/module?plugin_id=${encodeURIComponent(pluginId)}&sha256=${sha256}`;
}

async function importModuleFromBytes(module: WebModulePayload): Promise<WebModuleExports> {
  // 只有真正执行内联字节时才支付整模块哈希;URL import 的字节由服务端按摘要围栏。
  await verifyAssetAsync(module.module, module.moduleBytes, module.moduleSha256);
  const url = URL.createObjectURL(new Blob([module.module], { type: "text/javascript" }));
  registerAsset(url, module);
  try {
    return await import(/* @vite-ignore */ url) as WebModuleExports;
  } finally {
    URL.revokeObjectURL(url);
  }
}

/** Load cache hints without executing code from an old catalog. */
export function loadCachedDigests(): Map<string, string> {
  const digests = new Map<string, string>();
  try {
    const stored = JSON.parse(localStorage.getItem(cachedCatalogKey) ?? "null") as unknown;
    if (!isRecord(stored) || !isRecord(stored.modules)) return digests;
    for (const [pluginId, sha256] of Object.entries(stored.modules)) {
      if (typeof sha256 === "string" && /^[0-9a-f]{64}$/.test(sha256)) digests.set(pluginId, sha256);
    }
  } catch (error) {
    if (!(error instanceof SyntaxError) && !(error instanceof DOMException)) throw error;
    // Unavailable or damaged cache hints leave the inline path available.
  }
  return digests;
}

export function rememberCatalogDigests(bootstrap: WebUiBootstrap): void {
  try {
    const modules: Record<string, string> = {};
    for (const module of bootstrap.modules) modules[module.pluginId] = module.moduleSha256;
    localStorage.setItem(cachedCatalogKey, JSON.stringify({ modules }));
  } catch (error) {
    if (!(error instanceof DOMException)) throw error;
    // 存储不可写时下一次启动退回内联字节路径。
  }
}

// 首屏读取（会话、目录、历史、插件资源）都在挂载后几秒内发出；补缓存再等一会儿，不在弱网上和它们抢连接与带宽。
const MODULE_WARM_DELAY_MS = 20_000;

/** 内联字节路径启动后,首屏读取过后空闲时把内容寻址 URL 写入 HTTP 缓存,下一次暖启动才能命中。 */
export function warmModuleCache(modules: WebModulePayload[]): void {
  const idle = (callback: () => void) => window.setTimeout(() => window.requestIdleCallback
    ? window.requestIdleCallback(callback) : callback(), MODULE_WARM_DELAY_MS);
  idle(() => {
    const connection = (navigator as { connection?: { saveData?: boolean } }).connection;
    if (connection?.saveData) return;
    for (const module of modules) {
      if (module.bundleSha256) continue;
      // 预热只为下次打开，低优先级，不和当前页面的请求抢连接。
      void fetch(moduleUrl(module.pluginId, module.moduleSha256), { priority: "low" })
        .then((response) => response.blob())
        .catch(() => undefined);
    }
  });
}

/** 按实际 HTTP 缓存选择导入路径，缺失时校验并执行当前目录的内联字节。 */
export async function importModule(
  module: WebModulePayload,
  cached: Map<string, string>,
): Promise<WebModuleExports> {
  if (module.bundleSha256) {
    const url = `/dashboard/modules/${module.bundleSha256}/web_module.js`;
    registerAsset(url, module);
    return import(/* @vite-ignore */ url) as Promise<WebModuleExports>;
  }
  const url = moduleUrl(module.pluginId, module.moduleSha256);
  if (cached.get(module.pluginId) === module.moduleSha256 && !importedModuleUrls.has(url)) {
    // 1. 本机摘要只说明执行过，不证明 HTTP 缓存仍在；提前刷新、缓存逐出和省流量都会缺缓存。
    // 只查缓存，不为启动响应里已经携带的模块再等一次网络下载；未命中撤回提示，让空闲预热补缓存。
    let response: Response;
    try {
      response = await fetch(url, { cache: "only-if-cached", mode: "same-origin" });
    } catch (error) {
      // Chromium 的缓存未命中返回 TypeError，而不是规范中的 504 响应。
      if (!(error instanceof TypeError)) throw error;
      cached.delete(module.pluginId);
      return importModuleFromBytes(module);
    }
    await response.body?.cancel();
    if (!response.ok) {
      cached.delete(module.pluginId);
      return importModuleFromBytes(module);
    }
    // 2. 当前目录已批准该模块；跨页面复用编译缓存，同一页面换目录仍创建新模块实例。
    if (importedModuleUrls.has(url)) return importModuleFromBytes(module);
    importedModuleUrls.add(url);
    registerAsset(url, module);
    return (import(/* @vite-ignore */ url) as Promise<WebModuleExports>)
      .catch(() => importModuleFromBytes(module));
  }
  return importModuleFromBytes(module);
}

// 不同模块常携带字节相同的样式表（共享底包分别打包）：按样式哈希引用计数共享同一个
// <style>，最后一个使用者释放才移除。@scope 锚点是内容哈希，宿主元素本就各自带同一哈希。
const installedStyles = new Map<string, { element: HTMLStyleElement; users: number }>();

export function installStyle(module: WebModulePayload): Disposer {
  const scope = styleScopeId(module);
  const existing = installedStyles.get(scope);
  if (existing && existing.element.isConnected) {
    existing.users += 1;
    return once(() => releaseStyle(scope));
  }
  const style = document.createElement("style");
  style.dataset.akashicModuleStyle = module.pluginId;
  style.textContent = `@scope ([data-akashic-style="${scope}"]) {\n${module.stylesheet}\n}`;
  document.head.appendChild(style);
  installedStyles.set(scope, { element: style, users: 1 });
  return once(() => releaseStyle(scope));
}

function releaseStyle(scope: string): void {
  const installed = installedStyles.get(scope);
  if (!installed) return;
  installed.users -= 1;
  if (installed.users > 0) return;
  installedStyles.delete(scope);
  installed.element.remove();
}

export function styleScopeId(module: WebModulePayload): string {
  return module.stylesheetSha256 ?? module.moduleSha256;
}

/** 候选模块先下载，正式提交时才启用已按包根选择器限定的共享样式。 */
export function prepareBundleStyle(module: WebModulePayload) {
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.media = "not all";
  link.href = `/dashboard/modules/${module.bundleSha256}/static/web/style-${module.bundleStyleSha256}.css`;
  const ready = new Promise<void>((resolve, reject) => {
    link.onload = () => resolve();
    link.onerror = () => reject(new Error(`界面样式加载失败 ${link.href}`));
  });
  document.head.append(link);
  return { ready, apply: () => { link.media = "all"; }, close: once(() => link.remove()) };
}
