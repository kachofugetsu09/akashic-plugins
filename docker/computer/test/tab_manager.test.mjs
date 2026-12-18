import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { ComputerDriver } from "../driver/runtime.mjs";
import { TabLifecycleManager, normalizeTabUrl } from "../driver/tab-manager.mjs";

class FakeCdpConnection extends EventEmitter {
  constructor(handler) {
    super();
    this.handler = handler;
  }
  async send(method, params = {}, sessionId = undefined) {
    return await this.handler(method, params, sessionId);
  }
  close() {}
}

function createHarness(initialPages, { isExternalBusy = () => false, tabPolicy = null } = {}) {
  const pages = new Map(initialPages.map((p) => [p.targetId, { type: "page", ...p }]));
  const closed = [];
  const lifecycleCalls = [];
  let windowLookups = 0;
  let nextSession = 1;
  const sessionToTarget = new Map();

  const conn = new FakeCdpConnection(async (method, params = {}, sessionId) => {
    if (method === "Target.setDiscoverTargets") return {};
    if (method === "Target.getTargets") {
      return { targetInfos: [...pages.values()].map((p) => ({ ...p })) };
    }
    if (method === "Browser.getWindowForTarget") {
      windowLookups++;
      if (!pages.has(params.targetId)) throw new Error("No target with given id");
      return { windowId: 100 };
    }
    if (method === "Browser.setWindowBounds") return {};
    if (method === "Target.activateTarget") return {};
    if (method === "Target.attachToTarget") {
      const sid = `sid-${nextSession++}`;
      sessionToTarget.set(sid, params.targetId);
      return { sessionId: sid };
    }
    if (method === "Target.detachFromTarget") {
      sessionToTarget.delete(params.sessionId);
      return {};
    }
    if (method === "Page.setWebLifecycleState") {
      const targetId = sessionToTarget.get(sessionId);
      lifecycleCalls.push({ targetId, state: params.state });
      return {};
    }
    if (method === "Page.reload" || method === "Page.navigate") return {};
    if (method === "Target.closeTarget") {
      const ok = pages.delete(params.targetId);
      if (ok) closed.push(params.targetId);
      return { success: ok };
    }
    if (method === "Target.createTarget") {
      const tid = `created-${pages.size + 1}`;
      pages.set(tid, { targetId: tid, type: "page", title: "", url: params.url ?? "about:blank" });
      return { targetId: tid };
    }
    return {};
  });

  const driver = new ComputerDriver({
    isExternalBusy,
    tabPolicy: tabPolicy ?? {
      sweepIntervalMs: 60_000,
      blankIdleMs: 60_000,
      duplicateIdleMs: 120_000,
      freezeIdleMs: 180_000,
      externalIdleMs: 300_000,
      ephemeralIdleMs: 45_000,
      idleCloseMs: 1_800_000,
      keptGraceMs: 900_000,
      openCliGraceMs: 120_000,
      maxTabs: 4,
    },
  });
  driver.browser.start = async () => {
    driver.browser.browser = conn;
  };
  return {
    driver,
    conn,
    pages,
    closed,
    lifecycleCalls,
    getWindowLookups: () => windowLookups,
    resetWindowLookups: () => { windowLookups = 0; },
  };
}

test("normalizeTabUrl ignores hash and normalizes trailing slash without merging distinct paths", () => {
  assert.equal(normalizeTabUrl("https://x.com/home#top"), "https://x.com/home");
  assert.equal(normalizeTabUrl("https://x.com/home/"), "https://x.com/home");
  assert.notEqual(normalizeTabUrl("https://x.com/home"), normalizeTabUrl("https://x.com/explore"));
  assert.equal(normalizeTabUrl("about:blank"), "");
});

