// npm run build:web-plugins && node --test plugins/subagent/web/tests/background-polling.test.mjs
// 同一个页面同时挂载的插件。用真实发布入口，只替换外壳、网络、可见性和时钟。
import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { beforeEach, test } from "node:test";
import { JSDOM } from "jsdom";
import { act } from "react";
import { createRoot } from "react-dom/client";

const { window } = new JSDOM("", { url: "https://chat.test/", pretendToBeVisual: true });
const { document } = window;
const noop = () => {};
const host = () => document.body.appendChild(document.createElement("div"));
Object.assign(globalThis, {
  window, document, IS_REACT_ACT_ENVIRONMENT: true,
  render(host, node) {
    const root = createRoot(host);
    root.render(node);
    return () => root.unmount();
  },
});
registerHooks({
  resolve(id, context, next) {
    if (["@akashic/chat-ui-v1", "@akashic/web-ui-v1"].includes(id)) {
      const code = "export const {render}=globalThis, Notice=({children})=>children, ChoiceMenu=null, copyText=null, subscribeTheme=null, currentTheme=null";
      return { url: "data:text/javascript," + encodeURIComponent(code), shortCircuit: true };
    }
    return next(id, context);
  },
});
const plugin = (path) => import(`../../../${path}.js`);
const visibility = (hidden) => {
  Object.defineProperty(document, "hidden", { configurable: true, value: hidden });
  document.dispatchEvent(new window.Event("visibilitychange"));
};

beforeEach((t) => {
  t.mock.timers.enable({ apis: ["Date", "setTimeout", "setInterval"] });
  for (const name of ["setTimeout", "clearTimeout", "setInterval", "clearInterval"]) window[name] = globalThis[name];
  visibility(false);
  window.localStorage.clear();
  window.history.replaceState(null, "", "/");
  t.after(() => document.body.replaceChildren());
});

function dashboard(request) {
  const entries = {};
  return {
    entries, http: { request, webSocketUrl: () => "wss://chat.test/events" },
    ui: { inject: (name, setup) => setup({ register(entry) { entries[name] = entry; return noop; } }) },
    data: { resource: (_, load) => ({ refresh: () => load(new AbortController().signal) }) },
  };
}

test("工作台收起时每分钟只核对徽标，展开和回前台即刷，慢请求不叠加", async (t) => {
  const { activate } = await plugin("subagent/web_module");
  const calls = [];
  const slow = Promise.withResolvers();
  const ctx = dashboard(async (url, init) => {
    calls.push({ url, signal: init.signal });
    if (calls.length === 2) await slow.promise;
    return Response.json({});
  });
  const dispose = activate(ctx);
  let setActive, unmount;
  await act(async () => {
    unmount = ctx.entries["conversation.tools.v2"].render(host(), null, {
      session: "a", active: false, setIndicator: noop,
      onActiveChange(fn) { setActive = fn; return noop; },
      onIntent: () => noop, onSessionChange: () => noop,
    });
  });
  const tick = (ms) => act(async () => t.mock.timers.tick(ms));
  await tick(59_999);
  assert.equal(calls.length, 0);
  await tick(1);
  assert.equal(calls.length, 1);
  await act(async () => setActive(true));
  await tick(6000);
  assert.equal(calls.length, 2);
  await act(async () => visibility(true));
  assert.ok(calls[1].signal.aborted);
  await tick(120_000);
  assert.equal(calls.length, 2);
  await act(async () => { slow.resolve(); visibility(false); });
  assert.equal(calls.length, 3);
  await tick(1500);
  assert.equal(calls.length, 4);
  await act(unmount);
  dispose();
});

for (const [id, slot, delay, result] of [
  ["host_execution", "chat.notice", 0, { state: "healthy" }],
  ["working_directory", "header.meta", 200, { path: null, status: "unset", agents: { status: "ready", sources: [] } }],
]) {
  test(`${id} 合并显示信号，隐藏停表，慢请求单飞`, async (t) => {
    const { default: ui } = await plugin(id + "/plugin_ui");
    const slow = Promise.withResolvers();
    let calls = 0, shown, invalidate, stop;
    const tick = (ms) => act(async () => t.mock.timers.tick(ms));
    await act(async () => {
      stop = ui.slots[slot].mount(host(), {
        onShown(fn) { shown = fn; return noop; },
        onInvalidate(fn) { invalidate = fn; return noop; },
        meta: { publish: noop },
        query: async () => ++calls === 2 ? slow.promise : result,
      });
    });
    if (delay) {
      shown(); invalidate(); shown();
      await tick(delay - 1);
      assert.equal(calls, 0);
      await tick(1);
    }
    assert.equal(calls, 1);
    await tick(59_999);
    assert.equal(calls, 1);
    await tick(1);
    await act(async () => { shown(); invalidate?.(); invalidate?.(); });
    await tick(120_000);
    assert.equal(calls, 2);
    await act(async () => slow.resolve(result));
    await tick(200);
    assert.equal(calls, delay ? 3 : 2);
    visibility(true);
    const before = calls;
    await tick(120_000);
    assert.equal(calls, before);
    await act(async () => { visibility(false); shown(); });
    await tick(delay);
    assert.equal(calls, before + 1);
    await act(stop);
    await tick(120_000);
    assert.equal(calls, before + 1);
  });
}

