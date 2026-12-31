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
try {
  for (const status of [200, 404, 405]) await verify(status);
  console.log("chat history regression checks passed");
} finally {
  await browser.close();
  await server.close();
}
