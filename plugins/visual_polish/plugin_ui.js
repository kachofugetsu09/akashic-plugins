// 插件面板浮层由宿主按视口写死 left/width（左 12、宽 360），会越过侧栏分隔线。
// 这里只做测量：量出侧栏与触发钮的位置，写成根节点上的 CSS 变量，几何由 plugin_ui.css 决定。
// 触发钮不在可见侧栏里（侧栏收起、窄屏抽屉关闭）时撤掉标记，回到宿主默认定位。
const MARK = "vpRail";
const shown = (el) => el.getBoundingClientRect().width > 0;

// 窄屏时桌面侧栏里还藏着一个触发钮：优先取这次操作落在的那个，否则取第一个可见的。
function measure(event) {
  const root = document.documentElement;
  const hit = event?.target instanceof Element ? event.target.closest(".chat-sidebar__panels") : null;
  const trigger = hit ?? [...document.querySelectorAll(".chat-sidebar__panels")].find(shown);
  const rail = trigger?.closest(".chat-sidebar");
  if (rail) watch(rail);
  const box = rail?.getBoundingClientRect();
  const at = trigger?.getBoundingClientRect();
  if (!box || !at || box.width < 200 || at.width === 0) {
    delete root.dataset[MARK];
    return;
  }
  const inset = Math.max(0, at.left - box.left);
  root.style.setProperty("--vp-panel-left", `${at.left}px`);
  root.style.setProperty("--vp-panel-width", `${box.width - 2 * inset}px`);
  root.dataset[MARK] = "";
}

// 输入在捕获阶段先量一次（面板打开前就位），下一帧布局提交后再补量；侧栏调宽、收起由尺寸观察补量。
let sizes = null;
const watched = new WeakSet();
function watch(rail) {
  if (!sizes || watched.has(rail)) return;
  watched.add(rail);
  sizes.observe(rail);
}

export function activate() {
  const events = ["pointerdown", "keydown", "pointerup"];
  let frame = 0;
  const onInput = (event) => {
    measure(event);
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => measure());
  };
  sizes = new ResizeObserver(() => measure());
  for (const type of events) document.addEventListener(type, onInput, true);
  window.addEventListener("resize", onInput);
  measure();
  return () => {
    for (const type of events) document.removeEventListener(type, onInput, true);
    window.removeEventListener("resize", onInput);
    cancelAnimationFrame(frame);
    sizes?.disconnect();
    sizes = null;
    const root = document.documentElement;
    delete root.dataset[MARK];
    root.style.removeProperty("--vp-panel-left");
    root.style.removeProperty("--vp-panel-width");
  };
}
