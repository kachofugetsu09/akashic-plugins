// 侧栏人体工学：#2330（新会话图标、侧栏搜索、磁吸拖拽收起）改写成 Core 毛坯页（/basic）的叠加包。
// 只用宿主接口 basic.v1，不替换任何区域：图标经 icons、搜索与收起拉手经区域追加、拖宽手感经行为变换 sidebar.drag，
// 所以能和其它侧栏包共存；登记的东西由宿主按包撤回。
const PEN = `<svg class="se-ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4H7a3 3 0 0 0-3 3v10a3 3 0 0 0 3 3h10a3 3 0 0 0 3-3v-5"/><path d="M17.6 3.6a1.9 1.9 0 0 1 2.8 2.8L13 13.8l-3.6.8.8-3.6z"/></svg>`;
const LENS = `<svg class="se-ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><circle cx="11" cy="11" r="6.5"/><path d="m16 16 4 4"/></svg>`;

const CSS = `
.se-ic { width: 18px; height: 18px; flex: none; vertical-align: -4px; }
.se-find { display: flex; align-items: center; gap: 8px; margin: -4px 8px 8px; }
.se-find .row-btn { margin: 0; width: 100%; color: var(--ink2); }
.se-find kbd { margin-left: auto; font: 11px/1 var(--font); color: var(--muted); }
.se-search { flex: 1; height: 34px; padding: 0 10px; border: 1px solid var(--line); border-radius: 8px; outline: 0; background: var(--raised); }
.se-edge { position: fixed; left: 0; top: 0; bottom: 0; width: 10px; cursor: e-resize; z-index: 4; }
.se-edge:hover { background: linear-gradient(90deg, color-mix(in srgb, var(--accent) 22%, transparent), transparent); }
@media (max-width: 720px) { .se-edge, .se-find kbd { display: none; } }
`;

// 搜索：默认是一行"搜索会话"，点它或 ⌘K/Ctrl+K 原地变成输入框；Esc 先清词再收起。
function search(host) {
  let open = false;
  let box = null;
  const draw = () => {
    if (!box) return;
    box.innerHTML = `<div class="se-find">${open
      ? `<input class="se-search" placeholder="搜索会话" aria-label="搜索会话">`
      : `<button class="row-btn" type="button">${LENS} 搜索会话<kbd>${navigator.platform.includes("Mac") ? "⌘K" : "Ctrl K"}</kbd></button>`}</div>`;
    if (!open) return void (box.querySelector("button").onclick = show);
    const input = box.querySelector("input");
    input.focus();
    input.oninput = () => host.sessions.setFilter(input.value);
    input.onkeydown = (event) => {
      if (event.key !== "Escape") return;
      if (input.value) { input.value = ""; host.sessions.setFilter(""); } else hide();
    };
    input.onblur = () => { if (open && !input.value) hide(); };
  };
  const show = () => { if (host.sidebar.isCollapsed()) host.sidebar.expand(); open = true; draw(); };
  const hide = () => { open = false; host.sessions.setFilter(""); draw(); };
  host.keys.bind("mod+k", show);
  return (el) => { box = el; draw(); return () => { box = null; }; };
}

// 收起后最左缘的拉手：点击或右拖 ≥ 48px 展开。
function edge(el, host) {
  if (!host.sidebar.isCollapsed()) return null;
  const pull = document.createElement("div");
  pull.className = "se-edge";
  pull.title = "展开侧栏";
  let x0 = null;
  pull.onpointerdown = (event) => { x0 = event.clientX; pull.setPointerCapture(event.pointerId); };
  pull.onpointerup = (event) => {
    if (x0 !== null && (event.clientX - x0 >= 48 || Math.abs(event.clientX - x0) < 4)) host.sidebar.expand();
    x0 = null;
  };
  el.append(pull);
  return () => pull.remove();
}

// 拖宽手感：默认宽附近 C1 平滑磁吸（±28px 势阱、±6px 锁定、幂次 1.85）；
// 小于最小宽进入橡皮筋阻尼并淡出预警；越过 0.54×最小宽或快速左甩就收起，否则回弹。
function drag(home) {
  const MIN = 240, WELL = 28, LOCK = 6, POW = 1.85, MAX = 440;
  const magnet = (raw) => {
    const d = raw - home, a = Math.abs(d);
    if (a <= LOCK) return { width: home };
    if (a >= WELL) return { width: raw };
    return { width: home + Math.sign(d) * WELL * Math.pow((a - LOCK) / (WELL - LOCK), POW) };
  };
  return (ctx) => {
    if (ctx.phase === "move") {
      if (ctx.raw >= MIN) return magnet(Math.min(MAX, ctx.raw));
      const over = MIN - ctx.raw, span = MIN * 0.46;
      return { width: MIN - (1 - 1 / (over * 0.55 / span + 1)) * span, opacity: String(1 - 0.5 * Math.min(1, over / span)) };
    }
    if (ctx.raw < MIN * 0.54 || ctx.vx < -0.55) return { collapse: true, restore: home };
    return { width: ctx.raw < MIN ? MIN : ctx.width };
  };
}

export function activate(host) {
  host.styles.add(CSS);
  host.icons.set("newChat", PEN);
  host.regions.append("sidebar.header", search(host), { position: "after" });
  host.regions.append("sidebar.edge", (el) => edge(el, host));
  host.transform.behavior("sidebar.drag", drag(host.sidebar.width()));
}
