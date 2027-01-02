// After npm run build, from the repository root:
// CHROMIUM_PATH=/path/to/chrome node scripts/webui-performance/verify-interaction-perf.mjs /tmp/interaction [--revisit | --picker | --boundaries | --long-tail | --markdown | --hotspots [--invalidations]]
// Writes observer samples and a gzipped Chromium trace for each viewport. Use a distinct prefix per run.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { gzipSync } from "node:zlib";
import { chromium } from "playwright-core";
import { startDesktopFixtureServer } from "./desktop-fixture-server.mjs";
import { createWebUiBootstrap } from "./web-ui-fixtures.mjs";

const sample = "**p50=465~522ms / p90=949~1171ms**\n\n~118ms~\n\n10~20 和 30~40\n\n~~正常删除线~~";
const richSample = sample + "\n\n~~~txt\nrich\n~~~";
const markdown = process.argv.includes("--markdown");
const longTail = process.argv.includes("--long-tail");
const hotspots = markdown || longTail || process.argv.includes("--hotspots");
const boundaries = process.argv.includes("--boundaries");
const sha = data => createHash("sha256").update(data).digest("hex");
const webUi = createWebUiBootstrap(process.cwd());
for (const [pluginId, requires] of [["herdr", ["shell.pages.v1"]], ["computer", ["conversation.tools.v2"]]]) {
  const module = readFileSync(`plugins/${pluginId}/web_module.js`, "utf8");
  const stylesheet = readFileSync(`plugins/${pluginId}/web_module.css`, "utf8");
  const contract = { contractDigests: {}, provides: [], requires };
  webUi.bootstrap.modules.push({
    pluginId, ...contract, contractSha256: sha(JSON.stringify(contract)), generationId: sha(module),
    module, moduleBytes: Buffer.byteLength(module), moduleSha256: sha(module),
    stylesheet, stylesheetBytes: Buffer.byteLength(stylesheet), stylesheetSha256: sha(stylesheet),
  });
}
webUi.bootstrap.hostProtocolVersion = 4;
webUi.state.catalogId = webUi.bootstrap.catalogId = sha(JSON.stringify(webUi.bootstrap.modules));
const jobs = { module: readFileSync("plugins/jobs/plugin_ui.js"), stylesheet: readFileSync("plugins/jobs/plugin_ui.css") };

