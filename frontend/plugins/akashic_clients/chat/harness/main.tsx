import { initializeTheme, startCrossPortThemeSync } from "../../../../../packages/akashic-theme/src/theme-runtime";
import { mountChat } from "../src/mount";
import { ModelCapsulePicker } from "../src/model-capsule-picker";
import type { WebFactories } from "@akashic/web-ui-v1";

// 夹具页面没有外壳：主题由本页自己初始化，宿主接口全部空实现（没有底栏动作、工作台与覆盖层）。
initializeTheme();
startCrossPortThemeSync();
mountChat(document.getElementById("chat")!, {
  activateRailAction() {},
  activateHeaderAction() {},
  reportSession() {},
  reportOverlay() {},
  requestIntent: async () => "unhandled",
}, {
  get<K extends keyof WebFactories>(key: K): WebFactories[K] {
    if (key !== "model.capsule.v1") throw new Error(`夹具未提供 ${key}`);
    return ModelCapsulePicker as WebFactories[K];
  },
});
