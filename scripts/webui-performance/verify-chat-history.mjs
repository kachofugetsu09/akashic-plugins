/** npm run build 后运行。用真实 Chromium 检查切会话、旧缓存及工具结果接口回滚。 */
import assert from "node:assert/strict";
import { resolve } from "node:path";
import { build } from "esbuild";
import { chromium } from "playwright-core";
import { startDesktopFixtureServer } from "./desktop-fixture-server.mjs";
import { desktopMessages } from "./fixtures.mjs";
import { createWebUiBootstrap } from "./web-ui-fixtures.mjs";

const chat = resolve("static/chat");
const server = await startDesktopFixtureServer(chat, {
  dashboardRoot: resolve("static/dashboard"), chatAppRoot: chat, webUi: createWebUiBootstrap(process.cwd()),
});
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
const storage = await build({
  entryPoints: ["frontend/plugins/akashic_clients/chat/src/tail-storage.ts"],
  bundle: true, format: "iife", globalName: "storage", write: false,
});

const [input, call, result, final] = desktopMessages(4, { profile: "plain", sessionId: "perf-session" }).items;
call.body = { kind: "output", finish: "continue", parts: [
  { kind: "tool_call", binding_id: "read", name: "read", arguments: { path: "log" } },
] };
result.id = "out/1?x=&中文";
result.actor = result.author = "tool";
result.body = { kind: "tool_result", outcome: "success", call_ref: { message_id: call.id, part_index: 0 },
  parts: [{ kind: "text", value: "完整结果".repeat(500) }] };
const preview = { ...result, body: { ...result.body, truncated: true, parts: [{ kind: "text", value: "预览…" }] } };
const snapshot = { version: 2, through_seq: 4, before_seq: null, has_more: false, items: [input, call, preview, final] };

async function verify(status) {
  const page = await browser.newPage({ viewport: { width: 448, height: 920 }, hasTouch: true, isMobile: true });
  const errors = [], requests = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(8000);
  await page.addInitScript(() => localStorage.setItem("akashic.onboarding.seen", "1"));
  await page.route("**/api/chat/sessions/perf-session/message*", route => {
    const url = new URL(route.request().url());
    requests.push([url.pathname.split("/").at(-1), Object.fromEntries(url.searchParams)]);
    if (url.pathname.endsWith("/message")) return route.fulfill({ status, json: status === 200 ? result : {} });
    return route.fulfill({ json: { ...snapshot, items: [result], after_seq: 1, through_seq: 2 } });
  });

  // 首次打开失败后，同一页面下一次读写必须能恢复。快照尾部有一条不可见记录。
  await page.goto(server.origin + "/__fixture/received");
  await page.addScriptTag({ content: storage.outputFiles[0].text });
  await page.evaluate(async snapshot => {
    const open = indexedDB.open.bind(indexedDB);
    indexedDB.open = () => {
      const request = open("akashic.chat.history");
      request.onupgradeneeded = () => request.transaction.abort();
      return request;
    };
    await storage.readTailSnapshot("perf-session");
    delete indexedDB.open;
    storage.writeTailSnapshot("perf-session", snapshot);
  }, snapshot);
  await page.waitForFunction(async () => (await storage.readTailSnapshot("perf-session"))?.through_seq === 4);

  await page.goto(server.origin);
  const nav = page.locator(".compact-navigation-trigger:visible").first();
  await nav.tap();
  await page.locator(".compact-navigation-dialog:focus").waitFor();
  await page.getByText("性能基线会话", { exact: true }).tap();
  await page.locator(".turn-process-summary").last().tap();
  assert.deepEqual(requests, []);
  await page.locator("button.tool-step-summary").last().tap();
  await page.locator("[aria-label=复制工具结果]").waitFor();
  const expected = [["message", { message_id: result.id }]];
  if (status !== 200) expected.push(["messages", { after_seq: "1", through_seq: "2", page_size: "1" }]);
  assert.deepEqual(requests, expected);

  await page.addScriptTag({ content: storage.outputFiles[0].text });
  await page.waitForFunction(async () => !(await storage.readTailSnapshot("perf-session")).items[2].body.truncated);
  assert.deepEqual(await page.evaluate(async snapshot => {
    storage.writeTailSnapshot("perf-session", snapshot);
    return (await storage.readTailSnapshot("perf-session")).items[2];
  }, snapshot), result);

  if (status === 200) {
    await nav.tap();
    await page.getByText("纯文本性能会话", { exact: true }).evaluate(button => {
      const scroller = document.querySelector(".conversation-scroll");
      scroller.dispatchEvent(new WheelEvent("wheel", { deltaY: 100 }));
      button.click();
    });
    await page.locator('[data-message-id="desktop-plain-99"]').waitFor();
    assert.deepEqual(await page.locator(".conversation-scroll").first().evaluate(async scroll => {
      const reading = () => scroll.closest(".chat-main").classList.contains("is-reading");
      // Use native scroll events and sample after the corresponding layout.
      const move = async top => {
        scroll.scrollTop = top;
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        return reading();
      };
      // Wait for the initial last-prompt restoration to stop correcting scrollTop.
      // No new gesture here: wheel intent from the previous session must be gone.
      for (let i = 0; i < 30; i++) {
        await move(0);
        if (scroll.scrollTop === 0) break;
      }
      if (scroll.scrollTop !== 0) throw new Error("session restoration did not settle");
      const restored = await move(200);
      scroll.dispatchEvent(new WheelEvent("wheel", { deltaY: 100 }));
      const down = await move(400);
      scroll.dispatchEvent(new WheelEvent("wheel", { deltaY: -100 }));
      return [restored, down, await move(200)];
    }), [false, true, false]);
  }
  assert.deepEqual(errors, []);
  await page.close();
}

