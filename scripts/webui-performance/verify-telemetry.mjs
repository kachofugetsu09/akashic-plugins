/** 可控时钟复现 WebSocket 乱序、后台暂停和跨批迟到的浏览器指标。 */
import assert from "node:assert/strict";
import { build } from "esbuild";
import { JSDOM } from "jsdom";

const js = await build({
  stdin: {
    resolveDir: process.cwd(),
    contents: `
      export * from "./frontend/plugins/ui/dashboard/src/client-diagnostics";
      export * from "./frontend/plugins/akashic_clients/chat/src/web-turn-trace";
      export * from "./frontend/plugins/akashic_clients/chat/src/session-switch-trace";
      export * from "./frontend/plugins/akashic_clients/chat/src/chat-host";
      export * from "./frontend/plugins/akashic_clients/chat/src/plugin-ui-queries";
    `,
  },
  bundle: true, format: "iife", globalName: "sdk", write: false,
});

function fixture() {
  const { window } = new JSDOM("<textarea></textarea><input type=checkbox>", {
    url: "https://localhost/?akashic_perf=1", runScripts: "outside-only", pretendToBeVisual: true,
  });
  const frames = [], timers = [], entries = {};
  let time = 0;
  window.TextEncoder = TextEncoder;
  window.performance.now = () => time;
  window.requestAnimationFrame = (cb) => frames.push(cb);
  window.setInterval = window.setTimeout = (cb, ms) => timers.push({ cb, ms });
  window.clearInterval = window.clearTimeout = (id) => { delete timers[id - 1]; };
  window.matchMedia = () => ({ matches: false });
  window.PerformanceObserver = class {
    static supportedEntryTypes = ["event", "long-animation-frame", "interaction-contentful-paint"];
    observe({ type }) { this.list = entries[type] = []; }
    takeRecords() { return this.list.splice(0); }
  };
  window.eval(js.outputFiles[0].text);
  return {
    window, sdk: window.sdk, entries, advance: (ms) => { time += ms; },
    frame: () => frames.splice(0).forEach((cb) => cb(time)),
    tick: (ms) => timers.filter((t) => t.ms === ms).forEach(({ cb }) => cb()),
  };
}

