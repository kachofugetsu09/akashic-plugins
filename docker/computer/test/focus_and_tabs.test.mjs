import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { ComputerDriver } from "../driver/runtime.mjs";

class FakeCdpConnection extends EventEmitter {
  constructor(handler) {
    super();
    this.handler = handler;
  }
  async send(method, params = {}) {
    return await this.handler(method, params);
  }
  close() {}
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

test("Chrome-like focus: OAuth/noopener popups take front, fit fullscreen, and closing returns to opener or MRU tab", async () => {
  const activated = [];
  const boundsCalls = [];
  const liveTargets = new Map([
    ["tab-home", { targetId: "tab-home", type: "page", title: "Home", url: "https://example.com/" }],
    ["tab-x", { targetId: "tab-x", type: "page", title: "X / Login", url: "https://x.com/i/flow/login" }],
    ["tab-docs", { targetId: "tab-docs", type: "page", title: "Docs", url: "https://docs.example.com/" }],
  ]);
  const windowIds = new Map([
    ["tab-home", 1],
    ["tab-x", 2],
    ["tab-docs", 3],
    ["tab-oauth", 4],
    ["tab-popup", 5],
    ["tab-bg-popup", 6],
  ]);
  const fakeConn = new FakeCdpConnection(async (method, params) => {
    if (method === "Target.getTargets") return { targetInfos: [...liveTargets.values()] };
    if (method === "Browser.getWindowForTarget") return { windowId: windowIds.get(params.targetId) ?? 1 };
    if (method === "Browser.setWindowBounds") {
      boundsCalls.push(params);
      return {};
    }
    if (method === "Target.activateTarget") {
      activated.push(params.targetId);
      return {};
    }
    return {};
  });

  const driver = new ComputerDriver({ shouldAllowExternalFocus: () => true });
  driver.browser.start = async () => {
    driver.browser.browser = fakeConn;
  };
  await driver.start();

  // Switch user to X login tab (middle tab, not tab 0).
  const initialTargets = await driver.targets();
  const xTarget = initialTargets.find((t) => t.url.includes("x.com"));
  assert.ok(xTarget);
  await driver.show(xTarget.id);
  assert.equal(driver.browser.screen.front, "tab-x");

  // 1. Clicking Sign in with Google opens a rel="noopener" page (no openerId).
  activated.length = 0;
  boundsCalls.length = 0;
  liveTargets.set("tab-oauth", {
    targetId: "tab-oauth",
    type: "page",
    title: "Sign in - Google Accounts",
    url: "https://accounts.google.com/o/oauth2/auth",
  });
  fakeConn.emit("event", {
    method: "Target.targetCreated",
    params: { targetInfo: liveTargets.get("tab-oauth") },
  });
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(driver.browser.screen.front, "tab-oauth");
  assert.ok(activated.every((id) => id === "tab-oauth"), "must not yank front back to old tab");
  assert.ok(boundsCalls.some((c) => c.windowId === 4 && c.bounds.windowState === "fullscreen"),
    "external OAuth popup should be expanded to fullscreen");

  // 2. OAuth tab closes after auth -> must return to tab-x (MRU), NOT tab-home (tab 0).
  liveTargets.delete("tab-oauth");
  fakeConn.emit("event", {
    method: "Target.targetDestroyed",
    params: { targetId: "tab-oauth" },
  });
  await new Promise((r) => setTimeout(r, 50));
  assert.equal(driver.browser.screen.front, "tab-x");
  assert.equal(activated.at(-1), "tab-x");

  // 3. Popup with openerId from front tab -> becomes front, and closing returns directly to opener.
  liveTargets.set("tab-popup", {
    targetId: "tab-popup",
    type: "page",
    openerId: "tab-x",
    title: "OAuth Popup",
    url: "https://accounts.google.com/popup",
  });
  fakeConn.emit("event", {
    method: "Target.targetCreated",
    params: { targetInfo: liveTargets.get("tab-popup") },
  });
  assert.equal(driver.browser.screen.front, "tab-popup");
  liveTargets.delete("tab-popup");
  fakeConn.emit("event", {
    method: "Target.targetDestroyed",
    params: { targetId: "tab-popup" },
  });
  await new Promise((r) => setTimeout(r, 50));
  assert.equal(driver.browser.screen.front, "tab-x");

  // 4. Popup spawned by a background tab (tab-docs) must NOT steal front from tab-x (even after 150ms follow-up).
  activated.length = 0;
  liveTargets.set("tab-bg-popup", {
    targetId: "tab-bg-popup",
    type: "page",
    openerId: "tab-docs",
    title: "Background Popup",
    url: "https://docs.example.com/pop",
  });
  fakeConn.emit("event", {
    method: "Target.targetCreated",
    params: { targetInfo: liveTargets.get("tab-bg-popup") },
  });
  await new Promise((r) => setTimeout(r, 200));
  assert.equal(driver.browser.screen.front, "tab-x");
  assert.ok(activated.length >= 2 && activated.every((id) => id === "tab-x"),
    "both immediate and 150ms follow-up restores must keep user front");
});

test("Hidden BackgroundSpaces popup ALWAYS restores front even when shouldAllowExternalFocus is true", async () => {
  const activated = [];
  const liveTargets = new Map([
    ["tab-user", { targetId: "tab-user", type: "page", title: "User Page", url: "https://example.com/" }],
  ]);
  const fakeConn = new FakeCdpConnection(async (method, params) => {
    if (method === "Target.getTargets") return { targetInfos: [...liveTargets.values()] };
    if (method === "Browser.getWindowForTarget") return { windowId: 1 };
    if (method === "Target.activateTarget") {
      activated.push(params.targetId);
      return {};
    }
    return {};
  });

  const driver = new ComputerDriver({ shouldAllowExternalFocus: () => true });
  driver.browser.start = async () => {
    driver.browser.browser = fakeConn;
  };
  await driver.start();
  assert.equal(driver.browser.screen.front, "tab-user");

  // Register a hidden space root, then emit a popup spawned by it.
  driver.browser.hiddenTargets.add("space-root");
  activated.length = 0;
  fakeConn.emit("event", {
    method: "Target.targetCreated",
    params: {
      targetInfo: {
        targetId: "space-popup",
        type: "page",
        openerId: "space-root",
        title: "Hidden Space Popup",
        url: "https://hidden.example/",
      },
    },
  });
  await new Promise((r) => setTimeout(r, 200));
  assert.equal(driver.browser.screen.front, "tab-user");
  assert.ok(driver.browser.hiddenTargets.has("space-popup"));
  assert.ok(activated.length >= 1 && activated.every((id) => id === "tab-user"));
});

test("P0-1 & P0-2: manual show wins over in-flight recovery, and consecutive closes still recover to surviving tab", async () => {
  const liveTargets = new Map([
    ["tab-a", { targetId: "tab-a", type: "page", title: "A", url: "https://a.example/" }],
    ["tab-b", { targetId: "tab-b", type: "page", title: "B", url: "https://b.example/" }],
    ["tab-c", { targetId: "tab-c", type: "page", title: "C", url: "https://c.example/" }],
  ]);
  let pauseGetTargets = null;
  const fakeConn = new FakeCdpConnection(async (method, params) => {
    if (method === "Target.getTargets") {
      if (pauseGetTargets) {
        const gate = pauseGetTargets;
        pauseGetTargets = null;
        await gate.promise;
      }
      return { targetInfos: [...liveTargets.values()] };
    }
    if (method === "Browser.getWindowForTarget") {
      if (!liveTargets.has(params.targetId)) throw new Error("No target with given id");
      return { windowId: 1 };
    }
    if (method === "Target.activateTarget") {
      if (!liveTargets.has(params.targetId)) throw new Error("Target closed");
      return {};
    }
    return {};
  });

  const driver = new ComputerDriver();
  driver.browser.start = async () => {
    driver.browser.browser = fakeConn;
  };
  await driver.start();
  const list = await driver.targets();
  const idA = list.find((t) => t.title === "A").id;
  const idB = list.find((t) => t.title === "B").id;
  const idC = list.find((t) => t.title === "C").id;

  // Visit A -> B so MRU prefers A if B closes.
  await driver.show(idA);
  await driver.show(idB);
  assert.equal(driver.browser.screen.front, "tab-b");

  // P0-1: B closes, recovery pauses before finishing, meanwhile user explicitly selects C.
  const gate = deferred();
  pauseGetTargets = gate;
  liveTargets.delete("tab-b");
  const recovery = driver.recoverFront("tab-b");
  // Wait a microtask so recovery enters listTabs and awaits gate.
  await Promise.resolve();
  // Release getTargets right as user clicks C.
  const userSelect = driver.show(idC);
  gate.resolve();
  await Promise.all([recovery, userSelect]);
  assert.equal(driver.browser.screen.front, "tab-c", "manual user selection must not be overwritten by stale recovery");

  // P0-2: Consecutive closes (C closes, and while recovering to A, A also closes) -> must still find remaining survivor D.
  liveTargets.set("tab-d", { targetId: "tab-d", type: "page", title: "D", url: "https://d.example/" });
  await driver.targets();
  // Make A the MRU fallback before C.
  driver.browser.screen.history = ["tab-d", "tab-a", "tab-c"];
  liveTargets.delete("tab-c");
  // Delete A as soon as activateTarget("tab-a") would run.
  const origHandler = fakeConn.handler;
  let killedA = false;
  fakeConn.handler = async (method, params) => {
    if (method === "Target.activateTarget" && params.targetId === "tab-a" && !killedA) {
      killedA = true;
      liveTargets.delete("tab-a");
      throw new Error("Target tab-a closed during activation");
    }
    return origHandler(method, params);
  };
  await driver.recoverFront("tab-c");
  assert.equal(driver.browser.screen.front, "tab-d", "consecutive close must retry and land on surviving tab D");
  const snap = await driver.targets();
  assert.equal(snap.filter((t) => t.front).length, 1);
});

test("P0-3 & P0-5 & P1-2: concurrent listTabs preserves new tab ownership, rapid show is latest-wins, claimUserTab does not set agent=true", async () => {
  const liveTargets = new Map([
    ["t1", { targetId: "t1", type: "page", title: "One", url: "https://one.example/" }],
    ["t2", { targetId: "t2", type: "page", title: "Two", url: "https://two.example/" }],
    ["t3", { targetId: "t3", type: "page", title: "Three", url: "https://three.example/" }],
  ]);
  const slowActivateT2 = deferred();
  let holdT2 = false;
  const fakeConn = new FakeCdpConnection(async (method, params) => {
    if (method === "Target.getTargets") return { targetInfos: [...liveTargets.values()] };
    if (method === "Browser.getWindowForTarget") return { windowId: 1 };
    if (method === "Browser.setWindowBounds") return {};
    if (method === "Target.createTarget") {
      liveTargets.set("t-new", { targetId: "t-new", type: "page", title: "New Agent", url: "about:blank" });
      return { targetId: "t-new" };
    }
    if (method === "Target.activateTarget") {
      if (params.targetId === "t2" && holdT2) {
        holdT2 = false;
        await slowActivateT2.promise;
      }
      return {};
    }
    return {};
  });

  const driver = new ComputerDriver();
  driver.browser.start = async () => {
    driver.browser.browser = fakeConn;
  };
  await driver.start();

  // P0-3: Concurrent listTabs + createTab must not drop created tab or ownership.
  const [listA, created, listB] = await Promise.all([
    driver.browser.listTabs(),
    driver.browser.call("createTab", {}, { session_id: "s1", turn_id: "turn1" }),
    driver.browser.listTabs(),
  ]);
  assert.ok(listA.length >= 3);
  assert.ok(listB.length >= 3);
  const createdTab = driver.browser.tabs.get("t-new");
  assert.ok(createdTab, "newly created tab must remain in backend map");
  assert.equal(createdTab.created?.session_id, "s1");
  assert.equal(created.id, createdTab.id);

  // P1-2: Claiming user tab t2 must NOT set agent=true in targets() (only created tabs do).
  const t2 = driver.browser.tabs.get("t2");
  await driver.browser.call("claimUserTab", { tabId: t2.id }, { session_id: "s2", turn_id: "turn2" });
  const afterClaim = await driver.targets();
  const t2View = afterClaim.find((t) => t.title === "Two");
  const newView = afterClaim.find((t) => t.title === "New Agent");
  assert.equal(t2View.agent, false, "claimed user tab must not set agent=true and hijack followAgent");
  assert.equal(newView.agent, true, "Agent-created tab must set agent=true");

  // P0-5: Rapid show(t2) [slow] -> show(t3) [fast] must keep front on t3.
  const id2 = t2View.id;
  const id3 = afterClaim.find((t) => t.title === "Three").id;
  holdT2 = true;
  const p2 = driver.show(id2);
  const p3 = driver.show(id3);
  await p3;
  assert.equal(driver.browser.screen.front, "t3");
  slowActivateT2.resolve();
  await p2;
  assert.equal(driver.browser.screen.front, "t3", "stale slow show(t2) must not overwrite newer show(t3)");
});

test("Per-tab operating state, front-only cursor projection, stale cursor guard, and stable tab ordering", async () => {
  let reverseOrder = false;
  const liveTargets = [
    { targetId: "t1", type: "page", title: "First", url: "https://a.example/" },
    { targetId: "t2", type: "page", title: "Second", url: "https://b.example/" },
  ];
  const fakeBrowserConn = new FakeCdpConnection(async (method) => {
    if (method === "Target.getTargets") {
      return { targetInfos: reverseOrder ? [...liveTargets].reverse() : [...liveTargets] };
    }
    if (method === "Browser.getWindowForTarget") return { windowId: 1 };
    return {};
  });

  const driver = new ComputerDriver();
  driver.browser.start = async () => {
    driver.browser.browser = fakeBrowserConn;
  };
  await driver.start();
  const tabsBefore = await driver.targets();
  assert.deepEqual(tabsBefore.map((t) => t.title), ["First", "Second"]);

  // Chromium shuffling Target.getTargets must NOT shuffle tab order.
  reverseOrder = true;
  const tabsShuffled = await driver.targets();
  assert.deepEqual(tabsShuffled.map((t) => t.title), ["First", "Second"]);

  const t1Tab = driver.browser.tabs.get("t1");
  const t2Tab = driver.browser.tabs.get("t2");
  let pendingEval = null;
  let evalStarted = null;
  const pageConn = new FakeCdpConnection(async (method) => {
    if (method === "Runtime.evaluate") {
      if (pendingEval) {
        const gate = pendingEval;
        pendingEval = null;
        evalStarted?.resolve();
        evalStarted = null;
        return await gate.promise;
      }
      return { result: { value: { x: 100, y: 120, width: 1280, height: 800 } } };
    }
    return {};
  });
  driver.browser.connections.set(t1Tab.id, pageConn);
  driver.browser.connections.set(t2Tab.id, pageConn);

  const cursors = [];
  driver.on("cursor", (state) => cursors.push(state));

  // Operating on background tab t2 marks t2 operating=true, action="clicking", and does NOT project cursor onto front tab t1.
  await driver.browser.execute({
    target: { tabId: t2Tab.id },
    method: "Input.dispatchMouseEvent",
    commandParams: { type: "mousePressed", x: 100, y: 120, button: "left" },
  }, { session_id: "s1", turn_id: "turn1" });

  assert.equal(cursors.length, 0, "background tab clicks must not emit cursor onto front tab");
  const afterBgClick = await driver.targets();
  assert.equal(afterBgClick[0].operating, false);
  assert.equal(afterBgClick[1].operating, true);
  assert.equal(afterBgClick[1].action, "clicking");

  // Operating on front tab t1 MUST emit cursor and mark t1 operating=true.
  await driver.browser.execute({
    target: { tabId: t1Tab.id },
    method: "Input.dispatchMouseEvent",
    commandParams: { type: "mousePressed", x: 100, y: 120, button: "left" },
  }, { session_id: "s1", turn_id: "turn1" });
  assert.equal(cursors.length, 1);
  assert.equal(cursors[0].point.kind, "click");

  // P1-7: Late cursor failure after A -> B -> A must NOT emit error or stale click!
  cursors.length = 0;
  const evalGate = deferred();
  const startedGate = deferred();
  pendingEval = evalGate;
  evalStarted = startedGate;
  const staleClick = driver.browser.execute({
    target: { tabId: t1Tab.id },
    method: "Input.dispatchMouseEvent",
    commandParams: { type: "mousePressed", x: 50, y: 60, button: "left" },
  }, { session_id: "s1", turn_id: "turn1" });
  // Wait until publishCursor has actually started awaiting Runtime.evaluate on t1.
  await startedGate.promise;
  // Switch t1 -> t2 -> t1 while t1's Runtime.evaluate is still pending.
  driver.browser.screen.noteFront("t2");
  driver.browser.screen.noteFront("t1");
  evalGate.reject(new Error("late failure from previous watch epoch"));
  await staleClick;
  assert.equal(cursors.length, 0, "stale cursor rejection from earlier focusVersion must be ignored");

  driver.browser.clearIdleTabActivity();
});

test("Round 2 P0 regressions: serialized show (no rollback to A), recovery re-entry, transient getWindowForTarget, and openPage superseded by show", async () => {
  const pages = [
    { targetId: "tA", type: "page", title: "A", url: "https://a.example/", browserContextId: "default" },
    { targetId: "tB", type: "page", title: "B", url: "https://b.example/", browserContextId: "default" },
    { targetId: "tC", type: "page", title: "C", url: "https://c.example/", browserContextId: "default" },
  ];
  let physicalFront = "tA";
  let failWindowForAOnce = false;
  let bActivating = null;
  let bRelease = null;
  let listTabsPause = null;
  let listTabsResume = null;
  const activatedOrder = [];

  const browserConn = new FakeCdpConnection(async (method, params) => {
    if (method === "Target.setDiscoverTargets") return {};
    if (method === "Target.getTargets") {
      if (listTabsPause) {
        const g = listTabsPause;
        listTabsPause = null;
        g.resolve();
        await listTabsResume.promise;
      }
      return { targetInfos: pages.map((p) => ({ ...p })) };
    }
    if (method === "Browser.getWindowForTarget") {
      if (params.targetId === "tA" && failWindowForAOnce) {
        failWindowForAOnce = false;
        throw new Error("transient window lookup error");
      }
      return { windowId: 100 + pages.findIndex((p) => p.targetId === params.targetId) };
    }
    if (method === "Browser.setWindowBounds") return {};
    if (method === "Target.activateTarget") {
      physicalFront = params.targetId;
      activatedOrder.push(params.targetId);
      if (params.targetId === "tB" && bRelease) {
        bActivating?.resolve();
        const gate = bRelease;
        bRelease = null;
        await gate.promise;
      }
      return {};
    }
    if (method === "Target.createTarget") {
      const targetId = "tD";
      pages.push({ targetId, type: "page", title: "", url: params.url ?? "about:blank", browserContextId: "default" });
      return { targetId };
    }
    return {};
  });

  const driver = new ComputerDriver();
  driver.browser.start = async () => {
    driver.browser.browser = browserConn;
  };
  await driver.start();
  await driver.browser.listTabs();
  driver.browser.screen.noteFront("tA");

  // P0-3: Transient Browser.getWindowForTarget error must NOT delete tA's identity or claimed ownership.
  const tabABefore = driver.browser.tabs.get("tA");
  tabABefore.claimed = { session_id: "s1", turn_id: "turn1" };
  failWindowForAOnce = true;
  await driver.browser.listTabs();
  const tabAAfter = driver.browser.tabs.get("tA");
  assert.equal(tabAAfter?.id, tabABefore.id, "tA tab id must be preserved across transient getWindowForTarget error");
  assert.deepEqual(tabAAfter?.claimed, { session_id: "s1", turn_id: "turn1" }, "tA claimed ownership must be preserved");

  // P0-1: Split activation vs response — show(B) in-flight while show(C) queued MUST end with physical=C and front=C (never roll back to A!).
  const idB = `main:${driver.browser.tabs.get("tB").id}`;
  const idC = `main:${driver.browser.tabs.get("tC").id}`;
  const bActivatingGate = deferred();
  const bReleaseGate = deferred();
  bActivating = bActivatingGate;
  bRelease = bReleaseGate;
  const showB = driver.show(idB);
  await bActivatingGate.promise;
  const showC = driver.show(idC);
  bReleaseGate.resolve();
  await Promise.all([showB, showC]);
  assert.equal(driver.browser.screen.front, "tC", "logical front must be tC");
  assert.equal(physicalFront, "tC", "physical Chromium window must be tC, never rolled back to tA");
  assert.equal(activatedOrder.includes("tA"), false, "stale show(B) must not send compensating activateTarget(tA)");

  // P0-2: Recovery re-entry — while recovering after tC closes, transient popup tP becomes front & immediately closes -> must still recover to tB/tA, never leave front=null!
  const pauseGate = deferred();
  const resumeGate = deferred();
  listTabsPause = pauseGate;
  listTabsResume = resumeGate;
  pages.splice(pages.findIndex((p) => p.targetId === "tC"), 1);
  const recPromise = driver.recoverFront("tC");
  await pauseGate.promise;
  // Simulate popup tP becoming front and immediately closing while recoverFront is awaiting listTabs!
  driver.browser.screen.noteFront("tP");
  driver.browser.screen.clearFront();
  resumeGate.resolve();
  await recPromise;
  assert.ok(driver.browser.screen.front === "tA" || driver.browser.screen.front === "tB",
    `recovery must not leave front=null after mid-recovery popup close, got ${driver.browser.screen.front}`);

  // P0-4: openPage superseded by manual show(tB) before activation finishes must not steal front!
  driver.browser.screen.noteFront("tA");
  const openGate = deferred();
  const origSend = browserConn.send.bind(browserConn);
  browserConn.send = async (method, params) => {
    if (method === "Target.createTarget") {
      const res = await origSend(method, params);
      await openGate.promise;
      return res;
    }
    return origSend(method, params);
  };
  const opening = driver.openPage("about:blank");
  await new Promise((r) => setTimeout(r, 10));
  const manualShowB = driver.show(idB);
  await manualShowB;
  openGate.resolve();
  await opening;
  assert.equal(driver.browser.screen.front, "tB", "manual show(tB) during openPage must win over new tab activation");
  assert.equal(physicalFront, "tB", "physical window must remain on tB");
});
