// CHROMIUM_PATH=/path/to/chrome node scripts/webui-performance/verify-voice-playback.mjs /path/to/live2d-companion
// Exercise the independent stage offline. No model, microphone or synthesis service required.
import assert from "node:assert/strict";
import { resolve } from "node:path";
import { chromium } from "playwright-core";

assert(process.argv[2], "Pass the live2d-companion checkout directory");
const plugin = resolve(process.argv[2]);
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH,
  args: ["--autoplay-policy=no-user-gesture-required"],
});

async function replay(name, arrivals, interrupt = false) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/") return route.fulfill({ contentType: "text/html", body: `
      <meta name="viewport" content="width=device-width">
      <script>
        window.events = [];
        addEventListener("message", e => {
          if (e.data.source === "live2d_companion") events.push(e.data);
        });
      </script>
      <style>body { margin: 0 } iframe { width: 100%; height: 600px; border: 0 }</style>
      <iframe src="/live2d-companion/stage.html"></iframe>` });
    if (!/^\/live2d-companion\/(?:vendor\/)?[\w.-]+\.(?:html|js|json)$/.test(pathname)) return route.abort();
    return route.fulfill({ path: resolve(plugin, pathname.slice("/live2d-companion/".length)) });
  });
  // Measure the actual Web Audio schedule, independent of timer and onended delivery delays.
  await page.addInitScript(() => {
    window.spans = [];
    const start = AudioBufferSourceNode.prototype.start;
    AudioBufferSourceNode.prototype.start = function (when, ...rest) {
      start.call(this, when, ...rest);
      spans.push({ at: performance.now(), begin: when, end: when + this.buffer.duration });
    };
  });
  await page.goto("http://localhost/");
  await page.waitForFunction(() => events.some(e => e.type === "boot"));
  const first = await page.evaluate(async ({ arrivals, interrupt }) => {
    const frame = document.querySelector("iframe").contentWindow;
    if (frame.innerWidth !== 390 || !navigator.maxTouchPoints) throw Error("Expected 390px touch stage");
    const send = (type, buffer) => frame.postMessage({ type, speechId: 1, segmentIndex: 0, sampleRate: 24000, buffer },
      location.origin, buffer ? [buffer] : []);
    send("stream_begin");
    const origin = performance.now();
    for (const ms of arrivals) {
      await new Promise(resolve => setTimeout(resolve, Math.max(0, origin + ms - performance.now())));
      send("stream_chunk", new Int16Array(7680).fill(1000).buffer); // 320 ms of mono s16
    }
    if (!interrupt) send("stream_end");
    return origin + (performance.timeOrigin - frame.performance.timeOrigin);
  }, { arrivals, interrupt });
  if (interrupt) await page.touchscreen.tap(140, 200);
  await page.waitForFunction(() => events.some(e => ["ended", "interrupted", "play_error"].includes(e.type)));
  const { spans, terminal, refilling } = await page.evaluate(() => ({
    spans: document.querySelector("iframe").contentWindow.spans,
    terminal: events.find(e => ["ended", "interrupted", "play_error"].includes(e.type)),
    refilling: events.some(e => e.type === "level" && e.refilling),
  }));
  await page.close();
  assert.deepEqual(errors, []);
  assert.equal(terminal.type, interrupt ? "interrupted" : "ended");
  if (interrupt) {
    assert.equal(terminal.reason, "tap_character");
    assert.equal(terminal.playedSamples, 2 * 7680);
    return refilling;
  }
  assert.equal(terminal.playedSamples, arrivals.length * 7680);
  const gaps = spans.slice(1).map((s, i) => Math.round(1000 * (s.begin - spans[i].end))).filter(ms => ms > 20);
  const startMs = Math.round(spans[0].at - first);
  console.log(name, { startMs, gaps, playedSamples: terminal.playedSamples });
  assert(startMs >= 0 && startMs < 250, "Do not wait for the entire stream to start");
  return gaps;
}

try {
  console.log("Chromium", browser.version(), "390px touch");
  const fast = await replay("healthy", [0, 200, 400, 600, 800]);
  const jitter = await replay("recovery", [0, 670, 950, 1210, 1600, 1940, 2140, 2560, 2660, 2840]);
  const slow = await replay("0.48x", Array.from({ length: 10 }, (_, i) => i * 670));
  const refilling = await replay("tap during refill", [0, 670, 1340], true);
  assert.equal(fast.length, 0);
  assert(jitter.length <= 1 && jitter.every(ms => ms < 500), "Repeated underruns after a transient delay");
  assert(slow.length <= 4 && slow.every(ms => ms <= 2000), "Unbounded silence or block-by-block playback");
  // Even an ideal scheduler must wait 6030 - 9 * 320 = 3150 ms for the last block.
  assert(slow.reduce((sum, ms) => sum + ms, 0) <= 4000, "Excessive total refill delay");
  assert(refilling, "The host must be able to distinguish rebuffering from active speech");
} finally {
  await browser.close();
}
