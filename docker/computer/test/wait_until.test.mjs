import test from "node:test";
import assert from "node:assert/strict";
import {
  createWaitUntil,
  isTransientNavigationError,
  parseWaitUntilTimeout,
} from "../driver/wait_until.mjs";

test("parseWaitUntilTimeout defaults to 10000ms for string and function conditions", () => {
  assert.equal(parseWaitUntilTimeout("Saved"), 10000);
  assert.equal(parseWaitUntilTimeout(() => true), 10000);
  assert.equal(parseWaitUntilTimeout({ text: "Saved" }), 10000);
  assert.equal(parseWaitUntilTimeout({ text: "Saved", timeoutMs: 2500 }), 2500);
  assert.equal(parseWaitUntilTimeout({ text: "Saved", timeoutMs: 2500 }, { timeoutMs: 1200 }), 1200);
  assert.throws(() => parseWaitUntilTimeout("Saved", { timeoutMs: Number.NaN }), TypeError);
  assert.throws(() => parseWaitUntilTimeout("Saved", { timeoutMs: -1 }), TypeError);
  assert.throws(() => parseWaitUntilTimeout("Saved", { timeoutMs: Number.POSITIVE_INFINITY }), TypeError);
});

test("isTransientNavigationError matches navigation races and rejects unrelated errors", () => {
  assert.equal(isTransientNavigationError(new Error("Execution context was destroyed")), true);
  assert.equal(isTransientNavigationError(new Error("Cannot find context with specified id")), true);
  assert.equal(isTransientNavigationError(new Error("Frame was detached")), true);
  assert.equal(isTransientNavigationError(new Error("CDP timeout: Page.getFrameTree; effects may remain")), true);
  assert.equal(isTransientNavigationError(new Error("CDP timeout: Page.getFrameTree")), true);
  assert.equal(isTransientNavigationError(new Error("Target closed")), false);
  assert.equal(isTransientNavigationError(new Error("TypeError: bad context object")), false);
  assert.equal(isTransientNavigationError(new Error("CDP timeout: Input.dispatchMouseEvent")), false);
});

test("waitUntil string condition waits past 50ms default bug and succeeds", async () => {
  const waitUntil = createWaitUntil();
  const startedAt = Date.now();
  let calls = 0;
  const tab = {
    playwright: {
      async evaluate() {
        calls++;
        if (Date.now() - startedAt < 180) {
          await new Promise((r) => setTimeout(r, 70));
          return { ok: false, via: "timeout" };
        }
        return { ok: true, via: "mutation_event" };
      },
    },
  };
  const res = await waitUntil(tab, "Saved");
  assert.equal(res.ok, true);
  assert.equal(res.via, "mutation_event");
  assert.ok(calls >= 2);
  assert.ok(res.waitedMs >= 140);
});

test("waitUntil function condition waits past 50ms default bug and recovers from Page.getFrameTree timeout", async () => {
  const waitUntil = createWaitUntil();
  let calls = 0;
  const tab = {
    playwright: {
      async evaluate() {
        calls++;
        if (calls === 1) {
          throw new Error("CDP timeout: Page.getFrameTree; effects may remain");
        }
        if (calls === 2) {
          await new Promise((r) => setTimeout(r, 90));
          return false;
        }
        return true;
      },
    },
  };
  const res = await waitUntil(tab, () => true);
  assert.equal(res.ok, true);
  assert.equal(res.via, "fn_poll");
  assert.equal(calls, 3);
});

test("waitUntil string/object condition recovers from Page.getFrameTree and frame detached races", async () => {
  const waitUntil = createWaitUntil();
  let calls = 0;
  const tab = {
    playwright: {
      async evaluate() {
        calls++;
        if (calls === 1) throw new Error("CDP timeout: Page.getFrameTree; effects may remain");
        if (calls === 2) throw new Error("Frame was detached");
        return { ok: true, via: "immediate" };
      },
    },
  };
  const res = await waitUntil(tab, { text: "Dashboard" }, { timeoutMs: 2000 });
  assert.equal(res.ok, true);
  assert.equal(calls, 3);
});

test("waitUntil returns timeout instead of throwing when transient errors persist past deadline", async () => {
  const waitUntil = createWaitUntil();
  const tab = {
    playwright: {
      async evaluate() {
        throw new Error("CDP timeout: Page.getFrameTree; effects may remain");
      },
    },
  };
  const res = await waitUntil(tab, { text: "Never" }, { timeoutMs: 180 });
  assert.equal(res.ok, false);
  assert.equal(res.via, "timeout");
});

test("waitUntil rethrows non-transient errors immediately (e.g. Target closed or ReferenceError)", async () => {
  const waitUntil = createWaitUntil();
  let calls = 0;
  const tab = {
    playwright: {
      async evaluate() {
        calls++;
        throw new Error("Target closed");
      },
    },
  };
  await assert.rejects(() => waitUntil(tab, { text: "X" }, { timeoutMs: 2000 }), /Target closed/);
  assert.equal(calls, 1);
});

test("waitUntil pure urlIncludes recovers from transient Page.getFrameTree timeout", async () => {
  const waitUntil = createWaitUntil();
  let calls = 0;
  const tab = {
    playwright: {},
    async url() {
      calls++;
      if (calls === 1) throw new Error("CDP timeout: Page.getFrameTree; effects may remain");
      return calls === 2 ? "http://shop/login" : "http://shop/admin/dashboard";
    },
  };
  const res = await waitUntil(tab, { urlIncludes: "/admin/dashboard" }, { timeoutMs: 2000 });
  assert.equal(res.ok, true);
  assert.equal(res.via, "url_match");
  assert.equal(calls, 3);
});
