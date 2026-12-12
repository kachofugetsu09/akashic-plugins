import type { PluginUiDefinition } from "@akashic/chat-ui-v1";

export const definitions = new Map<string, {
  revision: string;
  definition: PluginUiDefinition;
}>();