async function fixtures(page) {
  await page.addInitScript(() => localStorage.setItem("akashic.onboarding.seen", "1"));
  await page.route("**/api/chat/plugin-ui/catalog*", async route => {
    const json = await (await route.fetch()).json();
    json.items.push({ id: "jobs", revision: "fixture", module_sha256: sha(jobs.module),
      stylesheet_sha256: sha(jobs.stylesheet), slots: ["header.meta"], navigation: null });
    await route.fulfill({ json });
  });
  await page.route("**/api/chat/plugin-ui/asset?*plugin_id=jobs*", route => {
    const kind = new URL(route.request().url()).searchParams.get("kind");
    return route.fulfill({ body: jobs[kind], contentType: kind === "module" ? "text/javascript" : "text/css" });
  });
  await page.routeWebSocket("**/ws*", socket => {
    const server = socket.connectToServer();
    socket.onMessage(message => {
      server.send(message);
      const frame = JSON.parse(message);
      if (frame.type === "session.follow") socket.send(JSON.stringify({
        type: "plugin_ui.event", plugin_id: "jobs", plugin_revision: "fixture", session_id: frame.session_id,
        value: { jobs: [{ id: "job1", label: "编译检查", detail: "", status: "running", kind: "build",
          started_at: Date.now() - 60000, finished_at: null, stoppable: true }] },
      }));
    });
  });
  await page.route("**/api/chat/artifacts/preview", route => route.fulfill({
    contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="200"><rect width="320" height="200" fill="teal"/></svg>',
  }));
  if (boundaries) await page.route("**/api/chat/sessions/perf-session/search*", route => route.fulfill({ json: {
    version: 1, through_seq: 99, total: 1, capped: false, items: [{ message_id: "desktop-rich-85", seq: 85,
      kind: "body", count: 2, timestamp: new Date(0).toISOString(), before: "", match: "probeValue = 7", after: "" }],
  } }));
  await page.route("**/api/chat/sessions/perf-session/messages*", async route => {
    const json = await (await route.fetch()).json();
    for (const row of json.items) {
      if (row.seq === 98) {
        row.attachments.push({ artifact_id: "preview", filename: "preview.svg", kind: "image",
          media_type: "image/svg+xml", size_bytes: 128, sha256: "a".repeat(64) });
        row.body.parts.push({ kind: "artifact_ref", value: "preview" });
      }
      if (hotspots && !longTail) {
        if (row.seq === 99 || row.seq === 97) {
          row.body.parts[0].value = row.seq === 97 ? richSample : sample;
        } else if (row.body.kind === "output") {
          row.body.parts[0].value = ("长消息含 **重点**、`代码` 与[链接](https://example.org)。\n\n").repeat(12)
            + (row.seq % 4 === 1 ? "~~~ts\nconst a = 1;\n~~~" : "");
        }
      } else if (boundaries) {
        if (row.seq === 98) row.body.parts.unshift({ kind: "reply_ref", value: "desktop-rich-90" });
        if (row.seq === 89) row.body.parts[0].value = "## 宽度测试\n\n" + ("测试换行".repeat(24) + "\n\n").repeat(60) + "~~~ts\nconst a = 1;\n~~~";
        if (row.seq === 85) row.body.parts[0].value = "## 历史\n\n" + "历史测试段落\n\n".repeat(80)
          + "[位置](https://example.org)\n\n~~~ts\nlet probeValue = 7;\nprobeValue = 7;\n~~~";
      } else if (row.seq >= 89 && row.seq < 99 && row.body.kind === "output") {
        const code = Array.from({ length: 400 }, (_, i) => `const value${i} = model.read("key", ${i});`).join("\n");
        // 默认附件回归仍压到 8k–12k 元素。长回答对照与重访沿用原来每条 60 段。
        const paragraphs = longTail || process.argv.includes("--revisit") ? 60 : 120;
        row.body.parts[0].value = "## 运行结果\n\n" + "长消息含 **重点**、`代码` 与[链接](https://example.org)。\n\n".repeat(paragraphs)
          + "\n~~~ts\n" + code + "\n~~~";
      }
    }
    await route.fulfill({ json });
  });
  await page.route("**/api/dashboard/computer/activity*", route => route.fulfill({ json: {} }));
  await page.routeWebSocket("**/api/dashboard/computer/events*", () => {});
  await page.routeWebSocket("**/api/dashboard/herdr/**", () => {});
  await page.route("**/api/dashboard/herdr/**", route => {
    const path = new URL(route.request().url()).pathname;
    const sessions = [1, 2].map(i => ({ pane_id: "p" + i, workspace_id: "w1", title: "测试窗格 " + i,
      agent: "codex", agent_name: "codex", agent_status: "idle", exited: false }));
    if (path.endsWith("/fleet")) return route.fulfill({ json: { machines: [{ id: "local", label: "Local", transport: "local",
      online: true, session: "demo", projects: Array.from({ length: hotspots ? 12 : 1 }, (_, i) => ({
        workspace_id: "w" + (i + 1), label: "demo" + i, cwd: "/demo" + i, branch: "main", active: true,
        sessions: hotspots ? Array.from({ length: 5 }, (_, j) => ({ ...sessions[0], workspace_id: "w" + (i + 1), pane_id: "p" + (5 * i + j + 1) })) : sessions,
      })) }],
      harnesses: [], blocked_count: 0, working_count: 0 } });
    if (path.endsWith("/chat")) return route.fulfill({ json: { items: Array.from({ length: hotspots ? 60 : 1 }, (_, i) => ({ kind: "user", id: "q" + i, text: "测试窗格正文" })),
      status: "idle", offset: 1, size: 1, approval: null } });
    return route.fulfill({ json: { commands: [], models: [], files: [], items: [] } });
  });
}

function installProbe() {
  window.samples = { events: [], frames: [] };
  for (const [type, key] of [["event", "events"], ["long-animation-frame", "frames"]]) {
    new PerformanceObserver(list => {
      for (const entry of list.getEntries()) {
        if (key === "frames" || entry.interactionId) window.samples[key].push(entry.toJSON());
      }
    }).observe({ type, durationThreshold: 16 });
  }
}

const round = x => Math.round(x * 100) / 100;
const sum = (list, get) => round(list.reduce((total, entry) => total + get(entry), 0));
// Same grouping and overlapping-frame attribution as client-diagnostics.ts. Event Timing rounds to 8ms.
function summarize({ events, frames }) {
  const first = events[0];
  if (!first) return { duration: null };
  const start = first.startTime;
  const duration = Math.max(...events.map(e => e.duration));
  const processingStart = Math.min(...events.map(e => e.processingStart));
  const processingEnd = Math.max(...events.map(e => e.processingEnd));
  const end = start + duration;
  const hit = frames.filter(f => f.startTime < end && f.startTime + f.duration > start);
  const scripts = hit.flatMap(f => f.scripts).sort((a, b) => b.duration - a.duration);
  return {
    duration, input_delay: round(processingStart - start), processing: round(Math.min(end, processingEnd) - processingStart),
    presentation: round(Math.max(0, end - processingEnd)), script: sum(scripts, s => s.duration),
    style_layout: sum(hit, f => f.styleAndLayoutStart ? f.startTime + f.duration - f.styleAndLayoutStart : 0),
    render: sum(hit, f => f.renderStart ? f.startTime + f.duration - f.renderStart : 0),
    forced: sum(scripts, s => s.forcedStyleAndLayoutDuration), invoker: scripts[0]?.invoker,
  };
}

