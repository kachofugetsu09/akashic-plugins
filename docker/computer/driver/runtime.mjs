import { randomUUID } from "node:crypto";
import { Worker } from "node:worker_threads";
import { mkdtemp, writeFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { EventEmitter } from "node:events";
import { BrowserBackend, SPACE_SENTINEL_URL } from "./cdp.mjs";
import { AnonymousBrowsers } from "./anonymous.mjs";
import { restoreSessionCookies, saveSessionCookies } from "./session-cookies.mjs";
import { BackgroundSpaces } from "./spaces.mjs";
import { TabLifecycleManager, policyFromEnv } from "./tab-manager.mjs";

// Core 的硬超时是 170s，调用本身最多 110s，等人的时间要留在余量里。
const HUMAN_WAIT_MS = 40_000;
const DEFAULT_SESSION_IDLE_MS = 10 * 60_000;
const MAX_SESSIONS = 16;

/** 一个容器只有一个带个人 profile 的浏览器；各 Session 隔离 JS 绑定并各自串行，Session 之间并行。 */
export class ComputerDriver extends EventEmitter {
  constructor({
    cdpUrl = undefined,
    anonymousIdleMs = 600000,
    maxSpaceConcurrency = 4,
    shouldAllowExternalFocus = null,
    isExternalBusy = null,
    tabPolicy = null,
    sessionIdleMs = DEFAULT_SESSION_IDLE_MS,
    sessionCookiePath = null,
  } = {}) {
    super();
    this.anonymous = new AnonymousBrowsers(anonymousIdleMs);
    this.browser = new BrowserBackend(cdpUrl, undefined, null, this.anonymous.contexts);
    this.spaces = new BackgroundSpaces({ browser: this.browser, maxConcurrency: maxSpaceConcurrency });
    this.shouldAllowExternalFocus = shouldAllowExternalFocus;
    this.sessionIdleMs = sessionIdleMs;
    this.sessionCookiePath = sessionCookiePath;
    const resolvedPolicy = tabPolicy ? policyFromEnv(process.env, tabPolicy) : policyFromEnv();
    this.browser.keptGraceMs = resolvedPolicy.keptGraceMs;
    this.tabManager = new TabLifecycleManager({
      browser: this.browser,
      isExternalBusy: () => Boolean(isExternalBusy?.()),
      onTargetsChanged: () => this.emit("targets"),
      policy: resolvedPolicy,
    });
    this.sessionReapTimer = null;
    this.anonymous.on("targets", () => this.emit("targets"));
    this.anonymous.on("cursor", (state) => this.emit("cursor", state));
    this.anonymous.on("closed", ({ browserId, reason, context }) => {
      this.emit("targets");
      this.sessions.get(context.session_id)?.worker.postMessage({ kind: "browserClosed", browserId, reason });
    });
    this.anonymous.on("cleanupError", error => {
      this.closed = true;
      this.rejectAll(error);
      console.error("Anonymous browser cleanup failed:", error.message);
    });
  }
  sessions = new Map();
  // session_id → 正在执行的调用；同一 Session 一次一个。
  actives = new Map();
  closed = false;
  cancelledCalls = new Map();
  control = null;
  controlVersion = 0;
  agentJobs = new Set();
  humanJobs = new Set();
  interceptionSync = Promise.resolve();
  activationChain = Promise.resolve();
  showSeq = 0;
  restoreTimer = null;
  recoveryJob = null;
  recoveryOpener = null;
  recoveryClosed = null;

  /** 人工操作租约先阻止 Agent 新操作，再等待已发操作和输入释放。 */
  async takeControl(id, target = "", signal) {
    if (this.closed) throw new Error("Computer driver is stopped");
    if (this.control) throw new Error("Another viewer controls this Computer");
    const control = { id, target, ready: false, jobs: new Set() };
    control.done = new Promise((resolve) => { control.resume = resolve; });
    control.instance = this.anonymous.instances.get(target.split(":")[0]);
    if (control.instance) this.anonymous.hold(control.instance);
    this.control = control;
    this.controlVersion++;
    this.emit("control");
    await this.syncInterception();
    try {
      await waitForSignal(Promise.allSettled([...this.agentJobs, ...this.humanJobs]), signal);
      if (this.control !== control || control.release) throw new Error("Control request was cancelled");
      control.preparing = (async () => {
        await this.browser.releaseInputs();
        for (const active of this.actives.values()) await this.anonymous.releaseInputs(active.context);
      })();
      await waitForSignal(control.preparing, signal);
      if (this.control !== control || control.release) throw new Error("Control request was cancelled");
      control.ready = true;
    } catch (error) {
      await this.releaseControl(id);
      throw error;
    }
  }

  /** 先禁止新输入，排空人工已发操作，再恢复 Agent；并发释放共用同一结果。 */
  async releaseControl(id) {
    const control = this.control;
    if (control?.id !== id) return;
    if (control.release) return control.release;
    const hadInput = control.ready || control.preparing;
    control.ready = false;
    control.release = (async () => {
      if (hadInput) {
        await control.preparing;
        await Promise.allSettled([...control.jobs]);
        await this.browser.releaseInputs();
        for (const instance of this.anonymous.instances.values())
          if (instance.backend && !instance.closing) await instance.backend.releaseInputs();
      }
      if (this.control !== control) throw new Error("Computer control owner changed during release");
      this.control = null;
      this.emit("control");
      await this.syncInterception();
      if (control.instance) this.anonymous.unhold(control.instance);
      control.releaseWorkload?.();
      control.resume();
    })();
    try { await control.release; }
    catch (error) { this.closed = true; this.rejectAll(error); throw error; }
  }

  // 拦截只在 Agent 持有浏览器时生效：有进行中的调用且无人接管。调用之间和接管期间没人能放行
  // 暂停的文档响应，iframe、跳转和点击会一直挂住，所以这时关掉拦截，已暂停的响应随之放行。
  syncInterception() {
    const work = this.interceptionSync.then(() => {
      const on = this.actives.size > 0 && !this.control;
      const backends = [this.browser];
      for (const instance of this.anonymous.instances.values())
        if (instance.backend && !instance.closing) backends.push(instance.backend);
      return Promise.all(backends.map(backend => backend.setInterception(on)));
    });
    this.interceptionSync = work.catch(() => {});
    return this.interceptionSync;
  }

  // active 给出时，一次调用累计最多等人 HUMAN_WAIT_MS；超过就明确失败，让模型去聊天里问用户。
  async waitForControl(signal, active) {
    if (active && this.control) this.waitStarted(active);
    try {
      while (this.control) {
        signal?.throwIfAborted();
        const control = this.control;
        if (!active) { await waitForSignal(control.done, signal); continue; }
        let timer;
        const late = new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error(
            "The user is operating the browser in the Computer panel. Do not retry now: ask the user in chat "
            + "whether they have finished (for example logging in), then continue.")),
            Math.max(0, HUMAN_WAIT_MS - active.waited - (Date.now() - active.waitingSince)));
        });
        try { await waitForSignal(Promise.race([control.done, late]), signal); }
        finally { clearTimeout(timer); }
      }
      signal?.throwIfAborted();
    } finally { if (active?.waiters) this.waitEnded(active); }
  }

  // 一次调用可能有几个操作同时等人：第一个开始等时暂停这次调用的计时，最后一个等完时记账并恢复。
  // 没在等人的调用（比如在跑页面外的 Promise）照常计时，不会因为人一直在操作而绕过上限。
  waitStarted(active) {
    if (active.waiters++) return;
    active.waitingSince = Date.now();
    if (!active.timer) return;
    clearTimeout(active.timer);
    active.remaining = Math.max(1, active.remaining - (Date.now() - active.startedAt));
    active.timer = null;
  }

  waitEnded(active) {
    if (--active.waiters) return;
    active.waited += Date.now() - active.waitingSince;
    this.startClock(active);
  }

  /** 通用 CDP 可能执行脚本，所有 Agent RPC 都经过同一个权限边界。 */
  async agentOperation(task, signal, active) {
    do {
      await this.waitForControl(signal, active);
      await waitForSignal(Promise.allSettled([...this.humanJobs]), signal);
    } while (this.control || this.humanJobs.size);
    const work = task();
    this.agentJobs.add(work);
    // OpenCLI 刷新等不经 tracked 的操作也要让面板知道 Agent 在用。
    this.emit("activity");
    try { return await work; } finally { this.agentJobs.delete(work); this.emit("activity"); }
  }

  // 测试与诊断读取的单一视图；并发时返回任意一个正在执行的调用。
  get active() {
    return this.actives.values().next().value ?? null;
  }

  findActive(callId) {
    return [...this.actives.values()].find(active => active.context.call_id === callId) ?? null;
  }

  rejectAll(error) {
    for (const active of this.actives.values()) active.reject(error);
  }

  startClock(active) {
    if (active.timer || active.cancelled) return;
    active.startedAt = Date.now();
    active.timer = setTimeout(() => active.reject(new Error("Computer call timed out")), active.remaining);
  }
  /** 目录直接来自存活页面：主浏览器的标签在前，匿名 Context 的标签在后；front 是屏幕最前的那个。 */
  async targets() {
    const groups = [{ id: "main", backend: this.browser, instance: null }];
    for (const instance of this.anonymous.instances.values())
      if (instance.backend && !instance.closing) groups.push({ id: instance.id, backend: instance.backend, instance });
    const collected = [];
    for (const group of groups) {
      const tabs = await group.backend.listTabs();
      collected.push({ ...group, tabs });
    }
    // 统一在全部目录枚举完成后读取一次 screen.front，保证单次快照至多一个 front=true。
    const frontTargetId = this.browser.screen.front;
    const targets = [];
    for (const { id, backend, instance, tabs } of collected)
      for (const tab of tabs) {
        let info;
        try {
          info = backend.tab(tab.id);
        } catch {
          continue;
        }
        const { targetId, created, claimed, status, frozen } = info;
        const op = backend.tabOperationState(targetId);
        const owner = instance?.context ?? created ?? claimed ?? null;
        targets.push({ id: `${id}:${tab.id}`, title: tab.title, url: tab.url,
          favicon: tab.favicon ?? "",
          anonymous: Boolean(instance), agent: Boolean(created),
          operating: op.operating, inFlight: Boolean(op.inFlight), action: op.operating ? op.action : "",
          kept: Boolean(status),
          frozen: Boolean(frozen),
          front: targetId === frontTargetId,
          sessionId: owner?.session_id ?? null,
          turn: owner ? JSON.stringify([owner.session_id, owner.turn_id]) : null });
      }
    return targets;
  }

  syncControlHoldForTargetId(targetId) {
    const control = this.control;
    if (!control) return;
    let nextInstance = null;
    for (const instance of this.anonymous.instances.values()) {
      if (instance.backend && !instance.closing && instance.backend.tabs.has(targetId)) {
        nextInstance = instance;
        break;
      }
    }
    if (control.instance !== nextInstance) {
      if (control.instance) this.anonymous.unhold(control.instance);
      control.instance = nextInstance;
      if (nextInstance) this.anonymous.hold(nextInstance);
    }
  }

  isCreatingInternalTarget() {
    if (this.browser.creatingInternalTargets > 0) return true;
    for (const instance of this.anonymous.instances.values()) {
      if (instance.backend && instance.backend.creatingInternalTargets > 0) return true;
    }
    return false;
  }

  async viewTarget(id) {
    if (typeof id !== "string" || id.length > 128) throw new TypeError("Invalid view target");
    const [group, tabText] = id.split(":");
    const instance = group === "main" ? null : this.anonymous.instances.get(group);
    const backend = group === "main" ? this.browser : instance?.backend;
    if (!backend || instance?.closing) throw new Error("Browser target has closed");
    const tabId = Number(tabText);
    const tabs = await backend.listTabs();
    if (!tabs.some(tab => tab.id === tabId)) throw new Error("Browser page has closed");
    return { backend, tabId, targetId: backend.tab(tabId).targetId };
  }

  enqueueActivation(task) {
    const next = this.activationChain.then(task, task);
    this.activationChain = next.catch(() => {});
    return next;
  }

  /** 把一个标签提到屏幕最前；所有观看者看到的是同一块屏幕。串行激活 + latest-wins，杜绝旧请求反向补偿激活。 */
  async show(id) {
    const seq = ++this.showSeq;
    const { backend, targetId } = await this.viewTarget(id);
    if (seq !== this.showSeq) return;
    await this.enqueueActivation(async () => {
      if (seq !== this.showSeq) return;
      const previousFront = this.browser.screen.front;
      await backend.unfreezeTab(targetId);
      backend.touchTab(targetId);
      await this.browser.browser.send("Target.activateTarget", { targetId });
      if (seq !== this.showSeq) {
        // 已有更新的切页在队列后方排队，绝不用旧 screen.front 做补偿激活；让后续最新请求直接接管屏幕。
        return;
      }
      this.browser.screen.noteFront(targetId);
      if (previousFront && previousFront !== targetId) {
        this.emit("cursor", { point: null });
      }
      // 接管期间切到另一个匿名浏览器时，由接管持有它，人工操作不被闲置回收打断。
      this.syncControlHoldForTargetId(targetId);
      this.emit("targets");
    });
  }

  /** 人工导航：在标签里打开地址、后退、前进或刷新；临时附着，用完就断开。 */
  async navigate(id, action, url = "") {
    const { backend, targetId } = await this.viewTarget(id);
    await backend.unfreezeTab(targetId);
    backend.touchTab(targetId);
    const connection = this.browser.browser;
    const { sessionId } = await connection.send("Target.attachToTarget", { targetId, flatten: true });
    try {
      if (action === "go") {
        const result = await connection.send("Page.navigate", { url }, sessionId);
        if (result.errorText) throw new Error(`Navigation failed: ${result.errorText}`);
      }
      else if (action === "reload") await connection.send("Page.reload", {}, sessionId);
      else {
        const { currentIndex, entries } = await connection.send("Page.getNavigationHistory", {}, sessionId);
        const entry = entries[currentIndex + (action === "back" ? -1 : 1)];
        if (entry) await connection.send("Page.navigateToHistoryEntry", { entryId: entry.id }, sessionId);
      }
    } finally {
      await connection.send("Target.detachFromTarget", { sessionId });
    }
  }

  /** 人工新开标签：个人浏览器里开一个窗口；若创建期间用户已切去别的标签，不抢夺前台。 */
  async openPage(url = "about:blank") {
    const seq = ++this.showSeq;
    const connection = this.browser.browser;
    this.browser.creatingInternalTargets++;
    let targetId;
    try {
      ({ targetId } = await connection.send("Target.createTarget", { url, newWindow: true }));
    } finally {
      this.browser.creatingInternalTargets--;
    }
    const now = Date.now();
    this.browser.noteTabMeta(targetId, { origin: "user", createdAt: now, lastActiveAt: now });
    await this.enqueueActivation(async () => {
      const activate = seq === this.showSeq;
      await this.browser.screen.place(connection, targetId, { activate });
      if (activate) this.emit("cursor", { point: null });
    });
    const tab = (await this.browser.listTabs()).find(item => this.browser.tab(item.id).targetId === targetId);
    this.emit("targets");
    if (!tab) throw new Error("The new browser page closed before it could be shown");
    return `main:${tab.id}`;
  }

  async closePage(id) {
    const { targetId } = await this.viewTarget(id);
    const result = await this.browser.browser.send("Target.closeTarget", { targetId });
    if (!result.success) throw new Error("Browser page could not be closed");
  }

  async cleanupTabs(mode = "idle") {
    return this.tabManager.cleanup(mode);
  }

  // 最前的标签被关掉时，按 Chrome 直觉依次回到 opener、最近访问过的标签，最后才兜底第一个或新建空白页。
  // 连续关闭合并为单一恢复循环，并以 focusVersion 防御并发人工切页被覆盖。
  async recoverFront(targetId) {
    const screen = this.browser.screen;
    const openerId = screen.forget(targetId);
    if (screen.front === targetId) {
      screen.clearFront();
      this.emit("cursor", { point: null });
      this.recoveryOpener = openerId;
      this.recoveryClosed = targetId;
      return this.ensureFrontRecovery();
    }
    if (screen.front === null && this.recoveryJob) {
      return this.recoveryJob;
    }
  }

  ensureFrontRecovery() {
    if (this.recoveryJob) return this.recoveryJob;
    this.recoveryJob = (async () => {
      const screen = this.browser.screen;
      const connection = this.browser.browser;
      try {
        for (let attempt = 0; attempt < 5; attempt++) {
          if (this.closed || screen.front !== null) return;
          const expectedVersion = screen.focusVersion;
          const liveTargetIds = new Set();
          const mainTabs = await this.browser.listTabs();
          for (const tab of mainTabs) {
            try { liveTargetIds.add(this.browser.tab(tab.id).targetId); } catch {}
          }
          for (const instance of this.anonymous.instances.values()) {
            if (!instance.backend || instance.closing) continue;
            for (const tab of await instance.backend.listTabs()) {
              try { liveTargetIds.add(instance.backend.tab(tab.id).targetId); } catch {}
            }
          }
          if (this.closed || screen.front !== null) return;
          if (screen.focusVersion !== expectedVersion) {
            // 期间短暂出现的前台又被关掉导致 front 再次为 null；带新版本继续恢复，不提前退出。
            continue;
          }
          let next = screen.pickRecoveryTarget(liveTargetIds, this.recoveryClosed, this.recoveryOpener);
          let createdBlank = false;
          if (!next && mainTabs.length > 0) {
            try { next = this.browser.tab(mainTabs[0].id).targetId; } catch {}
          }
          if (!next && liveTargetIds.size > 0) {
            next = liveTargetIds.values().next().value;
          }
          if (!next) {
            createdBlank = true;
            this.browser.creatingInternalTargets++;
            try {
              ({ targetId: next } = await connection.send("Target.createTarget", { url: "about:blank", newWindow: true }));
            } finally {
              this.browser.creatingInternalTargets--;
            }
          }
          try {
            if (!createdBlank) {
              await this.browser.unfreezeTab(next);
              this.browser.touchTab(next);
            }
            const ok = createdBlank
              ? await screen.place(connection, next, { activate: true, expectedVersion })
              : await screen.show(connection, next, { expectedVersion });
            if (ok) {
              this.syncControlHoldForTargetId(next);
              return;
            }
            // 若用户手动切去了别页（front !== null）则让位；若再次变成 null 则继续下一轮恢复。
            if (screen.front !== null) return;
          } catch {
            // 候选标签在恢复瞬间也关掉了，忘记它并重试下一候选。
            screen.forget(next);
          }
        }
      } catch (error) {
        console.error("Browser front recovery failed:", error.message);
      } finally {
        this.recoveryJob = null;
        this.emit("targets");
      }
    })();
    return this.recoveryJob;
  }

  async fitExternalPopup(targetId, expectedVersion) {
    const screen = this.browser.screen;
    const connection = this.browser.browser;
    try {
      const { windowId } = await connection.send("Browser.getWindowForTarget", { targetId });
      await connection.send("Browser.setWindowBounds", { windowId, bounds: { windowState: "fullscreen" } });
      if (screen.focusVersion !== expectedVersion) {
        await screen.restoreFront(connection);
      }
    } catch {
      // 外部弹窗可能已跳转或快速关闭。
    }
  }

  restoreFrontSoon() {
    const screen = this.browser.screen;
    const expectedVersion = screen.focusVersion;
    const expectedFront = screen.front;
    if (!expectedFront) return;
    void screen.restoreFront(this.browser.browser, expectedVersion);
    if (this.restoreTimer) clearTimeout(this.restoreTimer);
    this.restoreTimer = setTimeout(() => {
      this.restoreTimer = null;
      if (!this.closed && screen.focusVersion === expectedVersion && screen.front === expectedFront) {
        void screen.restoreFront(this.browser.browser, expectedVersion);
      }
    }, 150);
    this.restoreTimer.unref?.();
  }

  async start() {
    this.browser.on("cursor", (state) => this.emit("cursor", state));
    this.browser.on("tabActivity", () => this.emit("targets"));
    await this.browser.start();
    if (this.sessionCookiePath)
      await restoreSessionCookies(this.browser.browser, this.sessionCookiePath);
    this.anonymous.main = this.browser;
    // 1. 页面增删、换标题都要刷新目录；最前的页面关闭时补一个。
    this.browser.browser.on("event", ({ method, params }) => {
      if (!method?.startsWith("Target.target")) return;
      const info = params.targetInfo;
      const targetId = info?.targetId ?? params.targetId;
      if (method === "Target.targetDestroyed") {
        this.browser.hiddenTargetRoots.delete(targetId);
        this.browser.windowIds.delete(targetId);
        this.browser.pendingTabMeta.delete(targetId);
        if (this.browser.hiddenTargets.delete(targetId)) return;
        const trackedPage = this.browser.tabs.has(targetId) || this.browser.screen.front === targetId
          || this.browser.screen.history.includes(targetId) || this.browser.screen.openers.has(targetId);
        if (!trackedPage) return;
        void this.recoverFront(targetId);
        this.emit("targets");
        return;
      }
      // 忽略 iframe / service_worker / shared_worker / browser_ui 等非 page 噪声，避免频繁重查全量标签目录。
      if (info && info.type !== "page") return;
      const isHiddenSubtree =
        this.browser.hiddenTargets.has(targetId) ||
        info?.url === SPACE_SENTINEL_URL ||
        (Boolean(info?.openerId) && this.browser.hiddenTargets.has(info.openerId));
      if (isHiddenSubtree) {
        this.browser.hiddenTargets.add(targetId);
        if (info?.openerId) {
          const root = this.browser.hiddenTargetRoots.get(info.openerId) ?? info.openerId;
          this.browser.hiddenTargetRoots.set(targetId, root);
          // 后台 Space 子树任何弹窗都必须恢复用户前台，绝不受 shouldAllowExternalFocus 放宽。
          if (
            info.type === "page" &&
            this.browser.screen.front &&
            this.browser.screen.front !== targetId
          ) {
            this.restoreFrontSoon();
          }
        }
        return;
      }
      if (method === "Target.targetCreated" && info?.type === "page") {
        const now = Date.now();
        const allowExternal = Boolean(this.control) || (this.shouldAllowExternalFocus ? Boolean(this.shouldAllowExternalFocus()) : true);
        if (info.openerId) {
          this.browser.screen.recordOpener(targetId, info.openerId);
          // 若父标签是当前 Turn 的 Agent 标签，子弹窗继承其 created 归属，endTurn 时一并收口，不再漏关弹窗。
          const openerTab = this.browser.tabs.get(info.openerId);
          if (openerTab?.created) {
            this.browser.noteTabMeta(targetId, {
              origin: "agent",
              created: { ...openerTab.created },
              createdAt: now,
              lastActiveAt: now,
            });
          } else if (this.control || openerTab?.origin === "user") {
            this.browser.noteTabMeta(targetId, { origin: "user", createdAt: now, lastActiveAt: now });
          } else {
            this.browser.noteTabMeta(targetId, { origin: "external", createdAt: now, lastActiveAt: now });
          }
          // 只有当前前台标签弹出的窗口（如 OAuth 弹窗）且非后台维护期才跟着切到前台；后台标签弹窗不抢用户画面。
          if ((!this.browser.screen.front || info.openerId === this.browser.screen.front) && allowExternal) {
            const version = this.browser.screen.noteFront(targetId);
            this.emit("cursor", { point: null });
            void this.fitExternalPopup(targetId, version);
          } else {
            this.restoreFrontSoon();
          }
        } else if (!this.isCreatingInternalTarget()) {
          const allowNoOpener = Boolean(this.control) || Boolean(this.shouldAllowExternalFocus?.());
          this.browser.noteTabMeta(targetId, {
            origin: this.control ? "user" : "external",
            createdAt: now,
            lastActiveAt: now,
          });
          if (allowNoOpener) {
            // 用户点击 rel="noopener" 登录/跳转链接等：顺应 Chromium 前台焦点、铺满窗口并同步记录 front。
            const version = this.browser.screen.noteFront(targetId);
            this.emit("cursor", { point: null });
            void this.fitExternalPopup(targetId, version);
          } else if (this.browser.screen.front && this.browser.screen.front !== targetId) {
            this.restoreFrontSoon();
          }
        }
      }
      this.emit("targets");
    });
    await this.browser.browser.send("Target.setDiscoverTargets", { discover: true });
    // 2. 启动时屏幕上只有个人 profile 的首个窗口。
    const [first] = await this.browser.listTabs();
    if (first) this.browser.screen.noteFront(this.browser.tab(first.id).targetId);
    this.tabManager.start();
    this.startSessionReaper();
    this.browser.on("event", (event) => {
      for (const session of this.sessions.values())
        session.worker.postMessage({ kind: "event", event });
    });
    this.browser.on("disconnected", () => {
      this.tabManager.stop();
      this.stopSessionReaper();
      this.closed = true;
      this.rejectAll(
        new Error("Chromium disconnected; restart the Computer workload"),
      );
    });
  }
  startSessionReaper() {
    if (this.sessionReapTimer || !Number.isFinite(this.sessionIdleMs) || this.sessionIdleMs <= 0) return;
    const interval = Math.min(this.sessionIdleMs, 60_000);
    let nextCookieSave = 0;
    this.sessionReapTimer = setInterval(() => {
      // 借现有清理周期给意外退出留一份快照；即使 Session 回收很频繁，也至多每分钟一次。
      if (this.sessionCookiePath && !this.cookieSave && Date.now() >= nextCookieSave) {
        nextCookieSave = Date.now() + 60_000;
        this.cookieSave = saveSessionCookies(this.browser.browser, this.sessionCookiePath)
          .finally(() => { this.cookieSave = null; });
      }
      void this.reapIdleSessions().catch((error) => {
        console.error("Computer idle session cleanup failed:", error?.message ?? error);
      });
    }, interval);
    this.sessionReapTimer.unref?.();
  }
  stopSessionReaper() {
    if (this.sessionReapTimer) {
      clearInterval(this.sessionReapTimer);
      this.sessionReapTimer = null;
    }
  }
  isSessionIdle(sessionId) {
    if (this.actives.has(sessionId)) return false;
    for (const tab of this.browser.tabs.values()) {
      if (tab.created?.session_id === sessionId || tab.claimed?.session_id === sessionId) return false;
    }
    for (const instance of this.anonymous.instances.values()) {
      if (instance.context.session_id === sessionId && !instance.closing) return false;
    }
    return true;
  }
  async reapIdleSessions(now = Date.now()) {
    let reaped = 0;
    for (const [sessionId, session] of [...this.sessions.entries()]) {
      if (!this.isSessionIdle(sessionId)) continue;
      if (now - (session.lastUsed ?? 0) < this.sessionIdleMs) continue;
      this.sessions.delete(sessionId);
      await session.worker.terminate().catch(() => {});
      await rm(session.directory, { recursive: true, force: true }).catch(() => {});
      reaped++;
    }
    return reaped;
  }
  async evictOldestIdleSession() {
    let oldestId = null;
    let oldestAt = Infinity;
    for (const [sessionId, session] of this.sessions.entries()) {
      if (!this.isSessionIdle(sessionId)) continue;
      const at = session.lastUsed ?? 0;
      if (at < oldestAt) {
        oldestAt = at;
        oldestId = sessionId;
      }
    }
    if (!oldestId) return false;
    const session = this.sessions.get(oldestId);
    this.sessions.delete(oldestId);
    await session.worker.terminate().catch(() => {});
    await rm(session.directory, { recursive: true, force: true }).catch(() => {});
    return true;
  }
  async session(id) {
    if (this.sessions.has(id)) {
      const existing = this.sessions.get(id);
      existing.lastUsed = Date.now();
      return existing;
    }
    if (this.sessions.size >= MAX_SESSIONS) {
      await this.evictOldestIdleSession();
    }
    if (this.sessions.size >= MAX_SESSIONS)
      throw new Error(
        `Computer has ${MAX_SESSIONS} live JS sessions; reset an unused session first`,
      );
    const directory = await mkdtemp(join(tmpdir(), "akashic-computer-driver-"));
    const pipePath = join(directory, "cdp");
    await writeFile(pipePath, "", { mode: 0o600 });
    const worker = new Worker(new URL("./worker.mjs", import.meta.url), {
      workerData: { directory, pipePath },
    });
    const session = { worker, directory, id, lastUsed: Date.now() };
    this.sessions.set(id, session);
    worker.on("message", (message) => this.message(session, message));
    worker.on("error", (error) => {
      const active = this.actives.get(id);
      if (active?.session === session) active.reject(error);
    });
    worker.on("exit", (code) => {
      const active = this.actives.get(id);
      if (active?.session === session)
        active.reject(new Error(`JS worker exited: ${code}`));
    });
    return session;
  }
  message(session, message) {
    const active = this.actives.get(session.id);
    if (message.kind === "ready" || message.kind === "metadata") return;
    if (message.kind === "result") {
      if (active?.session === session) {
        if (message.error) {
          active.scriptError = message.scriptError === true;
          active.reject(
            Object.assign(new Error(message.error), {
              content: message.content,
            }),
          );
        } else active.resolve(message.content);
      }
      return;
    }
    if (message.kind !== "browser")
      throw new Error(`Invalid worker message: ${message.kind}`);
    if (
      !active ||
      active.cancelled ||
      active.session !== session ||
      active.context.call_id !== message.callId
    ) {
      session.worker.postMessage({
        kind: "reply",
        id: message.id,
        error: "This Computer call has ended",
      });
      return;
    }
    // 放行被拦截的请求是已开始导航的后续，不是新操作，也不产生输入：不等人。
    // 否则人在 Agent 导航时点一下画面，导航就卡到 CDP 超时。
    const call = () => this.browserCall(session, message, active.context);
    const work = message.method === "executeCdp" && String(message.params?.params?.method).startsWith("Fetch.")
      ? call() : this.agentOperation(call, active.controller.signal, active);
    active.pending.add(work);
    work
      .then(
        (result) =>
          session.worker.postMessage({ kind: "reply", id: message.id, result }),
        (error) =>
          session.worker.postMessage({
            kind: "reply",
            id: message.id,
            error: error.message,
          }),
      )
      .finally(() => active.pending.delete(work));
  }

  async browserCall(session, message, context) {
    if (message.method === "createBrowser") {
      let id;
      id = await this.anonymous.create(context, (event) =>
        session.worker.postMessage({ kind: "event", event, browserId: id }),
      );
      return id;
    }
    const { browserId, params } = message.params;
    if (browserId === "primary")
      return this.browser.call(message.method, params, context);
    return this.anonymous.call(browserId, message.method, params, context);
  }
  /** 调用结束先 drain 和释放输入；完整结算的脚本错误保留 Session。 */
  async run(
    { context, code = "", endTurn = false, timeoutMs = 60_000, task },
    signal,
  ) {
    if (endTurn) {
      while (this.actives.get(context?.session_id))
        await deadline(this.actives.get(context.session_id).done, 145000, "Wait for active call");
      signal?.throwIfAborted();
      if (!this.sessions.has(context?.session_id)) task = async () => [];
    }
    if (this.closed) throw new Error("Computer driver is stopped");
    if (this.actives.has(context?.session_id))
      throw new Error("This Session already has a running Computer call; retry after it settles");
    if (
      !context ||
      !["session_id", "turn_id", "call_id"].every(
        (key) =>
          typeof context[key] === "string" &&
          context[key].length > 0 &&
          context[key].length <= 256,
      )
    ) {
      throw new TypeError(
        "Computer call requires session_id, turn_id and call_id",
      );
    }
    if (typeof code !== "string" || Buffer.byteLength(code) > 128 * 1024)
      throw new TypeError("Computer code exceeds 128 KiB");
    if (!Number.isInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 110_000)
      throw new TypeError("timeoutMs must be 1..110000");
    if (this.cancelledCalls.has(context.call_id)) {
      this.cancelledCalls.delete(context.call_id);
      throw new Error(
        "Computer call cancelled before admission; no actions were sent",
      );
    }
    signal?.throwIfAborted();
    const active = {
      context,
      pending: new Set(),
      cancelled: false,
      controller: new AbortController(),
      remaining: timeoutMs,
      timer: null,
      waiters: 0,
      waited: 0,
    };
    this.actives.set(context.session_id, active);
    active.done = new Promise((resolve) => {
      active.finish = resolve;
    });
    const result = new Promise((resolve, reject) =>
      Object.assign(active, { resolve, reject }),
    );
    // 接管等待期间取消也会拒绝 result，立即安装观察者，避免未处理拒绝。
    void result.catch(() => {});
    const abort = () => {
      const error = signal.reason ?? new Error("Computer caller disconnected");
      active.controller.abort(error);
      active.reject(error);
    };
    let content = [],
      failure, reset = false;
    try {
      if (!task) active.session = await this.session(context.session_id);
      signal?.addEventListener("abort", abort, { once: true });
      if (signal?.aborted) abort();
      this.startClock(active);
      await this.waitForControl(active.controller.signal, active);
      await this.syncInterception();
      if (task) {
        const work = this.agentOperation(() => task(active.controller.signal, context), active.controller.signal, active);
        active.pending.add(work);
        work
          .then(active.resolve, active.reject)
          .finally(() => active.pending.delete(work));
      } else {
        active.session.worker.postMessage({
          kind: "run",
          context,
          code,
          endTurn,
        });
      }
      // 调用做完就返回；人还在操作时，下一次操作自己会等。
      content = await result;
    } catch (error) {
      failure = error;
      reset = !active.scriptError || endTurn || active.controller.signal.aborted;
      active.cancelled = true;
      active.controller.abort(error);
      if (reset && active.session) await active.session.worker.terminate();
    } finally {
      clearTimeout(active.timer);
      signal?.removeEventListener("abort", abort);
      // 浏览器已送出的 CDP 命令有自己的有界超时；结算后松开仍按住的键鼠。
      try {
        await Promise.allSettled([...active.pending]);
        await deadline(this.browser.releaseInputs(context.session_id), 11000, "Browser release");
        await deadline(this.anonymous.releaseInputs(context), 11000, "Anonymous input release");
        if (endTurn)
          await deadline(this.browser.endTurn(context), 11000, "Turn cleanup");
        if (endTurn || reset)
          await this.anonymous.cleanup(
            (instance) =>
              instance.context.session_id === context.session_id &&
              (reset || instance.context.turn_id === context.turn_id),
          );
      } catch (error) {
        this.closed = true;
        reset = true;
        this.browser.close();
        failure = new AggregateError(
          failure ? [failure, error] : [error],
          "Computer input release is uncertain; restart the workload",
        );
      }
      if (reset && active.session) {
        await active.session.worker.terminate();
        this.sessions.delete(context.session_id);
        await rm(active.session.directory, { recursive: true, force: true });
      } else if (active.session) {
        active.session.lastUsed = Date.now();
      }
      this.actives.delete(context.session_id);
      await this.syncInterception();
      active.finish();
    }
    if (failure) {
      failure.message +=
        reset ? "; earlier effects may remain; JS bindings for this session were reset"
          : "; earlier effects may remain; JS bindings and browser pages were kept; inspect the current page before retrying";
      throw failure;
    }
    return { content, call_id: context.call_id };
  }
  async perform(task, signal) {
    const callId = randomUUID();
    const result = await this.run(
      {
        context: {
          session_id: "legacy-page",
          turn_id: callId,
          call_id: callId,
        },
        timeoutMs: 30000,
        task,
      },
      signal,
    );
    return result.content;
  }
  async cancel(callId) {
    if (this.closed)
      throw new Error("Input release is uncertain; driver is stopped");
    if (typeof callId !== "string" || !callId.length || callId.length > 256)
      throw new TypeError("cancel requires a valid call_id");
    const active = this.findActive(callId);
    if (!active) {
      const now = Date.now();
      for (const [id, until] of this.cancelledCalls)
        if (until < now) this.cancelledCalls.delete(id);
      if (this.cancelledCalls.size >= 4096)
        throw new Error(
          "Too many pending cancellations; release was not confirmed",
        );
      this.cancelledCalls.set(callId, now + 300000);
      return;
    }
    active.reject(new Error("Computer call cancelled"));
    await active.done;
    if (this.closed)
      throw new Error("Input release is uncertain; restart the workload");
  }
  async reset(sessionId) {
    if (this.actives.has(sessionId))
      throw new Error("Cannot reset while this Session has a running Computer call");
    await this.anonymous.cleanup(
      (instance) => instance.context.session_id === sessionId,
    );
    await this.browser.closeSessionTabs(sessionId).catch(() => {});
    const session = this.sessions.get(sessionId);
    if (!session) return;
    await session.worker.terminate();
    this.sessions.delete(sessionId);
    await rm(session.directory, { recursive: true, force: true });
  }
  /** 0115：close 失败后由重启调用。只结束本 driver 创建的 worker 和匿名进程，不碰主 profile。 */
  async abandon() {
    this.tabManager.stop();
    this.stopSessionReaper();
    this.closed = true;
    this.rejectAll(new Error("Computer is restarting"));
    const control = this.control;
    this.control = null;
    this.emit("control");
    // 占用只归还一次：仍在等待的旧 releaseControl 稍后结束时不能再归还。
    const releaseWorkload = control?.releaseWorkload;
    if (control) control.releaseWorkload = null;
    releaseWorkload?.();
    control?.resume?.();
    for (const session of this.sessions.values()) await session.worker.terminate();
    await this.anonymous.abandon();
    this.browser.close();
    for (const session of this.sessions.values())
      await rm(session.directory, { recursive: true, force: true });
    this.sessions.clear();
  }

  async close() {
    this.tabManager.stop();
    this.stopSessionReaper();
    this.closed = true;
    const actives = [...this.actives.values()];
    this.rejectAll(new Error("Computer driver is stopping"));
    if (this.control) await this.releaseControl(this.control.id);
    await Promise.all(actives.map(active => active.done));
    for (const session of this.sessions.values())
      await session.worker.terminate();
    await this.anonymous.cleanup(() => true);
    await deadline(this.browser.releaseInputs(), 11000, "Browser release");
    if (this.sessionCookiePath) {
      // 先等周期快照写完，再取关闭前的最新值，避免旧快照覆盖退出登录等变更。
      await this.cookieSave;
      await saveSessionCookies(this.browser.browser, this.sessionCookiePath);
    }
    await this.browser.browser.send("Browser.close");
    this.browser.close();
    for (const session of this.sessions.values())
      await rm(session.directory, { recursive: true, force: true });
    this.sessions.clear();
  }
}

/** 清理也有截止时间，超时后关闭 admission，不能把不确定状态报成释放成功。 */
async function deadline(work, ms, label) {
  let timer;
  try {
    return await Promise.race([
      work,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(`${label} timed out`)), ms);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

/** 等待期间上游取消立即退出；已送出的操作仍由原 owner 结算。 */
async function waitForSignal(work, signal) {
  signal?.throwIfAborted();
  let abort;
  try {
    return await Promise.race([work, new Promise((_, reject) => {
      abort = () => reject(signal.reason);
      signal?.addEventListener("abort", abort, { once: true });
    })]);
  } finally { if (abort) signal?.removeEventListener("abort", abort); }
}