{
  const { window, sdk, frame, advance, tick } = fixture();
  const rows = [];
  const trace = new sdk.WebTurnTraceRegistry(() => {});
  const telemetry = { track: (kind, data) => rows.push({ kind, ...data }), flushNow() {} };
  trace.connect(telemetry);
  trace.submitted("s", { submit: 0, ack: 20, op_id: "send" });
  const preview = (message_id, thinking, text, output_deltas = 1) => trace.preview({
    session_id: "s", handle: "reply", preview: { message_id, thinking, text, output_deltas },
  });
  advance(1800);
  preview("model-a", "thinking", "");
  trace.committed("model-a");
  frame();
  trace.output("s", "model-a", "continue");
  frame();
  assert.equal(rows.length, 0);
  advance(300);
  preview("model-b", "", "a");
  trace.committed("model-b");
  frame();
  advance(200);
  preview("model-b", "", "a"); // 内容不变的状态更新不能截断上游间隔。
  advance(220);
  preview("model-b", "", "a", 2);
  trace.pace("model-b", 9, false);
  advance(80);
  Object.defineProperty(window.document, "hidden", { value: true, configurable: true });
  trace.visibility();
  advance(10000);
  tick(500);
  Object.defineProperty(window.document, "hidden", { value: false });
  trace.visibility();
  trace.output("s", "model-b", "complete");
  trace.committed("model-b");
  assert.equal(rows.length, 0);
  frame();
  assert.equal(rows.length, 1);
  const view = rows[0];
  assert.deepEqual([view.kind, view.turn_id, view.op_id, view.submit, view.ack], ["turn_view", "reply", "send", 0, 20]);
  assert.deepEqual([view.max_upstream_gap_ms, view.max_stall_with_backlog_ms, trace.snapshot().length], [420, 80, 12]);

  for (const reason of ["backlog", "no_progress"]) {
    trace.submitted("s", { submit: window.performance.now(), op_id: reason });
    preview("msg", "", "a");
    if (reason === "backlog") trace.pace("msg", 3, false);
    advance(reason === "backlog" ? 1999 : 14999);
    tick(500);
    assert.equal(rows.some((r) => r.op_id === reason), false);
    advance(1);
    tick(500);
    tick(500);
    trace.leave("switched");
    assert.equal(rows.filter((r) => r.kind === "turn_stall" && r.op_id === reason && r.reason === reason).length, 1);
  }
  trace.submitted("s", { submit: window.performance.now(), op_id: "unfinished" });
  trace.leave("switched");
  assert.equal(rows.at(-1).reason, "switched");
  trace.output("s", "late", "complete");
  trace.committed("late");
  trace.connect(telemetry);
  frame();
  assert.equal(rows.length, 4);
  for (const phase of ["first", "tool"]) {
    trace.submitted("s", { submit: window.performance.now(), op_id: phase });
    if (phase === "tool") {
      preview("call", "thinking", "");
      trace.output("s", "call", "continue");
    }
    advance(29999);
    tick(500);
    assert.equal(rows.some((r) => r.op_id === phase), false);
    advance(1);
    tick(500);
    assert.equal(rows.at(-1).reason, "no_progress");
    trace.reset();
  }
  for (const phase of ["retry-clear", "retry-shorten", "no-preview"]) {
    trace.submitted("s", { submit: window.performance.now(), op_id: phase });
    if (phase === "no-preview") {
      advance(29000);
      trace.output("s", "tool-only", "continue");
    } else {
      preview("retry", "long draft", "", 10);
      advance(14000);
      preview("retry", phase === "retry-clear" ? "" : "a", "", 0);
    }
    const wait = phase === "retry-shorten" ? 15000 : 30000;
    advance(wait - 1);
    tick(500);
    assert.equal(rows.some((r) => r.op_id === phase), false);
    if (phase !== "no-preview") {
      preview("retry", "ab", "", 1);
      advance(14999);
      tick(500);
      assert.equal(rows.some((r) => r.op_id === phase), false);
    }
    advance(1);
    tick(500);
    assert.equal(rows.at(-1).op_id, phase);
    assert.equal(rows.at(-1).reason, "no_progress");
    trace.reset();
  }
  assert.equal(trace.snapshot().length, 0);
}

{
  const { sdk, window } = fixture();
  const stages = [];
  let visible;
  window.IntersectionObserver = class {
    constructor(callback) { visible = callback; }
    observe() {}
    disconnect() {}
  };
  const op = name => ({ mark: s => stages.push(s), end: s => stages.push(name + "-" + s) });
  function select(id, request) {
    const trace = new sdk.SessionSwitchTrace(id, op("view"), op("sync"));
    trace.follow(id, request);
    trace.history();
    trace.committed(id, [window.document.body], false);
    return trace;
  }
  const a = select("A", "old");
  a.following("A", "old");
  a.end("cancelled");
  select("B", "other").end("cancelled");
  const current = select("A", "new");
  current.following("A", "old");
  current.following("B", "new");
  assert.equal(stages.filter(s => s === "ws_following").length, 1);
  visible([{ isIntersecting: true, target: window.document.body, intersectionRect: { width: 1, height: 1 } }]);
  assert.deepEqual(stages.slice(-2), ["body_visible_est", "view-ok"]);
  current.following("A", "new");
  assert.deepEqual(stages.slice(-2), ["ws_following", "sync-ok"]);
  select("A", "background");
  Object.defineProperty(window.document, "hidden", { value: true });
  window.document.dispatchEvent(new window.Event("visibilitychange"));
  assert.deepEqual(stages.slice(-2), ["sync-background", "view-background"]);
}

