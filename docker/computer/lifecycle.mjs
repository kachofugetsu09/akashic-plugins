import { spawn } from "node:child_process";
import { setTimeout as sleep } from "node:timers/promises";
import { performance } from "node:perf_hooks";

/** 主 profile 只有这个 owner 能启动；请求与 Turn 阻止空闲回收。 */
export class ComputerLifecycle {
  #state = "sleeping";
  error = "";
  users = 0;
  turns = new Set();
  lastUsed = performance.now();
  transition = null;
  child = null;

  constructor({
    start,
    stop,
    abandon,
    idleMs,
    onChange = () => {},
    runtimeCommand = "/opt/computer/start.sh",
    runtimeArgs = ["--runtime"],
    driverWaitMs = 20000,
    stopWaitMs = 15000,
    killWaitMs = 5000,
  }) {
    this.changed = onChange;
    this.startDriver = start;
    this.stopDriver = stop;
    this.abandonDriver = abandon;
    this.idleMs = idleMs;
    this.runtimeCommand = runtimeCommand;
    this.runtimeArgs = runtimeArgs;
    this.driverWaitMs = driverWaitMs;
    this.stopWaitMs = stopWaitMs;
    this.killWaitMs = killWaitMs;
    this.timer = setInterval(
      () => {
        if (
          this.state === "ready" &&
          !this.users &&
          !this.turns.size &&
          performance.now() - this.lastUsed >= this.idleMs
        ) {
          void this.stop().catch((error) =>
            console.error("Computer idle stop:", error),
          );
        }
      },
      Math.min(idleMs, 1000),
    );
  }

  // 状态变化通知订阅者；error 总与 state 一起读取，由订阅方合并同一轮的多次变化。
  get state() {
    return this.#state;
  }

  set state(value) {
    this.#state = value;
    this.changed();
  }

  status() {
    return {
      state: this.state,
      error: this.error,
      users: this.users,
      turns: this.turns.size,
      idleMs: this.idleMs,
    };
  }

  touch() {
    if (this.state === "ready") this.lastUsed = performance.now();
  }

  fail(error) {
    this.error = error.message;
    this.state = "failed";
  }

  async use(task) {
    const release = await this.acquire();
    try { return await task(); }
    finally { release(); }
  }

  async acquire() {
    this.users++;
    try {
      await this.wake();
    } catch (error) {
      this.users--;
      throw error;
    }
    return () => {
      this.users--;
      this.touch();
    };
  }

  async wake() {
    while (this.transition) await this.transition;
    if (this.state === "ready") return;
    if (this.state === "failed") {
      // Only recover a stopped runtime. A live driver with uncertain input
      // ownership still requires an explicit restart.
      if (this.child && !hasExited(this.child)) throw new Error(this.error);
      return this.restart();
    }
    this.state = "starting";
    this.transition = this.start().finally(() => {
      this.transition = null;
    });
    await this.transition;
  }

  /** 先确认真正就绪；启动失败也必须结束旧进程才能再次使用 profile。 */
  async start() {
    const child = spawn(
      this.runtimeCommand,
      this.runtimeArgs,
      {
        detached: true,
        stdio: "inherit",
      },
    );
    this.child = child;
    this.exited = new Promise((resolve) =>
      child.once("exit", (code, signal) => {
        // A detached leader can exit before its descendants. Signal the
        // group now, never by a saved, potentially reused PGID on restart.
        try {
          const residual = groupAlive(child.pid);
          if (residual) killGroup(child.pid);
          resolve({ residual });
        } catch (error) {
          resolve({ error });
        }
        if (this.state === "ready")
          this.fail(new Error(`Computer runtime exited (${code ?? signal}); profile flush was not confirmed`));
      }),
    );
    const spawned = new Promise((resolve, reject) => {
      child.once("spawn", resolve);
      child.once("error", reject);
    });
    try {
      await spawned;
      await this.startDriver(() => hasExited(child));
      if (hasExited(child)) throw new Error("Computer runtime exited during startup");
      this.state = "ready";
      this.error = "";
      this.touch();
    } catch (error) {
      this.state = "stopping";
      try {
        await this.stopRuntime({ terminate: true });
      } catch (cleanupError) {
        this.fail(new AggregateError([error, cleanupError],
          `Computer startup failed: ${error.message}; cleanup failed: ${cleanupError.message}`));
        throw new Error(this.error);
      }
      this.state = "sleeping";
      this.error = `Computer startup failed: ${error.message}`;
      throw error;
    }
  }

  /** Driver 先释放输入，再等 Chromium 正常退出以落盘登录状态。 */
  async stop() {
    while (this.transition) await this.transition;
    if (!this.child) return;
    this.state = "stopping";
    this.transition = (async () => {
      try {
        await this.stopRuntime();
        this.state = "sleeping";
        this.error = "";
      } catch (error) {
        this.state = "failed";
        this.error = `Computer stop failed: ${error.message}`;
        throw error;
      }
    })().finally(() => {
      this.transition = null;
    });
    await this.transition;
  }

