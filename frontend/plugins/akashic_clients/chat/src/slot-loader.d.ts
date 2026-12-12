declare module "@akashic/chat-ui-v1/loader" {
  export function loadSlot(href: string): Promise<{ default?: unknown }>;
  export function retryChunk(href: string, attempt: number): Promise<unknown>;
}