{
  const { window, sdk, advance, tick } = fixture();
  window.console.log = () => {};
  const rows = [], started = [];
  sdk.connectHost({ telemetry: { track: (kind, props) => rows.push([kind, props.duration, props.outcome]) } });
  const query = (slot, send) => sdk.enqueuePluginQuery({
    pluginId: "test", pluginRevision: "1", ownerId: "test", method: "test", slot, options: {}, payload: {},
  }, send);
  for (const ms of [999, 1000]) await query("message.meta", async () => { advance(ms); return {}; });
  await assert.rejects(query("message.meta", () => { throw new Error("failed"); }));
  assert.deepEqual(rows, [["query", 1000, "received"], ["query", 0, "failed"]]);

  const release = sdk.prioritizeHistory(true);
  const header = query("header.meta", async () => { started.push("header"); return {}; });
  await query("composer.suggest", async () => { started.push("interactive"); return {}; });
  const next = sdk.prioritizeHistory(true);
  release();
  assert.deepEqual(started, ["interactive"]);
  next();
  await header;
  sdk.prioritizeHistory(true);
  const delayed = query("message.meta", async () => { started.push("timeout"); return {}; });
  advance(1500);
  tick(1500);
  await delayed;
  assert.equal(rows.length, 2);
  const unlock = sdk.prioritizeHistory(true);
  const slow = query("message.meta", async () => { advance(1100); return {}; });
  advance(1400);
  unlock();
  await slow;
  assert.deepEqual(rows.at(-1), ["query", 1100, "received"]);
  assert.deepEqual(started, ["interactive", "header", "timeout"]);
}

const settle = () => new Promise((resolve) => setImmediate(resolve));
{
  const { window, sdk, advance, tick } = fixture();
  const posts = [];
  window.fetch = async (_, { body }) => {
    if (body) posts.push(JSON.parse(body).records);
    return { ok: true, json: () => ({ schema_versions: [2] }) };
  };
  sdk.startClientDiagnostics();
  await settle();
  const telemetry = sdk.telemetryFor("demo");
  for (const kind of ["request", "query", "mount", "turn_view"]) telemetry.track(kind, { duration: 1200 });
  for (const [duration, load_ms, outcome] of [[99, 499, "ok"], [1, 1, "disposed"], [100, 0, "ok"], [0, 500, "ok"], [1, 1, "failed"]]) {
    const op = telemetry.begin("plugin.activate");
    op.mark("loaded", { load_ms });
    advance(duration);
    op.end(outcome);
  }
  tick(2000);
  assert.equal(posts.length, 0);
  tick(15000);
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0].filter((r) => r.kind === "op").map((r) => r.duration), [100, 0, 1]);
  for (const kind of ["interaction", "loaf", "op", "turn_stall", "error"]) {
    telemetry.track(kind, { duration: 250, action: "chat.test" });
    tick(2000);
    assert.equal(posts.at(-1)[0].kind, kind);
  }
}

