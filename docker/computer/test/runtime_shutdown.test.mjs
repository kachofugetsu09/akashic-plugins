import assert from "node:assert/strict";
import {
  mkdir,
  mkdtemp,
  readFile,
  rename,
  rm,
  writeFile,
} from "node:fs/promises";
import { connect, createServer } from "node:net";
import { once } from "node:events";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { ComputerLifecycle } from "../lifecycle.mjs";

async function waitFor(check) {
  for (let i = 0; i < 200; i++) {
    if (await check()) return;
    await sleep(20);
  }
  assert.fail("runtime did not reach expected state");
}

function gone(group) {
  assert.throws(() => process.kill(-group, 0), { code: "ESRCH" });
}

// Run the image's shell in a private directory. Only the four stand-ins
// share its detached process group. No X server, CDP or real profile.
async function harness(t) {
  const dir = await mkdtemp(join(tmpdir(), "rt-"));
  const file = (name) => join(dir, name);
  const socket = file(".X11-unix/X99");
  await mkdir(file(".X11-unix"));
  await writeFile(
    file("child.py"),
    `
import os, signal, socket, sys, time
from pathlib import Path
role = sys.argv[1]
def stop(*_):
    Path(role + ".term").touch()
    while Path(role + ".hold").exists():
        time.sleep(.01)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
if role == "display":
    server = socket.socket(socket.AF_UNIX)
    path = Path(".X11-unix/X99")
    path.unlink(missing_ok=True)
    server.bind(str(path))
    server.listen()
    Path(".X99-lock").write_text(str(os.getpid()))
Path(role).write_text(str(os.getpid()))
while True:
    if role == "browser" and Path("exit").exists():
        sys.exit(int(Path("exit").read_text()))
    time.sleep(.01)
`,
  );
  const port = createServer().listen(0, "127.0.0.1");
  await once(port, "listening");
  t.after(() => port.close());
  const source = await readFile(
    new URL("../start.sh", import.meta.url),
    "utf8",
  );
  assert.ok(source.includes("\nfi\n"));
  const script = source
    .slice(source.indexOf("\nfi\n") + 4)
    .replaceAll("/data/", "./data/")
    .replaceAll("/tmp/", "./")
    .replaceAll("/run/akashic/", "./run/")
    .replaceAll("5999", String(port.address().port))
    .replace("\nXvnc ", "\npython3 child.py display ")
    .replace(
      "/opt/computer/stream-venv/bin/python ",
      "python3 child.py stream ",
    )
    .replace("\nmatchbox-window-manager ", "\npython3 child.py wm ")
    .replace("\nchromium ", "\npython3 child.py browser ");
  assert.doesNotMatch(script, /gateway\.mjs|\/tmp\/|(?<!\.)\/data\//);
  assert.equal(script.match(/python3 child.py/g)?.length, 4);
  await writeFile(
    file("run"),
    `set -eu
cd "$1"
export COMPUTER_RTC_FILE=./rtc/config COMPUTER_STREAM_TOKEN=test
${script}`,
  );
  const read = (name) => readFile(file(name), "utf8").catch(() => "");
  const exists = (name) =>
    readFile(file(name)).then(
      () => true,
      () => false,
    );
  async function write(name, value = "") {
    await writeFile(file(name + ".new"), value);
    await rename(file(name + ".new"), file(name));
  }
  const remove = (name) => rm(file(name), { force: true });
  let group;
  const runtime = new ComputerLifecycle({
    runtimeCommand: "/bin/sh",
    runtimeArgs: [file("run"), dir],
    idleMs: 60000,
    driverWaitMs: 300,
    stopWaitMs: 900,
    killWaitMs: 2000,
    async start(exited) {
      group = runtime.child.pid;
      await waitFor(async () => {
        if (exited()) throw Error("startup aborted");
        return (
          (await read("browser")) &&
          (await read("stream")) &&
          (await read("wm"))
        );
      });
    },
    stop: async () => {
      if (await exists("browser")) await write("exit", "0");
    },
    abandon: async () => {},
  });
  t.after(async () => {
    clearInterval(runtime.timer);
    if (group) {
      try {
        process.kill(-group, "SIGKILL");
      } catch (error) {
        if (error.code !== "ESRCH") throw error;
      }
    }
    if (runtime.child) await runtime.exited;
    await rm(dir, { recursive: true, force: true });
  });
  async function reset() {
    for (const name of ["browser", "stream", "wm", "exit", "stream.hold"])
      await remove(name);
  }
  return { runtime, port, socket, write, read, exists, reset };
}

test("TERM during EXIT preserves browser result and finishes stream, wm and display before next wake", async (t) => {
  const { runtime, port, write, exists, reset } = await harness(t);
  port.close();
  await runtime.wake();
  const pid = runtime.child.pid;
  await write("stream.hold");
  const stopping = runtime.stop();
  const result = stopping.catch((error) => error);
  await waitFor(() => exists("stream.term"));
  process.kill(pid, "SIGTERM");
  await sleep(50);
  await reset();
  assert.equal(await result, undefined);
  assert.ok(await exists("wm.term"));
  assert.ok(await exists("display.term"));
  gone(pid);
  await runtime.wake();
  await runtime.close();
});

test("stuck cleanup escalates, reports uncertain flush and next concurrent wakes share a fresh runtime", async (t) => {
  const { runtime, port, write, reset } = await harness(t);
  port.close();
  await runtime.wake();
  const pid = runtime.child.pid;
  await write("stream.hold");
  await assert.rejects(runtime.stop(), /SIGKILL.*flush/);
  gone(pid);
  assert.equal(runtime.state, "failed");
  await reset();
  let starts = 0;
  const start = runtime.startDriver;
  runtime.startDriver = (...args) => {
    starts++;
    return start(...args);
  };
  await Promise.all([runtime.wake(), runtime.wake()]);
  assert.equal(starts, 1);
  await runtime.close();
});

test("dead leader leaves no group behind, restart can reacquire display", async (t) => {
  const { runtime, port, reset } = await harness(t);
  port.close();
  await runtime.wake();
  const pid = runtime.child.pid;
  const stop = runtime.stopDriver;
  runtime.stopDriver = async () => process.kill(pid, "SIGKILL");
  await assert.rejects(runtime.stop(), /SIGKILL.*flush/);
  gone(pid);
  await reset();
  runtime.stopDriver = stop;
  await runtime.restart();
  assert.equal(runtime.state, "ready");
  await runtime.close();
});

test("nonzero browser exit and TERM before browser exit cannot confirm flush", async (t) => {
  const { runtime, port, write, reset } = await harness(t);
  port.close();
  await runtime.wake();
  runtime.stopDriver = () => write("exit", "7");
  await assert.rejects(runtime.stop(), /7.*flush/);
  await reset();
  runtime.stopDriver = async () => {};
  await runtime.restart();
  await assert.rejects(runtime.stop(), /flush/);
});

test("a foreign RFB listener or live X socket prevents startup without unlinking it", async (t) => {
  const { runtime, socket, port, exists, write, read } = await harness(t);
  await assert.rejects(runtime.wake(), /startup aborted/);
  assert.equal(await exists("display"), false);
  port.close();
  const server = createServer((c) => c.end()).listen(socket);
  t.after(() => server.close());
  await once(server, "listening");
  await write(".X99-lock", String(process.pid));
  await assert.rejects(runtime.wake(), /startup aborted/);
  assert.equal(await read(".X99-lock"), String(process.pid));
  const client = connect(socket);
  await once(client, "connect");
  client.destroy();
  assert.equal(await exists("display"), false);
});

test("driver timeout bounds shutdown, preserves failure, and recovers via abandon", async (t) => {
  const { runtime, port, reset } = await harness(t);
  port.close();
  await runtime.wake();
  const pid = runtime.child.pid;
  runtime.stopDriver = () => new Promise(() => {});
  let abandoned = false;
  runtime.abandonDriver = async () => {
    abandoned = true;
  };
  await assert.rejects(runtime.stop(), /driver stop timed out.*flush/);
  gone(pid);
  await reset();
  await runtime.wake();
  assert.equal(abandoned, true);
  assert.equal(runtime.state, "ready");
});

test("unexpected leader death drains immediately, live input failure requires explicit restart", async (t) => {
  const { runtime, port, reset } = await harness(t);
  port.close();
  await runtime.wake();
  const pid = runtime.child.pid;
  runtime.fail(new Error("input release uncertain"));
  await assert.rejects(runtime.wake(), /input release uncertain/);
  process.kill(pid, "SIGKILL");
  await runtime.exited;
  await waitFor(() => {
    try {
      process.kill(-pid, 0);
      return false;
    } catch (error) {
      return error.code === "ESRCH";
    }
  });
  await reset();
  await runtime.wake();
  await runtime.close();
});
