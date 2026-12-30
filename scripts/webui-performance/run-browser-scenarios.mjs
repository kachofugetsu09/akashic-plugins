import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, resolve } from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

import { chromium } from "playwright-core";
import { startDesktopFixtureServer } from "./desktop-fixture-server.mjs";
import { createWebUiBootstrap } from "./web-ui-fixtures.mjs";

import {
  aggregateBrowserRuns,
  compareBrowserMetrics,
  createBrowserBudgets,
} from "./browser-metrics.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(here, "..", "..");
const baselinePath = resolve(here, "baseline.json");
const updateBaseline = process.argv.includes("--update-baseline");
const runCount = integerArgument("--runs", 5);
const onlyScenario = process.argv.includes("--only") ? process.argv[process.argv.indexOf("--only") + 1] : "";
const desktopStreamIntervalMs = numberArgument("--desktop-stream-interval-ms", 2.5, 0);
// 流式场景按倍数降低 CPU，模拟普通笔记本；1 表示不降速。
const cpuThrottle = numberArgument("--cpu-throttle", 1, 1);
// 真实回答的一节：标题、加粗、行内代码、链接、列表和引用，多节累积成约 6–7k 字的长回答。
const longAnswerSection = "## 这一步做了什么\n\n先说结论：这一步主要影响**启动速度**和`缓存命中率`，细节见[说明](https://example.com/doc)。检查点\n\n"
  + "- 第一项：读取配置并校验字段\n- 第二项：按**优先级**排序任务\n- 第三项：写回 `state.json`\n\n> 注意：不要在生产环境直接执行。\n\n";

const buildRoot = mkdtempSync(resolve(tmpdir(), "akashic-webui-browser-"));
const results = [];
let browser;
let ownsBrowser = false;

try {
  const desktopOutput = buildTarget("frontend/plugins/akashic_clients/chat/vite.harness.config.ts", resolve(buildRoot, "desktop"));
  const { dashboardOutput, chatAppOutput } = buildProductionShell();
  const desktopServer = await startDesktopFixtureServer(desktopOutput, {
    dashboardRoot: dashboardOutput,
    chatAppRoot: chatAppOutput,
    webUi: createWebUiBootstrap(repoRoot),
  });
  try {
    const cdpEndpoint = process.env.AKASHIC_PLAYWRIGHT_CDP;
    browser = cdpEndpoint
      ? await chromium.connectOverCDP(cdpEndpoint)
      : await chromium.launch({ executablePath: chromiumExecutable(), headless: true });
    ownsBrowser = !cdpEndpoint;
    const measure = async (name, task) => {
      if (onlyScenario && name !== onlyScenario) return undefined;
      console.log(`[scenario] ${name} ...`);
      const reset = await fetch(`${desktopServer.origin}/__fixture/reset`, { method: "POST" });
      if (!reset.ok) throw new Error(`场景 ${name} 的 fixture 重置失败: ${reset.status}`);
      const result = await task();
      console.log(`[scenario] ${name} done`);
      return result;
    };
    for (let run = 1; run <= runCount; run += 1) {
      results.push({
        run,
        scenarios: {
          desktopStartup: await measure("desktopStartup", () => measureDesktopStartup(browser, desktopServer.origin)),
          desktopHistory: await measure("desktopHistory", () => measureDesktopHistory(browser, desktopServer.origin)),
          desktopLongHistory: await measure("desktopLongHistory", () => measureDesktopLongHistory(browser, desktopOutput)),
          desktopSessionSwitch: await measure("desktopSessionSwitch", () => measureDesktopSessionSwitch(browser, desktopServer.origin)),
          desktopModelPicker: await measure("desktopModelPicker", () => measureDesktopModelPicker(browser, desktopServer.origin)),
          desktopComposer: await measure("desktopComposer", () => measureDesktopComposer(browser, desktopServer.origin)),
          desktopPendingSendStop: await measure("desktopPendingSendStop", () => measureDesktopPendingSendStop(browser, desktopServer.origin)),
          desktopResponsive: await measure("desktopResponsive", () => measureDesktopResponsive(browser, desktopServer.origin)),
          desktopAccessibility: await measure("desktopAccessibility", () => measureDesktopAccessibility(browser, desktopServer.origin)),
          desktopStream600: await measure("desktopStream600", () => measureDesktopStream(browser, desktopServer.origin, desktopStreamIntervalMs)),
          desktopMarkdownStream: await measure("desktopMarkdownStream", () => measureDesktopStream(browser, desktopServer.origin, desktopStreamIntervalMs, "**片** ")),
          desktopCodeStream: await measure("desktopCodeStream", () => measureDesktopStream(browser, desktopServer.origin, 20, "```ts\nconst x = 1;\n```\n", 60)),
          desktopLongAnswerStream: await measure("desktopLongAnswerStream", () => measureDesktopStream(browser, desktopServer.origin, 120, longAnswerSection, 24, "检查点")),
          shellSettings: await measure("shellSettings", () => measureShellSettings(browser, desktopServer.origin)),
        },
      });
      console.log(`完成浏览器性能采样 ${run}/${runCount}`);
    }
    const measuredResults = results.map((run) => ({
      ...run,
      scenarios: Object.fromEntries(Object.entries(run.scenarios).filter(([, metric]) => metric !== undefined)),
    }));
    const aggregate = aggregateBrowserRuns(measuredResults);
    const report = {
      schemaVersion: 1,
      sourceCommit: gitCommit(),
      capturedAt: new Date().toISOString(),
      chromiumVersion: await browser.version(),
      runCount,
      fixture: { desktopStreamIntervalMs, cpuThrottle },
      aggregate,
      runs: measuredResults,
    };
    const reportPath = writeReport(report);
    console.log(`浏览器性能报告: ${reportPath}`);
    if (updateBaseline) updateBrowserBaseline(report);
    else if (onlyScenario) console.log(`单场景 ${onlyScenario} 不执行全套基线门禁`);
    else compareBrowserBaseline(report);
  } finally {
    await desktopServer.close();
  }
} finally {
  if (ownsBrowser) await browser?.close();
  rmSync(buildRoot, { recursive: true, force: true });
}
if (!ownsBrowser) process.exit(0);

