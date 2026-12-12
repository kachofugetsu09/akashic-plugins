export function loadSlot(href: string): Promise<{ default?: unknown }>;
export function retryChunk(href: string, attempt: number): Promise<unknown>;
