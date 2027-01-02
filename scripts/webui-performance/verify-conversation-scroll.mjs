// Isolate follow mode from SessionReadingMemory, which intentionally anchors the last user turn.
import assert from "node:assert/strict";
import { resolve } from "node:path";
import { build } from "esbuild";
import { chromium } from "playwright-core";

const src = resolve("frontend/plugins/akashic_clients/chat/src");
const bundle = await build({
  stdin: { resolveDir: src, loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { Conversation, ConversationContent } from "./components/ai-elements/conversation";
    const root = createRoot(document.body);
    window.render = (sessionId, height) => root.render(
      <Conversation><ConversationContent sessionId={sessionId}><div style={{height}} /></ConversationContent></Conversation>
    );
    window.render("long", 5600);
  ` },
  alias: { "@": src }, jsx: "automatic", bundle: true, write: false,
});
const browser = await chromium.launch({ executablePath: process.env.AKASHIC_PERF_CHROMIUM ?? process.env.CHROMIUM_PATH });
try {
  const page = await browser.newPage({ viewport: { width: 448, height: 900 }, hasTouch: true });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.setContent("<style>.conversation-scroll { overflow:auto; height:600px }</style>");
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const scroll = page.locator(".conversation-scroll");
  const positions = await scroll.evaluate(async el => {
    const settle = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await settle();
    const initial = el.scrollTop;
    window.render("short", 800);
    await settle();
    window.render("short", 1000);
    await settle();
    const switched = el.scrollTop;
    el.style.height = "400px";
    await settle();
    const resized = el.scrollTop;
    return { initial, switched, resized };
  });
  await page.touchscreen.tap(200, 200);
  const gesture = await scroll.evaluate(async el => {
    const grow = async height => {
      window.render("short", height);
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      return el.scrollTop;
    };
    for (const type of ["touchstart", "touchmove"]) el.dispatchEvent(new TouchEvent(type));
    const tapped = await grow(1200);
    // Simulate the interval before the compositor delivers the first scroll sample.
    for (const [type, clientY] of [["touchstart", 100], ["touchmove", 180]]) {
      el.dispatchEvent(new TouchEvent(type, { touches: [new Touch({ identifier: 1, target: el, clientY })] }));
    }
    const interrupted = await grow(1400);
    el.style.height = "300px";
    const reading = await grow(1500);
    window.render("anchored", 1500);
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    el.dataset.turnAnchored = "true";
    el.style.height = "200px";
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    return { tapped, interrupted, reading, anchored: el.scrollTop };
  });
  console.log({ positions, gesture });
  assert.deepEqual(errors, []);
  assert.deepEqual(positions, { initial: 5000, switched: 400, resized: 600 });
  assert.deepEqual(gesture, { tapped: 800, interrupted: 800, reading: 800, anchored: 1200 });
} finally {
  await browser.close();
}
