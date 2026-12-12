import { MarqueeText } from "@akashic/plugin-kit/marquee-text";
import { createContext, useContext } from "react";
import type { WebFactoryReader } from "@akashic/web-ui-v1";

/** 在挂载边界一次解析，缺失的组件直接交给页面错误处理。 */
export function bindSpaceFactories(reader: WebFactoryReader) {
  return {
    MarqueeText,
    ...reader.get("space.sidebar.v1"),
    ...reader.get("space.shell.v1"),
    ConversationContent: reader.get("conversation.content.v1"),
    ModelCapsulePicker: reader.get("model.capsule.v1"),
  };
}

type Bindings = ReturnType<typeof bindSpaceFactories>;
export const SpaceFactories = createContext<Bindings | null>(null);

export function useSpaceFactories(): Bindings {
  const factories = useContext(SpaceFactories);
  if (!factories) throw new Error("Herdr 空间缺少界面组件目录");
  return factories;
}
