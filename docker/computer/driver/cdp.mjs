import { EventEmitter, once } from "node:events";
import { randomInt } from "node:crypto";

// 导航由参考实现自己的等待与 stopLoading 收尾掌管；CDP 层只兜底，不能抢先以 10 秒超时打断。
const NAVIGATE_CEILING_MS = 120_000;
// 把页面行为交给 Agent 处理的拦截，以及关掉它的命令；关掉后 Chromium 恢复原生行为、放行已暂停的响应。
const INTERCEPTIONS = new Map([
  ["Fetch.enable", ["Fetch.disable", {}]],
  ["Fetch.disable", ["Fetch.disable", {}]],
  ["Page.setInterceptFileChooserDialog", ["Page.setInterceptFileChooserDialog", { enabled: false }]],
  ["Input.setInterceptDrags", ["Input.setInterceptDrags", { enabled: false }]],
]);

/** 每个 WebSocket 拥有自己的请求表；断连同时拒绝全部等待者。 */
class CdpConnection extends EventEmitter {
  pending = new Map();
  nextId = 1;
  async open(url) {
    this.socket = new WebSocket(url);
    this.socket.addEventListener("message", ({ data }) => {
      const message = JSON.parse(data);
      if (message.id != null) {
        const pending = this.pending.get(message.id);
        if (!pending) return;
        this.pending.delete(message.id);
        clearTimeout(pending.timer);
        if (message.error) pending.reject(new Error(message.error.message));
        else pending.resolve(message.result);
      } else this.emit("event", message);
    });
    this.socket.addEventListener("close", () => {
      for (const pending of this.pending.values()) {
        clearTimeout(pending.timer);
        pending.reject(
          new Error("Chromium connection closed; earlier effects may remain"),
        );
      }
      this.pending.clear();
      this.emit("close");
    });
    await Promise.race([
      once(this.socket, "open"),
      new Promise((_, reject) => {
        const timer = setTimeout(() => {
          this.socket.close();
          reject(new Error("Chromium connection timed out"));
        }, 5000);
        this.socket.addEventListener("open", () => clearTimeout(timer), {
          once: true,
        });
        this.socket.addEventListener(
          "error",
          () => {
            clearTimeout(timer);
            reject(new Error("Chromium connection failed"));
          },
          { once: true },
        );
      }),
    ]);
    return this;
  }
  send(method, params = {}, sessionId, timeoutMs = 10_000) {
    if (this.socket.readyState !== WebSocket.OPEN)
      return Promise.reject(new Error("Chromium connection is closed"));
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP timeout: ${method}; effects may remain`));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      this.socket.send(
        JSON.stringify({
          id,
          method,
          params,
          ...(sessionId ? { sessionId } : {}),
        }),
      );
    });
  }
  close() {
    this.socket.close();
  }
}

export const SPACE_SENTINEL_URL = "about:blank#akashic-space";

const OPERATING_TAIL_MS = 600;
const FAVICON_CACHE_TTL_MS = 2500;
const sharedFaviconCaches = new Map();

function getSharedFaviconCache(endpointUrl) {
  let cache = sharedFaviconCaches.get(endpointUrl);
  if (!cache) {
    cache = { entries: new Map(), fetchedAt: 0, inflight: null };
    sharedFaviconCaches.set(endpointUrl, cache);
  }
  return cache;
}

function actionKindForCdp(method, commandParams = {}) {
  if (method === "Input.dispatchMouseEvent" || method === "Input.emulateTouchFromMouseEvent") {
    if (commandParams.type === "mouseWheel") return "scrolling";
    if (commandParams.type === "mousePressed" || commandParams.type === "mouseReleased") return "clicking";
    return "";
  }
  if (method === "Input.dispatchTouchEvent") return "clicking";
  if (method === "Input.dispatchKeyEvent" || method === "Input.insertText") return "typing";
  if (method === "Page.navigate" || method === "Page.reload" || method === "Page.navigateToHistoryEntry") return "navigating";
  if (method === "Page.captureScreenshot" || method.startsWith("Accessibility.") || method.startsWith("DOM.")) {
    return "reading";
  }
  if (method === "Runtime.evaluate") return "working";
  return "";
}

function safeFaviconUrl(value) {
  if (typeof value !== "string" || value.length === 0 || value.length > 2048) return "";
  if (/^data:image\/(png|jpeg|jpg|webp|gif|x-icon|vnd\.microsoft\.icon);/i.test(value)) return value;
  try {
    const parsed = new URL(value);
    // 仅允许 https 与白名单 data URL，避免 HTTPS 面板出现混合内容告警。
    if (parsed.protocol === "https:") return parsed.href;
  } catch {
    return "";
  }
  return "";
}

function faviconMatchesPage(cachedPageUrl, currentUrl) {
  if (!cachedPageUrl || !currentUrl) return true;
  if (cachedPageUrl === currentUrl) return true;
  try {
    return new URL(cachedPageUrl).origin === new URL(currentUrl).origin;
  } catch {
    return false;
  }
}

/** 每个标签都是同一块屏幕上的窗口：新窗口铺满屏幕，记录焦点版本、历史与 opener 以符合 Chromium 切回直觉。 */
export class Screen {
  front = null;
  focusVersion = 0;
  history = [];
  openers = new Map();

  noteFront(targetId) {
    if (!targetId) return this.focusVersion;
    this.front = targetId;
    this.focusVersion++;
    const existing = this.history.indexOf(targetId);
    if (existing >= 0) this.history.splice(existing, 1);
    this.history.push(targetId);
    if (this.history.length > 64) this.history.shift();
    return this.focusVersion;
  }

  clearFront() {
    this.front = null;
    this.focusVersion++;
    return this.focusVersion;
  }

  recordOpener(targetId, openerId) {
    if (targetId && openerId && targetId !== openerId) {
      this.openers.set(targetId, openerId);
    }
  }

  forget(targetId) {
    const openerId = this.openers.get(targetId) ?? null;
    this.openers.delete(targetId);
    for (const [child, parent] of this.openers) {
      if (parent === targetId) this.openers.delete(child);
    }
    const existing = this.history.indexOf(targetId);
    if (existing >= 0) this.history.splice(existing, 1);
    return openerId;
  }

  pickRecoveryTarget(liveTargetIds, closedTargetId, openerId = null) {
    if (openerId && openerId !== closedTargetId && liveTargetIds.has(openerId)) {
      return openerId;
    }
    for (let i = this.history.length - 1; i >= 0; i--) {
      const candidate = this.history[i];
      if (candidate !== closedTargetId && liveTargetIds.has(candidate)) {
        return candidate;
      }
    }
    return null;
  }

  // 全屏会把窗口提到最前；activate=false 时把观看者的窗口提回来，Agent 开后台标签不切走画面。
  async place(connection, targetId, { activate = false, expectedVersion = null } = {}) {
    const { windowId } = await connection.send("Browser.getWindowForTarget", { targetId });
    await connection.send("Browser.setWindowBounds", { windowId, bounds: { windowState: "fullscreen" } });
    if (expectedVersion !== null && this.focusVersion !== expectedVersion) {
      // 等待期间用户或其他前台操作已改变焦点版本；不再强行改写当前前台。
      if (this.front && this.front !== targetId) {
        await connection.send("Target.activateTarget", { targetId: this.front }).catch(() => {});
      }
      return false;
    }
    if (activate) {
      await connection.send("Target.activateTarget", { targetId });
      if (expectedVersion !== null && this.focusVersion !== expectedVersion) {
        if (this.front && this.front !== targetId) {
          await connection.send("Target.activateTarget", { targetId: this.front }).catch(() => {});
        }
        return false;
      }
      this.noteFront(targetId);
      return true;
    }
    if (this.front && this.front !== targetId) {
      const frontToRestore = this.front;
      const versionBefore = this.focusVersion;
      await connection.send("Target.activateTarget", { targetId: frontToRestore }).catch(() => {
        if (this.front === frontToRestore && this.focusVersion === versionBefore) {
          this.clearFront();
        }
      });
    }
    return true;
  }
  async show(connection, targetId, { expectedVersion = null } = {}) {
    if (expectedVersion !== null && this.focusVersion !== expectedVersion) return false;
    await connection.send("Target.activateTarget", { targetId });
    if (expectedVersion !== null && this.focusVersion !== expectedVersion) {
      if (this.front && this.front !== targetId) {
        await connection.send("Target.activateTarget", { targetId: this.front }).catch(() => {});
      }
      return false;
    }
    this.noteFront(targetId);
    return true;
  }
  async restoreFront(connection, expectedVersion = null) {
    if (!this.front) return;
    if (expectedVersion !== null && this.focusVersion !== expectedVersion) return;
    await connection.send("Target.activateTarget", { targetId: this.front }).catch(() => {});
  }
}

/** 每个后端绑定一个浏览器端点，并可限制为一个匿名 Context；主后端排除全部匿名 Context。 */
export class BrowserBackend extends EventEmitter {
  constructor(
    url = "http://127.0.0.1:9222",
    name = "Akashic Chromium",
    browserContextId = null,
    excluded = new Set(),
    screen = new Screen(),
  ) {
    super();
    this.url = url;
    this.name = name;
    this.browserContextId = browserContextId;
    this.excluded = excluded;
    this.screen = screen;
  }
  tabs = new Map();
  connections = new Map();
  connecting = new Map();
  nextTab = randomInt(1, 2 ** 40);
  inputs = new Map();
  expressions = new Map();
  sessionNames = new Map();
  interceptions = new Map();
  intercepting = true;
  hiddenTargets = new Set();
  hiddenTargetRoots = new Map();
  creatingInternalTargets = 0;
  tabActivity = new Map();
  windowIds = new Map();
  pendingTabMeta = new Map();
  keptGraceMs = 15 * 60_000;
  listChain = Promise.resolve();
  connectedViaStart = false;
  noteTabMeta(targetId, meta = {}) {
    if (!targetId) return;
    const existing = this.tabs.get(targetId);
    if (existing) {
      if (meta.origin) existing.origin = meta.origin;
      if (meta.created) existing.created = meta.created;
      if (meta.ephemeral !== undefined) existing.ephemeral = Boolean(meta.ephemeral);
      if (meta.lastActiveAt !== undefined) existing.lastActiveAt = meta.lastActiveAt;
      if (meta.keptUntil !== undefined) existing.keptUntil = meta.keptUntil;
      return;
    }
    const pending = this.pendingTabMeta.get(targetId) ?? {};
    this.pendingTabMeta.set(targetId, { ...pending, ...meta });
  }
  touchTab(targetId, now = Date.now()) {
    if (!targetId) return;
    const tab = this.tabs.get(targetId);
    if (tab) {
      tab.lastActiveAt = now;
      return;
    }
    this.noteTabMeta(targetId, { lastActiveAt: now });
  }
  async setTabLifecycleState(targetId, state) {
    if (!this.browser || !targetId) return false;
    const tab = this.tabs.get(targetId);
    if (!tab) return false;
    const wantFrozen = state === "frozen";
    if (tab.frozen === wantFrozen) return true;
    // 已有常驻页面 CDP 连接时直接复用，否则临时附着并立刻释放，不额外驻留 WebSocket。
    const existingConn = this.connections.get(tab.id);
    if (existingConn) {
      try {
        await existingConn.send("Page.setWebLifecycleState", { state }, undefined, 3000);
        tab.frozen = wantFrozen;
        return true;
      } catch {
        return false;
      }
    }
    let sessionId = null;
    try {
      ({ sessionId } = await this.browser.send("Target.attachToTarget", { targetId, flatten: true }, undefined, 3000));
      await this.browser.send("Page.setWebLifecycleState", { state }, sessionId, 3000);
      tab.frozen = wantFrozen;
      return true;
    } catch {
      return false;
    } finally {
      if (sessionId) {
        await this.browser.send("Target.detachFromTarget", { sessionId }, undefined, 2000).catch(() => {});
      }
    }
  }
  async freezeTab(targetId) {
    return this.setTabLifecycleState(targetId, "frozen");
  }
  async unfreezeTab(targetId) {
    const tab = this.tabs.get(targetId);
    if (!tab || !tab.frozen) return true;
    const ok = await this.setTabLifecycleState(targetId, "active");
    if (!ok) tab.frozen = false;
    return ok;
  }
  async start() {
    const response = await fetch(`${this.url}/json/version`, {
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok)
      throw new Error(`Chromium discovery returned ${response.status}`);
    const { webSocketDebuggerUrl } = await response.json();
    this.browser = await new CdpConnection().open(webSocketDebuggerUrl);
    this.connectedViaStart = true;
    this.browser.on("close", () => this.emit("disconnected"));
  }
  beginTabAction(targetId, action) {
    if (!targetId || !action) return null;
    const token = Symbol(action);
    let entry = this.tabActivity.get(targetId);
    const wasOperating = Boolean(entry && (entry.actions.size > 0 || Date.now() < entry.tailUntil));
    const prevAction = entry?.action ?? "";
    if (!entry) {
      entry = { actions: new Map(), action, tailUntil: 0, timer: null };
      this.tabActivity.set(targetId, entry);
    }
    if (entry.timer) {
      clearTimeout(entry.timer);
      entry.timer = null;
    }
    entry.actions.set(token, action);
    entry.action = action;
    entry.tailUntil = 0;
    if (!wasOperating || prevAction !== action) this.emit("tabActivity");
    return token;
  }
  endTabAction(targetId, token = null) {
    const entry = this.tabActivity.get(targetId);
    if (!entry) return;
    if (token) entry.actions.delete(token);
    else {
      const firstKey = entry.actions.keys().next().value;
      if (firstKey) entry.actions.delete(firstKey);
    }
    if (entry.actions.size > 0) {
      const remainingAction = [...entry.actions.values()].at(-1) || "working";
      if (remainingAction !== entry.action) {
        entry.action = remainingAction;
        this.emit("tabActivity");
      }
      return;
    }
    entry.tailUntil = Date.now() + OPERATING_TAIL_MS;
    if (entry.timer) clearTimeout(entry.timer);
    entry.timer = setTimeout(() => {
      entry.timer = null;
      if (entry.actions.size === 0 && Date.now() >= entry.tailUntil) {
        this.tabActivity.delete(targetId);
        this.emit("tabActivity");
      }
    }, OPERATING_TAIL_MS + 20);
    entry.timer.unref?.();
  }
  clearIdleTabActivity() {
    let changed = false;
    for (const [targetId, entry] of this.tabActivity) {
      if (entry.actions.size > 0) continue;
      if (entry.timer) clearTimeout(entry.timer);
      this.tabActivity.delete(targetId);
      changed = true;
    }
    if (changed) this.emit("tabActivity");
  }
  tabOperationState(targetId) {
    const entry = this.tabActivity.get(targetId);
    if (!entry) return { operating: false, inFlight: false, action: "" };
    if (entry.actions.size > 0) {
      return { operating: true, inFlight: true, action: entry.action || "working" };
    }
    if (Date.now() < entry.tailUntil) {
      return { operating: true, inFlight: false, action: entry.action || "working" };
    }
    return { operating: false, inFlight: false, action: "" };
  }
  cachedFavicon(targetId, currentUrl) {
    // 匿名标签从不下发远端站点图标，避免观看端暴露匿名访问痕迹。
    if (this.browserContextId) return "";
    const cache = getSharedFaviconCache(this.url);
    const entry = cache.entries.get(targetId);
    if (!entry) return "";
    return faviconMatchesPage(entry.pageUrl, currentUrl) ? entry.favicon : "";
  }
  scheduleFaviconRefresh() {
    // 脱离 listTabs/焦点恢复关键路径；匿名 Context 与离线单测不刷新图标。
    if (!this.connectedViaStart || this.browserContextId) return;
    const cache = getSharedFaviconCache(this.url);
    if (Date.now() - cache.fetchedAt < FAVICON_CACHE_TTL_MS || cache.inflight) return;
    cache.inflight = (async () => {
      let changed = false;
      try {
        const response = await fetch(`${this.url}/json/list`, {
          signal: AbortSignal.timeout(250),
        });
        if (!response.ok) return;
        const items = await response.json();
        if (!Array.isArray(items)) return;
        const next = new Map();
        for (const item of items) {
          if (item && typeof item.id === "string") {
            const favicon = safeFaviconUrl(item.faviconUrl);
            if (favicon) {
              next.set(item.id, { pageUrl: typeof item.url === "string" ? item.url : "", favicon });
            }
          }
        }
        for (const [targetId, tab] of this.tabs) {
          const prev = tab.favicon ?? "";
          const entry = next.get(targetId);
          const cur = entry && faviconMatchesPage(entry.pageUrl, tab.url) ? entry.favicon : "";
          if (prev !== cur) changed = true;
        }
        cache.entries = next;
      } catch {
        // 瞬时超时不阻塞标签目录读取。
      } finally {
        cache.fetchedAt = Date.now();
        cache.inflight = null;
      }
      if (changed) this.emit("tabActivity");
    })();
  }
  listTabs() {
    // 串行化单后端目录枚举，避免并发快照逆序覆盖或误删新建标签与认领归属。
    const run = () => this.listTabsOnce();
    const next = this.listChain.then(run, run);
    this.listChain = next.catch(() => {});
    return next;
  }
  async listTabsOnce() {
    this.scheduleFaviconRefresh();
    const seenBefore = new Set(this.tabs.keys());
    const { targetInfos } = await this.browser.send("Target.getTargets");
    const live = new Set();
    const now = Date.now();
    const matched = targetInfos.filter(
      (item) =>
        item.type === "page" &&
        !this.hiddenTargets.has(item.targetId) &&
        item.url !== SPACE_SENTINEL_URL &&
        (this.browserContextId
          ? item.browserContextId === this.browserContextId
          : !this.excluded.has(item.browserContextId)),
    );
    // 仅对尚未缓存 windowId 的新目标并发查询一次 Browser.getWindowForTarget，
    // 稳态下把 O(N) 串行 CDP 降为 O(1)（零额外往返）。
    const missingWindowTargets = matched.filter((item) => !this.windowIds.has(item.targetId));
    if (missingWindowTargets.length > 0) {
      await Promise.all(
        missingWindowTargets.map(async (target) => {
          try {
            const { windowId } = await this.browser.send(
              "Browser.getWindowForTarget",
              { targetId: target.targetId },
            );
            this.windowIds.set(target.targetId, windowId);
          } catch {
            // 单目标窗口查询瞬时失败不删除已有归属。
          }
        }),
      );
    }
    const results = [];
    for (const target of matched) {
      // 以 Target.getTargets 结果为准认定存活；单目标窗口查询瞬时失败不删除已有归属。
      live.add(target.targetId);
      const windowId = this.windowIds.get(target.targetId);
      if (windowId === undefined) continue;
      let tab = this.tabs.get(target.targetId);
      if (!tab) {
        const pending = this.pendingTabMeta.get(target.targetId);
        this.pendingTabMeta.delete(target.targetId);
        tab = {
          id: this.nextTab++,
          targetId: target.targetId,
          created: pending?.created ?? null,
          claimed: null,
          status: null,
          origin: pending?.origin ?? (pending?.created ? "agent" : "external"),
          createdAt: pending?.createdAt ?? now,
          lastActiveAt: pending?.lastActiveAt ?? now,
          frozen: false,
          ephemeral: Boolean(pending?.ephemeral),
          keptUntil: pending?.keptUntil ?? null,
        };
        this.tabs.set(target.targetId, tab);
      } else if (tab.url && target.url && tab.url !== target.url) {
        tab.lastActiveAt = now;
      }
      Object.assign(tab, {
        url: target.url,
        title: target.title,
        favicon: this.cachedFavicon(target.targetId, target.url),
      });
      results.push({
        id: tab.id,
        title: tab.title,
        url: tab.url,
        favicon: tab.favicon,
        windowId,
      });
    }
    for (const [id, tab] of this.tabs)
      if (seenBefore.has(id) && !live.has(id)) {
        this.connections.get(tab.id)?.close();
        this.connections.delete(tab.id);
        this.tabs.delete(id);
        this.windowIds.delete(id);
        this.pendingTabMeta.delete(id);
        const activity = this.tabActivity.get(id);
        if (activity?.timer) clearTimeout(activity.timer);
        this.tabActivity.delete(id);
      }
    // 保持稳定的创建/发现顺序，避免 Chromium Target.getTargets 重排导致标签条乱跳。
    results.sort((a, b) => a.id - b.id);
    return results;
  }
  tab(id) {
    const tab = [...this.tabs.values()].find((tab) => tab.id === id);
    if (!tab)
      throw new Error(`Unknown or stale browser tab: ${id}; list tabs again`);
    return tab;
  }
  async attach(id) {
    if (this.connections.has(id)) return this.connections.get(id);
    if (!this.connecting.has(id))
      this.connecting.set(
        id,
        this.openTab(id).finally(() => this.connecting.delete(id)),
      );
    return this.connecting.get(id);
  }
  async openTab(id) {
    if (this.connections.has(id)) return this.connections.get(id);
    const tab = this.tab(id);
    const connection = await new CdpConnection().open(
      `${this.url.replace("http", "ws")}/devtools/page/${tab.targetId}`,
    );
    this.connections.set(id, connection);
    connection.on("event", (event) =>
      this.emit("event", {
        source: {
          tabId: id,
          ...(event.sessionId ? { sessionId: event.sessionId } : {}),
        },
        method: event.method,
        params: event.params ?? {},
      }),
    );
    connection.on("close", () => {
      if (this.connections.get(id) === connection) this.connections.delete(id);
      for (const [key, record] of this.interceptions)
        if (record.connection === connection) this.interceptions.delete(key);
    });
    return connection;
  }
  // Agent 开的拦截按标签、子 session 和种类记下；暂停期间新开的拦截立即关掉，恢复时按原参数重开。
  async recordInterception(target, method, params, connection) {
    const off = INTERCEPTIONS.get(method);
    const key = JSON.stringify([target.tabId, target.sessionId ?? "", off[0]]);
    if (method === "Fetch.disable" || (method !== "Fetch.enable" && !params.enabled))
      return void this.interceptions.delete(key);
    this.interceptions.set(key, { connection, sessionId: target.sessionId, on: [method, params], off });
    if (!this.intercepting) await connection.send(...off, target.sessionId);
  }
  // 关掉 Fetch 会放行全部已暂停的响应；关不掉就断开连接，Chromium 同样会放行并恢复原生行为。
  async setInterception(on) {
    if (this.intercepting === on) return;
    this.intercepting = on;
    await Promise.all([...this.interceptions.values()].map(async (record) => {
      try {
        await record.connection.send(...(on ? record.on : record.off), record.sessionId, 2000);
      } catch (error) {
        console.error("Computer request interception switch failed:", error.message);
        record.connection.close();
      }
    }));
  }
  /** 记录已送出的输入，取消后用相同 CDP target 发送 release。 */
  async execute(params, context) {
    const { target, method, commandParams = {} } = params;
    const tab = this.tab(target.tabId);
    if (tab.frozen) await this.unfreezeTab(tab.targetId);
    tab.lastActiveAt = Date.now();
    const connection = await this.attach(target.tabId);
    const key = JSON.stringify([context?.session_id, target.tabId, target.sessionId ?? ""]);
    let input = this.inputs.get(key);
    if (!input) {
      input = {
        owner: context?.session_id,
        target,
        buttons: new Map(),
        keys: new Map(),
        touch: false,
        emulatedTouch: null,
      };
      this.inputs.set(key, input);
    }
    if (method === "Input.dispatchMouseEvent") {
      if (commandParams.type === "mousePressed")
        input.buttons.set(commandParams.button, { ...commandParams });
    }
    if (method === "Input.dispatchKeyEvent") {
      const code =
        commandParams.code ??
        commandParams.key ??
        commandParams.windowsVirtualKeyCode;
      if (["keyDown", "rawKeyDown"].includes(commandParams.type))
        input.keys.set(code, { ...commandParams });
    }
    if (
      method === "Input.dispatchTouchEvent" &&
      ["touchStart", "touchMove"].includes(commandParams.type)
    )
      input.touch = true;
    if (method === "Input.emulateTouchFromMouseEvent") {
      if (commandParams.type === "mousePressed")
        input.emulatedTouch = { ...commandParams };
      if (commandParams.type === "mouseMoved" && input.emulatedTouch)
        Object.assign(input.emulatedTouch, {
          x: commandParams.x,
          y: commandParams.y,
        });
    }
    if (method === "Page.close") {
      this.checkOwner(tab, context);
    }
    const actionKind = actionKindForCdp(method, commandParams);
    const actionToken = actionKind ? this.beginTabAction(tab.targetId, actionKind) : null;
    // 在发送实际输入前捕获焦点版本，防止后台输入回执迟到时正好切到该页而错画旧光标。
    const inputFocusVersion = tab.targetId === this.screen.front ? this.screen.focusVersion : -1;
    let result;
    try {
      result = await connection.send(
        method,
        commandParams,
        target.sessionId,
        params.timeoutMs ?? (method === "Page.navigate" ? NAVIGATE_CEILING_MS : undefined),
      );
    } finally {
      if (actionToken) this.endTabAction(tab.targetId, actionToken);
    }
    if (INTERCEPTIONS.has(method))
      await this.recordInterception(target, method, commandParams, connection);
    if (
      method === "Input.dispatchMouseEvent" &&
      commandParams.type === "mouseReleased"
    )
      input.buttons.delete(commandParams.button);
    if (method === "Input.dispatchKeyEvent" && commandParams.type === "keyUp")
      input.keys.delete(
        commandParams.code ??
          commandParams.key ??
          commandParams.windowsVirtualKeyCode,
      );
    if (
      method === "Input.dispatchTouchEvent" &&
      ["touchEnd", "touchCancel"].includes(commandParams.type)
    )
      input.touch = false;
    if (
      method === "Input.emulateTouchFromMouseEvent" &&
      commandParams.type === "mouseReleased"
    )
      input.emulatedTouch = null;
    // 只投影输入前后均处于同一前台版本的已完成输入；后台标签操作不把光标画到用户正在看的页面上。
    if (this.listenerCount("cursor") && inputFocusVersion >= 0
      && tab.targetId === this.screen.front && this.screen.focusVersion === inputFocusVersion) {
      const point = method === "Input.dispatchTouchEvent" ? commandParams.touchPoints?.[0] : commandParams;
      const mouse = ["Input.dispatchMouseEvent", "Input.emulateTouchFromMouseEvent"].includes(method)
        && ["mouseMoved", "mousePressed", "mouseWheel"].includes(commandParams.type);
      const touch = method === "Input.dispatchTouchEvent"
        && ["touchStart", "touchMove"].includes(commandParams.type);
      if (mouse || touch) await this.publishCursor(connection, point,
        ["mousePressed", "touchStart"].includes(commandParams.type) ? "click" : "move", tab.targetId, inputFocusVersion);
    }
    return result;
  }
  /** 将主页面 CSS 坐标换算到同一 X11 桌面；投影失败不重试已送出的输入。 */
  async publishCursor(connection, point, kind, targetId, expectedVersion = null) {
    const version = expectedVersion ?? this.screen.focusVersion;
    if (targetId && (targetId !== this.screen.front || this.screen.focusVersion !== version)) return;
    try {
      // 1. 页面必须正在显示；浏览器缩放包含在 DPR 中，装饰边框不缩放。
      const { result, exceptionDetails } = await connection.send("Runtime.evaluate", {
        expression: `(() => {
          if (document.visibilityState !== "visible") return null;
          const scale = devicePixelRatio;
          const border = Math.max(0, (outerWidth - innerWidth * scale) / 2);
          return {x: screenX + border + ${JSON.stringify(point.x)} * scale,
            y: screenY + outerHeight - innerHeight * scale - border + ${JSON.stringify(point.y)} * scale,
            width: screen.width, height: screen.height};
        })()`, returnByValue: true,
      }, undefined, 250);
      if (exceptionDetails) throw new Error(exceptionDetails.text);
      if (targetId && (targetId !== this.screen.front || this.screen.focusVersion !== version)) return;
      // 2. 隐藏标签或桌面外的点击不把坐标画到当前桌面上。
      const value = result.value;
      const visible = value && value.x >= 0 && value.y >= 0
        && value.x < value.width && value.y < value.height;
      this.emit("cursor", { point: visible ? { ...value, kind } : null, targetId: targetId ?? "" });
    } catch (error) {
      if (targetId && (targetId !== this.screen.front || this.screen.focusVersion !== version)) return;
      console.error("Computer browser cursor read failed:", error.message);
      this.emit("cursor", { point: null, error: "操作位置读取失败", targetId: targetId ?? "" });
    }
  }
  checkOwner(tab, context) {
    const owner = tab.created ?? tab.claimed;
    if (!context || owner?.session_id !== context.session_id)
      throw new Error(
        "Claim this tab in the current Session before closing or marking it: "
          + "find it in await browser.user.openTabs() and pass that object to browser.user.claimTab()",
      );
  }
  async call(method, params = {}, context) {
    switch (method) {
      case "ping":
        return "pong";
      case "getInfo":
        return {
          type: "cdp",
          name: this.name,
          family: "chrome",
          capabilities: { browser: [], tab: [] },
          apiSupportOverrides: {
            "Browser.user": true,
            "Tab.markDeliverable": true,
            "Tab.markHandoff": true,
          },
        };
      case "getTabs":
      case "getUserTabs":
        return this.listTabs();
      case "attach":
        await this.attach(params.tabId);
        return;
      case "detach":
        this.connections.get(params.tabId)?.close();
        this.connections.delete(params.tabId);
        return;
      case "attachTarget": {
        const connection = await this.attach(params.tabId);
        return connection.send("Target.attachToTarget", {
          targetId: params.targetId,
          flatten: true,
        });
      }
      case "detachTarget":
        return (await this.attach(params.tabId)).send(
          "Target.detachFromTarget",
          { targetId: params.targetId },
        );
      case "executeCdp":
        return this.execute(params, context);
      case "executeCdpWithCachedExpression": {
        const { expressionCacheKey: key, commandParams } = params;
        if (commandParams.expression != null)
          this.expressions.set(key, commandParams.expression);
        if (!this.expressions.has(key)) return { kind: "cache_miss" };
        return {
          kind: "executed",
          result: await this.execute(
            {
              ...params,
              commandParams: {
                ...commandParams,
                expression: this.expressions.get(key),
              },
            },
            context,
          ),
        };
      }
      case "createTab": {
        // 每个 Agent 标签是独立窗口：互不遮挡渲染，也不切走用户正在看的标签。
        this.creatingInternalTargets++;
        let targetId;
        try {
          ({ targetId } = await this.browser.send("Target.createTarget", {
            url: "about:blank",
            newWindow: true,
            background: true,
            ...(this.browserContextId
              ? { browserContextId: this.browserContextId }
              : {}),
          }));
        } finally {
          this.creatingInternalTargets--;
        }
        const now = Date.now();
        this.noteTabMeta(targetId, {
          origin: "agent",
          created: {
            session_id: context.session_id,
            turn_id: context.turn_id,
          },
          createdAt: now,
          lastActiveAt: now,
        });
        await this.screen.place(this.browser, targetId);
        await this.listTabs();
        const tab = this.tabs.get(targetId);
        tab.origin = "agent";
        tab.created = {
          session_id: context.session_id,
          turn_id: context.turn_id,
        };
        tab.lastActiveAt = now;
        return { id: tab.id, title: tab.title, url: tab.url };
      }
      case "claimUserTab": {
        await this.listTabs();
        const tab = this.tab(params.tabId);
        const owner = tab.created ?? tab.claimed;
        if (owner && owner.session_id !== context.session_id)
          throw new Error("Tab belongs to another live Session");
        if (tab.frozen) await this.unfreezeTab(tab.targetId);
        tab.claimed = {
          session_id: context.session_id,
          turn_id: context.turn_id,
        };
        tab.lastActiveAt = Date.now();
        return { id: tab.id, title: tab.title, url: tab.url };
      }
      case "markTab":
        this.checkOwner(this.tab(params.tabId), context);
        this.tab(params.tabId).status = params.status;
        return;
      case "nameSession":
        this.sessionNames.set(context.session_id, params.name);
        return;
      case "moveMouse": {
        // 浏览器 UI 的指针移动不能松开 CDP 已按住的键，否则网页会中断拖拽。
        const held = this.inputs.get(JSON.stringify([context?.session_id, params.tabId, ""]))?.buttons;
        const masks = { left: 1, right: 2, middle: 4, back: 8, forward: 16 };
        let buttons = 0;
        for (const button of held?.keys() ?? []) buttons |= masks[button];
        return this.execute({
          target: { tabId: params.tabId },
          method: "Input.dispatchMouseEvent",
          commandParams: {
            type: "mouseMoved", x: params.x, y: params.y,
            button: held?.keys().next().value ?? "none", buttons,
          },
        });
      }
      case "turnEnded":
        return this.endTurn(context);
      default:
        throw new Error(
          `Browser backend method is unavailable in this container: ${method}`,
        );
    }
  }
  async endTurn({ session_id, turn_id }) {
    const now = Date.now();
    for (const tab of [...this.tabs.values()]) {
      const owned = tab.created ?? tab.claimed;
      if (owned?.session_id !== session_id || owned?.turn_id !== turn_id)
        continue;
      const keep = ["deliverable", "handoff"].includes(tab.status);
      if (tab.created && !keep) {
        try {
          await this.browser.send("Target.closeTarget", {
            targetId: tab.targetId,
          });
        } catch {
          // 目标可能已被页面脚本或用户关闭。
        }
      } else if (keep) {
        // deliverable / handoff 保留一段保护宽限期，之后仍纳入统一的冻结与空闲治理，不再成为永久孤儿。
        tab.lastActiveAt = now;
        tab.keptUntil = now + this.keptGraceMs;
        tab.ephemeral = false;
      }
      tab.created = null;
      tab.claimed = null;
      tab.status = null;
    }
  }
  /** reset Session 时同步关闭该 Session 遗留且未标记保留的 Agent 标签，防止会话重置后泄漏。 */
  async closeSessionTabs(sessionId) {
    if (!this.browser || !sessionId) return 0;
    let closed = 0;
    for (const tab of [...this.tabs.values()]) {
      if (tab.created?.session_id !== sessionId) continue;
      if (["deliverable", "handoff"].includes(tab.status)) {
        tab.created = null;
        tab.claimed = null;
        tab.status = null;
        tab.keptUntil = Date.now() + this.keptGraceMs;
        continue;
      }
      try {
        const res = await this.browser.send("Target.closeTarget", { targetId: tab.targetId }, undefined, 5000);
        if (res?.success !== false) closed++;
      } catch {
        // 已关闭则忽略。
      }
      tab.created = null;
      tab.claimed = null;
      tab.status = null;
    }
    return closed;
  }
  /** 只松开这个 Session 按住的键鼠；不给 Session 时松开全部（人工接管与关闭）。 */
  async releaseInputs(sessionId) {
    const errors = [];
    for (const input of this.inputs.values()) {
      if (sessionId !== undefined && input.owner !== sessionId) continue;
      const connection = this.connections.get(input.target.tabId);
      if (!connection) {
        if (
          input.buttons.size ||
          input.keys.size ||
          input.touch ||
          input.emulatedTouch
        )
          errors.push(
            new Error("Lost CDP input owner; release cannot be confirmed"),
          );
        continue;
      }
      if (input.touch) {
        try {
          await connection.send(
            "Input.dispatchTouchEvent",
            { type: "touchCancel", touchPoints: [] },
            input.target.sessionId,
          );
          input.touch = false;
        } catch (error) {
          errors.push(error);
        }
      }
      if (input.emulatedTouch) {
        try {
          await connection.send(
            "Input.emulateTouchFromMouseEvent",
            { ...input.emulatedTouch, type: "mouseReleased" },
            input.target.sessionId,
          );
          input.emulatedTouch = null;
        } catch (error) {
          errors.push(error);
        }
      }
      for (const [button, params] of input.buttons) {
        try {
          await connection.send(
            "Input.dispatchMouseEvent",
            { ...params, type: "mouseReleased", buttons: 0 },
            input.target.sessionId,
          );
          input.buttons.delete(button);
        } catch (error) {
          errors.push(error);
        }
      }
      for (const [key, params] of input.keys) {
        try {
          await connection.send(
            "Input.dispatchKeyEvent",
            { ...params, type: "keyUp" },
            input.target.sessionId,
          );
          input.keys.delete(key);
        } catch (error) {
          errors.push(error);
        }
      }
    }
    for (const [key, input] of this.inputs)
      if (
        !input.buttons.size &&
        !input.keys.size &&
        !input.touch &&
        !input.emulatedTouch
      )
        this.inputs.delete(key);
    if (errors.length)
      throw new AggregateError(errors, "Browser input release failed");
  }
  close() {
    for (const entry of this.tabActivity.values()) {
      if (entry.timer) clearTimeout(entry.timer);
    }
    this.tabActivity.clear();
    this.windowIds.clear();
    this.pendingTabMeta.clear();
    for (const connection of this.connections.values()) connection.close();
    this.connections.clear();
    this.browser?.close();
  }
}