test("Herdr 徽标和 WS 共用一次 Fleet 读取，合并变更，忽略隐藏和非活跃空间的事件", async (t) => {
  let socket, calls = 0, unmount, update;
  const slow = Promise.withResolvers();
  const tick = (ms) => act(async () => t.mock.timers.tick(ms));
  const { activate } = await plugin("herdr/web_module");
  const ctx = dashboard(async (url) => {
    if (!url.includes("/fleet")) return Response.json({});
    if (++calls === 3) await slow.promise;
    return Response.json({ machines: [], harnesses: [], blocked_count: 0, working_count: 0 });
  });
  ctx.factories = { has: () => true, get: () => ({ ChatSpaceShell: () => null }) };
  let activeId = "herdr";
  const spaces = { snapshot: () => ({ activeId }), subscribe(fn) { update = fn; return noop; } };
  const original = globalThis.WebSocket;
  t.after(() => { globalThis.WebSocket = original; });
  globalThis.WebSocket = class {
    constructor() { socket = this; }
    close() {}
  };
  const dispose = activate(ctx);
  await tick(0);
  await act(async () => { unmount = ctx.entries["shell.pages.v1"].render(host(), null, { spaces }); });
  assert.equal(calls, 2);
  const event = () => socket.onmessage({ data: '{"type":"changed"}' });
  event(); event();
  await tick(180);
  event(); event();
  await tick(120_000);
  assert.equal(calls, 3);
  await act(async () => slow.resolve());
  assert.equal(calls, 4);
  await act(async () => { activeId = "chat"; update(); });
  event();
  await tick(59_820);
  assert.equal(calls, 5);
  visibility(true);
  event();
  await tick(120_000);
  assert.equal(calls, 5);
  await act(async () => visibility(false));
  assert.equal(calls, 6);
  await act(unmount);
  dispose();
});

test("引导首屏不发请求，可见 1.5 秒后只读一次，已看过或卸载不再探测", async (t) => {
  const { activate } = await plugin("onboarding/web_module");
  const calls = [];
  const ctx = dashboard(async (url, init) => {
    calls.push([url, init.priority]);
    return Response.json({ catalog: { groups: [], steps: [] }, statuses: {} });
  });
  const dispose = activate(ctx);
  t.mock.timers.tick(1499);
  visibility(true);
  t.mock.timers.tick(30_000);
  assert.deepEqual(calls, []);
  visibility(false);
  await act(async () => t.mock.timers.tick(1500));
  assert.deepEqual(calls, [["/api/dashboard/onboarding/status", "low"]]);
  dispose();
  activate(ctx)();
  window.localStorage.setItem("akashic.onboarding.seen", "1");
  const stop = activate(ctx);
  t.mock.timers.tick(10_000);
  assert.equal(calls.length, 1);
  stop();
});

function mockViewport(t) {
  const observers = new Map();
  globalThis.IntersectionObserver = class {
    constructor(callback) { this.callback = callback; }
    observe(node) { this.node = node; observers.set(node, this); }
    disconnect() { observers.delete(this.node); }
  };
  t.after(() => { delete globalThis.IntersectionObserver; });
  return (node, isIntersecting = true) => observers.get(node)?.callback([{ isIntersecting }]);
}