// The same request must survive a drag. Appended rows can arrive while its
// response waits, and approaching the start must promote the next page.
async function verifyPrepend() {
  const page = await browser.newPage({ viewport: { width: 1380, height: 900 }, hasTouch: true });
  const input = await page.context().newCDPSession(page);
  const touch = (type, y) => input.send("Input.dispatchTouchEvent", {
    type, touchPoints: y ? [{ x: 800, y }] : [],
  });
  const rows = desktopMessages(100, { profile: "plain" }).items.map((row, i) => ({ ...row, id: `gesture-${i}` }));
  const requests = [];
  const release = [Promise.withResolvers(), Promise.withResolvers()];
  const respond = async (index, before) => {
    const sent = page.waitForResponse(response =>
      new URL(response.url()).searchParams.get("before_seq") === String(before));
    release[index].resolve();
    await (await sent).finished();
  };
  page.setDefaultTimeout(10000);
  await page.addInitScript(() => localStorage.setItem("akashic.onboarding.seen", "1"));
  await page.route("**/api/chat/sessions/perf-session/messages*", async route => {
    const before = Number(new URL(route.request().url()).searchParams.get("before_seq")) || 100;
    const start = before === 100 ? 20 : before - 10;
    const index = before === 100 ? -1 : requests.push(before) - 1;
    if (index >= 0) await release[index].promise;
    await route.fulfill({ json: { version: 2, items: rows.slice(start, before), through_seq: 99,
      has_more: start > 0, before_seq: start || null } });
  });
  await page.goto(server.origin);
  await page.locator(".conversation-session:visible").filter({ hasText: "性能基线会话" }).first().click();
  const scroll = page.locator(".conversation-scroll:visible").first();
  const row = i => scroll.locator(`.web-message-anchor[data-message-id="gesture-${i}"]`);
  await row(99).waitFor({ state: "attached" });
  await scroll.locator(".desktop-history-loader[data-loading]").waitFor({ state: "attached" });
  await page.mouse.move(800, 360);
  await page.mouse.wheel(0, -150);
  await scroll.evaluate(root => { root.scrollTop = 450; });
  await touch("touchStart", 360);
  await touch("touchMove", 395);
  await page.waitForTimeout(180);
  const y = () => row(25).evaluate(element => element.getBoundingClientRect().top);
  const before = await y();
  await respond(0, 20);
  await fetch(server.origin + "/__fixture/stream?count=8&interval_ms=6&terminal=1", { method: "POST" });
  const live = scroll.locator('[data-message-seq="100"]');
  await live.waitFor({ state: "attached" });
  assert.equal(await row(10).count(), 0);
  await touch("touchEnd");
  await row(10).waitFor({ state: "attached" });
  await page.waitForTimeout(200);
  assert(Math.abs(await y() - before) <= 2);
  assert.equal(await live.count(), 1);

  await scroll.evaluate(root => { root.scrollTop = 440; });
  await scroll.locator(".desktop-history-loader[data-loading]").waitFor({ state: "attached" });
  await touch("touchStart", 360);
  await respond(1, 10);
  await scroll.evaluate(root => { root.scrollTop = 32; });
  await row(0).waitFor({ state: "attached" });
  await touch("touchEnd");
  assert.deepEqual(requests, [20, 10]);
  assert.equal(await live.count(), 1);
  await page.close();
}