// Trace includes sub-16ms events and unrounded timings. Only group events sharing a presentation;
// a drag can span many different paints. Also report whole-window work, including deferred updates.
function traceMetrics(trace, name, frames) {
  const start = trace.find(e => e.name === "start-" + name);
  const end = trace.find(e => e.name === "end-" + name);
  const window = trace.filter(e => e.tid === start.tid && e.ts >= start.ts && e.ts <= end.ts);
  const entries = window.filter(e => e.name === "EventTiming" && e.args.data?.interactionId)
    .map(e => e.args.data).filter(e => ["pointerdown", "pointerup", "click", "keydown", "keyup"].includes(e.type));
  assert(["focus", "scroll", "inert"].includes(name) || entries.length, "No traced input for " + name);
  const longest = entries.reduce((a, b) => a.duration >= b.duration ? a : b, { duration: 0 });
  const paint = (longest.timeStamp ?? 0) + longest.duration;
  const events = entries.filter(e => e.interactionId === longest.interactionId && Math.abs(e.timeStamp + e.duration - paint) < 0.1)
    .map(e => ({ ...e, startTime: e.timeStamp })).sort((a, b) => a.startTime - b.startTime);
  const styles = window.filter(e => e.name === "UpdateLayoutTree");
  const scrolls = window.filter(e => e.name === "EventDispatch" && e.args.data?.type === "scroll");
  const layout = window.filter(e => ["UpdateLayoutTree", "Layout"].includes(e.name));
  const total = type => sum(window.filter(e => e.name === type), e => e.dur / 1000);
  return {
    ...summarize({ events, frames }), duration: round(longest.duration),
    scrollForced: sum(layout.filter(e => scrolls.some(s => e.ts >= s.ts && e.ts < s.ts + s.dur)), e => e.dur / 1000),
    forcedMs: sum(layout.filter(e => e.args.beginData?.stackTrace), e => e.dur / 1000),
    loafForced: sum(frames.flatMap(f => f.scripts), s => s.forcedStyleAndLayoutDuration),
    scrolls: scrolls.length,
    recalc: total("UpdateLayoutTree"), layout: total("Layout"), paint: total("Paint"),
    maxRestyled: Math.max(0, ...styles.map(e => e.args.elementCount ?? 0)),
    restyled: sum(styles, e => e.args.elementCount ?? 0), maxRecalc: round(Math.max(0, ...styles.map(e => e.dur / 1000))),
    longestFrame: round(Math.max(0, ...frames.map(f => f.duration))), entries,
  };
}

async function checkMenu(page) {
  const trigger = page.locator(".conversation-heading__more:visible").first();
  const menu = page.locator(".conversation-heading__menu");
  await trigger.tap();
  await menu.waitFor();
  assert(await menu.evaluate(el => !el.hasAttribute("data-chat-modal") && !!el.closest(".akashic-chat")
    && !document.body.hasAttribute("data-scroll-locked") && document.body.style.pointerEvents !== "none"));
  const card = page.locator(".ak-attachment__surface:visible").first();
  const { x, y, width, height } = await card.boundingBox();
  await page.touchscreen.tap(x + width / 2, y + height / 2);
  await menu.waitFor({ state: "detached" });
  assert.equal(await page.locator("dialog.media-popup").count(), 0);
  await trigger.focus();
  await page.keyboard.press("ArrowDown");
  await menu.locator('[role="menuitem"]:focus').waitFor();
  await page.keyboard.press("ArrowDown");
  await menu.locator('[data-header-action="workbench"]:focus').waitFor();
  await page.keyboard.press("Escape");
  await page.locator(".conversation-heading__more:focus").waitFor();
  await page.keyboard.press("ArrowDown");
  await menu.locator('[data-header-action="find"]:focus').waitFor();
  await page.keyboard.press("Enter");
  await page.locator(".thread-find input:focus").waitFor();
  await page.keyboard.press("Escape");
  await trigger.tap();
  await menu.locator('[data-header-action="workbench"]').tap();
  // The host action toggles the panel. A second onCloseAutoFocus invocation would close it.
  await page.locator(".conversation-tools-close:visible").first().tap();
  await page.locator(".conversation-tools-close:visible").first().waitFor({ state: "hidden" });
  console.log("MoreMenu dismissal, keyboard, focus and host action passed");
}

