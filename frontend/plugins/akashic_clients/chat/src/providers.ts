import { createElement } from "react";
import { ChatFactoryScope } from "./chat-factories";
import type { WebFactoryRegistry, WebFactoryReader } from "@akashic/web-ui-v1";
import type { SpaceFactories } from "@akashic/space-ui-v1";
import type { ModelFactories } from "@akashic/models-ui-v1";
import type { ConversationFactories } from "@akashic/conversation-ui-v1";
import { mountChat } from "./mount";
import { ConversationContentView } from "./conversation-surface";
import { MarqueeText } from "./marquee-text";
import { NavigationRowMenu } from "./navigation-row-menu";
import { SessionStatusMark } from "./session-status-mark";
import { ModelCapsulePicker, ModelPickerBody } from "./model-capsule-picker";
import { ChatSpaceShell } from "./space-shell";
import {
  SidebarBrandCard,
  SidebarDisclosure,
  SidebarFooter,
  SidebarScrollArea,
  SidebarSearchBar,
  SidebarSpaceDock,
  SidebarToolbar,
} from "./sidebar-primitives";
import { SpaceHeaderActions } from "./space-header";
import { useWorkbenchSplitter } from "./workbench-splitter";

import { acquireStyles } from "./styles";

/** 页面和独立夹具共用同一组默认实现，每个目录绑定自己的读取端。 */
export function defaultFactories(reader: WebFactoryReader): SpaceFactories & ModelFactories & ConversationFactories {
  return {
    "chat.page.v1": (host, link) => mountChat(host, link, reader),
    "text.marquee.v1": MarqueeText,
    "navigation.rowMenu.v1": NavigationRowMenu,
    "session.status.v1": SessionStatusMark,
    "sidebar.brand.v1": SidebarBrandCard,
    "sidebar.disclosure.v1": SidebarDisclosure,
    "sidebar.footer.v1": SidebarFooter,
    "sidebar.scroll.v1": SidebarScrollArea,
    "sidebar.search.v1": SidebarSearchBar,
    "sidebar.spaces.v1": SidebarSpaceDock,
    "sidebar.toolbar.v1": SidebarToolbar,
    "space.actions.v1": SpaceHeaderActions,
    "space.shell.v1": ChatSpaceShell,
    "model.capsule.v1": (props) => createElement(ModelCapsulePicker, { ...props, Picker: reader.get("model.picker.v1") }),
    "model.picker.v1": ModelPickerBody,
    "workbench.splitter.v1": useWorkbenchSplitter,
    "conversation.content.v1": (props) => createElement(ChatFactoryScope, { reader }, createElement(ConversationContentView, props)),
  };
}

export function activate(factories: WebFactoryRegistry) {
  const defaults = defaultFactories({ get: factories.get });
  for (const name of Object.keys(defaults) as (keyof typeof defaults)[]) {
    factories.provide(name, defaults[name]);
  }
  return acquireStyles();
}