test("TabLifecycleManager cleans redundant blanks, deduplicates URLs, reaps stale external/LRU tabs, and freezes idle tabs", async () => {
  let clock = 1_000_000;
  const h = createHarness([
    { targetId: "t-front", title: "Home / X", url: "https://x.com/home" },
    { targetId: "t-x-dup1", title: "Home / X", url: "https://x.com/home#feed" },
    { targetId: "t-x-dup2", title: "Home / X", url: "https://x.com/home/" },
    { targetId: "t-blank", title: "about:blank", url: "about:blank" },
    { targetId: "t-ext-old", title: "Old OpenCLI", url: "https://example.com/old" },
    { targetId: "t-user-idle", title: "Docs", url: "https://docs.example.com/guide" },
    { targetId: "t-user-fresh", title: "Mail", url: "https://mail.example.com/inbox" },
  ]);
  await h.driver.start();
  h.driver.tabManager.stop(); // 手动驱动 sweep，保证测试确定性。
  h.driver.tabManager = new TabLifecycleManager({
    browser: h.driver.browser,
    isExternalBusy: () => false,
    onTargetsChanged: () => h.driver.emit("targets"),
    policy: {
      sweepIntervalMs: 60_000,
      blankIdleMs: 60_000,
      duplicateIdleMs: 120_000,
      freezeIdleMs: 180_000,
      externalIdleMs: 300_000,
      ephemeralIdleMs: 45_000,
      idleCloseMs: 1_800_000,
      keptGraceMs: 900_000,
      openCliGraceMs: 120_000,
      maxTabs: 4,
    },
    now: () => clock,
    log: () => {},
  });

  // 设定每个标签的来源与最后活跃时间。
  h.driver.browser.screen.noteFront("t-front");
  h.driver.browser.tabs.get("t-x-dup1").lastActiveAt = clock - 180_000;
  h.driver.browser.tabs.get("t-x-dup2").lastActiveAt = clock - 200_000;
  h.driver.browser.tabs.get("t-blank").lastActiveAt = clock - 90_000;
  h.driver.browser.tabs.get("t-ext-old").origin = "external";
  h.driver.browser.tabs.get("t-ext-old").lastActiveAt = clock - 400_000;
  h.driver.browser.tabs.get("t-user-idle").origin = "user";
  h.driver.browser.tabs.get("t-user-idle").lastActiveAt = clock - 240_000; // > 3m freeze, < 30m close
  h.driver.browser.tabs.get("t-user-fresh").origin = "user";
  h.driver.browser.tabs.get("t-user-fresh").lastActiveAt = clock - 30_000;

  const res = await h.driver.tabManager.sweep();
  assert.equal(res.closed, 4, "should close blank + 2 duplicate x.com + stale external tab");
  assert.deepEqual(new Set(h.closed), new Set(["t-blank", "t-x-dup1", "t-x-dup2", "t-ext-old"]));
  assert.equal(res.frozen, 1, "t-user-idle should be frozen while t-front and t-user-fresh stay active");
  assert.equal(h.driver.browser.tabs.get("t-user-idle").frozen, true);
  assert.equal(h.driver.browser.tabs.get("t-front").frozen, false);
  assert.equal(h.driver.browser.tabs.get("t-user-fresh").frozen, false);

  // 切回已冻结标签时必须透明唤醒（Page.setWebLifecycleState -> active）。
  const idleTargetId = `main:${h.driver.browser.tabs.get("t-user-idle").id}`;
  await h.driver.show(idleTargetId);
  assert.equal(h.driver.browser.tabs.get("t-user-idle").frozen, false);
  assert.deepEqual(
    h.lifecycleCalls.filter((c) => c.targetId === "t-user-idle").map((c) => c.state),
    ["frozen", "active"],
  );
  h.driver.stopSessionReaper();
});

test("Agent child popup inherits created ownership and closes on endTurn; reset closes leftover session tabs", async () => {
  const h = createHarness([
    { targetId: "t-home", title: "Home", url: "https://example.com/" },
  ]);
  await h.driver.start();
  h.driver.tabManager.stop();

  const ctx = { session_id: "sess-1", turn_id: "turn-1" };
  const created = await h.driver.browser.call("createTab", {}, ctx);
  const agentTab = h.driver.browser.tab(created.id);
  assert.equal(agentTab.origin, "agent");

  // Agent 标签弹出一个子标签 -> 自动继承 created 归属。
  h.pages.set("t-popup", {
    targetId: "t-popup",
    type: "page",
    openerId: agentTab.targetId,
    title: "Popup",
    url: "https://example.com/popup",
  });
  h.conn.emit("event", {
    method: "Target.targetCreated",
    params: { targetInfo: h.pages.get("t-popup") },
  });
  await h.driver.browser.listTabs();
  const popupTab = h.driver.browser.tabs.get("t-popup");
  assert.deepEqual(popupTab.created, ctx, "child popup of agent tab must inherit turn ownership");

  // endTurn 应同时关闭 Agent 标签与它弹出的未标记子标签。
  await h.driver.browser.endTurn(ctx);
  assert.ok(h.closed.includes(agentTab.targetId));
  assert.ok(h.closed.includes("t-popup"));

  // 再开一个未结束 turn 的 Agent 标签，reset(sessionId) 必须把它关掉。
  const ctx2 = { session_id: "sess-2", turn_id: "turn-2" };
  const created2 = await h.driver.browser.call("createTab", {}, ctx2);
  const agentTab2 = h.driver.browser.tab(created2.id);
  await h.driver.reset("sess-2");
  assert.ok(h.closed.includes(agentTab2.targetId), "reset(sessionId) must close unmarked tabs created by that session");
  h.driver.stopSessionReaper();
});