async function checkSplitter(page) {
  await page.locator('[data-header-action="workbench"]:visible').first().click();
  const bar = page.locator(".conversation-tools-splitter:visible");
  const cover = page.locator(".conversation-tools-splitter.is-resizing");
  const start = async () => {
    const { x, y, height } = await bar.boundingBox();
    await page.mouse.move(x, y + height / 2);
    await page.mouse.down();
  };
  for (const reason of ["lost", "blur", "captureError", "resize"]) {
    await bar.evaluate((el, reason) => {
      el.addEventListener("pointerdown", e => { el.dataset.testPointer = String(e.pointerId); }, { once: true });
      if (reason === "captureError") el.setPointerCapture = () => { throw new DOMException("detached", "NotFoundError"); };
    }, reason);
    await start();
    if (reason !== "captureError") await cover.waitFor();
    if (reason === "lost") {
      await page.mouse.move(850, 400);
      await bar.evaluate(el => el.releasePointerCapture(Number(el.dataset.testPointer)));
      await page.mouse.move(840, 400);
    } else if (reason === "blur") await page.evaluate(() => window.dispatchEvent(new Event("blur")));
    else if (reason === "captureError") await bar.evaluate(el => { delete el.setPointerCapture; });
    else {
      await page.setViewportSize({ width: 1200, height: 960 });
      await page.mouse.move(100, 400);
      await page.mouse.up();
      const size = await bar.evaluate(el => [Number(el.getAttribute("aria-valuenow")), Number(el.getAttribute("aria-valuemax"))]);
      assert.deepEqual(size, [780, 780]);
      await page.setViewportSize({ width: 1592, height: 960 });
    }
    await cover.waitFor({ state: "detached" });
    await page.mouse.up();
    await bar.click({ trial: true });
  }
  await page.locator(".conversation-tools-close:visible").click();
  console.log("Splitter capture loss, blur, capture failure and resize passed");
}

async function checkHistory(page, mobile) {
  const row = seq => page.locator(`.web-message-anchor[data-message-seq="${seq}"]`);
  const frames = n => page.evaluate(async n => {
    for (let i = 0; i < n; i++) await new Promise(requestAnimationFrame);
  }, n);
  const reference = row(98).locator(".message-reply-reference");
  const reply = row(89);
  await reply.locator(".reading-code-scroll").first().waitFor({ state: "attached" });
  await frames(3);
  // Reproduce two late subtree replacements while isolated. No quiet-time assumption.
  await page.waitForFunction(() => document.querySelector('[data-message-seq="89"]').style.contentVisibility === "auto");
  const wide = await reply.evaluate(el => el.offsetHeight);
  await reply.evaluate(el => {
    const pre = document.createElement("pre");
    pre.dataset.testLate = "";
    pre.style.cssText = "height: 100px; margin: 0";
    el.append(pre);
    requestAnimationFrame(() => {
      const replacement = pre.cloneNode();
      replacement.style.height = "7254px";
      pre.replaceWith(replacement);
    });
  });
  const waitHeight = expected => page.waitForFunction(expected => {
    const el = document.querySelector('[data-message-seq="89"]');
    return el.style.contentVisibility === "auto" && Math.abs(el.offsetHeight - expected) <= 1;
  }, expected);
  await waitHeight(wide + 7254);
  await reply.locator("[data-test-late]").evaluate(el => el.remove());
  await waitHeight(wide);
  console.log("Late pre replacement and removal passed");
  await page.setViewportSize({ width: 400, height: 920 });
  await frames(6);
  const narrow = await reply.evaluate(el => el.offsetHeight);
  if (!mobile) assert(narrow > wide * 1.3, JSON.stringify({ wide, narrow }));
  await reference.click();
  await frames(24);
  const target = await row(90).evaluate(el => [el.getBoundingClientRect().top, document.activeElement === el]);
  assert(target[0] > 0 && target[0] < 800 && target[1], JSON.stringify(target));
  const real = await reply.evaluate(el => el.offsetHeight);
  assert(Math.abs(narrow - real) <= 1, JSON.stringify({ wide, narrow, real }));
  console.log("Reference at 400px", { wide, narrow, real, target });
  // History outside the eager tail. Tab scrolls the still-plain copy button into the buffer.
  const old = row(85);
  await old.evaluate(el => el.scrollIntoView({ block: "start", behavior: "instant" }));
  const link = old.locator("a").last();
  await link.waitFor({ state: "attached" });
  await old.locator("pre[data-markstream-pre]").waitFor({ state: "attached" });
  await link.evaluate(el => el.focus({ preventScroll: true }));
  await page.keyboard.press("Tab");
  await page.waitForFunction(() => document.querySelector('[data-message-seq="85"] diffs-container')?.shadowRoot?.querySelector("[data-line]"));
  await old.locator(".code-action-btn:focus").waitFor();
  console.log("History copy focus passed");
  await page.keyboard.press("Control+f");
  await page.locator(".thread-find input").fill("probeValue = 7");
  await page.waitForFunction(() => {
    const hit = [...(CSS.highlights.get("thread-find-active") ?? [])][0];
    return hit?.startContainer.getRootNode() instanceof ShadowRoot && hit.toString() === "probeValue = 7"
      && document.querySelector(".thread-find__count")?.textContent.includes("1/2");
  });
  // A late token replacement invalidates the previous Range without touching the light DOM.
  await old.locator("diffs-container").first().evaluate(el => {
    const token = [...CSS.highlights.get("thread-find-active")][0].startContainer;
    const replacement = token.cloneNode(true);
    token.replaceWith(replacement);
    window.newToken = replacement;
  });
  await page.waitForFunction(() => [...CSS.highlights.get("thread-find-active")][0]?.startContainer === window.newToken);
  await page.getByRole("button", { name: "下一个结果" }).click();
  await page.waitForFunction(() => document.querySelector(".thread-find__count")?.textContent.includes("2/2"));
  await page.locator(".thread-find input").focus();
  await page.keyboard.press("Escape");
  await page.locator(".thread-find").waitFor({ state: "detached" });
  console.log("Shadow DOM find and next hit passed");
}