async function measureDesktopStartup(browserInstance, origin) {
  const context = await browserInstance.newContext({ viewport: { width: 1440, height: 1000 } });
  const page = await context.newPage();
  await installPerformanceProbe(page);
  const ready = async () => {
    await page.locator(".composer__textarea").waitFor({ state: "visible" });
    await page.locator(".home-hero__title").waitFor({ state: "visible" });
  };
  await page.goto(`${origin}/chat?akashic_perf=1`, { waitUntil: "domcontentloaded" });
  await ready();
  const metric = await readPerformanceProbe(page, 0, ".conversation-session");
  await page.reload({ waitUntil: "domcontentloaded" });
  await ready();
  const warm = await readPerformanceProbe(page, 0, ".conversation-session");
  metric.warmDurationMs = warm.durationMs;
  metric.warmFirstContentfulPaintMs = warm.firstContentfulPaintMs;
  metric.warmLargestContentfulPaintMs = warm.largestContentfulPaintMs;
  metric.warmLongTaskTotalMs = warm.longTaskTotalMs;
  metric.warmResourceTransferBytes = warm.resourceTransferBytes;
  await context.close();
  return metric;
}

async function measureShellSettings(browserInstance, origin) {
  const context = await browserInstance.newContext({ viewport: { width: 1440, height: 1000 } });
  await context.addInitScript(() => localStorage.setItem("akashic.onboarding.seen", "1"));
  const page = await context.newPage();
  const browserErrors = [];
  const writeRequests = [];
  let modelCatalogRequests = 0;
  page.on("pageerror", (error) => browserErrors.push(error.message));
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/api/dashboard/models/catalog") modelCatalogRequests += 1;
    if (url.pathname.startsWith("/api/") && request.method() !== "GET" && !isReadOnlyPluginQuery(request)) {
      writeRequests.push(`${request.method()} ${url.pathname}`);
    }
  });
  await installPerformanceProbe(page);
  await page.goto(origin, { waitUntil: "domcontentloaded" });
  const chat = page;
  await chat.locator(".composer__textarea").waitFor({ state: "visible" })
    .catch(async (error) => {
      const body = await page.locator("body").textContent();
      throw new Error(`Shell 首屏未就绪: ${JSON.stringify({ browserErrors, body: body?.slice(0, 2000) })}\n${error.message}`);
    });
  await chat.locator(".home-hero__title").waitFor({ state: "visible" });
  const startup = await readPerformanceProbe(page, 0, ".conversation-session");
  await page.evaluate(() => window.__resetAkashicPerf());
  const startedAt = await page.evaluate(() => performance.now());
  await chat.getByRole("button", { name: "功能设置", exact: true }).click();
  await page.getByRole("dialog", { name: "功能设置" }).waitFor({ state: "visible" });
  await page.locator(".settings-provider-card").nth(47).waitFor({ state: "visible" });
  const metric = await readPerformanceProbe(page, startedAt, ".settings-provider-card");
  metric.shellReadyMs = startup.durationMs;
  metric.modelCatalogAfterOpen = modelCatalogRequests;
  const sectionStartedAt = await page.evaluate(() => performance.now());
  await page.getByRole("button", { name: "新手引导", exact: true }).click();
  await page.locator(".onboarding-overview").waitFor({ state: "visible" });
  metric.settingsSectionSwitchMs = await page.evaluate((start) => performance.now() - start, sectionStartedAt);
  metric.modelCatalogAfterSection = modelCatalogRequests;
  const modelsStartedAt = await page.evaluate(() => performance.now());
  await page.getByRole("button", { name: "模型", exact: true }).click();
  await page.locator(".settings-provider-card").nth(47).waitFor({ state: "visible" });
  metric.settingsModelsBackMs = await page.evaluate(start => performance.now() - start, modelsStartedAt);
  metric.modelCatalogAfterBack = modelCatalogRequests;
  const returnStartedAt = await page.evaluate(() => performance.now());
  await page.getByRole("button", { name: "关闭设置", exact: true }).click();
  await page.getByRole("dialog", { name: "功能设置" }).waitFor({ state: "hidden" });
  await chat.locator(".composer__textarea").waitFor({ state: "visible" });
  metric.settingsReturnMs = await page.evaluate((start) => performance.now() - start, returnStartedAt);
  metric.modelCatalogRequests = modelCatalogRequests;
  metric.hostErrors = await page.locator(".web-host-entry-error").count();
  if (browserErrors.length || metric.hostErrors || writeRequests.length) {
    throw new Error(`完整 Shell 设置场景失败: ${JSON.stringify({ browserErrors, writeRequests, modelCatalogRequests, hostErrors: metric.hostErrors })}`);
  }
  await context.close();
  return metric;
}

function isReadOnlyPluginQuery(request) {
  if (new URL(request.url()).pathname !== "/api/chat/plugin-ui/query") return false;
  try {
    const payload = JSON.parse(request.postData() ?? "{}");
    return payload.method === "chat.models" || payload.method === "call.latest";
  } catch {
    return false;
  }
}

async function measureDesktopHistory(browserInstance, origin) {
  const context = await browserInstance.newContext({ viewport: { width: 1440, height: 1000 } });
  const page = await context.newPage();
  await installPerformanceProbe(page);
  // The idle prefetch may win the race with Playwright's wheel event. Let the
  // request run, but deliver the older page only after recording the old edge.
  const edgeReady = Promise.withResolvers();
  await page.route(url => url.pathname.endsWith("/messages") && url.searchParams.has("before_seq"), async route => {
    const response = await route.fetch();
    await edgeReady.promise;
    await route.fulfill({ response });
  }, { times: 1 });
  await page.goto(`${origin}/chat?akashic_perf=1`, { waitUntil: "networkidle" });
  await page.evaluate(() => window.__resetAkashicPerf());
  const startedAt = await page.evaluate(() => performance.now());
  await page.getByText("性能基线会话", { exact: true }).click();
  await page.locator(".web-message-anchor").nth(49).waitFor();
  // 直接滚动到上沿，只有自动补页正常工作才能读到上一页。
  const scroller = page.locator(".conversation-scroll");
  await scroller.hover();
  // 滚轮可能停在距顶部几像素处，用实际到达的位置检查补页。
  const edge = await scroller.evaluateHandle((node) => {
    const position = {};
    const remember = () => {
      if (node.scrollTop >= node.clientHeight) return;
      node.removeEventListener("scroll", remember);
      position.row = node.querySelector(".web-message-anchor");
      position.top = position.row.getBoundingClientRect().top;
    };
    node.addEventListener("scroll", remember);
    return position;
  });
  await page.mouse.wheel(0, -await scroller.evaluate((node) => node.scrollHeight));
  await page.waitForFunction(position => position.row !== undefined, edge);
  edgeReady.resolve();
  await page.locator(".web-message-anchor").nth(99).waitFor();
  await page.locator(".web-message-anchor .message-row").nth(99).waitFor();
  const metric = await readPerformanceProbe(page, startedAt, ".web-message-anchor");
  await page.waitForTimeout(1_000);
  const settled = await readPerformanceProbe(page, startedAt, ".web-message-anchor");
  // 补页时位置正确还不够，上方占位换成不同高度的富文本后也要留在原处。
  if (!await edge.evaluate(({ row, top }) => row?.isConnected && Math.abs(row.getBoundingClientRect().top - top) <= 2)) {
    throw new Error("富文本排版后，原页第一条消息偏离了阅读位置");
  }
  metric.settledLongTaskMaxMs = settled.longTaskMaxMs;
  metric.settledFrameGapMaxMs = settled.frameGapMaxMs;
  metric.settledLayoutShift = settled.layoutShift;
  metric.settledDomElements = await page.locator("*").count();
  metric.enhancedRows = 100 - await page.locator(".desktop-message-placeholder").count();
  // 复制动作由两条渲染路径各自提供：静态 markdown 的 [data-static-code-copy]
  // 与 markstream 代码块头部的 .code-action-btn，任一存在即满足合同。
  metric.codeCopyButtons = await page.locator("[data-static-code-copy], .code-action-btn").count();
  if (metric.codeCopyButtons < 1) throw new Error("settled code copy action is unavailable");
  await page.locator('[data-message-id="desktop-rich-99"] .message-reply-reference').click();
  await page.waitForFunction(() => {
    const target = document.querySelector('[data-message-id="desktop-rich-10"]');
    return target !== null && !target.querySelector(".desktop-message-placeholder");
  });
  await context.close();
  return metric;
}

