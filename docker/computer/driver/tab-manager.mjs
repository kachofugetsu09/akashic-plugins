/**
 * 统一标签生命周期管理器：
 * - 保护前台标签、活跃 Turn 持有标签、正在操作标签与刚交接（deliverable/handoff）的标签；
 * - 自动回收冗余空白页、重复 URL 副本、OpenCLI 等外部遗留页以及超龄/超额后台标签（LRU）；
 * - 对保留但长时间未使用的后台标签调用 CDP Page.setWebLifecycleState("frozen") 省电冻结，
 *   保持 DOM/登录态不丢、切回或操作时透明唤醒，后台 CPU 归零。
 */

export const DEFAULT_TAB_POLICY = Object.freeze({
  sweepIntervalMs: 30_000,
  blankIdleMs: 60_000,
  duplicateIdleMs: 2 * 60_000,
  freezeIdleMs: 3 * 60_000,
  externalIdleMs: 5 * 60_000,
  ephemeralIdleMs: 45_000,
  idleCloseMs: 30 * 60_000,
  keptGraceMs: 15 * 60_000,
  openCliGraceMs: 2 * 60_000,
  maxTabs: 8,
});

export function isBlankUrl(url) {
  return !url || url === "about:blank" || url === "chrome://newtab/" || url === "chrome://newtab";
}

/** 规范化用于去重的 URL：忽略空白页与纯 hash 锚点抖动，保留路径与查询参数。 */
export function normalizeTabUrl(url) {
  if (isBlankUrl(url)) return "";
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
    parsed.hash = "";
    // 去掉根目录多余尾斜杠以外保持精确，避免把不同业务路径误合并。
    const path = parsed.pathname === "/" ? "/" : parsed.pathname.replace(/\/+$/, "");
    return `${parsed.origin}${path}${parsed.search}`;
  } catch {
    return "";
  }
}

function positiveInt(raw, fallback) {
  const value = Number(raw);
  return Number.isFinite(value) && value >= 1 ? Math.floor(value) : fallback;
}

export function policyFromEnv(env = process.env, overrides = {}) {
  return {
    sweepIntervalMs: positiveInt(env.COMPUTER_TAB_SWEEP_MS, DEFAULT_TAB_POLICY.sweepIntervalMs),
    blankIdleMs: positiveInt(env.COMPUTER_BLANK_TAB_IDLE_MS, DEFAULT_TAB_POLICY.blankIdleMs),
    duplicateIdleMs: positiveInt(env.COMPUTER_DUPLICATE_TAB_IDLE_MS, DEFAULT_TAB_POLICY.duplicateIdleMs),
    freezeIdleMs: positiveInt(env.COMPUTER_TAB_FREEZE_MS, DEFAULT_TAB_POLICY.freezeIdleMs),
    externalIdleMs: positiveInt(env.COMPUTER_EXTERNAL_TAB_TTL_MS, DEFAULT_TAB_POLICY.externalIdleMs),
    ephemeralIdleMs: positiveInt(env.COMPUTER_EPHEMERAL_TAB_TTL_MS, DEFAULT_TAB_POLICY.ephemeralIdleMs),
    idleCloseMs: positiveInt(env.COMPUTER_TAB_IDLE_CLOSE_MS, DEFAULT_TAB_POLICY.idleCloseMs),
    keptGraceMs: positiveInt(env.COMPUTER_KEPT_TAB_GRACE_MS, DEFAULT_TAB_POLICY.keptGraceMs),
    openCliGraceMs: positiveInt(env.COMPUTER_OPENCLI_TAB_GRACE_MS, DEFAULT_TAB_POLICY.openCliGraceMs),
    maxTabs: positiveInt(env.COMPUTER_MAX_TABS, DEFAULT_TAB_POLICY.maxTabs),
    ...overrides,
  };
}

export class TabLifecycleManager {
  constructor({
    browser,
    isExternalBusy = () => false,
    onTargetsChanged = () => {},
    policy = policyFromEnv(),
    now = () => Date.now(),
    log = (message) => console.log(message),
  }) {
    this.browser = browser;
    this.isExternalBusy = isExternalBusy;
    this.onTargetsChanged = onTargetsChanged;
    this.policy = { ...DEFAULT_TAB_POLICY, ...policy };
    this.now = now;
    this.log = log;
    this.timer = null;
    this.sweeping = null;
    this.stopped = false;
  }

  start() {
    if (this.stopped || this.timer) return;
    this.timer = setInterval(() => {
      void this.sweep().catch((error) => {
        console.error("Computer tab sweep failed:", error?.message ?? error);
      });
    }, this.policy.sweepIntervalMs);
    this.timer.unref?.();
  }