test("Manual cleanup(idle / others) protects front and operating tabs", async () => {
  const h = createHarness([
    { targetId: "t-front", title: "Front", url: "https://a.example/" },
    { targetId: "t-op", title: "Agent Busy", url: "https://b.example/" },
    { targetId: "t-ext", title: "External", url: "https://c.example/" },
    { targetId: "t-user", title: "User", url: "https://d.example/" },
  ]);
  await h.driver.start();
  h.driver.tabManager.stop();
  h.driver.browser.screen.noteFront("t-front");
  h.driver.browser.tabs.get("t-user").origin = "user";
  h.driver.browser.tabs.get("t-ext").origin = "external";
  const token = h.driver.browser.beginTabAction("t-op", "clicking");

  // idle 清理关闭外部遗留页，保留前台、运行中和刚打开的用户页。
  const idleRes = await h.driver.cleanupTabs("idle");
  assert.equal(idleRes.closed, 1);
  assert.deepEqual(h.closed, ["t-ext"]);

  // others 清理关闭除前台和正在操作标签之外的所有标签。
  const othersRes = await h.driver.cleanupTabs("others");
  assert.equal(othersRes.closed, 1);
  assert.deepEqual(new Set(h.closed), new Set(["t-ext", "t-user"]));
  assert.ok(h.pages.has("t-front"));
  assert.ok(h.pages.has("t-op"));

  h.driver.browser.endTabAction("t-op", token);
  h.driver.browser.clearIdleTabActivity();
  h.driver.stopSessionReaper();
});

test("Performance: windowId is cached across listTabs and non-page target events do not trigger targets emission", async () => {
  const h = createHarness([
    { targetId: "t-1", title: "One", url: "https://one.example/" },
    { targetId: "t-2", title: "Two", url: "https://two.example/" },
    { targetId: "t-3", title: "Three", url: "https://three.example/" },
  ]);
  await h.driver.start();
  h.driver.tabManager.stop();
  h.resetWindowLookups();

  // 稳态重复 listTabs 不再调用 Browser.getWindowForTarget。
  await h.driver.browser.listTabs();
  await h.driver.browser.listTabs();
  assert.equal(h.getWindowLookups(), 0, "steady-state listTabs must reuse cached windowIds");

  // service_worker / iframe / browser_ui 事件不触发 targets 广播。
  let targetEmissions = 0;
  h.driver.on("targets", () => targetEmissions++);
  for (const type of ["service_worker", "shared_worker", "iframe", "browser_ui"]) {
    h.conn.emit("event", {
      method: "Target.targetInfoChanged",
      params: { targetInfo: { targetId: `noise-${type}`, type, title: "", url: "https://x.com/sw.js" } },
    });
    h.conn.emit("event", {
      method: "Target.targetDestroyed",
      params: { targetId: `noise-${type}` },
    });
  }
  assert.equal(targetEmissions, 0, "non-page target events must not emit targets updates");
  h.driver.stopSessionReaper();
});

test("Idle JS session reaper terminates unused session workers while sparing active or tab-owning sessions", async () => {
  const h = createHarness([{ targetId: "t-1", title: "One", url: "https://one.example/" }]);
  await h.driver.start();
  h.driver.tabManager.stop();
  h.driver.sessionIdleMs = 60_000;

  let terminatedIdle = false;
  let terminatedBusy = false;
  h.driver.sessions.set("idle-sess", {
    id: "idle-sess",
    lastUsed: 1000,
    directory: "/tmp/nonexistent-computer-test-dir-1",
    worker: { terminate: async () => { terminatedIdle = true; } },
  });
  h.driver.sessions.set("owner-sess", {
    id: "owner-sess",
    lastUsed: 1000,
    directory: "/tmp/nonexistent-computer-test-dir-2",
    worker: { terminate: async () => { terminatedBusy = true; } },
  });
  h.driver.browser.tabs.get("t-1").created = { session_id: "owner-sess", turn_id: "t1" };

  const reaped = await h.driver.reapIdleSessions(100_000);
  assert.equal(reaped, 1);
  assert.equal(terminatedIdle, true);
  assert.equal(terminatedBusy, false);
  assert.equal(h.driver.sessions.has("idle-sess"), false);
  assert.equal(h.driver.sessions.has("owner-sess"), true);
  h.driver.stopSessionReaper();
});
