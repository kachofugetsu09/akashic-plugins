import { useSyncExternalStore } from "react";

// 每份代码只跟踪自己的渲染资源。浏览器会记住已拒绝的模块地址，换代后自然清空。
const failures = new AbortController();

export function reportMissingRenderer(): void {
  failures.abort();
}

function subscribe(notify: () => void) {
  failures.signal.addEventListener("abort", notify);
  return () => failures.signal.removeEventListener("abort", notify);
}

export function useMissingRenderer(): boolean {
  return useSyncExternalStore(subscribe, () => failures.signal.aborted);
}