/** 长会话先读最新一轮。模拟慢速补页，确认等待期间的滚动和回到最新都不会丢失。 */
async function measureDesktopLongHistory(browserInstance, desktopOutput) {
  const server = await startDesktopFixtureServer(desktopOutput, { historyCount: 10_000 });
  const context = await browserInstance.newContext({ viewport: { width: 1440, height: 900 } });
  const resume = Promise.withResolvers();
  const refresh = Promise.withResolvers();
  try {
    const page = await context.newPage();
    await installPerformanceProbe(page);
    // 尾页含插件部件。刷新时快照仍需通过与网络响应相同的校验。
    const history = "**/api/chat/sessions/*/messages?**";
    await page.route(history, async (route) => {
      const response = await route.fetch();
      const json = await response.json();
      json.items.at(-1).body.parts.push({ kind: "fixture.note", value: "附注" });
      await route.fulfill({ response, json });
    }, { times: 1 });
    // 直达时逐帧检查，不能先闪回新会话首页或先显示回答末尾。
    const latestSelector = '[data-message-seq="9998"]';
    await page.addInitScript((selector) => {
      window.__firstQuestionTop = new Promise((resolve) => {
        const check = () => {
          const question = document.querySelector(selector);
          if (document.querySelector(".composer-wrap.home")) resolve(null);
          else if (question) resolve(question.getBoundingClientRect().top);
          else requestAnimationFrame(check);
        };
        requestAnimationFrame(check);
      });
    }, latestSelector);
    await page.goto(`${server.origin}/chat?akashic_perf=1&session=perf-session-plain`, { waitUntil: "domcontentloaded" });
    const latest = page.locator(latestSelector);
    await latest.locator(".user-bubble").waitFor();
    const firstTop = await page.evaluate(() => window.__firstQuestionTop);
    if (firstTop === null) throw new Error("直达已有会话时闪现了新会话首页");
    const metric = await readPerformanceProbe(page, 0, ".web-message-anchor");
    // 1. 不动滚轮，最近一百轮也应当可达。短回答仍从最新提问开始读。
    await page.locator(".web-message-anchor[data-user-input]").nth(99).waitFor({ state: "attached" });
    const top = (row) => row.evaluate((node) => node.getBoundingClientRect().top);
    const latestTop = await top(latest);
    if (latestTop <= 0 || latestTop >= 100) throw new Error("预读后最新提问偏离阅读区");
    if (Math.abs(firstTop - latestTop) > 2) throw new Error("最新提问从首帧到预读完成发生跳动");
    const first = Number(await page.locator("[data-message-seq]").first().getAttribute("data-message-seq"));
    if (first === 0) throw new Error("打开会话不应整段拉取一万条消息");
    // 2. 请求发出后继续向下读，直到上一轮真的排版完再比较当前消息的位置。
    await page.route(history, async (route) => {
      await resume.promise;
      await route.continue();
    });
    const scroll = page.locator(".conversation-scroll");
    await scroll.hover();
    const pending = page.waitForRequest((r) => new URL(r.url()).searchParams.get("before_seq") === String(first));
    await page.mouse.wheel(0, -await scroll.evaluate((node) => node.scrollHeight));
    await pending;
    const anchor = page.locator(`[data-message-seq="${first + 2}"]`);
    await anchor.locator(".user-bubble").waitFor();
    await page.mouse.wheel(0, 210);
    await page.waitForFunction(() => document.querySelector(".conversation-scroll").scrollTop >= 200);
    const before = await top(anchor);
    resume.resolve();
    await page.locator(`[data-message-seq="${first - 2}"] .user-bubble`).waitFor();
    if (Math.abs(await top(anchor) - before) > 2) throw new Error("补页覆盖了用户在等待期间的滚动");
    // 3. 经过远距离跳转，最新一轮的落点应和打开时一致。
    await page.getByRole("button", { name: "回到最新一轮开头" }).click();
    await page.waitForFunction(([selector, y]) => Math.abs(document.querySelector(selector).getBoundingClientRect().top - y) < 2, [latestSelector, latestTop]);
    // 4. 刷新时先用本机快照阅读。即使新尾页仍在路上，第一帧也不能停在回答底部。
    await page.route(history, async (route) => {
      await refresh.promise;
      await route.continue();
    });
    await page.reload({ waitUntil: "domcontentloaded" });
    await latest.locator(".user-bubble").waitFor({ timeout: 5_000 });
    const cachedTop = await page.evaluate(() => window.__firstQuestionTop);
    if (cachedTop === null || Math.abs(cachedTop - latestTop) > 2) throw new Error("刷新时本机快照没有从最新提问开始显示");
    refresh.resolve();
    await page.locator(".web-message-anchor[data-user-input]").nth(99).waitFor({ state: "attached" });
    if (Math.abs(await top(latest) - latestTop) > 2) throw new Error("刷新后收到历史页时最新提问发生跳动");
    return metric;
  } finally {
    resume.resolve();
    refresh.resolve();
    await context.close();
    await server.close();
  }
}

