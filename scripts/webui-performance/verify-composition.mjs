/** 用正式构建的外壳、聊天、Herdr 和模型模块验证跨插件组合。 */
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { chromium } from "playwright-core";
import { startDesktopFixtureServer } from "./desktop-fixture-server.mjs";
import { createWebUiBootstrap } from "./web-ui-fixtures.mjs";

const sha = (data) => createHash("sha256").update(data).digest("hex");
function descriptor(pluginId, module, requires = [], stylesheet = "") {
  const contract = { contractDigests: {}, provides: [], requires };
  return {
    pluginId, ...contract, contractSha256: sha(JSON.stringify(contract)), generationId: sha(module),
    module, moduleBytes: Buffer.byteLength(module), moduleSha256: sha(module),
    stylesheet, stylesheetBytes: Buffer.byteLength(stylesheet), stylesheetSha256: stylesheet ? sha(stylesheet) : null,
  };
}

const webUi = createWebUiBootstrap(process.cwd());
const base = [...webUi.bootstrap.modules, descriptor("herdr", readFileSync("plugins/herdr/web_module.js", "utf8"),
  ["shell.pages.v1"], readFileSync("plugins/herdr/web_module.css", "utf8"))];
const themes = descriptor("themes", readFileSync("plugins/themes/web_module.js", "utf8"));
function publish(modules) {
  const catalogId = sha(JSON.stringify(modules));
  Object.assign(webUi.bootstrap, { hostProtocolVersion: 4, modules, catalogId });
  webUi.state.catalogId = catalogId;
}
publish([...base, themes]);
const chat = resolve("static/chat");
const server = await startDesktopFixtureServer(chat, { dashboardRoot: resolve("static/dashboard"), chatAppRoot: chat, webUi });
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
try {
  for (const width of [1440, 390]) {
    const page = await browser.newPage({ viewport: { width, height: 844 }, reducedMotion: "reduce" });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("console", (msg) => {
      if (msg.type() === "error" && !msg.text().startsWith("Failed to load resource:")) errors.push(msg.text());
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
    const override = descriptor("accent", `
      export const themeOnly = true;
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
    await update([...base, themes]);
    assert.equal(await color(), original);
    // 第三方完整配色可与单角色覆盖同时存在。卸载时保留用户的配色选择。
    const template = await page.evaluate(async () => (await import("@akashic/web-ui-v1")).themeFamilies()[0]);
    const face = (mode, primary) => ({
      ...template[mode], id: "forest-" + mode, family: "forest", material: { ...template[mode].material, primary },
    });
    const forest = { id: "forest", label: "松林", light: face("light", "#265c44"), dark: face("dark", "#83d1a5") };
    const provider = descriptor("forest", `
      export const themeOnly = true;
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
    assert.equal(await page.locator("link[rel=stylesheet][href*='chat-app.css']").count(), 1);
    assert.deepEqual(errors, []);
    await page.close();
    console.log(width, "Chat / Models / Herdr / 亮暗配色通过");
  }
  // 同一个组件覆盖应同时影响主界面和第三方空间，卸载后恢复默认。
  const extension = descriptor("custom-picker", `
    import { createElement } from "react";
    export function activate(ctx) {
      ctx.factories.provide("model.capsule.v1", () => createElement("button", {id:"custom-picker"}, "自定义模型"), 10);
      ctx.factories.provide("sidebar.toolbar.v1", ({children}) =>
        createElement("div", {className:"chat-sidebar__toolbar", "data-custom-toolbar":""}, children), 10);
      return () => {};
    }`);
  publish([...base, extension]);
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  await page.goto(server.origin);
  await page.locator("#custom-picker").waitFor();
  await page.locator(".akashic-chat [data-custom-toolbar]").first().waitFor();
  await page.goto(server.origin + "/#herdr");
  await page.locator(".herdr-root [data-custom-toolbar]").first().waitFor();
  await page.goto(server.origin + "/#chat");
  await page.locator("#custom-picker").first().waitFor();
  publish(base);
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.locator(".model-picker__trigger").first().waitFor();
  assert.equal(await page.locator("#custom-picker").count(), 0);
  assert.equal(await page.locator("link[rel=stylesheet][href*='chat-app.css']").count(), 1);
  assert.equal(await page.locator("[data-custom-toolbar]").count(), 0);
  console.log("双空间替换与撤销侧栏、模型组件通过");
} finally {
  await browser.close();
  await server.close();
}
