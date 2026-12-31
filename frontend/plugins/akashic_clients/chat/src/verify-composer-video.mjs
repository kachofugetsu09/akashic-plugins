/** npm run build:web-plugins 后用 CHROMIUM_PATH 指定本机 Chromium，需要 ffmpeg。仅在本机夹具运行。 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { appendFileSync, mkdtempSync, statSync, truncateSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { resolve } from "node:path";
import { chromium } from "playwright-core";
import { build } from "vite";
import { startDesktopFixtureServer } from "../../../../../scripts/webui-performance/desktop-fixture-server.mjs";

const dir = mkdtempSync(resolve(tmpdir(), "composer-video-"));
const dist = resolve(dir, "dist");
await build({ configFile: resolve(import.meta.dirname, "../vite.harness.config.ts"), logLevel: "error",
  build: { outDir: dist, emptyOutDir: true } });
const fixture = await startDesktopFixtureServer(dist);
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
try {
  const name = "screen-20261231-095220-1798681899052";
  const portrait = resolve(dir, name + ".mp4");
  const landscape = resolve(dir, "landscape.mp4");
  const file = resolve(dir, name + "-attachment.pdf");
  const image = resolve(dir, "image.png");
  const broken = resolve(dir, "broken.mp4");
  const oversized = resolve(dir, "over-limit.mp4");
  for (const [path, size] of [[portrait, "1080x1920"], [landscape, "3840x2160"], [image, "128x128"]]) {
    execFileSync("ffmpeg", ["-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=" + size,
      "-frames:v", "1", "-threads", "2", path]);
  }
  // 用合法的 MP4 free box 补到录屏的字节数，稀疏文件不占等量内存。
  const bytes = 162 * 1024 ** 2;
  const box = Buffer.from("0000free");
  box.writeUInt32BE(bytes - statSync(portrait).size);
  appendFileSync(portrait, box);
  truncateSync(portrait, bytes);
  writeFileSync(file, "%PDF");
  writeFileSync(broken, "invalid");
  writeFileSync(oversized, "");
  truncateSync(oversized, 256 * 1024 ** 2 + 1);

  for (const width of [390, 1366]) {
    const page = await browser.newPage({ viewport: { width, height: 844 }, isMobile: width === 390, hasTouch: width === 390 });
    await page.goto(fixture.origin + "/chat", { waitUntil: "networkidle" });
    if (width === 390) await page.getByRole("button", { name: "打开导航" }).click();
    await page.getByText("纯文本性能会话", { exact: true }).click();
    await page.locator(".composer.is-compact").waitFor();
    const input = page.locator('input[aria-label="选择要上传的文件"]');
    const textarea = page.locator("textarea[name=message]");
    await page.evaluate(() => {
      window.framesChecked = 0;
      window.violations = [];
      function check() {
        const form = document.querySelector("form.composer");
        const row = form.querySelector(".composer-tray, .composer-queue-refused");
        if (row) {
          window.framesChecked++;
          const group = form.querySelector('[data-slot="input-group"]');
          if (row.getBoundingClientRect().bottom > group.getBoundingClientRect().top + 1
            || form.scrollHeight > form.clientHeight + 1 || document.body.scrollWidth > innerWidth
            || form.querySelector("textarea").clientWidth < group.clientWidth - 1) {
            window.violations.push(form.className);
          }
        }
        requestAnimationFrame(check);
      }
      check();
    });
    const capture = async (tag) => {
      await page.screenshot({ path: resolve(dir, width + "-" + tag + ".png"), animations: "disabled" });
      const cards = await page.locator(".composer-tray .is-media").evaluateAll((nodes) => nodes.map((n) => [n.offsetWidth, n.offsetHeight]));
      for (const card of cards) assert.deepEqual(card, [64, 64]);
    };
    await input.setInputFiles(oversized);
    await page.getByText(/超过 256 MiB/).waitFor();
    await capture("limit");
    await page.locator(".composer.is-compact").waitFor();
    await input.setInputFiles(file);
    const head = page.locator(".composer-tray .ak-attachment__head");
    await head.waitFor();
    assert.ok(await head.evaluate((n) => n.scrollWidth > n.clientWidth && getComputedStyle(n).textOverflow === "ellipsis"
      && n.offsetHeight <= Math.ceil(parseFloat(getComputedStyle(n).lineHeight))));
    await capture("file");
    await page.getByRole("button", { name: /移除 screen/ }).click();
    await page.locator(".composer.is-compact").waitFor();
    await input.setInputFiles(portrait);
    await page.waitForFunction(() => document.querySelector(".composer-tray video")?.videoHeight === 1920);
    await capture("portrait");
    await input.setInputFiles(file);
    await head.waitFor();
    await capture("video-and-file");
    await textarea.fill("第一行\n第二行");
    await input.setInputFiles([landscape, image, broken]);
    await page.waitForFunction(() => document.querySelectorAll(".composer-tray video")[1]?.videoWidth === 3840);
    await page.locator('.composer-tray [title*="无法预览"]').waitFor();
    await capture("mixed");
    assert.equal(await page.locator(".composer-tray .is-media").count(), 4);
    if (width === 390) assert.ok(await page.locator(".composer-tray").evaluate((t) => t.scrollWidth > t.clientWidth));
    const checks = await page.evaluate(() => ({ frames: window.framesChecked, violations: window.violations }));
    assert.ok(checks.frames > 0);
    assert.deepEqual(checks.violations, []);
    console.log(width, checks);
    await page.close();
  }
} finally {
  await browser.close();
  await fixture.close();
  console.log(dir);
}
