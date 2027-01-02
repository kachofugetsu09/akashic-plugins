/** 用正式构建的外壳、聊天、Herdr 和模型模块验证跨插件组合。 */
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import postcss from "postcss";
import { chromium } from "playwright-core";
import { startDesktopFixtureServer } from "./desktop-fixture-server.mjs";
import { createWebUiBootstrap } from "./web-ui-fixtures.mjs";

const sha = (data) => createHash("sha256").update(data).digest("hex");
function descriptor(pluginId, module, requires = [], stylesheet = "", themeOnly = false) {
  const contract = { contractDigests: {}, provides: [], requires, ...(themeOnly ? {themeOnly: true} : {}) };
  return {
    pluginId, ...contract, contractSha256: sha(JSON.stringify(contract)), generationId: sha(module),
    module, moduleBytes: Buffer.byteLength(module), moduleSha256: sha(module),
    stylesheet, stylesheetBytes: Buffer.byteLength(stylesheet), stylesheetSha256: stylesheet ? sha(stylesheet) : null,
  };
}

/** 静态正文和富文本均从会话所属机器取图，切换机器时不把旧页路径交给新机器。 */
async function verifyHerdrImages(browser, origin) {
  const page = await browser.newPage({ reducedMotion: "reduce" });
  page.setDefaultTimeout(8000);
  const reads = [];
  const raw = [];
  const machines = ["remote", "local"].map((id) => ({
    id, label: id, transport: id === "local" ? "local" : "ssh", online: true, session: "demo",
    projects: [{ workspace_id: "w1", label: "images", cwd: "/home/dev", branch: "main", active: true,
      sessions: [{ pane_id: "p1", workspace_id: "w1", title: `图片会话 ${id}`, agent: "codex",
        agent_name: "codex-test", agent_status: "idle", exited: false }] }],
  }));
  const png = Buffer.from(await page.evaluate(() => document.createElement("canvas").toDataURL().split(",")[1]), "base64");
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/tmp/")) raw.push(path);
  });
  await page.routeWebSocket("**/api/dashboard/herdr/**", () => {});
  await page.route("**/api/dashboard/herdr/**", (route) => {
    const url = new URL(route.request().url());
    const id = url.searchParams.get("machine_id");
    if (url.pathname.endsWith("/fleet")) {
      return route.fulfill({ json: { machines, harnesses: [], blocked_count: 0, working_count: 0 } });
    }
    if (url.pathname.endsWith("/chat")) {
      const code = id === "local" ? "~~~js\n1\n~~~\n\n" : "";
      const text = code + `![预览](/tmp/${id}%20image.png)\n\n[查看原图](/tmp/all.png)\n\n\`/tmp/code.png\``;
      const items = [{ kind: "user", id: "q", text: "看图" }, { kind: "assistant", id: "a", text }];
      return route.fulfill({ json: { items, status: "idle", offset: 2, size: 2, approval: null } });
    }
    if (url.pathname.endsWith("/file")) {
      reads.push([route.request().headers()["x-akashic-web-module"], id, url.searchParams.get("path")]);
      return route.fulfill({ body: png, contentType: "image/png" });
    }
    return route.fulfill({ json: { commands: [], models: [], items: [], files: [] } });
  });
  await page.goto(origin + "/#herdr");
  const preview = page.getByRole("dialog", { name: "图片预览" }).locator("img");
  for (const { id } of machines) {
    await page.getByText(`图片会话 ${id}`, { exact: true }).first().click();
    const renderer = id === "local" ? ".message-response-markstream" : ".static-message-response";
    const image = page.locator(renderer).getByRole("img", { name: "预览" });
    await image.evaluate((node) => node.decode());
    const desktop = page.viewportSize();
    await page.setViewportSize({ width: 390, height: 844 });
    for (const target of [image, page.getByText("查看原图", { exact: true })]) {
      await target.click();
      await preview.evaluate((node) => node.decode());
      await preview.click();
    }
    await image.evaluate((node) => node.decode());
    await page.setViewportSize(desktop);
  }
  assert.deepEqual(raw, []);
  assert.deepEqual(reads, machines.flatMap(({ id }) => [
    ["herdr", id, `/tmp/${id} image.png`], ["herdr", id, "/tmp/all.png"],
  ]));
  await page.close();
}

