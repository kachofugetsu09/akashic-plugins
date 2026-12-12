import { createContext, createElement, useContext, useMemo, type ReactNode } from "react";
import type { WebFactoryReader } from "@akashic/web-ui-v1";

/** 激活结束后再解析一次。列表里的每一行共享同一批组件，挂载期间身份不变。 */
function bind(reader: WebFactoryReader) {
  return {
    reader,
    MarqueeText: reader.get("text.marquee.v1"),
    NavigationRowMenu: reader.get("navigation.rowMenu.v1"),
    SessionStatusMark: reader.get("session.status.v1"),
    SidebarToolbar: reader.get("sidebar.toolbar.v1"),
    SidebarFooter: reader.get("sidebar.footer.v1"),
    SidebarScrollArea: reader.get("sidebar.scroll.v1"),
    SidebarSpaceDock: reader.get("sidebar.spaces.v1"),
    SidebarDisclosure: reader.get("sidebar.disclosure.v1"),
    SidebarBrandCard: reader.get("sidebar.brand.v1"),
    SidebarSearchBar: reader.get("sidebar.search.v1"),
  };
}

const ChatFactories = createContext<ReturnType<typeof bind> | null>(null);

export function ChatFactoryScope({ reader, children }: { reader: WebFactoryReader; children?: ReactNode }) {
  const value = useMemo(() => bind(reader), [reader]);
  return createElement(ChatFactories.Provider, { value }, children);
}

export function useChatFactories() {
  const bindings = useContext(ChatFactories);
  if (!bindings) throw new Error("聊天界面未绑定组件目录");
  return bindings;
}
