// 当前目录和候选目录可同时引用同一份样式。加载成功后才允许渲染。
let active: { link: HTMLLinkElement; ready: Promise<void>; users: number } | undefined;

export async function acquireStyles() {
  if (!active) {
    const link = document.createElement("link");
    link.rel = "stylesheet";
    const url = new URL(/* @vite-ignore */ "./chat-app.css", import.meta.url);
    url.search = new URL(import.meta.url).search;
    link.href = url.href;
    const ready = new Promise<void>((resolve, reject) => {
      link.onload = () => resolve();
      link.onerror = () => reject(new Error(`界面样式加载失败：${url.pathname}`));
    });
    active = { link, ready, users: 0 };
    document.head.append(link);
  }
  const sheet = active;
  sheet.users++;
  const release = () => {
    if (--sheet.users === 0) {
      sheet.link.remove();
      active = undefined;
    }
  };
  try {
    await sheet.ready;
    return release;
  } catch (error) {
    release();
    throw error;
  }
}
