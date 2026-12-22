const DEFAULT_TIMEOUT_MS = 10000;
const MIN_TIMEOUT_MS = 50;
const MAX_SINGLE_OP_MS = 4500;

export function parseWaitUntilTimeout(condition, options = {}) {
  const conditionTimeout =
    condition !== null && typeof condition === "object"
      ? condition.timeoutMs
      : undefined;
  const rawTimeout = options?.timeoutMs ?? conditionTimeout ?? DEFAULT_TIMEOUT_MS;
  const parsed = Number(rawTimeout);
  if (!Number.isFinite(parsed) || parsed < 0) {
    throw new TypeError("waitUntil timeoutMs must be finite and non-negative");
  }
  return parsed;
}

export function isTransientNavigationError(error) {
  const message = String(error?.message ?? error);
  return (
    /\bexecution context (?:was |has been )?destroyed\b/i.test(message) ||
    /\bcannot find context with specified id\b/i.test(message) ||
    /\bcannot find default execution context\b/i.test(message) ||
    /\bframe (?:was |has been |got |is )?detached\b/i.test(message) ||
    /\bdetached frame\b/i.test(message) ||
    /\bno frame with given id found\b/i.test(message) ||
    /\bCDP timeout:\s*Page\.getFrameTree(?:;|$)/i.test(message) ||
    /\bwaitUntil operation exceeded \d+ms\b/i.test(message)
  );
}

function raceWithTimeout(promise, budgetMs) {
  let timer = null;
  const timeoutPromise = new Promise((_, reject) => {
    timer = setTimeout(() => {
      reject(new Error(`waitUntil operation exceeded ${budgetMs}ms`));
    }, budgetMs);
  });
  return Promise.race([promise, timeoutPromise]).finally(() => {
    if (timer) clearTimeout(timer);
  });
}

