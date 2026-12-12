import { createContext, useContext } from "react";
import type { WebFactoryReader } from "@akashic/web-ui-v1";

/** 在挂载边界一次解析，缺失的组件直接交给页面错误处理。 */
export function bindSpaceFactories(reader: WebFactoryReader) {
  return {
    SessionStatusMark: reader.get("session.status.v1"),
    MarqueeText: reader.get("text.marquee.v1"),
    NavigationRowMenu: reader.get("navigation.rowMenu.v1"),
    SidebarBrandCard: reader.get("sidebar.brand.v1"),
    SidebarDisclosure: reader.get("sidebar.disclosure.v1"),
    SidebarFooter: reader.get("sidebar.footer.v1"),
    SidebarScrollArea: reader.get("sidebar.scroll.v1"),
    SidebarSearchBar: reader.get("sidebar.search.v1"),
    SidebarSpaceDock: reader.get("sidebar.spaces.v1"),
    SidebarToolbar: reader.get("sidebar.toolbar.v1"),
    ConversationContent: reader.get("conversation.content.v1"),
    ChatSpaceShell: reader.get("space.shell.v1"),
    SpaceHeaderActions: reader.get("space.actions.v1"),
    ModelCapsulePicker: reader.get("model.capsule.v1"),
    useWorkbenchSplitter: reader.get("workbench.splitter.v1"),
  };
}

type Bindings = ReturnType<typeof bindSpaceFactories>;
export const SpaceFactories = createContext<Bindings | null>(null);

export function useSpaceFactories(): Bindings {
  const factories = useContext(SpaceFactories);
  if (!factories) throw new Error("Herdr 空间缺少界面组件目录");
  return factories;
}