for (const versions of [[1], [1, 2]]) {
  const { window, sdk, entries, tick, advance } = fixture();
  const posts = [];
  let gets = 0, status = 204;
  window.fetch = async (_, { body }) => {
    if (!body) {
      gets++;
      return { ok: true, json: () => ({ schema_versions: versions }) };
    }
    assert(Buffer.byteLength(body) <= 46080);
    posts.push(JSON.parse(body));
    return { ok: status === 204, status };
  };
  sdk.startClientDiagnostics();
  sdk.startClientDiagnostics();
  const plugin = sdk.telemetryFor("owner");
  for (let i = 0; i < 260; i++) plugin.track("test", { i, plugin_id: "fake", text: "字".repeat(500) });
  plugin.flushNow();
  assert.equal(posts.length, 0);
  await settle();
  assert.equal(gets, 1);
  if (!versions.includes(2)) {
    assert.equal(posts.length, 0);
    continue;
  }
  assert.equal(posts[0].health.dropped, 4);
  assert.equal(posts[0].records[0].i, 4);
  assert.equal(posts[0].records[0].plugin_id, "owner");
  posts.length = 0;
  plugin.begin("plugin.render").end();
  plugin.begin("plugin.activate").end();
  const circular = {};
  circular.ref = circular;
  plugin.track("bad", circular);
  const target = window.document.querySelector("textarea");
  function event(interactionId, startTime, name = "keydown", element = target) {
    entries.event.push({ interactionId, startTime, duration: 56, name, target: element,
      processingStart: startTime - 1, processingEnd: startTime - 2 });
  }
  event(1, 20);
  event(2, 300);
  event(3, 400, "input");
  event(4, 500, "click");
  event(5, 600, "keyup", window.document.querySelector("input"));
  event(6, 700);
  event(7, 800);
  event(8, 900);
  event(9, 1100);
  const key = new window.Event("keydown", { bubbles: true });
  Object.defineProperty(key, "timeStamp", { value: 0 });
  target.dispatchEvent(key);
  const background = plugin.begin("plugin.render");
  const business = plugin.begin("chat.message.send");
  entries.event.push(
    { interactionId: 10, name: "keydown", startTime: key.timeStamp, duration: 40,
      processingStart: key.timeStamp + 1, processingEnd: key.timeStamp + 3, target },
    { interactionId: 10, name: "input", startTime: 1300, duration: 104, processingStart: 1310, processingEnd: 1330, target },
  );
  background.end();
  const frames = entries["long-animation-frame"];
  const paint = entries["interaction-contentful-paint"];
  frames.push({ startTime: 10, duration: 190, scripts: [], blockingDuration: 140 },
    { startTime: 690, duration: 160, scripts: [], blockingDuration: 110 });
  frames.push({ startTime: 900, duration: 90, blockingDuration: 35, scripts: [
    { startTime: 900, duration: 50, forcedStyleAndLayoutDuration: 40, sourceURL: "" },
  ] }, { startTime: 1100, duration: 90, blockingDuration: 25, scripts: [] });
  paint.push({ interactionId: 1, startTime: 20, duration: 1300 }, { interactionId: 3, startTime: 400, duration: 250 });
  const hide = () => window.dispatchEvent(new window.Event("pagehide"));
  hide();
  paint.push({ interactionId: 2, startTime: 300, duration: 999 });
  hide();
  const samples = posts.flatMap((p) => p.records);
  const interactions = samples.filter((r) => r.kind === "interaction");
  assert.deepEqual(interactions.map((r) => r.interaction_id), [1, 3, 4, 5, 6, 7, 8, 10]);
  assert.equal(interactions.at(-1).op_id, business.id);
  assert.equal(interactions.at(-1).processing, 20);
  assert.equal(interactions.at(-1).input_delay, 10);
  assert.equal(interactions[0].icp_ms, 1300);
  assert.deepEqual(interactions[0].frame_ids, ["10"]);
  assert.equal(interactions[0].processing, 0);
  assert.equal(interactions[0].input_delay, 0);
  assert(!samples.some((r) => r.kind === "op"));
  const hist = samples.find((r) => r.kind === "input_hist");
  assert.equal(hist.buckets[7], 2);
  assert(hist.first_at < hist.last_at && !("count" in hist));
  assert.equal(samples.at(-1).icp_ms, 999);

  // 切走前已完成的帧仍结算。切回后才投递的跨后台帧不应归给新交互。
  advance(2000);
  const visibility = (value) => {
    Object.defineProperty(window.document, "hidden", { value, configurable: true });
    window.document.dispatchEvent(new window.Event("visibilitychange"));
  };
  const longFrame = (startTime, duration) => ({ startTime, duration, scripts: [], blockingDuration: 80 });
  frames.push(longFrame(1600, 200));
  visibility(true);
  advance(10000);
  visibility(false);
  event(11, 12010, "click");
  frames.push(longFrame(1900, 10250), longFrame(12160, 200));
  hide();
  const records = posts.flatMap(p => p.records);
  assert.deepEqual(records.filter(r => r.kind === "loaf").map(r => r.frame_id), ["1600", "12160"]);
  assert.equal(records.find(r => r.interaction_id === 11).frame_ids, undefined);

  plugin.captureError("repeat");
  plugin.flushNow();
  plugin.captureError("repeat");
  plugin.captureError("repeat");
  plugin.flushNow();
  tick(60000);
  plugin.flushNow();
  const errors = posts.flatMap((p) => p.records).filter((r) => r.kind === "error");
  assert.equal(errors[0].op_id, undefined);
  assert.deepEqual(errors.map((r) => r.delta_count), [1, 2]);
  for (status of [422, 429, 500]) {
    const before = posts.length;
    plugin.track("request");
    plugin.flushNow();
    await settle();
    tick(1000);
    await settle();
    assert.equal(posts.length - before, status === 422 ? 1 : 2);
  }
}
console.log("telemetry regression checks passed");
