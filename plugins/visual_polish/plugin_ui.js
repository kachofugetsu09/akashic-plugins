// 插件面板浮层由宿主按视口写死 left/width（左 12、宽 360），会越过侧栏分隔线。
// 这里只做测量：在打开面板的操作发生时量出侧栏与触发钮的位置，写成根节点上的 CSS 变量，几何由 plugin_ui.css 决定。
// 触发钮不在可见侧栏里（侧栏收起、窄屏抽屉）时撤掉标记，回到宿主默认定位。
const MARK = "vpRail";

const shown = (el) => el.getBoundingClientRect().width > 0;

// 窄屏时桌面侧栏里还藏着一个触发钮：优先取这次操作落在的那个，否则取第一个可见的。
function measure(event) {
  const root = document.documentElement;
  const hit = event?.target instanceof Element ? event.target.closest(".chat-sidebar__panels") : null;
  const trigger = hit ?? [...document.querySelectorAll(".chat-sidebar__panels")].find(shown);
  const rail = trigger?.closest(".chat-sidebar");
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

export function activate() {
  const events = ["pointerdown", "keydown", "pointerup"];
  for (const type of events) document.addEventListener(type, measure, true);
  window.addEventListener("resize", measure);
  measure();
  return () => {
    for (const type of events) document.removeEventListener(type, measure, true);
    window.removeEventListener("resize", measure);
    const root = document.documentElement;
    delete root.dataset[MARK];
    root.style.removeProperty("--vp-panel-left");
    root.style.removeProperty("--vp-panel-width");
  };
}