  async stopRuntime({ terminate = false } = {}) {
    let driverError = null;
    try {
      await withDeadline(this.stopDriver(), this.driverWaitMs);
    } catch (error) {
      driverError = error;
    }
    try {
      if (this.child?.pid)
        await this.stopProcess({ sendTerm: terminate || Boolean(driverError) });
      else this.child = null;
    } catch (error) {
      if (!driverError) throw error;
      throw new AggregateError([driverError, error], `${driverError.message}; ${error.message}`);
    }
    if (driverError)
      throw new Error(`${driverError.message}; profile flush was not confirmed`, { cause: driverError });
  }

  async stopProcess({ sendTerm = false } = {}) {
    const child = this.child;
    // Browser.close needs time to flush. TERM during shell cleanup is safe,
    // but interrupting the browser wait must produce a nonzero exit.
    const grace = sendTerm ? 0 : Math.max(1, Math.floor(this.stopWaitMs / 3));
    if (grace && !hasExited(child)) await waitForExit(this.exited, grace);
    const requested = !hasExited(child);
    if (requested) {
      terminateProcess(child.pid);
      await waitForExit(this.exited, this.stopWaitMs - grace);
    }
    const forced = !hasExited(child);
    const residual = await this.killRuntime();
    if (forced)
      throw new Error("Computer runtime required SIGKILL; profile flush was not confirmed");
    if (child.signalCode || child.exitCode !== 0) {
      // Startup rollback / driver failure already has a primary error.
      if (sendTerm && requested && !residual && (child.signalCode === "SIGTERM" || child.exitCode === 143)) return;
      throw new Error(`Computer runtime exited by ${child.signalCode ?? child.exitCode}; profile flush was not confirmed`);
    }
    if (residual)
      throw new Error("Computer runtime left processes requiring SIGKILL; profile flush was not confirmed");
  }

  /** 从 failed 恢复。旧运行时整组结束、确认无进程后，才允许再次打开主 profile。 */
  async restart() {
    while (this.transition) await this.transition;
    if (this.state !== "failed")
      throw new Error(`Computer is ${this.state}; only a failed Computer can be restarted`);
    this.state = "stopping";
    this.transition = (async () => {
      // 1. 能正常收尾就正常收尾，让还活着的 Chromium 有机会落盘；原生输入卡住时
      //    收尾可能永远等不到回执，所以给出期限。
      try {
        await withDeadline(this.stopDriver(), this.driverWaitMs);
      } catch (error) {
        // 2. 失败或超时就强制结束 driver 自己的子进程；旧输入随下面的 X server 一起消失。
        console.error("Computer restart: driver stop failed:", error.message);
        await this.abandonDriver();
      }
      // 3. 整组结束运行时（Xvnc、桌面、Chromium、推流），并确认组内没有存活进程。
      await this.killRuntime();
      this.state = "sleeping";
      this.error = "";
    })().catch((error) => {
      this.state = "failed";
      this.error = `Computer restart failed: ${error.message}`;
      throw error;
    }).finally(() => {
      this.transition = null;
    });
    await this.transition;
    // 4. 和普通唤醒走同一条路径；启动失败按原规则回到休眠或 failed。
    await this.wake();
  }

  async killRuntime() {
    const child = this.child;
    if (!child?.pid) return;
    const deadline = performance.now() + this.killWaitMs;
    if (!hasExited(child)) {
      killGroup(child.pid);
      await waitForExit(this.exited, this.killWaitMs);
      if (!hasExited(child)) throw new Error("Computer runtime did not exit after SIGKILL");
    }
    const { residual, error } = await this.exited;
    if (error) throw error;
    while (residual && groupAlive(child.pid)) {
      if (performance.now() >= deadline)
        throw new Error("Computer runtime processes did not exit after SIGKILL");
      await sleep(50);
    }
    this.child = null;
    return residual;
  }

  async close() {
    clearInterval(this.timer);
    await this.stop();
  }
}

function terminateProcess(pid) {
  try {
    process.kill(pid, "SIGTERM");
  } catch (error) {
    if (error.code !== "ESRCH") throw error;
  }
}

function hasExited(child) {
  return child.exitCode !== null || child.signalCode !== null;
}

async function waitForExit(exited, ms) {
  let timer;
  try {
    await Promise.race([exited, new Promise(resolve => { timer = setTimeout(resolve, ms); })]);
  } finally {
    clearTimeout(timer);
  }
}

function killGroup(pid) {
  try {
    process.kill(-pid, "SIGKILL");
  } catch (error) {
    if (error.code !== "ESRCH") throw error;
  }
}

export function duration(name, defaultMs) {
  const value = Number(process.env[name] ?? defaultMs);
  if (!Number.isSafeInteger(value) || value <= 0)
    throw new Error(`${name} must be positive milliseconds`);
  return value;
}

async function withDeadline(work, ms) {
  let timer;
  try {
    return await Promise.race([
      work,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(`driver stop timed out after ${ms}ms`)), ms);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

function groupAlive(pid) {
  try {
    process.kill(-pid, 0);
    return true;
  } catch (error) {
    if (error.code === "ESRCH") return false;
    throw error;
  }
}
