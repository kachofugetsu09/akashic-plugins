import type { WebUiDisposer } from "@akashic/web-ui-v1";

export type Disposer = WebUiDisposer;

export function disposeReverse(disposers: Disposer[]): void {
  for (const dispose of [...disposers].reverse()) {
    try { dispose(); } catch (error) { console.error("[web-host] cleanup failed", error); }
  }
  disposers.length = 0;
}

export function once(dispose: Disposer): Disposer {
  let active = true;
  return () => {
    if (!active) return;
    active = false;
    dispose();
  };
}
