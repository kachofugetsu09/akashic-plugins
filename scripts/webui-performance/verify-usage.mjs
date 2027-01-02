// 在合成目录 npm run build 后运行。只替换夹具的诊断路由，真实 ASGI 收包并写入临时工作区。
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { resolve } from "node:path";
import { chromium } from "playwright-core";
import { startDesktopFixtureServer } from "./desktop-fixture-server.mjs";
import { desktopMessages } from "./fixtures.mjs";
import { createWebUiBootstrap } from "./web-ui-fixtures.mjs";

const backend = spawn("python", ["-c", `
from pathlib import Path
from tempfile import TemporaryDirectory
import uvicorn
from plugins.akashic_clients.chat_api import create_chat_app
from plugins.akashic_clients.web_chat import WebChatChannel
from plugins.akashic_clients.client_diagnostics import read_usage_events

with TemporaryDirectory() as directory:
    workspace = Path(directory)
    app = create_chat_app(workspace=workspace, channel=WebChatChannel())
    @app.get("/check")
    async def check(cursor: int):
        return read_usage_events(workspace / "diagnostics/telemetry.sqlite3", after_cursor=cursor, limit=2)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    sock = config.bind_socket()
    sock.listen()
    print(sock.getsockname()[1], flush=True)
    uvicorn.Server(config).run(sockets=[sock])
`], { stdio: ["ignore", "pipe", "inherit"] });

const items = desktopMessages(4).items;
items[0].attachments = [{ artifact_id: "note", kind: "file", filename: "note.txt", media_type: "text/plain", size_bytes: 5, sha256: "a".repeat(64) }];
items[1].body = { kind: "output", finish: "continue", parts: [
  { kind: "tool_call", name: "shell", binding_id: "sample", arguments: { command: "echo hello" } },
] };
items[2] = { ...items[2], actor: "tool", author: "tool", body: { kind: "tool_result", outcome: "success",
  call_ref: { message_id: items[1].id, part_index: 0 }, parts: [{ kind: "text", value: "result" }] } };
items[3].body.parts = [{ kind: "text", value: "~~~js\nconst hello = 3;\n~~~\n\n" + "下一段测试正文。\n\n".repeat(58) }];

