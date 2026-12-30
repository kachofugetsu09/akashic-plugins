import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { link, mkdir, mkdtemp, readFile, readdir, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { ComputerDriver } from "../driver/runtime.mjs";

const session = { name: "_t", value: "token", domain: ".example.test", path: "/", session: true };
const persistent = { ...session, name: "remember", session: false, expires: 2_000_000_000 };
const anonymous = { ...session, value: "private" };

async function cookieFile(t) {
  const dir = await mkdtemp(join(tmpdir(), "computer-cookies-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  return join(dir, "session-cookies.json");
}

function createDriver(file, getCookies = () => [], setCookies = () => {}) {
  const driver = new ComputerDriver({ sessionCookiePath: file });
  driver.anonymous.contexts.add("anon");
  const calls = [];
  driver.browser.start = async () => {
    driver.browser.browser = Object.assign(new EventEmitter(), {
      async send(method, params = {}, sessionId) {
        calls.push({ method, params, sessionId });
        if (method === "Target.getTargets") return { targetInfos: [] };
        if (method === "Storage.getCookies")
          return { cookies: params.browserContextId === "anon" ? [anonymous] : await getCookies() };
        if (method === "Storage.setCookies") await setCookies(params.cookies);
        return {};
      },
      close() {},
    });
  };
  return { driver, calls };
}

test("close atomically replaces the snapshot with only default-context session cookies", async t => {
  const file = await cookieFile(t);
  const old = file + ".old";
  await writeFile(file, "[]", { mode: 0o644 });
  await link(file, old);
  const byExpiry = { ...session, name: "JSESSIONID", session: false, expires: -1 };
  const { driver, calls } = createDriver(file, () => [session, byExpiry, persistent]);
  await driver.start();
  await driver.close();

  assert.deepEqual(calls.slice(-2).map(c => c.method), ["Storage.getCookies", "Browser.close"]);
  assert.deepEqual(calls.at(-2).params, {});
  assert.equal(calls.at(-2).sessionId, undefined);
  assert.deepEqual(JSON.parse(await readFile(file, "utf8")), [session, byExpiry]);
  assert.equal((await stat(file)).mode & 0o777, 0o600);
  assert.equal(await readFile(old, "utf8"), "[]", "old inode must not be modified in place");
  assert.equal((await readdir(dirname(file))).length, 2);
});

test("start restores only writable fields, preserves partitions and leaves current profile cookies intact", async t => {
  const file = await cookieFile(t);
  const partitionKey = { topLevelSite: "https://shop.test", hasCrossSiteAncestor: true };
  const fields = { name: "_t", value: "token", domain: ".example.test", path: "/",
    secure: true, httpOnly: true, sameSite: "None", partitionKey };
  await writeFile(file, JSON.stringify([
    { ...fields, size: 9, expires: -1, sameParty: false, sourcePort: 443, sourceScheme: "Secure" },
    session, persistent, null, { ...session, name: "opaque", partitionKeyOpaque: true },
  ]));
  const { driver, calls } = createDriver(file, () => [{ ...persistent, name: "_t", value: "newer" }]);
  await driver.start();
  const writes = calls.filter(c => c.method === "Storage.setCookies");
  assert.deepEqual(writes, [{ method: "Storage.setCookies", params: { cookies: [fields] }, sessionId: undefined }]);
  await driver.close();
  assert.deepEqual(JSON.parse(await readFile(file, "utf8")), [], "logout must clear the snapshot");
});

test("a rejected cookie does not prevent restoring its neighbors or expose values in logs", async t => {
  const file = await cookieFile(t);
  await writeFile(file, JSON.stringify([session, { ...session, name: "bad" }, { ...session, name: "last" }]));
  const warnings = t.mock.method(console, "warn", () => {});
  const restored = [];
  const { driver } = createDriver(file, () => [], cookies => {
    if (cookies.some(c => c.name === "bad")) throw new Error("rejected token");
    restored.push(...cookies.map(c => c.name));
  });
  await driver.start();
  assert.deepEqual(restored, ["_t", "last"]);
  assert.equal(warnings.mock.callCount(), 1);
  assert.doesNotMatch(warnings.mock.calls[0].arguments.join(" "), /token/);
  await driver.close();
});

test("a live checkpoint uses the default context and cannot overwrite the final snapshot", async t => {
  t.mock.timers.enable({ apis: ["setInterval", "Date"] });
  const file = await cookieFile(t);
  const pending = Promise.withResolvers();
  let reads = 0;
  const { driver, calls } = createDriver(file, () => ++reads === 1 ? [session] : reads === 2 ? pending.promise : []);
  await driver.start();
  driver.tabManager.stop();
  t.mock.timers.tick(60_000);
  await driver.cookieSave;
  assert.deepEqual(JSON.parse(await readFile(file, "utf8")), [session]);
  t.mock.timers.tick(60_000);
  assert.equal(reads, 2);
  const closing = driver.close();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads, 2);
  pending.resolve([session]);
  await closing;
  assert.equal(reads, 3);
  assert.deepEqual(JSON.parse(await readFile(file, "utf8")), []);
  assert.ok(calls.every(c => !c.params.browserContextId));
});

test("bad JSON and failed CDP export allow startup and shutdown without replacing the file", async t => {
  const file = await cookieFile(t);
  await writeFile(file, "[");
  t.mock.method(console, "warn", () => {});
  const { driver, calls } = createDriver(file, () => { throw new Error("unavailable"); });
  await driver.start();
  await driver.close();
  assert.equal(calls.at(-1).method, "Browser.close");
  assert.equal(await readFile(file, "utf8"), "[");
});

test("a failed atomic rename removes the temporary file and still closes Chromium", async t => {
  const file = await cookieFile(t);
  t.mock.method(console, "warn", () => {});
  const { driver, calls } = createDriver(file, () => [session]);
  await driver.start();
  await mkdir(file);
  await driver.close();
  assert.equal(calls.at(-1).method, "Browser.close");
  assert.deepEqual(await readdir(dirname(file)), ["session-cookies.json"]);
});