async function measureDesktopSessionSwitch(browserInstance, origin) {
  const context = await browserInstance.newContext({ viewport: { width: 1440, height: 1000 } });
  const page = await context.newPage();
  const requests = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (/^\/api\/chat\/sessions\/[^/]+\/messages$/u.test(url.pathname)) requests.push(url.pathname + url.search);
    // 模型目录由 models 插件经插件查询读取。
    if (url.pathname === "/api/chat/plugin-ui/query" && request.postData()?.includes('"chat.models"')) requests.push("chat.models");
  });
  await installPerformanceProbe(page);
  await page.goto(`${origin}/chat?akashic_perf=1`, { waitUntil: "networkidle" });
  await page.evaluate(() => window.__resetAkashicPerf());
  requests.length = 0;
  const startedAt = await page.evaluate(() => performance.now());
  await page.getByText("纯文本性能会话", { exact: true }).click();
  const clickedAt = await page.evaluate(() => performance.now());
  await page.locator('[data-message-id="desktop-plain-99"]').waitFor();
  const metric = await readPerformanceProbe(page, startedAt, ".web-message-anchor");
  metric.sessionClickMs = clickedAt - startedAt;
  metric.messageContentWaitMs = metric.durationMs - metric.sessionClickMs;
  metric.messageResourceMs = await page.evaluate(() => performance.getEntriesByType("resource")
    .filter((entry) => entry.name.includes("/messages?"))
    .reduce((latest, entry) => Math.max(latest, entry.responseEnd), 0));
  metric.resourceTimeline = await page.evaluate(() => performance.getEntriesByType("resource")
    .filter((entry) => entry.name.includes("/messages?") || entry.name.includes(".woff2"))
    .map((entry) => ({ name: entry.name.split("/").at(-1), startTime: entry.startTime, responseEnd: entry.responseEnd, duration: entry.duration })));
  // 100 条夹具首屏后自动预读一页。保留整个窗口的请求，按游标区分预读和重复取尾页。
  await page.locator('[data-message-id="desktop-plain-0"]').waitFor({ state: "attached" });
  const pages = requests.filter(request => request.includes("/messages")).map(request => new URL(request, origin));
  const older = pages.filter(url => url.searchParams.has("before_seq"));
  metric.messageRequests = pages.length;
  metric.preloadRequests = older.length;
  metric.modelRequests = requests.filter(request => request === "chat.models").length;
  if (pages.length - older.length !== 1 || older.length !== 1 || older[0].searchParams.get("before_seq") !== "50"
    || metric.modelRequests > 1) {
    throw new Error(`unexpected session switch requests: ${JSON.stringify(requests)}`);
  }
  const repeatStart = requests.length;
  const activeSession = page.getByRole("button", { name: "纯文本性能会话", exact: true });
  await activeSession.click();
  await page.waitForTimeout(100);
  const repeated = requests.slice(repeatStart);
  metric.repeatMessageRequests = repeated.filter((request) => request.includes("/messages")).length;
  metric.repeatModelRequests = repeated.filter((request) => request === "chat.models").length;
  metric.sessionRows = await page.locator(".conversation-session").count();
  if (metric.repeatMessageRequests !== 0 || metric.repeatModelRequests !== 0) {
    throw new Error(`active session repeated requests: messages=${metric.repeatMessageRequests}, models=${metric.repeatModelRequests}`);
  }
  if (await activeSession.getAttribute("aria-current") !== "true") {
    throw new Error("selected desktop session does not expose its current state");
  }
  await context.close();
  return metric;
}

async function measureDesktopModelPicker(browserInstance, origin) {
  const context = await browserInstance.newContext({ viewport: { width: 1440, height: 1000 } });
  const page = await context.newPage();
  const browserErrors = [];
  page.on("pageerror", (error) => browserErrors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") browserErrors.push(message.text());
  });
  await installPerformanceProbe(page);
  await page.goto(`${origin}/chat?akashic_perf=1`, { waitUntil: "networkidle" });
  const metric = {
    closedOptions: await page.locator(".model-picker__option").count(),
    closedDomElements: await page.locator("*").count(),
  };
  await page.evaluate(() => window.__resetAkashicPerf());
  const startedAt = await page.evaluate(() => performance.now());
  await page.locator(".model-picker__trigger").click().catch(async (error) => {
    const body = await page.locator("body").textContent();
    throw new Error(`模型胶囊未挂载: ${JSON.stringify({ browserErrors, body: body?.slice(-2000) })}\n${error.message}`);
  });
  await page.locator(".model-picker__panel").waitFor();
  Object.assign(metric, await readPerformanceProbe(page, startedAt, ".model-picker__option"));
  metric.openOptions = await page.locator(".model-picker__option").count();
  // 焦点留在搜索框，方向键与 Home/End 只移动 aria-activedescendant 指向的高亮行。
  const activeOption = () => page.evaluate(() =>
    document.getElementById(document.activeElement?.getAttribute("aria-activedescendant") ?? "")?.textContent ?? "");
  await page.keyboard.press("End");
  const last = await activeOption();
  metric.keyboardEnd = last && !last.includes("跟随默认模型") ? 1 : 0;
  await page.keyboard.press("Home");
  metric.keyboardHome = (await activeOption()).includes("跟随默认模型") ? 1 : 0;
  await page.keyboard.press("Escape");
  metric.focusRestored = await page.evaluate(() => document.activeElement?.classList.contains("model-picker__trigger") ? 1 : 0);
  if (metric.closedOptions !== 0 || metric.keyboardEnd !== 1 || metric.keyboardHome !== 1 || metric.focusRestored !== 1) {
    throw new Error(`model picker interaction contract failed: ${JSON.stringify(metric)}`);
  }
  await context.close();
  return metric;
}