  stop() {
    this.stopped = true;
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
  }

  /** 标记由外部临时操作（如 OpenCLI 刷新/后台命令）产生的标签，允许在并发结束后尽快收口。 */
  markEphemeral(targetId) {
    const tab = this.browser.tabs.get(targetId);
    if (!tab) return;
    tab.ephemeral = true;
    if (!tab.origin || tab.origin === "external") tab.origin = "external";
  }

  isProtected(tab, now, frontTargetId, { manual = false } = {}) {
    if (tab.targetId === frontTargetId) return true;
    const op = this.browser.tabOperationState(tab.targetId);
    if (op.operating) return true;
    if (tab.created || tab.claimed) return true;
    if (!manual) {
      if (tab.keptUntil && now < tab.keptUntil) return true;
      if (this.isExternalBusy() && (tab.origin === "external" || tab.ephemeral)
        && now - (tab.createdAt ?? now) < this.policy.openCliGraceMs) {
        return true;
      }
    }
    return false;
  }

  async sweep() {
    if (this.stopped) return { closed: 0, frozen: 0, remaining: this.browser.tabs.size };
    if (this.sweeping) return this.sweeping;
    this.sweeping = this.#runSweep().finally(() => {
      this.sweeping = null;
    });
    return this.sweeping;
  }

  async #runSweep() {
    if (!this.browser?.browser) return { closed: 0, frozen: 0, remaining: 0 };
    await this.browser.listTabs();
    const now = this.now();
    const front = this.browser.screen.front;
    const allTabs = [...this.browser.tabs.values()];
    if (allTabs.length === 0) return { closed: 0, frozen: 0, remaining: 0 };

    const toClose = new Map(); // targetId -> reason
    const scheduleClose = (tab, reason) => {
      if (toClose.has(tab.targetId)) return false;
      // 始终至少保留 1 个标签，避免把主浏览器清空后反复重建。
      if (allTabs.length - toClose.size <= 1) return false;
      if (this.isProtected(tab, now, front)) return false;
      toClose.set(tab.targetId, reason);
      return true;
    };

    // 1. 清理冗余空白页（保留至少 1 页；前台受保护）。
    for (const tab of allTabs) {
      if (!isBlankUrl(tab.url)) continue;
      const idle = now - (tab.lastActiveAt ?? tab.createdAt ?? now);
      if (idle >= this.policy.blankIdleMs) {
        scheduleClose(tab, "blank");
      }
    }

    // 2. 相同 URL 去重：保留前台或最近活跃的 1 个，关闭空闲重复副本。
    const byUrl = new Map();
    for (const tab of allTabs) {
      if (toClose.has(tab.targetId)) continue;
      const key = normalizeTabUrl(tab.url);
      if (!key) continue;
      let group = byUrl.get(key);
      if (!group) {
        group = [];
        byUrl.set(key, group);
      }
      group.push(tab);
    }
    for (const group of byUrl.values()) {
      if (group.length <= 1) continue;
      group.sort((a, b) => {
        if (a.targetId === front) return -1;
        if (b.targetId === front) return 1;
        return (b.lastActiveAt ?? 0) - (a.lastActiveAt ?? 0);
      });
      for (const duplicate of group.slice(1)) {
        const idle = now - (duplicate.lastActiveAt ?? duplicate.createdAt ?? now);
        if (idle >= this.policy.duplicateIdleMs) {
          scheduleClose(duplicate, "duplicate");
        }
      }
    }

    // 3. 清理外部/临时残留标签和超龄后台标签。
    for (const tab of allTabs) {
      if (toClose.has(tab.targetId)) continue;
      const idle = now - (tab.lastActiveAt ?? tab.createdAt ?? now);
      if (tab.ephemeral && idle >= this.policy.ephemeralIdleMs) {
        scheduleClose(tab, "ephemeral");
      } else if (tab.origin === "external" && idle >= this.policy.externalIdleMs) {
        scheduleClose(tab, "external-idle");
      } else if (idle >= this.policy.idleCloseMs) {
        scheduleClose(tab, "idle-ttl");
      }
    }

    // 4. 超过软上限 maxTabs 时，按 LRU 从最久未活跃的未受保护标签开始回收。
    if (allTabs.length - toClose.size > this.policy.maxTabs) {
      const candidates = allTabs
        .filter((tab) => !toClose.has(tab.targetId) && !this.isProtected(tab, now, front))
        .sort((a, b) => (a.lastActiveAt ?? 0) - (b.lastActiveAt ?? 0));
      for (const tab of candidates) {
        if (allTabs.length - toClose.size <= this.policy.maxTabs) break;
        scheduleClose(tab, "lru-cap");
      }
    }

    let closed = 0;
    const reasons = {};
    for (const [targetId, reason] of toClose) {
      if (this.stopped) break;
      // 关闭前再次确认没有刚变成前台或刚被接管。
      const latest = this.browser.tabs.get(targetId);
      if (!latest || this.isProtected(latest, this.now(), this.browser.screen.front)) continue;
      try {
        const res = await this.browser.browser.send("Target.closeTarget", { targetId }, undefined, 5000);
        if (res?.success !== false) {
          closed++;
          reasons[reason] = (reasons[reason] ?? 0) + 1;
        }
      } catch {
        // 目标可能已关闭，忽略。
      }
    }

    // 5. 对保留但空闲的后台标签执行省电冻结（0 CPU，保留 DOM/登录态）。
    let frozen = 0;
    for (const tab of [...this.browser.tabs.values()]) {
      if (this.stopped) break;
      if (toClose.has(tab.targetId) || tab.frozen) continue;
      if (this.isProtected(tab, now, this.browser.screen.front)) continue;
      const idle = now - (tab.lastActiveAt ?? tab.createdAt ?? now);
      if (idle >= this.policy.freezeIdleMs) {
        const ok = await this.browser.freezeTab(tab.targetId);
        if (ok) frozen++;
      }
    }

    if (closed > 0 || frozen > 0) {
      await this.browser.listTabs().catch(() => {});
      this.onTargetsChanged();
      const summary = Object.entries(reasons).map(([k, v]) => `${k}:${v}`).join(", ");
      this.log(`Tab lifecycle: closed=${closed}${summary ? ` (${summary})` : ""}, frozen=${frozen}, remaining=${this.browser.tabs.size}`);
    }
    return { closed, frozen, remaining: this.browser.tabs.size };
  }

  /**
   * 人工触发一键清理：
   * - "others": 关闭除当前前台和正在被 Agent 操作的标签之外的所有标签；
   * - "idle": 立即关闭所有冗余空白页、重复 URL 副本、外部遗留页以及已冻结/空闲标签。
   */
  async cleanup(mode = "idle") {
    if (mode !== "others" && mode !== "idle") {
      throw new Error("cleanup mode must be 'others' or 'idle'");
    }
    await this.browser.listTabs();
    const now = this.now();
    const front = this.browser.screen.front;
    const allTabs = [...this.browser.tabs.values()];
    const toClose = new Set();

    const canClose = (tab) => {
      if (toClose.has(tab.targetId)) return false;
      if (allTabs.length - toClose.size <= 1) return false;
      if (tab.targetId === front) return false;
      const op = this.browser.tabOperationState(tab.targetId);
      if (op.operating) return false;
      if (mode === "idle" && (tab.created || tab.claimed)) return false;
      return true;
    };

    if (mode === "others") {
      for (const tab of allTabs) {
        if (canClose(tab)) toClose.add(tab.targetId);
      }
    } else {
      // idle 模式：清空白、清重复、清外部残留、清已冻结或超过 freezeIdleMs 的后台标签。
      const seenUrls = new Set();
      const frontTab = allTabs.find((t) => t.targetId === front);
      if (frontTab) {
        const frontKey = normalizeTabUrl(frontTab.url);
        if (frontKey) seenUrls.add(frontKey);
      }
      const ordered = [...allTabs].sort((a, b) => (b.lastActiveAt ?? 0) - (a.lastActiveAt ?? 0));
      for (const tab of ordered) {
        if (!canClose(tab)) continue;
        if (isBlankUrl(tab.url)) {
          toClose.add(tab.targetId);
          continue;
        }
        const key = normalizeTabUrl(tab.url);
        if (key) {
          if (seenUrls.has(key)) {
            toClose.add(tab.targetId);
            continue;
          }
          seenUrls.add(key);
        }
        const idle = now - (tab.lastActiveAt ?? tab.createdAt ?? now);
        if (tab.frozen || tab.ephemeral || tab.origin === "external" || idle >= this.policy.freezeIdleMs) {
          toClose.add(tab.targetId);
        }
      }
    }

    let closed = 0;
    for (const targetId of toClose) {
      try {
        const res = await this.browser.browser.send("Target.closeTarget", { targetId }, undefined, 5000);
        if (res?.success !== false) closed++;
      } catch {
        // 已关闭则忽略。
      }
    }
    await this.browser.listTabs().catch(() => {});
    if (closed > 0) this.onTargetsChanged();
    return { closed, remaining: this.browser.tabs.size };
  }
}
