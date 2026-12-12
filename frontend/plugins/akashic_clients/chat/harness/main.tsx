import { initializeTheme, startCrossPortThemeSync } from "../../../../../packages/akashic-theme/src/theme-runtime";
import { mountChat } from "../src/mount";
import { defaultFactories } from "../src/providers";
import type { WebFactoryReader } from "@akashic/web-ui-v1";

// 夹具页面没有外壳：主题由本页自己初始化，宿主接口全部空实现（没有底栏动作、工作台与覆盖层）。
initializeTheme();
startCrossPortThemeSync();
const reader: WebFactoryReader = { get: (name) => defaults[name], has: (name) => name in defaults };
const defaults = defaultFactories(reader);
mountChat(document.getElementById("chat")!, {
  activateRailAction() {},
  activateHeaderAction() {},
  reportSession() {},
  reportOverlay() {},
  requestIntent: async () => "unhandled",
}, reader);