/** 守卫保留草稿时，GET 能重绑，写操作和事件连接仍须等待新目录。 */
async function verifyComputerCatalog(browser, origin) {
  const computer = descriptor("computer@release", readFileSync("plugins/computer/web_module.js", "utf8"),
    ["conversation.tools.v2"], readFileSync("plugins/computer/web_module.css", "utf8"));
  const editor = descriptor("editor", `
    export function activate(ctx) {
      window.originalHttp ??= ctx.http;
      return ctx.navigation.guard(request => {
        if (request.reason === "catalog" && document.querySelector(".akashic-chat textarea")?.value) {
          request.hold({ resume: true });
          window.resumeSwap ??= request.go;
          window.held = true;
        }
      });
    }`);
  const modules = [...webUi.bootstrap.modules, editor];
  for (const scenario of ["rebound", "race", "withdrawn"]) {
    publish([...modules, computer]);
    const original = webUi.bootstrap.catalogId;
    const page = await browser.newPage({ reducedMotion: "reduce" });
    page.setDefaultTimeout(8000);
    const errors = [], reads = [], sockets = [];
    page.on("pageerror", error => errors.push(error.message));
    const first = Promise.withResolvers();
    await page.route("**/api/dashboard/computer/activity", async route => {
      const headers = route.request().headers();
      reads.push([headers["x-akashic-web-catalog"], headers["x-akashic-web-generation"]]);
      return route.fulfill(reads.length === 1 ? await first.promise : { json: {} });
    });
    await page.routeWebSocket("**/api/dashboard/computer/events?*", socket => {
      sockets.push(new URL(socket.url()).searchParams);
      socket.send(JSON.stringify({ type: "state", noticeId: 1, active: false, busy: false, turns: [],
        browser: { state: "starting", error: "" }, targets: [], control: false }));
    });
    await page.goto(origin);
    const draft = page.locator(".akashic-chat textarea").first();
    await draft.fill("未提交的编辑");
    await page.getByRole("button", { name: /工作台/ }).first().click();
    await page.locator(".conversation-tools-launch-tool").filter({ hasText: "浏览器" }).click();
    const panel = page.locator(".computer-view");
    await panel.waitFor();
    publish(scenario === "withdrawn" ? modules : [...modules, { ...computer, generationId: "next" }]);
    const current = webUi.bootstrap.catalogId;
    if (scenario === "race") {
      // 在途 GET 返回正常，但 focus 核对已经使同步 URL 失效。
      await page.evaluate(() => window.dispatchEvent(new Event("focus")));
      await page.waitForFunction(() => window.held);
      first.resolve({ json: {} });
    } else {
      first.resolve({ status: 409, headers: { "X-Akashic-Web-Stale": "1" } });
    }
    const reload = panel.getByRole("button", { name: "刷新页面" });
    await reload.waitFor();
    await page.waitForFunction(() => window.held);
    // 编辑器仍可读回执；重绑不能把成功的 GET 标成失败，也不能给原页面发放新代连接。
    const headers = await page.evaluate(async () => {
      const response = await window.originalHttp.request("/api/dashboard/plugins/install");
      return [response.status, response.headers.get("X-Akashic-Web-Rebound"), response.headers.get("X-Akashic-Web-Stale")];
    });
    assert.deepEqual(headers, [200, "1", null]);
    await assert.rejects(page.evaluate(() => window.originalHttp.request("/api/dashboard/editor", { method: "POST" })),
      /WebCatalogStaleError/);
    await assert.rejects(page.evaluate(() => window.originalHttp.webSocketUrl("/api/dashboard/editor/events")),
      /WebCatalogStaleError/);
    await page.evaluate(() => { window.held = false; });
    await reload.click();
    assert.equal(await page.evaluate(() => window.held), true);
    assert.equal(await draft.inputValue(), "未提交的编辑");
    assert.equal(await page.locator("#root").getAttribute("data-akashic-catalog"), original);
    const expected = [[original, computer.generationId]];
    if (scenario === "rebound") expected.push([current, "next"]);
    assert.deepEqual(reads, expected);
    assert.equal(sockets.length, 0);
    if (scenario === "rebound") {
      await draft.fill("");
      await page.evaluate(() => window.resumeSwap());
      await panel.getByText("正在启动浏览器…").waitFor({ state: "attached" });
      assert.equal(sockets.length, 1);
      assert.deepEqual(Object.fromEntries(sockets[0]), {
        __akashic_web_snapshot: webUi.bootstrap.snapshotId, __akashic_web_catalog: current,
        __akashic_web_module: computer.pluginId, __akashic_web_generation: "next",
      });
    }
    assert.deepEqual(errors, []);
    await page.close();
    console.log(`Computer 换代与导航守卫通过 (${scenario})`);
  }
}