async function measureDesktopComposer(browserInstance, origin) {
  const context = await browserInstance.newContext({ viewport: { width: 1440, height: 1000 } });
  await context.addInitScript(() => {
    Object.defineProperty(Crypto.prototype, "randomUUID", {
      configurable: true,
      value: undefined,
    });
  });
  const page = await context.newPage();
  let uploadRequests = 0;
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/chat/uploads") uploadRequests += 1;
  });
  await installPerformanceProbe(page);
  await page.goto(`${origin}/chat?akashic_perf=1`, { waitUntil: "networkidle" });
  await page.getByText("纯文本性能会话", { exact: true }).click();
  await page.locator('[data-message-id="desktop-plain-99"]').waitFor();
  await fetch(`${origin}/__fixture/reset`, { method: "POST" });
  await fetch(`${origin}/__fixture/history-delay?ms=500`, { method: "POST" });
  await fetch(`${origin}/__fixture/stream?count=1&interval_ms=0&terminal=0`, { method: "POST" });
  await page.waitForFunction(async (fixtureOrigin) => {
    const received = await fetch(`${fixtureOrigin}/__fixture/received`).then((response) => response.json());
    return received.requests.some((request) => request.includes("/messages"));
  }, origin);
  await page.evaluate(() => window.__resetAkashicPerf());
  const startedAt = await page.evaluate(() => performance.now());
  const text = "输入响应基线".repeat(40);
  await page.locator('textarea[name="message"]').pressSequentially(text);
  const metric = await readPerformanceProbe(page, startedAt, ".web-message-anchor");
  metric.typedCharacters = text.length;
  metric.randomUUIDUnavailable = await page.evaluate(() => typeof crypto.randomUUID === "undefined" ? 1 : 0);
  metric.messageRowsAfterTyping = await page.locator(".web-message-anchor").count();
  await page.locator('input[type="file"]').setInputFiles({ name: "composer.txt", mimeType: "text/plain", buffer: Buffer.from("附件内容") });
  await page.getByText("composer.txt", { exact: true }).waitFor();
  await page.getByRole("button", { name: "发送消息" }).click();
  await page.getByRole("button", { name: "中止回答" }).waitFor();
  await page.waitForTimeout(1200);
  metric.optimisticMessageVisible = await page.locator(".web-message-anchor.user", { hasText: text }).count();
  await page.locator('textarea[name="message"]').fill("");
  await page.getByRole("button", { name: "中止回答" }).waitFor();
  // Esc closes overlays. Exercise both clicks even when the first sets aria-disabled.
  await page.getByRole("button", { name: "中止回答" }).dblclick();
  let received;
  for (let attempt = 0; attempt < 20; attempt += 1) {
    received = await fetch(`${origin}/__fixture/received`).then((response) => response.json());
    if (received.items.some((frame) => frame.type === "message.send" && frame.text === "/stop")) break;
    await page.waitForTimeout(50);
  }
  received ??= { items: [], requests: [] };
  const sends = received.items.filter((frame) => frame.type === "message.send");
  // 当前停止合同是 message.send + text "/stop"；双击去重后应恰好一条用户消息和一条停止请求。
  metric.sendFrames = sends.filter((frame) => frame.text !== "/stop").length;
  metric.stopFrames = sends.filter((frame) => frame.text === "/stop").length;
  metric.uploadRequests = uploadRequests;
  metric.sentMedia = sends.find((frame) => frame.text !== "/stop")?.media?.length ?? 0;
  metric.receivedItems = received.items;
  if (metric.randomUUIDUnavailable !== 1 || metric.sendFrames !== 1 || metric.stopFrames !== 1 || metric.uploadRequests !== 1 || metric.sentMedia !== 1 || metric.optimisticMessageVisible !== 1) {
    throw new Error(`desktop composer transport contract failed: ${JSON.stringify(metric)}`);
  }
  await context.close();
  return metric;
}

async function measureDesktopPendingSendStop(browserInstance, origin) {
  const context = await browserInstance.newContext({ viewport: { width: 1440, height: 1000 } });
  await context.addInitScript(() => {
    class StalledWebSocket extends EventTarget {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSING = 2;
      static CLOSED = 3;
      readyState = StalledWebSocket.CONNECTING;
      close() { this.readyState = StalledWebSocket.CLOSED; }
      send() { throw new Error("stalled websocket cannot send"); }
    }
    window.WebSocket = StalledWebSocket;
  });
  const page = await context.newPage();
  await page.goto(`${origin}/chat?akashic_perf=1`, { waitUntil: "networkidle" });
  await page.getByText("纯文本性能会话", { exact: true }).click();
  const text = "连接未完成时可撤回";
  await page.locator('textarea[name="message"]').fill(text);
  await page.getByRole("button", { name: "发送消息" }).click();
  await page.getByRole("button", { name: "中止回答" }).click();
  await page.getByRole("button", { name: "发送消息" }).waitFor();
  // 中止竞态：sendMessage 可能在 ensureSession 的历史分页中收到 abort，输入恢复随后才落地。
  await page.waitForFunction(
    (expected) => document.querySelector('textarea[name="message"]')?.value === expected,
    text, { timeout: 15_000 },
  );
  const metric = {
    inputRestored: await page.locator('textarea[name="message"]').inputValue() === text ? 1 : 0,
    optimisticRows: await page.locator(".web-message-anchor.user", { hasText: text }).count(),
  };
  if (metric.inputRestored !== 1 || metric.optimisticRows !== 0) {
    throw new Error(`pending desktop send did not recover after stop: ${JSON.stringify(metric)}`);
  }
  await context.close();
  return metric;
}

// 模型设置已迁移为 models 插件 web_module（/settings 308 到 /#models），
// fixture 无法挂载插件 UI，desktopSettings 场景待按插件挂载路径重建。