function sleepMs(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function createWaitUntil({ requireCall } = {}) {
  return async function waitUntil(tab, condition, options = {}) {
    if (typeof requireCall === "function") requireCall();
    if (!tab || !tab.playwright) {
      throw new TypeError("waitUntil(tab, condition, options) expects a valid Tab as first argument");
    }
    const timeoutMs = parseWaitUntilTimeout(condition, options);
    const start = Date.now();
    const deadline = start + Math.max(MIN_TIMEOUT_MS, timeoutMs);

    // 1. 纯 URL 条件（不碰页面上下文，跨导航最稳）
    if (
      typeof condition === "object" &&
      condition !== null &&
      condition.urlIncludes &&
      !condition.selector &&
      !condition.text &&
      !condition.gone
    ) {
      const backoffs = [50, 100, 150, 200];
      let step = 0;
      let lastUrl = "";
      while (true) {
        const rem = deadline - Date.now();
        if (rem <= 0) return { ok: false, waitedMs: Date.now() - start, via: "timeout", url: lastUrl };
        try {
          const u = await raceWithTimeout(tab.url(), Math.min(rem + 250, MAX_SINGLE_OP_MS));
          if (typeof u === "string") lastUrl = u;
          if (typeof u === "string" && u.includes(condition.urlIncludes)) {
            return { ok: true, waitedMs: Date.now() - start, via: "url_match", url: u };
          }
        } catch (error) {
          if (!isTransientNavigationError(error)) throw error;
          if (Date.now() >= deadline) {
            return { ok: false, waitedMs: Date.now() - start, via: "timeout", url: lastUrl };
          }
        }
        const left = deadline - Date.now();
        if (left <= 0) return { ok: false, waitedMs: Date.now() - start, via: "timeout", url: lastUrl };
        await sleepMs(Math.min(left, backoffs[Math.min(step++, backoffs.length - 1)]));
      }
    }

    // 2. 自定义函数断言：在外层用自适应退避轮询调用只读 evaluate（不依赖 unsafe-eval）
    if (typeof condition === "function") {
      const backoffs = [40, 80, 120, 200];
      let step = 0;
      while (true) {
        const rem = deadline - Date.now();
        if (rem <= 0) return { ok: false, waitedMs: Date.now() - start, via: "timeout" };
        try {
          const hit = await raceWithTimeout(
            tab.playwright.evaluate(condition),
            Math.min(rem + 250, MAX_SINGLE_OP_MS),
          );
          if (hit) {
            return { ok: true, waitedMs: Date.now() - start, via: step === 0 ? "immediate" : "fn_poll" };
          }
        } catch (error) {
          if (!isTransientNavigationError(error)) throw error;
          if (Date.now() >= deadline) {
            return { ok: false, waitedMs: Date.now() - start, via: "timeout" };
          }
        }
        const left = deadline - Date.now();
        if (left <= 0) return { ok: false, waitedMs: Date.now() - start, via: "timeout" };
        await sleepMs(Math.min(left, backoffs[Math.min(step++, backoffs.length - 1)]));
      }
    }

    // 3. 字符串或结构化对象：用页面内 MutationObserver 事件唤醒 + 有界兜底（零 eval/new Function，兼容严格 CSP）
    let spec;
    if (typeof condition === "string") {
      spec = { selector: null, text: condition, urlIncludes: null, gone: false, matchUrlToo: true };
    } else if (typeof condition === "object" && condition !== null) {
      spec = {
        selector: condition.selector ?? null,
        text: condition.text ?? null,
        urlIncludes: condition.urlIncludes ?? null,
        gone: Boolean(condition.gone),
        matchUrlToo: false,
      };
    } else {
      throw new TypeError("waitUntil condition must be a string, function, or {selector, text, urlIncludes, gone}");
    }

    const navBackoffs = [50, 100, 200, 400];
    let navRetries = 0;
    while (true) {
      const rem = deadline - Date.now();
      if (rem <= 0) return { ok: false, waitedMs: Date.now() - start, via: "timeout" };
      const sliceMs = Math.min(rem, 4000);
      try {
        const res = await raceWithTimeout(
          tab.playwright.evaluate(
            ([s, budgetMs]) =>
              new Promise((resolve) => {
                const check = () => {
                  try {
                    if (s.urlIncludes && !location.href.includes(s.urlIncludes)) return false;
                    let matched = true;
                    if (s.selector) {
                      const el = document.querySelector(s.selector);
                      if (!el) {
                        matched = false;
                      } else {
                        const style = getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        const visible =
                          style.display !== "none" &&
                          style.visibility !== "hidden" &&
                          (rect.width > 0 || rect.height > 0);
                        matched =
                          visible &&
                          (!s.text || (el.innerText || el.textContent || "").includes(s.text));
                      }
                    } else if (s.text) {
                      const bodyText = document.body ? document.body.innerText : "";
                      matched =
                        bodyText.includes(s.text) ||
                        (s.matchUrlToo && location.href.includes(s.text));
                    }
                    return s.gone ? !matched : matched;
                  } catch {
                    return false;
                  }
                };
                if (check()) return resolve({ ok: true, via: "immediate" });
                let done = false;
                let timer = null;
                const endAt = performance.now() + budgetMs;
                const finish = (ok, via) => {
                  if (done) return;
                  done = true;
                  observer.disconnect();
                  if (timer) clearTimeout(timer);
                  resolve({ ok, via });
                };
                const observer = new MutationObserver(() => {
                  if (check()) finish(true, "mutation_event");
                });
                if (document.documentElement) {
                  observer.observe(document.documentElement, {
                    childList: true,
                    subtree: true,
                    attributes: true,
                    characterData: true,
                  });
                }
                const backoffs = [50, 100, 200];
                let step = 0;
                const poll = () => {
                  if (done) return;
                  if (check()) return finish(true, "fallback_poll");
                  const left = endAt - performance.now();
                  if (left <= 0) return finish(false, "timeout");
                  timer = setTimeout(poll, Math.min(left, backoffs[Math.min(step++, backoffs.length - 1)]));
                };
                timer = setTimeout(poll, Math.min(budgetMs, backoffs[0]));
              }),
            [spec, sliceMs],
          ),
          sliceMs + 500,
        );
        if (res?.ok) {
          return { ok: true, waitedMs: Date.now() - start, via: res.via };
        }
        if (Date.now() >= deadline) {
          return { ok: false, waitedMs: Date.now() - start, via: "timeout" };
        }
      } catch (error) {
        // 跨页跳转瞬间旧上下文销毁、frame detached 或瞬态 CDP timeout（如 Page.getFrameTree），短等后在新页面继续检测
        if (isTransientNavigationError(error)) {
          const left = deadline - Date.now();
          if (left <= 0) {
            return { ok: false, waitedMs: Date.now() - start, via: "timeout" };
          }
          await sleepMs(Math.min(left, navBackoffs[Math.min(navRetries++, navBackoffs.length - 1)]));
          continue;
        }
        throw error;
      }
    }
  };
}
