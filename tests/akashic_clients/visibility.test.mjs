import assert from "node:assert/strict";
import test from "node:test";
import { JSDOM } from "jsdom";

test("获焦和显示合并到绘制后，卸载的插件不再刷新", async t => {
  const { window } = new JSDOM("", { pretendToBeVisual: true });
  Object.assign(globalThis, { window, document: window.document });
  t.after(() => { window.close(); delete globalThis.window; delete globalThis.document; });
  const frames = [], tasks = [];
  window.requestAnimationFrame = fn => frames.push(fn);
  window.setTimeout = fn => tasks.push(fn);
  const { notifyShown, onPageShown, shownSubscriptions } =
    await import("../../frontend/plugins/akashic_clients/chat/src/plugin-ui-visibility.ts");
  const calls = [];
  const stop = onPageShown(() => calls.push("host"));
  const plugin = shownSubscriptions(() => true);
  plugin.onShown(() => calls.push("plugin"));
  window.dispatchEvent(new window.Event("blur"));
  document.dispatchEvent(new window.Event("visibilitychange"));
  window.dispatchEvent(new window.Event("focus"));
  notifyShown();
  assert.equal(frames.length, 1);
  frames.shift()();
  assert.deepEqual(calls, []);
  plugin.dispose();
  tasks.shift()();
  assert.deepEqual(calls, ["host"]);
  stop();
});