async function measureDesktopResponsive(browserInstance, origin) {
  const context = await browserInstance.newContext({
    viewport: { width: 320, height: 800 },
    reducedMotion: "reduce",
  });
  const page = await context.newPage();
  const browserErrors = [];
  page.on("pageerror", (error) => browserErrors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") browserErrors.push(message.text());
  });

  await page.goto(`${origin}/chat?akashic_perf=1`, { waitUntil: "networkidle" });
  const navigationTrigger = page.getByRole("button", { name: "打开导航" });
  // CompactNavigation 低优先级挂载、下一帧移入焦点。等焦点进出抽屉，再验证恢复和第二次打开。
  const drawer = page.getByRole("dialog", { name: "Akashic 导航" });
  await navigationTrigger.click();
  await drawer.locator(":focus").waitFor();
  await page.keyboard.press("Escape");
  await drawer.waitFor({ state: "detached" });
  await page.locator(".compact-navigation-trigger:focus").waitFor();
  const metric = { navigationFocusRestored: await navigationTrigger.evaluate((element) => document.activeElement === element ? 1 : 0) };
  // 再打开后只等 aria-expanded 提交，不等下一帧焦点移入就立刻 Escape。
  await navigationTrigger.click();
  await page.locator('.compact-navigation-trigger[aria-expanded="true"]').waitFor({ state: "attached" });
  await page.keyboard.press("Escape");
  await page.locator('.compact-navigation-trigger[aria-expanded="false"]:focus').waitFor();
  await drawer.waitFor({ state: "detached" });
  metric.quickEscapeRestored = 1;
  await navigationTrigger.click();
  await drawer.getByRole("button", { name: "性能基线会话", exact: true }).click();
  await page.locator(".web-message-anchor").last().waitFor();
  metric.chatOverflowPx = await horizontalOverflow(page);
  metric.composerVisible = await page.locator(".composer__textarea").isVisible() ? 1 : 0;
  await page.locator('textarea[name="message"]').click();
  await page.locator(".model-picker__trigger").click().catch(async (error) => {
    const body = await page.locator("body").textContent();
    const composer = await page.locator(".composer-wrap").evaluateAll((elements) => elements.map((element) => ({ class: element.className, html: element.innerHTML.slice(0, 1000) })));
    throw new Error(`窄屏模型入口不可用: ${JSON.stringify({ browserErrors, composer, body: body?.slice(-1000) })}\n${error.message}`);
  });
  metric.modelPickerOverflowPx = await horizontalOverflow(page);
  await page.keyboard.press("Escape");

  // 窄屏覆盖会话与模型选择。
  const overflowMetrics = Object.entries(metric).filter(([name]) => name.endsWith("OverflowPx"));
  if (overflowMetrics.some(([, value]) => value !== 0) || metric.navigationFocusRestored !== 1
    || metric.composerVisible !== 1) {
    throw new Error(`narrow desktop interaction contract failed: ${JSON.stringify(metric)}`);
  }
  // 向上滚动触发自动补页。锚点补偿会增大 scrollTop，不能因此藏起导航。
  const scroller = page.locator(".conversation-scroll");
  await scroller.hover();
  await page.mouse.wheel(0, -await scroller.evaluate((node) => node.scrollHeight));
  await page.locator('[data-message-id="desktop-rich-0"]').waitFor({ state: "attached" });
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  if (!await navigationTrigger.evaluate((node) => node.getBoundingClientRect().top >= 0)) {
    throw new Error("上翻补页后导航入口移出了视口");
  }
  await page.locator('.reading-return[data-state="open"]').click();
  await page.waitForFunction(() => {
    const top = document.querySelector('[data-message-id="desktop-rich-98"]')?.getBoundingClientRect().top;
    return top >= 0 && top < window.innerHeight / 2;
  });
  await context.close();
  return metric;
}

async function measureDesktopAccessibility(browserInstance, origin) {
  const context = await browserInstance.newContext({ viewport: { width: 1440, height: 1000 } });
  const page = await context.newPage();
  const violations = [];

  async function scan(surface) {
    await page.addScriptTag({ path: resolve(repoRoot, "node_modules/axe-core/axe.min.js") });
    const results = await page.evaluate(async () => window.axe.run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"] },
    }));
    for (const violation of results.violations) {
      violations.push({
        surface, id: violation.id, impact: violation.impact,
        nodes: violation.nodes.map((node) => ({ target: node.target, html: node.html, summary: node.failureSummary })),
      });
    }
  }

  await page.goto(`${origin}/chat?akashic_perf=1`, { waitUntil: "networkidle" });
  await page.getByText("性能基线会话", { exact: true }).click();
  await page.locator(".web-message-anchor").last().waitFor();
  await scan("chat");
  await page.locator(".model-picker__trigger").click();
  await scan("model-picker");
  await page.keyboard.press("Escape");

  // settings/runtime surface 均已迁移为插件 web_module，axe 覆盖需改走插件挂载点，本轮先跳过。
  // 以下为套件恢复运行时确认的存量设计债，逐项签名登记：命中仍报告但不判失败，
  // 新增违规照常 fail。债务清理由独立的可访问性任务完成，不在性能分支内改主题 token。
  const hasTarget = (node, signature) => String(node.target).includes(signature);
  const isDebt = (violation) => violation.id === "color-contrast"
    ? violation.nodes.every((node) => ["markstream-react", "code-header-title", "stream-diffs"].some((signature) => hasTarget(node, signature)))
    : violation.id === "scrollable-region-focusable" && violation.nodes.every((node) => hasTarget(node, "code-editor-container"));
  const debt = violations.filter(isDebt);
  const fresh = violations.filter((violation) => !isDebt(violation));
  if (debt.length > 0) console.log(`已知可访问性债务 ${debt.length} 项（第三方渲染器，待专项清理）`);
  if (fresh.length > 0) throw new Error(`desktop accessibility violations: ${JSON.stringify(fresh)}`);
  await context.close();
  return { scannedSurfaces: 2, violations: fresh.length, knownDebt: debt.length };
}

async function horizontalOverflow(page) {
  return page.evaluate(() => Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth));
}

async function readStreamText(page, selector) {
  return page.evaluate((target) => {
    const root = document.querySelector(target);
    if (!root) return "";
    return (root.textContent ?? "") + [...root.querySelectorAll("diffs-container")]
      .map((element) => element.shadowRoot?.textContent ?? "").join("");
  }, selector);
}