/** 同一列跨断点时收放屏外正文，保留阅读锚点、选区和跳转目标。 */
async function verifyHistoryBuffer(browser, origin) {
  const page = await browser.newPage({ viewport: { width: 1365, height: 860 }, reducedMotion: "reduce" });
  page.setDefaultTimeout(8000);
  try {
    await page.goto(origin);
    await page.getByText("纯文本性能会话", { exact: true }).first().click();
    const row = (seq) => page.locator(`.web-message-anchor[data-message-seq="${seq}"]`);
    const first = row(0).locator(".user-bubble");
    await row(99).waitFor({ state: "attached" });
    await row(0).waitFor({ state: "attached" });
    await page.mouse.move(820, 400);
    await page.mouse.wheel(0, -120);
    await first.waitFor({ state: "detached" });
    await row(0).evaluate(node => node.scrollIntoView({ block: "center" }));
    await first.waitFor();
    await row(2).locator(".user-bubble").selectText();
    const selected = () => page.evaluate(() => getSelection()?.toString());
    const text = await selected();
    assert.match(text, /纯文本消息 2/);
    await page.setViewportSize({ width: 390, height: 844 });
    await row(99).evaluate(node => node.scrollIntoView({ block: "center" }));
    await first.waitFor({ state: "detached" });
    assert.equal(await selected(), text);
    assert(await row(0).evaluate(node => node.getBoundingClientRect().height > 0));
    await page.evaluate(() => getSelection()?.removeAllRanges());
    await row(0).evaluate(node => node.scrollIntoView({ block: "center" }));
    await first.waitFor();
    await row(99).evaluate(node => node.scrollIntoView({ block: "center" }));
    await first.waitFor({ state: "detached" });
    await page.setViewportSize({ width: 760, height: 844 });
    await first.waitFor({ state: "detached" });
    await row(0).evaluate(node => node.scrollIntoView({ block: "center" }));
    await first.waitFor();
  } finally {
    await page.close();
  }
}

const webUi = createWebUiBootstrap(process.cwd());
const probe = descriptor("probe", `
  export function activate(ctx) {
    window.write = () => ctx.http.request("/api/dashboard/probe/remove", {method:"POST"}).then(r => r.text());
    window.lateFactory = () => ctx.factories.provide("space.sidebar.v1", {}, 8);
    window.late = () => ctx.themes.override({themeId:"light", priority:8, material:{primary:"#aec320"}});
    return () => {};
  }`);
const base = [...webUi.bootstrap.modules, probe, descriptor("herdr", readFileSync("plugins/herdr/web_module.js", "utf8"),
  ["shell.pages.v1"], readFileSync("plugins/herdr/web_module.css", "utf8"))];
