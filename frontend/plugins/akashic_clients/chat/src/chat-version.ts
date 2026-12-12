import { fetchChatJson, type WebShellState, webShellState } from "./web-chat-data";

// 页面版本：挂载入口给出构建时写入的版本；夹具页面没有，不做版本核对。
export let pageBuild: string | null = null;

export function setPageBuild(build: string): void {
  pageBuild = build;
}

const PAGE_BUILD_RETRY_MS = [2_000, 5_000, 15_000];

export function pageBuildOutdated(state: WebShellState): boolean {
  return Boolean(pageBuild && state.build && state.build !== pageBuild);
}

// 服务端升级后旧页面的展示合同或后端代码可能已更新：每次连上都对照页面自带的版本与首次见到的 commit。
// 读取失败（重启中的短暂 503 等）按退避有限重试；live 为假时本次连接已结束，不再重试。
export function checkRuntimeState(onState: (state: WebShellState) => void, live: () => boolean, attempt = 0) {
  void fetchChatJson<unknown>("/api/shell/state").then(webShellState).then((state) => {
    onState(state);
  }).catch(() => {
    const delay = PAGE_BUILD_RETRY_MS[attempt];
    if (delay !== undefined) window.setTimeout(() => { if (live()) checkRuntimeState(onState, live, attempt + 1); }, delay);
  });
}