async function measureDesktopStream(browserInstance, origin, intervalMs, delta = "片", count = 600, unit = "") {
  const textDelta = delta.replaceAll("**", "");
  const code = delta.startsWith("```");
  const contentUnit = unit || (code ? "const x = 1;" : textDelta.trim());
  const markdown = delta.includes("**") || code;
  const context = await browserInstance.newContext({ viewport: { width: 1440, height: 1000 } });
  const page = await context.newPage();
  const browserErrors = [];
  page.on("pageerror", (error) => browserErrors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") browserErrors.push(`${message.text()} ${message.location().url}`);
  });
  page.on("requestfailed", (request) => browserErrors.push(`${request.failure()?.errorText} ${request.url()}`));
  page.on("response", (response) => {
    if (response.status() >= 400) browserErrors.push(`${response.status()} ${response.url()}`);
  });
  await installPerformanceProbe(page);
  await page.goto(`${origin}/chat?akashic_perf=1`, { waitUntil: "networkidle" });
  await page.getByText("性能基线会话", { exact: true }).click();
  await page.locator(".web-message-anchor").last().waitFor();
  if (cpuThrottle > 1) await (await context.newCDPSession(page)).send("Emulation.setCPUThrottlingRate", { rate: cpuThrottle });
  const scrollStateBefore = await page.locator('.conversation-scroll').evaluate((element) => {
    element.dispatchEvent(new WheelEvent("wheel", { deltaY: -240, bubbles: true }));
    element.scrollTop = 0;
    element.dispatchEvent(new Event("scroll"));
    return { scrollTop: element.scrollTop, distanceFromBottom: element.scrollHeight - element.clientHeight - element.scrollTop };
  });
  if (scrollStateBefore.distanceFromBottom <= 100) throw new Error("desktop stream fixture is not scrollable");
  await page.waitForTimeout(100);
  await page.evaluate(() => window.__akashicWebTrace?.reset());
  await page.evaluate(() => window.__resetAkashicPerf());
  const startedAt = await page.evaluate(() => performance.now());
  // 夹具端点在广播完所有帧后才返回；草稿必须先并发等待，否则终态帧已把草稿清掉。
  const fixturePromise = fetch(`${origin}/__fixture/stream?count=${count}&interval_ms=${intervalMs}&terminal=1&delta=${encodeURIComponent(delta)}`, { method: "POST" })
    .then(async (response) => {
      if (!response.ok) throw new Error(`桌面 WebSocket 夹具失败: ${response.status}`);
      return { result: await response.json(), broadcastEnd: performance.now() };
    });
  // v2 协议下流式正文先出现在 reply.status 草稿行，messages.appended 提交后才进入历史锚点。
  let firstTextAt = null;
  let firstDraftAt = null;
  await page.waitForFunction(({ text, expected }) => {
    const root = document.querySelector(".reply-activity");
    const content = (root?.textContent ?? "") + [...(root?.querySelectorAll("diffs-container") ?? [])]
      .map((element) => element.shadowRoot?.textContent ?? "").join("");
    return content.split(text).length - 1 >= expected;
  }, { text: contentUnit, expected: code || unit ? 1 : 20 }, { timeout: 20_000 });
  firstTextAt = await page.evaluate(() => performance.now());
  if (markdown && !code) await page.locator(".reply-activity strong").first().waitFor();
  firstDraftAt = await page.evaluate(() => performance.now());
  const { result: fixtureResult, broadcastEnd } = await fixturePromise;
  if (!fixtureResult?.draftId) throw new Error("桌面流式夹具未返回草稿标识");
  await page.waitForFunction(({ text, expected }) => {
    const root = [...document.querySelectorAll(".web-message-anchor")].at(-1);
    const content = (root?.textContent ?? "") + [...(root?.querySelectorAll("diffs-container") ?? [])]
      .map((element) => element.shadowRoot?.textContent ?? "").join("");
    return content.split(text).length - 1 >= expected;
  }, { text: contentUnit, expected: count }, { timeout: 20_000 })
    .catch(async (error) => {
      const tail = await readStreamText(page, ".web-message-anchor:last-of-type");
      throw new Error(`流式终态文本不完整（期望 ${count}，实际 ${tail?.split(contentUnit).length - 1}）：${tail?.slice(-200)}\n${error.message}`);
    });
  if (markdown) await page.locator(".web-message-anchor").last().locator(code ? "diffs-container" : "strong").first().waitFor();
  const highlightedAt = code ? await page.evaluate(() => performance.now()) : null;
  const metric = await readPerformanceProbe(page, startedAt, ".web-message-anchor");
  if (highlightedAt !== null) metric.streamHighlightedMs = highlightedAt - startedAt;
  if (firstTextAt !== null && firstDraftAt !== null) {
    metric.streamFirstTextMs = firstTextAt - startedAt;
    metric.streamFirstDraftMs = firstDraftAt - startedAt;
    metric.streamAfterBroadcastMs = performance.now() - broadcastEnd;
    metric.streamCommitTailMs = metric.durationMs - metric.streamFirstDraftMs;
    metric.streamDraftVisible = 1;
  }
  if (code) {
    // A complete source preview may precede editor startup. Also verify every final block.
    await page.waitForFunction(({ count, text }) => {
      const row = [...document.querySelectorAll(".web-message-anchor")].at(-1);
      const blocks = [...row.querySelectorAll("diffs-container")];
      return blocks.length === count && blocks.every(host => host.shadowRoot?.textContent.includes(text));
    }, { count, text: contentUnit }, { timeout: 20_000 });
    const settled = await readPerformanceProbe(page, startedAt, ".web-message-anchor");
    metric.streamAllCodeMs = settled.durationMs;
    metric.settledLongTaskMaxMs = settled.longTaskMaxMs;
  }
  metric.streamResources = await page.evaluate(() => performance.getEntriesByType("resource")
    .filter((entry) => entry.name.endsWith(".js"))
    .map((entry) => ({ name: entry.name.split("/").at(-1), startTime: entry.startTime, responseEnd: entry.responseEnd })));
  const scrollStateAfter = await page.locator('.conversation-scroll').evaluate((element) => ({
    scrollTop: element.scrollTop,
    distanceFromBottom: element.scrollHeight - element.clientHeight - element.scrollTop,
  }));
  metric.streamPreservedScrollEscape = scrollStateAfter.distanceFromBottom > 100 ? 1 : 0;
  const scrollButton = page.locator(".reading-return");
  metric.scrollReturnAvailable = await scrollButton.isVisible() ? 1 : 0;
  await scrollButton.click();
  await page.waitForFunction((previous) => {
    const element = document.querySelector('.conversation-scroll');
    return element !== null && element.scrollTop > previous;
  }, scrollStateAfter.scrollTop);
  metric.scrollReturnAdvanced = 1;
  metric.trace = await page.evaluate(() => {
    const records = window.__akashicWebTrace?.snapshot() ?? [];
    const first = records.find((record) => record.event === "webui.frame_received" && record.kind === "answer");
    const committed = records.find((record) => record.event === "webui.react_committed" && record.kind === "answer");
    const nextFrame = records.find((record) => record.event === "webui.next_frame_ready" && record.kind === "answer");
    return {
      eventCount: records.length,
      frameToCommitMs: first && committed ? committed.performance_ms - first.performance_ms : null,
      frameToNextFrameMs: first && nextFrame ? nextFrame.performance_ms - first.performance_ms : null,
      events: records.map((record) => `${record.event}:${record.kind}`),
    };
  });
  if (metric.trace.frameToCommitMs === null || metric.trace.frameToNextFrameMs === null) {
    throw new Error(`缺少流式绘制里程碑: ${JSON.stringify(metric.trace)}`);
  }
  if (browserErrors.length > 0) throw new Error(`桌面流式场景出现浏览器异常:\n${browserErrors.join("\n")}`);
  if (metric.streamPreservedScrollEscape !== 1 || metric.scrollReturnAvailable !== 1 || metric.scrollReturnAdvanced !== 1) {
    throw new Error(`desktop stream scroll contract failed: ${JSON.stringify(metric)}`);
  }
  await context.close();
  return metric;
}

