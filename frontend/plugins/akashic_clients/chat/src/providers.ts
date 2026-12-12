import { createElement } from "react";
import { ChatFactoryScope } from "./chat-factories";
import type { WebFactoryRegistry, WebFactoryReader } from "@akashic/web-ui-v1";
import type { SpaceFactories } from "@akashic/space-ui-v1";
import type { ModelFactories } from "@akashic/models-ui-v1";
import type { ConversationFactories } from "@akashic/conversation-ui-v1";
export { mountChat } from "./mount";
import { ConversationContentView } from "./conversation-surface";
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


/** 页面和独立夹具共用同一组默认实现，每个目录绑定自己的读取端。 */
export function defaultFactories(reader: WebFactoryReader): SpaceFactories & ModelFactories & ConversationFactories {
  return {
    "space.sidebar.v1": {
      SidebarBrandCard, SidebarDisclosure, SidebarFooter, SidebarScrollArea, SidebarSearchBar,
      SidebarSpaceDock, SidebarToolbar, NavigationRowMenu, SessionStatusMark,
    },
    "space.shell.v1": { ChatSpaceShell, SpaceHeaderActions },
    "model.capsule.v1": (props) => createElement(ModelCapsulePicker, { ...props, Picker: reader.get("model.picker.v1") }),
    "model.picker.v1": ModelPickerBody,
    "conversation.content.v1": (props) => createElement(ChatFactoryScope, { reader }, createElement(ConversationContentView, props)),
  };
}

export function provideComponents(factories: WebFactoryRegistry) {
  const defaults = defaultFactories({ get: factories.get, has: factories.has });
  for (const name of Object.keys(defaults) as (keyof typeof defaults)[]) {
    factories.provide(name, defaults[name]);
  }
}