const palette = (id, source) => descriptor(id, source, [], "", true);
const themes = palette("themes", readFileSync("plugins/themes/web_module.js", "utf8"));
function publish(modules) {
  const catalogId = sha(JSON.stringify(modules));
  Object.assign(webUi.bootstrap, { hostProtocolVersion: 4, modules, catalogId });
  webUi.state.catalogId = catalogId;
}
const chat = resolve("static/chat");
// 共享组件样式跨多个挂载点使用。只允许组件命名空间、公共 token 与宿主投影。
postcss.parse(readFileSync(resolve(chat, "style.css"))).walkRules((rule) => {
  if (rule.parent.name === "keyframes") return;
  for (const selector of rule.selectors) {
    assert.match(selector, /:root|\.akashic-chat\b|\[data-chat|\[data-shell-tools/u);
  }
});
const server = await startDesktopFixtureServer(chat, { dashboardRoot: resolve("static/dashboard"), chatAppRoot: chat, webUi });
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
try {
  await verifyHistoryBuffer(browser, server.origin);
  await verifyComputerCatalog(browser, server.origin);
  publish([...base, themes]);
  await verifyHerdrImages(browser, server.origin);
  for (const width of [1440, 390]) {
    const page = await browser.newPage({ viewport: { width, height: 844 }, reducedMotion: "reduce" });
    const errors = [];
    await page.route("**/api/dashboard/probe/remove", (route) => {
      const request = route.request();
      assert.equal(request.method(), "POST");
      return route.fulfill({ body: request.headers()["x-akashic-web-catalog"] });
    });
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("console", (msg) => {
      if (msg.type() === "error") errors.push(msg.text() + " " + msg.location().url);
    });
    page.setDefaultTimeout(8000);
    await page.route("**/api/dashboard/herdr/**", (route) => route.fulfill({ json: {
      machines: [], harnesses: [], blocked_count: 0, working_count: 0,
    } }));
    await page.routeWebSocket("**/api/dashboard/herdr/**", () => {});
    await page.goto(server.origin);
    await page.locator(".akashic-chat textarea").first().waitFor();
    await page.locator(".model-picker__trigger").first().waitFor();
    if (width > 900) {
      await page.locator(".chat-sidebar__search-trigger").first().click();
      const search = page.locator(".chat-sidebar__search input").first();
      await search.fill("查找一个会话");
      await search.press("Escape");
      assert.equal(await search.inputValue(), "");
      await search.press("Escape");
      await page.locator(".chat-sidebar__search-trigger").first().waitFor();
      await page.locator(".model-picker__trigger").first().click();
      await page.locator(".model-picker__panel").first().waitFor();
      await page.keyboard.press("Escape");
    }
    const draft = page.locator(".akashic-chat textarea").first();
    await draft.fill("保留这份草稿");
    await draft.evaluate((node) => { window.originalDraft = node; });
    const override = palette("accent", `
      export function activate(ctx) {
        return ctx.themes.override({themeId:"light", priority:1, material:{primary:"#8b2842"}});
      }`);
    const update = async (modules) => {
      publish(modules);
      await page.evaluate(() => window.dispatchEvent(new Event("focus")));
      await page.waitForFunction((id) => document.querySelector("[data-akashic-catalog]")?.dataset.akashicCatalog === id,
        webUi.bootstrap.catalogId);
      assert.ok(await draft.evaluate((el) => el === window.originalDraft && el === document.activeElement));
      assert.equal(await draft.inputValue(), "保留这份草稿");
    };
    const color = () => page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--md-sys-color-primary").trim());
    const original = await color();
    await update([...base, themes, override]);
    assert.equal(await color(), "#8b2842");
    await assert.rejects(page.evaluate(() => window.late()), /激活期间/);
    await assert.rejects(page.evaluate(() => window.lateFactory()), /激活期间/);
    const conflict = palette("other", override.module.replace("#8b2842", "#372101"));
    for (const pair of [[override, conflict], [conflict, override]]) {
      await update([...base, themes, ...pair]);
      assert.equal(await color(), original);
      const warning = await page.locator(".web-host-partial-error").textContent();
      assert.match(warning, /accent、other/);
      assert.equal(await page.evaluate(() => window.write()), webUi.bootstrap.catalogId);
    }
    for (const broken of [palette("broken", "export {"), {...override, pluginId: "broken", contractSha256: "0".repeat(64)}]) {
      await update([...base, themes, broken]);
      assert.match(await page.locator(".web-host-partial-error").textContent(), /broken/);
      assert.equal(await page.evaluate(() => window.write()), webUi.bootstrap.catalogId);
      const i = errors.findIndex((message) => message.startsWith("[web-host] failed to activate broken"));
      assert.ok(i >= 0);
      errors.splice(i, 1);
    }
    await update([...base, themes]);
    assert.equal(await color(), original);
    // 第三方完整配色可与单角色覆盖同时存在。卸载时保留用户的配色选择。
    const template = await page.evaluate(async () => (await import("@akashic/web-ui-v1")).themeFamilies()[0]);
    const face = (mode, primary) => ({
      ...template[mode], id: "forest-" + mode, family: "forest", material: { ...template[mode].material, primary },
    });
    const forest = { id: "forest", label: "松林", light: face("light", "#265c44"), dark: face("dark", "#83d1a5") };
    const provider = palette("forest", `
      export function activate(ctx) { return ctx.themes.register(${JSON.stringify(forest)}); }`);
    await update([...base, themes, provider, override]);
    assert.equal(await color(), "#8b2842");
    await page.evaluate(async () => (await import("@akashic/web-ui-v1")).setThemePreference("forest", "dark"));
    assert.equal((await color()).toLowerCase(), "#83d1a5");
    await update([...base, themes]);
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), "dark");
    await update([...base, themes, provider]);
    assert.equal((await color()).toLowerCase(), "#83d1a5");
    await page.evaluate(async () => (await import("@akashic/web-ui-v1")).setThemePreference("parchment", "dark"));
    await update(base);
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), "dark");
    await update([...base, themes]);
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), "parchment-dark");
    await page.goto(server.origin + "/#herdr");
    await page.locator(".herdr-stage textarea").waitFor();
    await page.evaluate(async () => {
      const sdk = await import("@akashic/web-ui-v1");
      assertLayout();
      function assertLayout() {
        const input = document.querySelector(".herdr-stage textarea");
        const { left, right, width, height } = input.getBoundingClientRect();
        if (left < 0 || right > innerWidth || width < 40 || height <= 0) throw Error("输入卡超出视口");
      }
      if (sdk.themeFamilies().length !== 7) throw Error("配色目录不完整");
      for (const family of sdk.themeFamilies()) {
        for (const mode of ["light", "dark"]) {
          sdk.setThemePreference(family.id, mode);
          const ink = getComputedStyle(document.querySelector(".herdr-stage")).getPropertyValue("--md-sys-color-primary");
          if (ink.trim().toLowerCase() !== family[mode].material.primary.toLowerCase()) throw Error(family.id);
          assertLayout();
        }
      }
    });
    assert.equal(await page.locator("link[rel=stylesheet][href*='/static/web/style-']").count(), 1);
    assert.deepEqual(errors, []);
    await page.close();
    console.log(width, "Chat / Models / Herdr / 亮暗配色通过");
  }
  // 同一个组件覆盖应同时影响主界面和第三方空间，卸载后恢复默认。
  const extension = descriptor("custom-picker", `
    import { createElement } from "react";
    export function activate(ctx) {
      ctx.factories.provide("model.capsule.v1", () => createElement("button", {id:"custom-picker"}, "自定义模型"), 10);
      const Box = ({children}) => createElement("div", null, children);
      ctx.factories.provide("space.sidebar.v1", {
        SidebarToolbar: ({children}) => createElement("div", {"data-custom-toolbar":""}, "自定义侧栏", children),
        SidebarBrandCard: Box, SidebarSearchBar: Box, SidebarSpaceDock: Box,
        SidebarDisclosure: Box, SidebarScrollArea: Box, SidebarFooter: Box,
        NavigationRowMenu: Box, SessionStatusMark: Box,
      }, 10);
      return () => {};
    }`);
  publish([...base, extension]);
  const page = await browser.newPage();
  await page.route("**/api/dashboard/probe/remove", (route) =>
    route.fulfill({ body: route.request().headers()["x-akashic-web-catalog"] }));
  page.setDefaultTimeout(8000);
  await page.goto(server.origin);
  await page.locator("#custom-picker").waitFor();
  await page.locator(".akashic-chat [data-custom-toolbar]").first().waitFor();
  await page.goto(server.origin + "/#herdr");
  await page.locator(".herdr-root [data-custom-toolbar]").first().waitFor();
  await page.goto(server.origin + "/#chat");
  await page.locator("#custom-picker").first().waitFor();
  const duplicate = descriptor("second", `
    export function activate(ctx) {
      ctx.factories.provide("model.capsule.v1", () => null, 10);
      return () => {};
    }`);
  for (const pair of [[extension, duplicate], [duplicate, extension]]) {
    publish([...base, ...pair]);
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await page.waitForFunction((id) => document.querySelector("[data-akashic-catalog]")?.dataset.akashicCatalog === id,
      webUi.bootstrap.catalogId);
    await page.locator(".model-picker__trigger").first().waitFor();
    assert.match(await page.locator(".web-host-partial-error").textContent(), /custom-picker、second/);
    await page.locator(".akashic-chat [data-custom-toolbar]").first().waitFor();
    assert.equal(await page.evaluate(() => window.write()), webUi.bootstrap.catalogId);
  }
  publish(base);
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.waitForFunction((id) => document.querySelector("[data-akashic-catalog]")?.dataset.akashicCatalog === id,
    webUi.bootstrap.catalogId);
  await page.locator(".model-picker__trigger").first().waitFor();
  assert.equal(await page.locator("#custom-picker").count(), 0);
  assert.equal(await page.locator("link[rel=stylesheet][href*='/static/web/style-']").count(), 1);
  assert.equal(await page.locator("[data-custom-toolbar]").count(), 0);
  const incomplete = descriptor("incomplete", `
    export function activate(ctx) {
      ctx.factories.provide("space.sidebar.v1", { SidebarToolbar: () => null }, 2);
      ctx.factories.provide("model.capsule.v1", () => "模型仍可用", 2);
      return () => {};
    }`);
  publish([...base, incomplete]);
  await page.reload();
  await page.getByText("模型仍可用").first().waitFor();
  await page.locator(".chat-sidebar__search-trigger").first().waitFor();
  assert.match(await page.locator(".web-host-partial-error").textContent(), /space.sidebar.v1.*incomplete/);
  console.log("双空间替换与撤销侧栏、模型组件通过");
  // 旧目录的懒加载路径在新版本生效后失效，正文必须仍可读，刷新后恢复富文本。
  const guard = descriptor("editor", `
    export function activate(ctx) {
      return ctx.navigation.guard((request) => {
        if (request.reason === "catalog" && document.querySelector(".akashic-chat textarea")?.value) {
          request.hold();
          window.held = true;
        }
      });
    }`);
  publish([...base, guard]);
  const failures = [];
  page.on("pageerror", (error) => failures.push(error.message));
  await page.addInitScript(() => Object.defineProperty(navigator.connection, "saveData", {value:true}));
  await page.reload();
  const draft = page.locator(".akashic-chat textarea").first();
  await draft.fill("未提交的编辑");
  const previous = base.find((module) => module.bundleSha256);
  const { contractDigests, provides, requires } = previous;
  const contract = {bundleSha256:sha("changed"), contractDigests, provides, requires};
  const next = { ...previous, ...contract, generationId:"changed", contractSha256:sha(JSON.stringify(contract)) };
  publish([...base.map((module) => module === previous ? next : module), guard]);
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.waitForFunction(() => window.held);
  assert.equal(await draft.inputValue(), "未提交的编辑");
  const retired = page.waitForResponse((response) => response.url().includes(previous.bundleSha256)
    && response.url().includes("message-response-") && response.status() === 404);
  await page.getByText("性能基线会话", {exact:true}).first().click();
  await page.getByRole("button", {name:"刷新页面"}).first().waitFor();
  await retired;
  await page.locator(".static-message-response").getByText("性能节点 99").first().waitFor();

  await page.getByRole("button", {name:"刷新页面"}).first().click();
  await page.getByText("性能节点 99").first().waitFor();
  assert.equal(await page.locator(".update-line").count(), 0);
  assert.deepEqual(failures, []);
  console.log("已退役分块 404 时正文可读，刷新恢复");
} finally {
  await browser.close();
  await server.close();
}