async function run(page, mobile, file) {
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.setDefaultTimeout(15000);
  const cdp = await page.context().newCDPSession(page);
  if (hotspots && mobile) await cdp.send("Emulation.setCPUThrottlingRate", { rate: 4 });
  await fixtures(page);
  await page.addInitScript(installProbe);
  await page.goto(server.origin);
  const one = selector => page.locator(selector + ":visible").first();
  const tap = locator => mobile ? locator.tap() : locator.click();
  const nav = one(".compact-navigation-trigger");
  const session = name => page.locator(".conversation-session:visible").filter({ hasText: name }).first();
  if (mobile) await tap(nav);
  await tap(session("性能基线会话"));
  const card = one(".ak-attachment__surface");
  await card.waitFor();
  if (boundaries) {
    await checkHistory(page, mobile);
    await page.setViewportSize(mobile ? { width: 448, height: 920 } : { width: 1592, height: 960 });
    await card.scrollIntoViewIfNeeded();
    if (mobile) await checkMenu(page);
    else await checkSplitter(page);
    assert.deepEqual(errors, []);
    return;
  }
  if (process.argv.includes("--revisit")) {
    // Check the initial last-turn anchor before Playwright can scroll the attachment into view.
    // The Suspense fallback is also tall. Wait for the actual rich source
    // before comparing its geometry with the mounted highlighter on revisit.
    await page.waitForFunction(() => [89, 91, 93, 95, 97].every(seq => {
      const row = document.querySelector(`[data-message-seq="${seq}"]`);
      return row?.offsetHeight > 9000 && row.querySelector(".reading-code-scroll");
    }));
    await page.waitForFunction(() => {
      const turn = document.querySelector('[data-message-seq="98"]');
      const top = turn.getBoundingClientRect().top;
      return top >= 0 && top < 120 && !document.querySelector('.reading-return[data-state="open"]');
    });
  } else await page.waitForTimeout(2200);
  await card.scrollIntoViewIfNeeded();
  await page.waitForTimeout(500);
  if (markdown) {
    const check = async (selector, name) => {
      const row = one(selector);
      await row.locator("s,del").first().waitFor();
      await row.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
      await page.waitForTimeout(500);
      const text = await row.innerText();
      for (const literal of ["p50=465~522ms / p90=949~1171ms", "~118ms~", "10~20 和 30~40"]) {
        assert(text.includes(literal), text);
      }
      assert.deepEqual(await row.locator("s,del,sub").allTextContents(), ["正常删除线"]);
      await page.screenshot({ path: file + "-" + name + ".png" });
      console.log(name, text);
    };
    await page.mouse.move(mobile ? 210 : 850, 420);
    await page.mouse.wheel(0, -120);
    await check('[data-message-seq="97"] .message-response-markstream', "rich");
    await check('[data-message-seq="99"] .static-message-response', "static");
    const stream = new URL("/__fixture/stream", server.origin);
    stream.search = new URLSearchParams({ count: "1", terminal: "0", delta: richSample }).toString();
    assert((await fetch(stream, { method: "POST" })).ok);
    await check(".reply-activity .message-response-markstream.is-streaming", "streaming");
    assert.deepEqual(errors, []);
    return;
  }
  const trace = [];
  cdp.on("Tracing.dataCollected", ({ value }) => trace.push(...value));
  await cdp.send("Tracing.start", { categories: "devtools.timeline,blink.user_timing,loading,v8.execute,disabled-by-default-devtools.timeline.stack"
    + (process.argv.includes("--invalidations") ? ",disabled-by-default-devtools.timeline.invalidationTracking" : "") });
  const results = {};
  const measure = async (name, target, custom) => {
    await target.waitFor();
    await target.scrollIntoViewIfNeeded();
    await page.waitForTimeout(150);
    // Keep instrumentation outside the trace markers. Light DOM counts omit code tokens.
    const tree = await page.evaluate(() => {
      let shadowNodes = 0, highlightedBlocks = 0;
      function count(root) {
        const nodes = root.querySelectorAll("*");
        for (const el of nodes) {
          if (!el.shadowRoot) continue;
          if (el.localName === "diffs-container" && el.shadowRoot.querySelector("[data-line]")) highlightedBlocks++;
          shadowNodes += count(el.shadowRoot);
        }
        return nodes.length;
      }
      const dom = count(document);
      const frame = document.querySelector(".conversation-page-chat [data-chat-width]");
      return { dom, shadowNodes, highlightedBlocks, chatWidth: frame?.clientWidth, breakpoints: frame?.dataset.chatWidth };
    });
    await page.evaluate(name => {
      window.samples = { events: [], frames: [] };
      performance.mark("start-" + name);
    }, name);
    if (custom) await custom(target);
    else await tap(target);
    await page.waitForTimeout(hotspots && ["space", "return"].includes(name) ? 1150 : 450);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    await page.waitForTimeout(120);
    const sample = await page.evaluate(name => {
      performance.mark("end-" + name);
      return window.samples;
    }, name);
    const metrics = summarize(sample);
    results[name] = { ...tree, observer: metrics, ...sample };
    console.log(name, JSON.stringify(tree), JSON.stringify(metrics));
  };
  const picker = async measureKeys => {
    await measure("model", one(".model-picker__trigger"));
    await one(".model-picker__list").waitFor();
    for (const key of ["End", "Home"]) {
      const press = () => page.keyboard.press(key);
      if (measureKeys) await measure(key, one(".model-picker__list"), press);
      else await press();
      await page.waitForFunction(key => {
        const list = document.querySelector(".model-picker__list");
        const options = list.querySelectorAll('[role="option"]');
        const active = document.getElementById(list.getAttribute("aria-activedescendant"));
        if (active !== options[key === "End" ? options.length - 1 : 0]) return false;
        const rect = active.getBoundingClientRect();
        const box = list.getBoundingClientRect();
        return rect.top >= box.top - 1 && rect.bottom <= box.bottom + 1;
      }, key);
    }
    await page.keyboard.press("Escape");
    await page.waitForTimeout(350);
    assert(await one(".model-picker__trigger").evaluate(el => document.activeElement === el));
  };
  try {
    if (hotspots) {
      for (const seq of longTail ? [] : [97, 99]) {
        const row = one(`[data-message-seq="${seq}"]`);
        console.log("Markdown", seq, await row.evaluate(el => [el.innerText, ...Array.from(el.querySelectorAll("del,s,sub"), n => n.outerHTML)]));
        await row.screenshot({ path: file + "-md" + seq + ".png" });
      }
      const input = one(".composer__textarea");
      await input.focus();
      await measure("type", input, () => page.keyboard.type("abcdefgh", { delay: 65 }));
      // Playwright keeps background tabs focused by default. Exercise a trusted window focus event.
      await cdp.send("Emulation.setFocusEmulationEnabled", { enabled: false });
      const other = await page.context().newPage();
      await other.bringToFront();
      assert.equal(await page.evaluate(() => document.hasFocus()), false);
      await measure("focus", input, () => page.bringToFront());
      assert(await page.evaluate(() => document.hasFocus()));
      await other.close();
      if (longTail) {
        assert.deepEqual(errors, []);
        return;
      }
      const scroll = one(".conversation-scroll");
      await measure("scroll", scroll, async () => {
        if (mobile) {
          for (let i = 0; i < 10; i++) {
            const touch = (type, y) => cdp.send("Input.dispatchTouchEvent", { type, touchPoints: y ? [{ x: 210, y }] : [] });
            await touch("touchStart", 170);
            for (let y = 220; y <= 670; y += 50) await touch("touchMove", y);
            await touch("touchEnd");
            await page.waitForTimeout(150);
          }
        } else {
          await page.mouse.move(850, 420);
          for (let i = 0; i < 36; i++) {
            await page.mouse.wheel(0, -320);
            await page.waitForTimeout(35);
          }
        }
      });
      const census = () => page.evaluate(() => Array.from(document.querySelectorAll(".shell-view"), view => ({
        active: view.classList.contains("is-active"), total: view.querySelectorAll("*").length,
        messages: view.querySelectorAll(".web-message-anchor *").length, rows: view.querySelectorAll(".web-message-anchor:not(:empty)").length,
        panes: view.querySelectorAll(".herdr-session-open").length,
      })));
      await page.waitForTimeout(950);
      results.scroll.views = await census();
      results.scroll.position = await scroll.evaluate(el => [el.scrollTop, el.scrollHeight, el.clientHeight]);
      console.log("After scroll", results.scroll.views, results.scroll.position);
      if (mobile) await nav.click();
      await measure("space", one('.chat-space-dock__tile[data-space-id="herdr"]'));
      await page.waitForTimeout(650);
      if (mobile) await tap(nav);
      await tap(one(".herdr-session-open"));
      await page.getByText("测试窗格正文", { exact: true }).last().waitFor();
      await page.waitForTimeout(850);
      results.space.views = await census();
      console.log("Herdr", results.space.views);
      if (mobile) {
        if (process.argv.includes("--invalidations")) {
          await measure("inert", nav, async () => {
            const body = one(".herdr-root .chat-shell-body");
            await body.evaluate(el => { el.inert = true; });
            await page.waitForTimeout(300);
            await body.evaluate(el => { el.inert = false; });
          });
        }
        await measure("drawer", nav);
        results.drawer.views = await census();
        console.log("Open", results.drawer.views);
        assert(await page.evaluate(() => !!document.activeElement.closest(".compact-navigation-dialog")));
        await measure("dismiss", one(".compact-navigation-overlay"), el => el.tap({ position: { x: 440, y: 440 } }));
        await page.locator(".compact-navigation-dialog").waitFor({ state: "detached" });
        await tap(nav);
        await page.waitForTimeout(500);
      }
      await measure("return", one('.chat-space-dock__tile[data-space-id="conversation"]'));
      await page.waitForTimeout(650);
      await input.waitFor();
      assert.equal(await input.inputValue(), "abcdefgh");
      results.return.position = await scroll.evaluate(el => [el.scrollTop, el.scrollHeight, el.clientHeight]);
      console.log("Return", results.return.position);
      if (mobile) {
        // 在计时区间外启用无障碍树。带焦点退场的抽屉会被 Chromium 拒绝隐藏。
        await cdp.send("Accessibility.enable");
        page.on("console", msg => {
          if (msg.text().includes("Blocked aria-hidden")) errors.push(msg.text());
        });
        await tap(nav);
        await tap(one('.chat-space-dock__tile[data-space-id="herdr"]'));
        await page.waitForTimeout(1300);
        await tap(nav);
        const drawer = one(".herdr-root .compact-navigation-dialog");
        const list = drawer.locator(".chat-sidebar__navigation");
        await list.waitFor();
        await page.waitForTimeout(400);
        await nav.focus();
        assert(await drawer.evaluate(el => el.contains(document.activeElement)));
        for (const index of [39, 59]) {
          await list.evaluate(el => { el.scrollTop = el.scrollHeight; });
          await list.locator(".herdr-session-open").nth(index).waitFor({ state: "attached" });
        }
        await page.keyboard.press("Escape");
        await drawer.waitFor({ state: "detached" });
        await page.locator(".herdr-root .compact-navigation-trigger:focus").waitFor();
        console.log("Herdr lazy panes, background focus, Escape and focus return passed");
      }
      assert.deepEqual(errors, []);
      return;
    }
    if (process.argv.includes("--picker")) {
      await picker(true);
      assert.deepEqual(errors, []);
      return;
    }
    if (process.argv.includes("--revisit")) {
      // Revisit every code block, including ones initially outside the prefetch buffer.
      // Compare each placeholder with the real highlighted block, then test the hot path again.
      // Real scroll input must release session restoration before the first history jump.
      await page.mouse.move(mobile ? 200 : 800, 400);
      await page.mouse.wheel(0, -120);
      const heights = [];
      for (const seq of [89, 91, 93, 95, 97]) {
        const row = one(`.web-message-anchor[data-message-seq="${seq}"]`);
        const before = await row.evaluate(el => el.offsetHeight);
        await row.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
        await page.waitForFunction(seq => {
          const host = document.querySelector(`.web-message-anchor[data-message-seq="${seq}"] diffs-container`);
          return host?.shadowRoot?.querySelectorAll("[data-line]").length === 400;
        }, seq);
        await page.waitForTimeout(250);
        const after = await row.evaluate(el => el.offsetHeight);
        heights.push({ seq, before, after });
        console.log("Revisit height", { seq, before, after });
        assert(Math.abs(after - before) <= 1, JSON.stringify(heights));
      }
      await card.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
      await page.waitForTimeout(500);
      await measure("revisit", card);
      results.revisit.heights = heights;
      const corner = el => mobile ? el.tap({ position: { x: 4, y: 4 } }) : el.click({ position: { x: 4, y: 4 } });
      await measure("stage", one(".media-popup__stage"), corner);
      await page.locator("dialog.media-popup").waitFor({ state: "detached" });
      await tap(card);
      await measure("dialog", one("dialog.media-popup"), corner);
      await page.locator("dialog.media-popup").waitFor({ state: "detached" });
      await card.focus();
      await page.keyboard.press("Enter");
      await one("dialog.media-popup").waitFor();
      await page.keyboard.press("Escape");
      await page.locator("dialog.media-popup").waitFor({ state: "detached" });
      assert(await card.evaluate(el => document.activeElement === el));
      assert.deepEqual(errors, []);
      return;
    }
    await measure("attachment", card);
    assert(results.attachment.dom >= 8000 && results.attachment.dom <= 12000);
    const popup = one("dialog.media-popup[open]");
    await popup.waitFor();
    assert(await popup.evaluate(el => el.matches(":modal") && el.querySelector("button") === document.activeElement));
    await measure("image", one("img.media-popup__media"));
    await popup.waitFor({ state: "hidden" });
    await measure("reopen", card);
    await measure("close", one("button.media-popup__btn"));
    await popup.waitFor({ state: "hidden" });
    await measure("jobs", one(".header-meta button"));
    await one(".job-list__row").waitFor();
    await measure("meta", one(".header-meta-node__row"));
    await page.keyboard.press("Escape");
    await page.waitForTimeout(350);
    await picker(false);
    if (mobile) await measure("more", one(".conversation-heading__more"));
    await measure("workbench", one('[data-header-action="workbench"]'));
    if (!mobile) {
      await one(".composer__textarea").fill("保留草稿");
      const chat = page.locator(".conversation-page-chat").first();
      const initialWidth = await chat.evaluate(el => el.clientWidth);
      const scroll = chat.locator(".conversation-scroll").first();
      const top = await scroll.evaluate(el => el.scrollTop);
      await measure("maximize", one('[aria-label="铺满"]'));
      assert.equal(await chat.evaluate(el => el.clientWidth), initialWidth);
      assert(await page.evaluate(() => Boolean(document.elementFromPoint(100, 300)?.closest(".conversation-tools"))));
      const launch = one(".conversation-tools-new");
      await launch.click();
      const activeTab = one('.conversation-tools-tab[aria-selected="true"]');
      await activeTab.press("Home");
      assert(await one(".conversation-tools-tab").evaluate(el => el.getAttribute("aria-selected") === "true"));
      await activeTab.press("End");
      assert(await activeTab.evaluate(el => {
        const strip = el.closest(".conversation-tools-tabs").getBoundingClientRect();
        const box = el.getBoundingClientRect();
        return box.left >= strip.left && box.right <= strip.right;
      }));
      await one('[aria-label="上下分屏"]').click();
      await one('[aria-label="取消分屏"]').click();
      await measure("restore", one('[aria-label="还原"]'));
      assert.equal(await one(".composer__textarea").inputValue(), "保留草稿");
      assert(Math.abs(await scroll.evaluate(el => el.scrollTop) - top) <= 2);
      await measure("toolsCloseWide", one(".conversation-tools-close"));
      assert.equal(results.toolsCloseWide.chatWidth, 922);
      assert.equal(results.toolsCloseWide.breakpoints, "");
      await tap(one('[data-header-action="workbench"]'));
      const splitter = one(".conversation-tools-splitter");
      const width = () => splitter.evaluate(el => Number(el.getAttribute("aria-valuenow")));
      const initial = await width();
      await measure("drag", splitter, async target => {
        const { x, y, height } = await target.boundingBox();
        await page.mouse.move(x, y + height / 2);
        await page.mouse.down();
        await page.mouse.move(x - 120, y + height / 2, { steps: 6 });
        await page.mouse.up();
      });
      assert(Math.abs(await width() - initial - 120) <= 1);
    }
    await measure("toolsClose", one(".conversation-tools-close"));
    if (!mobile) {
      assert.equal(results.toolsClose.chatWidth, 802);
      assert.equal(results.toolsClose.breakpoints, "820");
      await page.waitForFunction(() => document.querySelector(".conversation-page-chat [data-chat-width]").dataset.chatWidth === "");
    }
    await one(".composer__textarea").fill("发送测试");
    await measure("send", one(".composer-action-button"));
    assert.equal(await one(".composer__textarea").inputValue(), "");
    if (mobile) await measure("navigation", nav);
    await measure("session", session("纯文本性能会话"));
    await one(".ak-attachment__surface").waitFor({ state: "hidden" });
    if (mobile) await tap(nav);
    await tap(session("性能基线会话"));
    await card.waitFor();
    await page.waitForTimeout(2000);
    if (mobile) await tap(nav);
    await measure("space", one('.chat-space-dock__tile[data-space-id="herdr"]'));
    await page.waitForTimeout(600);
    if (mobile) await tap(nav);
    await measure("herdr", one(".herdr-session-open"));
    await page.getByText("测试窗格正文", { exact: true }).first().waitFor();
    assert.deepEqual(errors, []);
  } finally {
    const complete = new Promise(resolve => cdp.once("Tracing.tracingComplete", resolve));
    await cdp.send("Tracing.end");
    await complete;
    writeFileSync(file + ".json.gz", gzipSync(JSON.stringify({ traceEvents: trace })));
    for (const [name, result] of Object.entries(results)) result.trace = traceMetrics(trace, name, result.frames);
    writeFileSync(file + ".json", JSON.stringify(results, null, 2));
    if (errors.length) console.error(errors);
  }
}

const prefix = process.argv.slice(2).find(arg => !arg.startsWith("--")) ?? (process.argv.includes("--revisit") ? "revisit" : process.argv.includes("--picker") ? "picker" : "interaction");
const chat = resolve("static/chat");
const server = await startDesktopFixtureServer(chat, { dashboardRoot: resolve("static/dashboard"), chatAppRoot: chat, webUi });
let browser;
try {
  browser = await chromium.launch({ executablePath: process.env.AKASHIC_PERF_CHROMIUM ?? process.env.CHROMIUM_PATH });
  console.log("Chromium", browser.version());
  for (const width of longTail ? [1440] : hotspots ? [448, 1440] : [1592, 448]) {
    const mobile = width === 448;
    console.log("Viewport width", width);
    const context = await browser.newContext({ viewport: { width, height: hotspots ? 900 : mobile ? 920 : 960 }, hasTouch: mobile, isMobile: mobile });
    const page = await context.newPage();
    await run(page, mobile, prefix + "-" + width);
    await context.close();
  }
} finally {
  await browser?.close();
  await server.close();
}