// 真实会话页的草稿、响应式断点和切回核对。冻结与强排另用 Chromium 性能跟踪复核。
async function verifyLiveReply() {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(10000);
  await page.addInitScript(() => localStorage.setItem("akashic.onboarding.seen", "1"));
  let socket;
  await page.routeWebSocket("**/ws*", route => {
    route.connectToServer();
    socket = route;
  });
  await page.goto(server.origin);
  await page.locator(".conversation-session:visible").filter({ hasText: "性能基线会话" }).first().click();
  await page.locator('[data-message-seq="99"]').waitFor({ state: "attached" });
  const session_id = "perf-session";
  let revision = 0;
  const draft = (message_id, text, thinking = "") => socket.send(JSON.stringify({
    type: "reply.status", version: 2, session_id, available: true, snapshot_id: String(++revision),
    items: [{ session_id, handle: "live", source: "akashic", active: true, preview: { message_id, text, thinking } }],
  }));
  const tail = page.locator(".reply-activity .is-tail");
  draft("first", "", "思考".repeat(100));
  await page.locator(".reply-activity .is-tail.is-clipped").waitFor();
  draft("first", "", "短句");
  await page.locator(".reply-activity .is-tail:not(.is-clipped)").waitFor();
  assert.equal(await tail.textContent(), "短句");
  draft("first", "正文");
  for (let i = 1; i <= 40; i++) draft("first", "正文" + "字".repeat(i));
  const body = page.locator(".reply-activity .plain-message-response");
  await page.waitForFunction(() => document.querySelector(".reply-activity .plain-message-response")?.textContent?.length === 42);
  assert.equal(await body.textContent(), "正文" + "字".repeat(40));
  draft("second", "换稿");
  await page.locator('[data-preview-message-id="second"]').waitFor();
  await body.filter({ hasText: "换稿" }).waitFor();
  assert.equal(await body.textContent(), "换稿");

  const changes = await page.evaluate(() => {
    const observer = new MutationObserver(() => {});
    observer.observe(document.documentElement, { attributes: true });
    let events = 0;
    const count = () => events++;
    window.addEventListener("akashic-theme-change", count);
    window.dispatchEvent(new Event("focus"));
    window.removeEventListener("akashic-theme-change", count);
    const writes = observer.takeRecords().length;
    observer.disconnect();
    return { writes, events };
  });
  assert.deepEqual(changes, { writes: 0, events: 0 });
  await page.context().addCookies([{ name: "akashic_theme", value: "dark", url: server.origin }]);
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.locator('html.dark[data-theme="dark"]').waitFor({ state: "attached" });
  await page.setViewportSize({ width: 610, height: 900 });
  const frame = page.locator(".conversation-page-chat .akashic-chat").first();
  await page.locator('.conversation-page-chat [data-chat-width="820"]').waitFor();
  await page.evaluate(() => { document.documentElement.style.fontSize = "20px"; });
  await page.locator('.conversation-page-chat [data-chat-width~="32rem"]').waitFor();
  assert.equal(await frame.getAttribute("data-chat-width"), "820 36rem 32rem");
  await page.close();
}

try {
  await verifyLiveReply();
  await verifyPrepend();
  for (const status of [200, 404, 405]) await verify(status);
  console.log("chat history regression checks passed");
} finally {
  await browser.close();
  await server.close();
}
