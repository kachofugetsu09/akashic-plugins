import type { WebFactoryRegistry } from "@akashic/web-ui-v1";
import { mountChat } from "./mount";
import { ConversationContentView } from "./conversation-surface";
import { MarqueeText } from "./marquee-text";
import { NavigationRowMenu } from "./navigation-row-menu";
import { SessionStatusMark } from "./session-status-mark";
import { ModelCapsulePicker, ModelPickerBody } from "./model-capsule-picker";
import {
  ChatSpaceShell, SidebarBrandCard, SidebarDisclosure, SidebarFooter, SidebarScrollArea,
  SidebarSearchBar, SidebarSpaceDock, SidebarToolbar, SpaceHeaderActions, useWorkbenchSplitter,
} from "./space-shell";

// 候选目录与当前目录可以同时引用同一份样式，最后一份目录释放时撤下。
let stylesheet: HTMLLinkElement | undefined;
let users = 0;

export function activate(factories: WebFactoryRegistry) {
  factories.provide("chat.page.v1", (host, link) => mountChat(host, link, factories));
  factories.provide("text.marquee.v1", MarqueeText);
  factories.provide("navigation.rowMenu.v1", NavigationRowMenu);
  factories.provide("session.status.v1", SessionStatusMark);
  factories.provide("sidebar.brand.v1", SidebarBrandCard);
  factories.provide("sidebar.disclosure.v1", SidebarDisclosure);
  factories.provide("sidebar.footer.v1", SidebarFooter);
  factories.provide("sidebar.scroll.v1", SidebarScrollArea);
  factories.provide("sidebar.search.v1", SidebarSearchBar);
  factories.provide("sidebar.spaces.v1", SidebarSpaceDock);
  factories.provide("sidebar.toolbar.v1", SidebarToolbar);
  factories.provide("space.actions.v1", SpaceHeaderActions);
  factories.provide("space.shell.v1", ChatSpaceShell);
  factories.provide("model.capsule.v1", ModelCapsulePicker);
  factories.provide("model.picker.v1", ModelPickerBody);
  factories.provide("workbench.splitter.v1", useWorkbenchSplitter);
  factories.provide("conversation.content.v1", ConversationContentView);

  if (!stylesheet) {
    stylesheet = document.createElement("link");
    stylesheet.rel = "stylesheet";
    const url = new URL(/* @vite-ignore */ "./chat-app.css", import.meta.url);
    url.search = new URL(import.meta.url).search;
    stylesheet.href = url.href;
    document.head.append(stylesheet);
  }
  users++;
  return () => {
    if (--users > 0) return;
    stylesheet?.remove();
    stylesheet = undefined;
  };
}
