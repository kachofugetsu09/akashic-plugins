import type { ConversationTabView } from "@akashic/conversation-tools-v2";
import type { WebHostContextV1, WebUiDisposer } from "@akashic/web-ui-v1";
import { ComputerDisplay } from "./display";
import { ClipboardPopover } from "./clipboard";
import { ComputerEvents, type ComputerState } from "./computer-events";
import { canInputDirectly, present, type ActionId, type LinkState, type PanelFacts, type RuntimeState } from "./panel-state";
import { PanelSurface, tabTitle, type NavAction, type Target, type ToolId } from "./panel-view";
import { keysymForKey } from "./remote-input.js";
import "./style.css";

// 这三种连接结果需要用户明确处理，轮询不自动重连。
const SETTLED_LINKS: readonly LinkState[] = ["failed", "stale"];

// 地址栏输入：带协议的地址原样打开；绝对路径当本地文件；像域名、localhost 或 IP 的补上协议；其余当作搜索词。
function addressToUrl(text: string): string {
  const value = text.trim();
  if (/^(https?:\/\/|file:\/\/|about:blank$)/i.test(value)) return value;
  if (value.startsWith("/")) return `file://${value}`;
  if (/^(localhost|\d{1,3}(\.\d{1,3}){3}|\[[0-9a-f:]+\])(:\d+)?([/?#].*)?$/i.test(value)) return `http://${value}`;
  if (!/\s/.test(value) && /^[^/?#]+\.[a-z]{2,}(:\d+)?([/?#].*)?$/i.test(value)) return `https://${value}`;
  return `https://www.google.com/search?q=${encodeURIComponent(value)}`;
}

function targetsEqual(a: readonly Target[], b: readonly Target[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    const x = a[i]!;
    const y = b[i]!;
    if (x.id !== y.id || x.title !== y.title || x.url !== y.url || x.favicon !== y.favicon
      || x.anonymous !== y.anonymous || x.agent !== y.agent || x.operating !== y.operating
      || x.inFlight !== y.inFlight || x.action !== y.action || x.turn !== y.turn
      || x.front !== y.front || Boolean(x.frozen) !== Boolean(y.frozen)) {
      return false;
    }
  }
  return true;
}

/** 控制器：采集事实、维持连接、执行动作。呈现规则在 panel-state，DOM 在 panel-view。 */
function renderComputer(ctx: WebHostContextV1, host: HTMLElement, rawView: unknown): WebUiDisposer {
  const view = rawView as ConversationTabView;
  if (!view || typeof view.active !== "boolean" || typeof view.onActiveChange !== "function"
    || typeof view.requestAttention !== "function") throw new Error("Computer 缺少 conversation.tools.v2 view");
  const surface = new PanelSurface(id => void perform(id), id => {
    for (const turn of turns) manualTurns.add(turn);
    follow = "";
    void select(id);
  }, id => void tool(id), (action, value) => void navigate(action, value));
  const screen = surface.screen;
  const clipboard = new ClipboardPopover(surface.clipboardToggle, { paste: text => paste(text) });
  surface.stage.append(clipboard.element);
  host.replaceChildren(surface.root);

  let targets: Target[] = [];
  // 正在画面里的标签；以状态流里的 front 为准，点击切换时先乐观更新。
  let selected = "";
  // 跟随 Agent：它新开标签时画面切过去；你手动选过标签后本轮不再跟随，Agent 开始新一轮时恢复。
  const manualTurns = new Set<string>();
  let turns: readonly string[] = [];
  let known = new Set<string>();
  let receivedTargets = false;
  // 正在切换的标签；请求结束前状态流里的旧 front 不覆盖它。
  let showing = "";
  let selectSeq = 0;
  let latestServerFront = "";
  let controlActive = false;
  // Agent 新开、还没切过去的标签：面板收起或还没连上时先记下，连上后再切（自动展开时就是这种情况）。
  let follow = "";
  let runtime: RuntimeState = "loading";
  let runtimeError = "";
  let wakeError = "";
  let wakeRequested = false;
  let restartRequested = false;
  // 人工打开面板时还没收到首个状态，等状态到达后再决定是否唤醒。
  let wakeOnState = false;
  let statusError = "";
  let link: LinkState = "idle";
  let linkError = "";
  let agentActive = false;
  let agentBusy = false;
  // 当前键鼠是否送到浏览器：只有 Agent 正在执行一步时不送。
  let inputOn = false;
  let active = view.active;
  let disposed = false;
  let lastNotice: number | null = null;
  let display: ComputerDisplay | null = null;
  let retry = 0;
  let attempt = 0;
  const events = new ComputerEvents(ctx);
  const held = new Map<string, number>();

  function facts(): PanelFacts {
    const target = targets.find(item => item.id === selected);
    const bgInFlight = targets.find(item => item.operating && item.inFlight && item.id !== selected);
    const bgOp = bgInFlight ?? targets.find(item => item.operating && item.id !== selected);
    // 若当前页只是 600ms 视觉尾部、而后台标签已有真实在途动作，优先让在途后台动作主导状态与跳转提示。
    const frontOperating = Boolean(target?.operating && (target.inFlight || !bgInFlight));
    return {
      runtime,
      runtimeError: runtimeError || wakeError,
      link,
      linkError,
      agentActive,
      agentBusy,
      frontOperating,
      frontAction: frontOperating ? (target?.action ?? "") : "",
      backgroundOperating: bgOp ? { id: bgOp.id, title: tabTitle(bgOp), action: bgOp.action } : null,
      anonymous: target?.anonymous ?? false,
      wakeRequested,
      restartRequested,
      statusError,
    };
  }

  function update() {
    if (disposed) return;
    const current = facts();
    surface.render(present(current));
    const next = active && canInputDirectly(current);
    // 输入权限收回前先松开按住的键，避免远端留下按下状态。
    if (inputOn && !next) releaseKeys();
    inputOn = next;
    display?.setInput(inputOn);
    // 地址栏和标签操作在网关排队到 Agent 这一步之后，不随单步闪烁。
    surface.renderNav(runtime === "ready");
  }

  function releaseKeys() {
    for (const [code, keysym] of held) display?.sendKey(keysym, code, false);
    held.clear();
  }

  function disconnect() {
    attempt++;
    releaseKeys();
    display?.disconnect();
    display = null;
  }

  function markStale() {
    events.close();
    window.clearTimeout(retry);
    disconnect();
    link = "stale";
    update();
  }

  function handlePanelShortcut(event: KeyboardEvent): boolean {
    if (event.type !== "keydown" || event.defaultPrevented || event.isComposing) return false;
    const mod = event.ctrlKey || event.metaKey;
    const lower = event.key.toLowerCase();
    const target = event.target as HTMLElement | null;
    const isEditable = target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement || Boolean(target?.isContentEditable);

    // Ctrl/Cmd+L 聚焦地址栏；Ctrl/Cmd+Shift+A 打开全部标签页切换器（同 Chrome）。
    if (mod && !event.shiftKey && !event.altKey && lower === "l") {
      event.preventDefault();
      event.stopPropagation();
      releaseKeys();
      surface.focusAddress();
      return true;
    }
    if (mod && event.shiftKey && !event.altKey && lower === "a") {
      event.preventDefault();
      event.stopPropagation();
      if (!event.repeat) {
        releaseKeys();
        surface.toggleSwitcher();
      }
      return true;
    }
    // Ctrl/Cmd+R 或 F5 刷新远端标签；即使 Agent 暂时忙碌也先拦住宿主页默认刷新。
    if ((mod && !event.shiftKey && !event.altKey && lower === "r")
      || (!mod && !event.shiftKey && !event.altKey && event.key === "F5")) {
      event.preventDefault();
      event.stopPropagation();
      if (!event.repeat && runtime === "ready") {
        releaseKeys();
        void navigate("reload");
      }
      return true;
    }
    // Ctrl/Cmd+T 新建标签走面板。
    if (mod && !event.shiftKey && !event.altKey && lower === "t") {
      event.preventDefault();
      event.stopPropagation();
      if (!event.repeat && runtime === "ready") {
        releaseKeys();
        void navigate("open");
      }
      return true;
    }
    // Alt+← / Alt+→ 走远端后退/前进，和本地 Chrome 一致（编辑框内不拦截）。
    if (!isEditable && event.altKey && !mod && !event.shiftKey && (event.key === "ArrowLeft" || event.key === "ArrowRight")) {
      event.preventDefault();
      event.stopPropagation();
      if (!event.repeat && runtime === "ready") {
        releaseKeys();
        void navigate(event.key === "ArrowLeft" ? "back" : "forward");
      }
      return true;
    }
    return false;
  }

  function inputKey(event: KeyboardEvent) {
    if (handlePanelShortcut(event)) return;
    if (!inputOn) return;
    const mod = event.ctrlKey || event.metaKey;
    const lower = event.key.toLowerCase();
    if (event.type === "keydown" && mod && lower === "v") {
      const clip = navigator.clipboard;
      if (!clip?.readText) {
        clipboard.report("当前非安全上下文无法读取本机剪贴板，请点工具栏“剪贴板”手动粘贴");
        return;
      }
      event.preventDefault();
      releaseKeys();
      void clip.readText().then(paste).catch(error => clipboard.report(String(error)));
      return;
    }
    event.preventDefault();
    const keysym = keysymForKey(event.key, event.code);
    if (keysym == null) return;
    if (event.type === "keydown") held.set(event.code, keysym);
    else held.delete(event.code);
    display?.sendKey(keysym, event.code, event.type === "keydown");
  }

  async function paste(value: string) {
    if (!inputOn || !display) throw new Error("Agent 正在执行一步，稍后再粘贴");
    await display.clipboardPasteFrom(value);
    display.sendKey(0xffe3, "ControlLeft", true);
    display.sendKey(0x76, "KeyV", true);
    display.sendKey(0x76, "KeyV", false);
    display.sendKey(0xffe3, "ControlLeft", false);
  }

  function connect() {
    if (!active || runtime !== "ready" || disposed || SETTLED_LINKS.includes(link)) return;
    disconnect();
    link = "connecting";
    const current = ++attempt;
    const next = new ComputerDisplay(screen, ctx, { keydown: inputKey, keyup: inputKey,
      blur: releaseKeys, paste: event => {
        event.preventDefault();
        void paste(event.clipboardData?.getData("text/plain") ?? "").catch(error => clipboard.report(String(error)));
      } }, events);
    display = next;
    next.addEventListener("connect", () => {
      if (attempt !== current) return;
      link = "connected";
      followAgent();
      update();
    });
    next.addEventListener("clipboard", event => clipboard.receive((event as CustomEvent<{ text: string }>).detail.text));
    next.addEventListener("error", event => {
      if (attempt !== current) return;
      link = "failed";
      linkError = (event as CustomEvent<{ reason: string }>).detail.reason;
      update();
    });
    // 画面同一时刻只给一个窗口：被别的窗口接走后不自动抢回，避免两边来回顶替。
    next.addEventListener("superseded", () => {
      if (attempt !== current) return;
      link = "failed";
      linkError = "另一个窗口正在看这个浏览器。点“重新连接”在这里继续看。";
      update();
    });
    next.addEventListener("stale", () => {
      if (attempt === current) markStale();
    });
    next.addEventListener("disconnect", () => {
      if (attempt !== current) return;
      display = null;
      if (!SETTLED_LINKS.includes(link)) link = "lost";
      update();
      // 画面断开不会带来新的状态事件，自己隔一秒重连。
      window.clearTimeout(retry);
      retry = window.setTimeout(() => { if (link === "lost") connect(); }, 1000);
    });
    update();
  }

  // 地址栏、前进后退、新开、关闭和批量清理标签：网关等 Agent 做完当前这一步再执行。
  async function navigate(action: NavAction, value = "") {
    const isCleanup = action === "cleanup-idle" || action === "cleanup-others";
    const path = action === "open" ? "open" : action === "close" ? "close" : isCleanup ? "cleanup" : "navigate";
    const body = action === "open" ? {}
      : action === "close" ? { target: value }
        : isCleanup ? { mode: action === "cleanup-others" ? "others" : "idle" }
          : { target: selected, action, ...(action === "go" ? { url: addressToUrl(value) } : {}) };
    const openSeq = action === "open" ? ++selectSeq : 0;
    const preServerFront = latestServerFront;
    if (action === "open") {
      follow = "";
      showing = "__open__";
    }
    try {
      const response = await ctx.http.request(`/api/dashboard/computer/${path}`, {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
      if (!response.ok) {
        const detail = await response.json().then((data: { detail?: unknown }) => data.detail, () => undefined);
        throw new Error(typeof detail === "string" && detail ? detail : `操作失败（${response.status}）`);
      }
      if (isCleanup) {
        const { closed = 0 } = await response.json() as { closed?: number };
        surface.notify(closed > 0 ? `已清理 ${closed} 个标签页` : "没有可清理的多余标签页");
        return;
      }
      // 新开的标签立即选中并聚焦地址栏，像本地浏览器的 Ctrl+T；若等待期间用户已手动切去别页，则不抢焦点。
      if (action === "open") {
        const { target } = await response.json() as { target?: string };
        if (openSeq === selectSeq) {
          if (target) {
            selected = target;
            events.clearCursor();
            display?.clearCursor();
            surface.renderTargets(targets, selected);
            update();
          }
          surface.focusAddress();
        }
      }
    } catch (error) {
      surface.notify(error instanceof Error ? error.message : String(error));
    } finally {
      if (action === "open" && openSeq === selectSeq && showing === "__open__") {
        showing = "";
        if (latestServerFront && latestServerFront !== preServerFront && latestServerFront !== selected
          && targets.some(item => item.id === latestServerFront)) {
          selected = latestServerFront;
          surface.renderTargets(targets, selected);
          update();
        }
      }
    }
  }

  // 切换标签只把它提到屏幕最前，画面连接不动；快速连点以最后一次为准，点当前已选中标签也会重新同步一次。
  async function select(id: string) {
    if (showing === id) return;
    const seq = ++selectSeq;
    const previous = selected;
    const preServerFront = latestServerFront;
    const changed = id !== selected;
    selected = id;
    showing = id;
    if (changed) {
      events.clearCursor();
      display?.clearCursor();
      surface.renderTargets(targets, selected);
      update();
    }
    try {
      const response = await ctx.http.request("/api/dashboard/computer/show", {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ target: id }) });
      if (!response.ok) throw new Error(`切换失败（${response.status}）`);
    } catch (error) {
      if (seq === selectSeq) {
        if (changed) {
          selected = latestServerFront || previous;
          surface.renderTargets(targets, selected);
          update();
        }
        surface.notify(error instanceof Error ? error.message : String(error));
      }
    } finally {
      if (seq === selectSeq && showing === id) {
        showing = "";
        // 请求期间若服务端已推进到另一新前台（例如 OAuth 弹窗），立即与之对齐。
        if (latestServerFront && latestServerFront !== preServerFront && latestServerFront !== selected
          && targets.some(item => item.id === latestServerFront)) {
          selected = latestServerFront;
          surface.renderTargets(targets, selected);
          update();
        }
      }
    }
  }

  async function perform(id: ActionId) {
    // 1. 重连：被别的窗口顶掉或连接失败后，由人明确点重新连接。
    if (id === "reconnect") {
      link = "idle";
      connect();
    } else if (id === "reload") ctx.navigation.request("catalog", () => location.reload());
    else if (id === "jump-agent") {
      // 单次切过去看，不改写用户本轮的手动切换偏好；优先跳去真正在途操作的标签。
      const op = targets.find(item => item.operating && item.inFlight && item.id !== selected)
        ?? targets.find(item => item.operating && item.id !== selected)
        ?? targets.find(item => item.operating);
      if (op) void select(op.id);
    } else if (id === "copy-error") await navigator.clipboard.writeText(runtimeError || wakeError);
    else if (id === "restart") {
      // 3. 重启同样是长请求；失败时后端回到 failed 并带上原因，由状态流呈现。
      restartRequested = true;
      wakeError = "";
      update();
      try {
        const response = await ctx.http.request("/api/dashboard/computer/restart", { method: "POST" });
        if (!response.ok) wakeError = `重启请求失败（${response.status}）`;
      } catch (error) { wakeError = String(error); }
      restartRequested = false;
      update();
    } else if (id === "wake") {
      // 2. 唤醒是长请求；期间轮询会看到 starting，失败原因留在本地直到下次尝试。
      wakeRequested = true;
      wakeError = "";
      update();
      try {
        const response = await ctx.http.request("/api/dashboard/computer/wake", { method: "POST" });
        if (!response.ok) wakeError = `唤醒请求失败（${response.status}）`;
      } catch (error) { wakeError = String(error); }
      wakeRequested = false;
      update();
    }
  }

  // 状态流的每个快照：只观察；休眠需明确唤醒，通知不修改面板和观看目标。
  function apply(state: ComputerState) {
    statusError = "";
    runtime = state.browser.state as RuntimeState;
    runtimeError = state.browser.error;
    if (wakeOnState) { wakeOnState = false; wakeIfSleeping(); }
    agentActive = state.active;
    agentBusy = state.busy;
    controlActive = state.control;
    turns = state.turns;
    if ((lastNotice !== null && lastNotice !== state.noticeId) || (lastNotice === null && state.active))
      view.requestAttention(`computer:${state.noticeId}`);
    lastNotice = state.noticeId;
    // Agent 在当前会话里用浏览器：桌面端展开面板，每轮最多一次，你关掉后这一轮不再弹出。
    const mine = state.active ? state.turns.find(turn => (JSON.parse(turn) as unknown[])[0] === view.session) : undefined;
    if (mine) view.reveal(`computer:${mine}`);
    latestServerFront = state.targets.find(target => target.front)?.id ?? "";
    const front = showing || (latestServerFront || selected);
    const opened = state.targets.filter(target => target.agent && !known.has(target.id)).at(-1);
    const first = !receivedTargets;
    receivedTargets = true;
    known = new Set(state.targets.filter(target => target.agent).map(target => target.id));
    if (!targetsEqual(targets, state.targets) || front !== selected) {
      targets = state.targets;
      selected = front;
      surface.renderTargets(targets, selected);
    }
    const openedSession = opened?.turn ? (() => {
      try { return (JSON.parse(opened.turn) as unknown[])[0]; } catch { return null; }
    })() : null;
    if (opened?.turn && openedSession === view.session && !manualTurns.has(opened.turn) && !state.control && !first) {
      follow = opened.id;
    }
    followAgent();
    if (runtime !== "ready") {
      if (display) disconnect();
      if (link !== "stale") link = "idle";
    } else if (active && !display) connect();
    update();
  }

  function followAgent() {
    if (!follow || !active || link !== "connected") return;
    if (controlActive) {
      follow = "";
      return;
    }
    const id = follow;
    follow = "";
    const target = targets.find(item => item.id === id);
    if (!target || (target.turn && manualTurns.has(target.turn))) return;
    if (id !== selected) void select(id);
  }

  events.addEventListener("state", event => apply((event as CustomEvent<ComputerState>).detail));
  // 读取失败与画面连接无关：不改写 link，已确定的 stale 等终态保持不变。
  events.addEventListener("error", event => {
    statusError = (event as CustomEvent<string>).detail;
    update();
  });
  events.addEventListener("stale", markStale);

  // 头部工具：都只读当前画面或地址，不改变连接。
  async function tool(id: ToolId) {
    const url = targets.find(item => item.id === selected)?.url ?? "";
    try {
      if (id === "fullscreen")
        await (document.fullscreenElement ? document.exitFullscreen() : surface.root.requestFullscreen());
      else if (id === "open-url") window.open(url, "_blank", "noopener");
      else if (id === "copy-url") {
        const clip = navigator.clipboard;
        if (!clip?.writeText) {
          surface.focusAddress();
          surface.notify("无法直接写入剪贴板，已选中地址栏可按 Ctrl+C 复制");
          return;
        }
        try {
          await clip.writeText(url);
          surface.notify("已复制链接");
        } catch {
          surface.focusAddress();
          surface.notify("无法直接写入剪贴板，已选中地址栏可按 Ctrl+C 复制");
        }
      } else if (id === "shot") {
        if (!display || link !== "connected") throw new Error("画面还没连上");
        save(await display.snapshot());
        surface.notify("截图已保存");
      }
    } catch (error) { surface.notify(`${id === "shot" ? "截图" : "操作"}失败：${error instanceof Error ? error.message : String(error)}`); }
  }

  function save(blob: Blob) {
    const link = document.createElement("a");
    const stamp = new Date().toISOString().slice(0, 19).replace(/[-:]/g, "").replace("T", "-");
    link.href = URL.createObjectURL(blob);
    link.download = `computer-${stamp}.${blob.type === "image/jpeg" ? "jpg" : blob.type === "image/webp" ? "webp" : "png"}`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }

  surface.root.addEventListener("keydown", event => { handlePanelShortcut(event); });
  screen.addEventListener("keydown", inputKey, true);
  screen.addEventListener("keyup", inputKey, true);
  // Agent 正在执行一步时点画面不会有效果：闪一下状态胶囊，说明它马上做完。
  screen.addEventListener("pointerdown", () => { if (!inputOn && link === "connected") surface.nudge(); });
  // 0084：人工打开面板唤醒一次。注册时的首次回调只报告现状，不算打开；
  // 之后保持打开不会再次唤醒，休眠后由用户点"唤醒浏览器"。
  function wakeIfSleeping() {
    if (runtime === "loading") wakeOnState = true;
    else if (runtime === "sleeping" && !runtimeError && !wakeError && !wakeRequested) void perform("wake");
  }

  const HIDDEN_RELEASE_DELAY_MS = 30_000;
  let hideTimer = 0;

  function cancelHideRelease() {
    if (hideTimer) {
      window.clearTimeout(hideTimer);
      hideTimer = 0;
    }
  }

  function scheduleHideRelease() {
    cancelHideRelease();
    hideTimer = window.setTimeout(() => {
      hideTimer = 0;
      if (active || disposed) return;
      disconnect();
      link = SETTLED_LINKS.includes(link) ? link : "idle";
      update();
    }, HIDDEN_RELEASE_DELAY_MS);
  }

  let registered = false;
  const stopActive = view.onActiveChange(value => {
    const opened = registered && value && !active;
    active = value;
    if (!active) {
      wakeOnState = false;
      releaseKeys();
      inputOn = false;
      display?.setInput(false);
      // 仅对已连上的画面保留 30s 宽限期；尚未就绪的 connecting 连接立即取消，避免后台完成握手顶掉其他前台窗口。
      if (display && link === "connected") scheduleHideRelease();
      else {
        cancelHideRelease();
        disconnect();
        link = SETTLED_LINKS.includes(link) ? link : "idle";
      }
    } else {
      cancelHideRelease();
      if (!display) connect();
      else followAgent();
    }
    update();
    if (opened) wakeIfSleeping();
  });
  registered = true;
  update();
  return () => {
    disposed = true;
    cancelHideRelease();
    events.close();
    window.clearTimeout(retry);
    stopActive();
    disconnect();
    surface.destroy();
    host.replaceChildren();
  };
}

export function activate(ctx: WebHostContextV1): WebUiDisposer {
  return ctx.ui.inject("conversation.tools.v2", mount => mount.register({
    id: "computer", label: "浏览器", order: 10, hint: "带你登录态的浏览器，Agent 和你都能用", background: true,
    icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg>',
    render(host, _entryView, props) { return renderComputer(ctx, host, props); },
  }));
}
