// 只有既有的插槽目录和内容寻址的重试路径需要在运行时选择 URL。
export function loadSlot(href) {
  const url = new URL(href, location.href);
  const path = url.pathname;
  if (url.origin !== location.origin || !(
    (path === "/api/chat/plugin-ui/asset" && url.searchParams.get("kind") === "module" &&
      /^[a-f0-9]{64}$/.test(url.searchParams.get("sha256"))) ||
    /^\/api\/chat\/plugin-ui\/files\/[^/]+\/[^/]+\/[a-f0-9]{64}\//.test(path)
  )) throw new Error("无效的插槽模块地址");
  return import(/* @vite-ignore */ url.href);
}

export function retryChunk(href, attempt) {
  const url = new URL(href, location.href);
  if (url.origin !== location.origin || !/^\/dashboard\/modules\/[a-f0-9]{64}\/static\/web\/[\w.-]+\.m?js$/.test(url.pathname)) {
    throw new Error("无效的重试分块地址");
  }
  url.searchParams.set("retry", String(attempt));
  return import(/* @vite-ignore */ url.href);
}
