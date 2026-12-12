import { fetchChatJson, type WebShellState, webShellState } from "./web-chat-data";

const PAGE_BUILD_RETRY_MS = [2_000, 5_000, 15_000];

// 服务端升级后旧页面的展示合同或后端代码可能已更新：每次连上都对照首次见到的 commit。
// 读取失败（重启中的短暂 503 等）按退避有限重试；live 为假时本次连接已结束，不再重试。
export function checkRuntimeState(onState: (state: WebShellState) => void, live: () => boolean, attempt = 0) {
  void fetchChatJson<unknown>("/api/shell/state").then(webShellState).then((state) => {
    onState(state);
  }).catch(() => {
    const delay = PAGE_BUILD_RETRY_MS[attempt];
    if (delay !== undefined) window.setTimeout(() => { if (live()) checkRuntimeState(onState, live, attempt + 1); }, delay);
  });
}