test("100 轮历史只查进入视口的 3 轮，重新挂载复用已闭合回想，按会话隔离", async (t) => {
  const show = mockViewport(t);
  const { mountRecall } = await plugin("akasha/message_ui");
  const changes = (await plugin("workspace_changes/message_ui")).default.slots["turn.after_answer"].mount;
  const counts = { "recall.turn": 0, "turn.message": 0 };
  const context = (i) => ({
    sessionId: "a", messageId: String(i), onInvalidate: () => noop,
    query: async (method) => {
      counts[method]++;
      return method === "recall.turn" ? { items: [], pending: false } : { phase: "ended", files: 0 };
    },
  });
  const rows = Array.from({ length: 100 }, (_, i) => {
    const a = host(), b = host();
    const one = mountRecall(a, context(i)), two = changes(b, context(i));
    return { a, b, stop() { one(); two(); } };
  });
  assert.deepEqual(counts, { "recall.turn": 0, "turn.message": 0 });
  await act(async () => { for (const { a, b } of rows.slice(-3)) { show(a); show(b); } });
  assert.deepEqual(counts, { "recall.turn": 3, "turn.message": 3 });
  rows.forEach(row => row.stop());
  for (const row of rows) show(row.a);
  for (const sessionId of ["a", "b"]) {
    const node = host();
    const stop = mountRecall(node, { ...context(99), sessionId });
    await act(async () => show(node));
    assert.equal(counts["recall.turn"], sessionId === "a" ? 3 : 4);
    stop();
  }
});

test("旧记录翻页不缓存，未闭合回想等待失效，查询中失效只追读一次", async (t) => {
  const show = mockViewport(t);
  const { mountRecall } = await plugin("akasha/message_ui");
  const slow = Promise.withResolvers();
  let invalidate, calls = 0;
  const node = host();
  const stop = mountRecall(node, {
    sessionId: "c", messageId: "one",
    onInvalidate(fn) { invalidate = fn; return noop; },
    async query() {
      calls++;
      if (calls === 1) return { pending: false, legacy_pending: true };
      if (calls === 2) return { pending: true, items: [] };
      if (calls === 3) await slow.promise;
      return { pending: false, items: [] };
    },
  });
  await act(async () => show(node));
  assert.equal(calls, 2);
  show(node, false);
  invalidate();
  assert.equal(calls, 2);
  show(node);
  invalidate(); invalidate();
  assert.equal(calls, 3);
  await act(async () => slow.resolve());
  assert.equal(calls, 4);
  stop();
});

test("热更遇到旧引导后端时串行回退，保留步骤路径中的斜杠", async (t) => {
  const { activate } = await plugin("onboarding/web_module");
  const prefix = "/api/dashboard/onboarding/";
  const first = Promise.withResolvers();
  const calls = [];
  const ctx = dashboard(async (url) => {
    const path = url.slice(prefix.length);
    calls.push(path);
    if (path === "status") return Response.json({}, { status: 404 });
    if (path === "catalog") return Response.json({ groups: [], steps: [{ id: "a/x" }, { id: "b/y" }] });
    if (path === "status/a/x") await first.promise;
    return Response.json({ ready: true });
  });
  const stop = activate(ctx);
  await act(async () => t.mock.timers.tick(1500));
  assert.deepEqual(calls, ["status", "catalog", "status/a/x"]);
  await act(async () => first.resolve());
  assert.deepEqual(calls, ["status", "catalog", "status/a/x", "status/b/y"]);
  stop();
});

test("改动统计未结束时离屏暂停，回到视口拿到最终摘要后停止", async (t) => {
  const show = mockViewport(t);
  const { default: ui } = await plugin("workspace_changes/message_ui");
  const node = host();
  let calls = 0;
  const stop = ui.slots["turn.after_answer"].mount(node, {
    sessionId: "a", messageId: "output", onInvalidate: () => noop,
    query: async () => ++calls === 1 ? { phase: "pending" } : { phase: "ended", files: 1, added: 2, removed: 3 },
  });
  await act(async () => show(node));
  show(node, false);
  t.mock.timers.tick(60_000);
  assert.equal(calls, 1);
  await act(async () => show(node));
  assert.match(node.textContent, /1 个文件/);
  t.mock.timers.tick(60_000);
  assert.equal(calls, 2);
  stop();
});

test("弱网下同时进入视口的 10 轮最多发出 2 次回想查询，跳过已离屏或卸载的排队项", async (t) => {
  const show = mockViewport(t);
  const { mountRecall } = await plugin("akasha/message_ui");
  const slow = Promise.withResolvers();
  const calls = [];
  const rows = Array.from({ length: 10 }, (_, i) => {
    const node = host();
    const stop = mountRecall(node, {
      sessionId: "slow", messageId: String(i), onInvalidate: () => noop,
      async query() {
        calls.push(i);
        await slow.promise;
        return { items: [], pending: false };
      },
    });
    show(node);
    return { node, stop };
  });
  assert.deepEqual(calls, [0, 1]);
  show(rows[2].node, false);
  rows[3].stop();
  await act(async () => slow.resolve());
  assert.deepEqual(calls, [0, 1, 4, 5, 6, 7, 8, 9]);
  await act(async () => show(rows[2].node));
  assert.equal(calls.at(-1), 2);
  rows.forEach(row => row.stop());
});