async function installPerformanceProbe(page) {
  await page.addInitScript(() => {
    const state = { longTasks: [], shifts: [], frameGaps: [], previousFrame: 0, largestContentfulPaint: 0 };
    new PerformanceObserver((list) => state.longTasks.push(...list.getEntries().map((entry) => entry.duration))).observe({ type: "longtask", buffered: true });
    new PerformanceObserver((list) => state.shifts.push(...list.getEntries().filter((entry) => !entry.hadRecentInput).map((entry) => entry.value))).observe({ type: "layout-shift", buffered: true });
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) state.largestContentfulPaint = Math.max(state.largestContentfulPaint, entry.startTime);
    }).observe({ type: "largest-contentful-paint", buffered: true });
    const frame = (timestamp) => {
      if (state.previousFrame > 0) state.frameGaps.push(timestamp - state.previousFrame);
      state.previousFrame = timestamp;
      requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
    window.__resetAkashicPerf = () => {
      state.longTasks.length = 0;
      state.shifts.length = 0;
      state.frameGaps.length = 0;
      state.previousFrame = 0;
      state.largestContentfulPaint = 0;
    };
    window.__readAkashicPerf = (startedAt, selector) => {
      const resources = performance.getEntriesByType("resource");
      return {
        durationMs: performance.now() - startedAt,
        firstContentfulPaintMs: performance.getEntriesByName("first-contentful-paint")[0]?.startTime ?? 0,
        largestContentfulPaintMs: state.largestContentfulPaint,
        resourceCount: resources.length,
        resourceTransferBytes: resources.reduce((sum, entry) => sum + entry.transferSize, 0),
        resourceDecodedBytes: resources.reduce((sum, entry) => sum + entry.decodedBodySize, 0),
        longTaskCount: state.longTasks.length,
        longTaskTotalMs: state.longTasks.reduce((sum, value) => sum + value, 0),
        longTaskMaxMs: Math.max(0, ...state.longTasks),
        frameGapP75Ms: percentile(state.frameGaps, 0.75),
        frameGapMaxMs: Math.max(0, ...state.frameGaps),
        layoutShift: state.shifts.reduce((sum, value) => sum + value, 0),
        domRows: document.querySelectorAll(selector).length,
        domElements: document.querySelectorAll("*").length,
        jsHeapBytes: performance.memory?.usedJSHeapSize ?? null,
      };
    };
    function percentile(values, ratio) {
      if (values.length === 0) return 0;
      const sorted = [...values].sort((left, right) => left - right);
      return sorted[Math.min(sorted.length - 1, Math.ceil(sorted.length * ratio) - 1)];
    }
  });
}

async function readPerformanceProbe(page, startedAt, selector) {
  return page.evaluate(({ start, rowSelector }) => window.__readAkashicPerf(start, rowSelector), { start: startedAt, rowSelector: selector });
}

function updateBrowserBaseline(report) {
  const baseline = JSON.parse(readFileSync(baselinePath, "utf8"));
  baseline.browser = {
    status: "measured",
    sourceCommit: report.sourceCommit,
    chromiumVersion: report.chromiumVersion,
    sampling: { runs: report.runCount, aggregate: "median", tail: "p75" },
    reference: report.aggregate,
    budgets: createBrowserBudgets(report.aggregate),
  };
  writeFileSync(baselinePath, `${JSON.stringify(baseline, null, 2)}\n`);
  console.log(`已更新浏览器性能基线: ${baselinePath}`);
}

function compareBrowserBaseline(report) {
  const baseline = JSON.parse(readFileSync(baselinePath, "utf8"));
  if (baseline.browser.status !== "measured") {
    console.log("浏览器基线尚未采样：本次只生成报告，不作为回归门禁。使用 baseline:webui-performance:browser 显式提升。 ");
    return;
  }
  const checks = compareBrowserMetrics(report.aggregate, baseline.browser.budgets);
  for (const check of checks) {
    console.log(`${check.passed ? "PASS" : "FAIL"} ${check.scenario}.${check.metric}.p75: ${check.actual} <= ${check.maximum}`);
  }
  if (checks.some((check) => !check.passed)) process.exitCode = 1;
}

function buildProductionShell() {
  for (const script of ["build:dashboard", "build:chat"]) {
    const result = spawnSync("npm", ["run", script], { cwd: repoRoot, encoding: "utf8" });
    if (result.status !== 0) throw new Error(`${script} 构建失败\n${result.stdout}\n${result.stderr}`);
  }
  return {
    dashboardOutput: resolve(repoRoot, "static", "dashboard"),
    chatAppOutput: resolve(repoRoot, "static", "chat"),
  };
}

function buildTarget(config, outputDirectory) {
  const vite = resolve(repoRoot, "node_modules/vite/bin/vite.js");
  const result = spawnSync(process.execPath, [vite, "build", "--config", config, "--outDir", outputDirectory, "--emptyOutDir"], {
    cwd: repoRoot,
    encoding: "utf8",
  });
  if (result.status !== 0) throw new Error(`${config} 构建失败\n${result.stdout}\n${result.stderr}`);
  return outputDirectory;
}

function chromiumExecutable() {
  if (process.env.AKASHIC_PERF_CHROMIUM) return process.env.AKASHIC_PERF_CHROMIUM;
  const candidate = ["/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"].find(existsSync);
  if (!candidate) throw new Error("未找到 Chromium；请设置 AKASHIC_PERF_CHROMIUM 指向受控浏览器可执行文件");
  return candidate;
}

function integerArgument(name, fallback) {
  const index = process.argv.indexOf(name);
  if (index === -1) return fallback;
  const value = Number(process.argv[index + 1]);
  if (!Number.isSafeInteger(value) || value < 1) throw new Error(`${name} 必须是正整数`);
  return value;
}

function numberArgument(name, fallback, minimum) {
  const index = process.argv.indexOf(name);
  if (index === -1) return fallback;
  const value = Number(process.argv[index + 1]);
  if (!Number.isFinite(value) || value < minimum) throw new Error(`${name} 必须是不小于 ${minimum} 的数值`);
  return value;
}

function writeReport(report) {
  const outputDirectory = resolve(repoRoot, "artifacts", "webui-performance");
  mkdirSync(outputDirectory, { recursive: true });
  const stamp = report.capturedAt.replaceAll(":", "-");
  const outputPath = resolve(outputDirectory, `browser-${stamp}.json`);
  writeFileSync(outputPath, `${JSON.stringify(report, null, 2)}\n`);
  return outputPath;
}

function gitCommit() {
  const result = spawnSync("git", ["rev-parse", "HEAD"], { cwd: repoRoot, encoding: "utf8" });
  if (result.status !== 0) throw new Error("无法读取 Git commit");
  return result.stdout.trim();
}