async function verify(browser, origin, api, shell) {
  const page = await browser.newPage({ viewport: { width: 1365, height: 844 }, reducedMotion: "reduce",
    permissions: ["clipboard-write"], ...shell && { hasTouch: true, userAgent: "Android Chrome/158.0 Mobile AkashicShell/0.14.0" } });
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", msg => { if (msg.type() === "error") errors.push(msg.text()); });
  let pageId;
  await page.route("**/api/client/diagnostics", async route => {
    const request = route.request();
    if (request.method() === "POST") {
      assert.ok(request.postDataBuffer().length <= 49152);
      if (request.postDataJSON().channel === "usage") pageId = request.postDataJSON().page_id;
    }
    const response = await route.fetch({ url: api + "/api/client/diagnostics" });
    assert.ok(response.ok());
    await route.fulfill({ response });
  });
  await page.route("**/api/chat/artifacts/note", route => route.fulfill({ body: "hello" }));
  await page.route("**/api/chat/sessions/perf-session/messages?*", route =>
    route.fulfill({ json: { version: 2, items, through_seq: 3, has_more: false, before_seq: null } }));
  await page.goto(origin);
  await page.getByText("性能基线会话", { exact: true }).first().click();
  if (shell) await page.setViewportSize({ width: 390, height: 844 });
  const row = page.locator('[data-message-seq="3"]');
  await row.locator('[data-perf="chat.tool.toggle"][aria-expanded=false]').first().click();
  const tool = row.locator(".tool-step button.tool-step-summary[aria-expanded=false]").first();
  if (await tool.count()) await tool.click();
  await page.getByRole("button", { name: "复制工具参数" }).first().click();
  await page.locator('[data-message-seq="0"] [data-perf="chat.attachment.open"]').click();
  await page.getByRole("button", { name: "复制全文" }).click();
  await page.getByRole("button", { name: "已复制", exact: true }).last().waitFor();
  await page.keyboard.press("Escape");
  await row.getByRole("button", { name: "复制代码" }).first().click();
  await page.waitForTimeout(350);

  const cdp = await page.context().newCDPSession(page);
  const forced = [];
  cdp.on("Tracing.dataCollected", ({ value }) => forced.push(...value.filter(event =>
    event.name === "Layout" && event.args?.beginData?.stackTrace?.length)));
  await cdp.send("Tracing.start", { categories: "devtools.timeline,disabled-by-default-devtools.timeline.stack", transferMode: "ReportEvents" });
  if (shell) {
    const touch = (type, y) => cdp.send("Input.dispatchTouchEvent", { type, touchPoints: y ? [{ x: 190, y }] : [] });
    await touch("touchStart", 620);
    for (let y = 580; y > 140; y -= 40) await touch("touchMove", y);
    await touch("touchEnd");
  } else {
    await page.mouse.move(740, 410);
    for (let i = 0; i < 8; i++) await page.mouse.wheel(0, 160);
  }
  await page.waitForTimeout(450);
  const ended = once(cdp, "Tracing.tracingComplete");
  await cdp.send("Tracing.end");
  await ended;
  assert.deepEqual(forced, []);

  await row.locator('[data-perf="message.copy"]').click();
  if (!shell) {
    await row.locator('[data-perf="message.more"]').click();
    await page.locator('[data-perf="message.menu.reply"]').click();
    const textarea = page.locator(".akashic-chat textarea").first();
    await textarea.fill("reply test");
    await textarea.press("Enter");
    await page.waitForTimeout(300);
  }
  await page.request.post(origin + "/__fixture/stream?count=2&terminal=0&interval_ms=1");
  await page.locator(".composer-action-button[data-mode=stop]").click();
  await page.waitForTimeout(300);
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pagehide")));
  await page.waitForTimeout(2100); // 服务端按 1.5 秒合批落盘
  assert.ok(pageId);
  let cursor = 0;
  const events = [];
  for (;;) {
    const data = await (await fetch(api + "/check?cursor=" + cursor)).json();
    for (const item of data.items) if (item.page_id === pageId) {
      assert.match(item.client, shell ? /^shell\// : /^web-desktop/);
      events.push(item.event);
    }
    if (!data.has_more) break;
    assert.ok(data.next_cursor > cursor);
    cursor = data.next_cursor;
  }
  assert.deepEqual(errors, []);
  assert.deepEqual([...new Set(events.map(e => e.kind))].sort(), ["control", "inspect", "use", "view"]);
  assert.ok(events.some(e => e.kind === "view" && e.active_ms > 0 && e.active_ms <= e.visible_ms
    && e.manual && e.form === "code" && e.message_seq === 3 && [0.25, 0.5, 0.75, 1].includes(e.depth)));
  for (const target of ["tool", "attachment", "code", "message"]) {
    assert.ok(events.some(e => e.action === "copy" && e.target === target), target);
  }
  for (const action of ["tool_expand", "attachment_open", ...shell ? [] : ["quote_insert", "reply_sent"]]) {
    assert.ok(events.some(e => e.action === action), action);
  }
  assert.ok(events.some(e => e.action === "stop" && e.phase === "streaming"));
  console.log(shell ? "Shell UA + touch" : "Desktop", events.length, "events, 0 forced layouts during scroll, 0 errors");
  await page.close();
}

let server, browser;
try {
  const [port] = await once(backend.stdout, "data");
  const chat = resolve("static/chat");
  server = await startDesktopFixtureServer(chat, { dashboardRoot: resolve("static/dashboard"), chatAppRoot: chat,
    webUi: createWebUiBootstrap(process.cwd()) });
  browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  for (const shell of [false, true]) await verify(browser, server.origin, "http://127.0.0.1:" + String(port).trim(), shell);
} finally {
  backend.kill();
  await browser?.close();
  await server?.close();
}
