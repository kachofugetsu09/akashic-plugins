// COMPAT_V3_BRIDGE 仅在 v3 宿主尚未升级的窗口内挂载原有聊天。
import { mountChat } from "@akashic/chat-app-v1";

export function activate(ctx) {
  return ctx.ui.inject("shell.pages.v1", (pages) => pages.register({
    id: "conversation", label: "对话", route: "", order: 10,
    iconSvg: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M2 3h20v16H6l-4 3Z"/></svg>',
    children: [{ id: "conversation.tools.v2", cardinality: "list" }],
    render(host, _view, props) {
      const actions = props?.railActions ?? [];
      const spaces = props?.spaces;
      const chat = mountChat(host, {
        activateRailAction: (id) => actions.find((entry) => entry.id === id)?.onActivate(),
        activateSpace: (id, geometry) => spaces?.activate?.(id, geometry),
        activateHeaderAction() {}, reportSession() {}, reportOverlay() {},
        requestIntent: async () => "unhandled",
      });
      chat.setRailActions(actions);
      if (spaces?.snapshot) chat.setSpaces(spaces.snapshot());
      return () => chat.dispose();
    },
  }));
}
