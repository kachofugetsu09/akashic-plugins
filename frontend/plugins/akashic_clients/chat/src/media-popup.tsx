import { usage, usageSource } from "./usage-telemetry";
import { measureClick } from "./chat-host";
import { useEffect } from "react";
import { claimActiveMedia, releaseActiveMedia } from "./audio-attachment";
import { chatPortalRoot } from "./chat-layout";

export interface MediaPopupItem {
  url: string;
  kind: "image" | "video";
  label: string;
}

const CLOSE_SVG = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>`;
const DOWNLOAD_SVG = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" x2="12" y1="15" y2="3"/></svg>`;

// 页内看一张图或一段视频：原生 <dialog>，顶部轻工具条给文件名/下载/关闭，点空白或 Esc 关闭。
// 不用新标签：安卓壳的 WebView 不开多窗口，window.open 会把聊天页本身换掉。
export function openMediaPopup(item: MediaPopupItem): void {
  // 1. 弹窗直接挂在 body 上，关掉即移除，不进 React 状态。
  const dialog = document.createElement("dialog");
  dialog.className = "media-popup";
  dialog.setAttribute("aria-label", item.label);

  // 2. 顶部轻工具条：文件名、下载原文件与关闭按钮。
  const bar = document.createElement("header");
  bar.className = "media-popup__bar";
  const title = document.createElement("span");
  title.className = "media-popup__title";
  title.textContent = item.label;
  title.title = item.label;

  const actions = document.createElement("div");
  actions.className = "media-popup__actions";

  const download = document.createElement("a");
  download.className = "media-popup__btn";
  download.href = item.url;
  download.download = item.label || "附件";
  download.setAttribute("aria-label", `下载 ${item.label}`);
  download.title = "下载";
  download.innerHTML = DOWNLOAD_SVG;

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "media-popup__btn";
  closeBtn.setAttribute("aria-label", "关闭预览");
  closeBtn.title = "关闭";
  closeBtn.innerHTML = CLOSE_SVG;
  closeBtn.addEventListener("click", () => dialog.close());

  actions.append(download, closeBtn);
  bar.append(title, actions);

  // 3. 图片按视口等比缩放；视频带原生控件并自动起播，点控件不关闭。
  const stage = document.createElement("div");
  stage.className = "media-popup__stage";
  const media = item.kind === "video" ? document.createElement("video") : document.createElement("img");
  media.className = "media-popup__media";
  media.src = item.url;
  if (media instanceof HTMLVideoElement) {
    media.controls = true;
    media.playsInline = true;
    media.autoplay = true;
    media.addEventListener("play", () => claimActiveMedia(media));
    media.addEventListener("pause", () => releaseActiveMedia(media));
    media.addEventListener("ended", () => releaseActiveMedia(media));
    claimActiveMedia(media);
  } else {
    media.alt = item.label;
  }
  stage.append(media);
  dialog.append(bar, stage);

  // 4. 点击背景关闭（工具条与视频控件除外）；关闭后移除节点，焦点由原生 dialog 还回触发处。
  dialog.addEventListener("click", (event) => {
    const target = event.target;
    if (target instanceof HTMLVideoElement) return;
    if (target instanceof Element && target.closest(".media-popup__bar")) return;
    dialog.close();
  });
  dialog.addEventListener("close", () => {
    if (media instanceof HTMLVideoElement) {
      media.pause();
      releaseActiveMedia(media);
    }
    dialog.remove();
  }, { once: true });
  chatPortalRoot().append(dialog);
  dialog.showModal();
  closeBtn.focus();
}

const REPLY_IMAGE_SCOPE = ".agent-content, .process-markdown";

// 回复正文里的 Markdown 图片（普通 img，不在链接或按钮里）点开同一个弹窗：在文档上委托一次点击。
export function useReplyImagePopup(): void {
  useEffect(() => {
    const onClick = (event: MouseEvent) => {
      const node = event.target;
      if (!(node instanceof HTMLImageElement) || !node.closest(REPLY_IMAGE_SCOPE) || node.closest("a, button, dialog")) return;
      event.preventDefault();
      if (!node.closest("[data-perf]")) measureClick("chat.attachment.open");
      const source = usageSource(node);
      if (source) usage({ ...source, kind: "inspect", action: "attachment_open" });
      openMediaPopup({ url: node.currentSrc || node.src, kind: "image", label: node.alt || "图片" });
    };
    document.addEventListener("click", onClick);
    return () => document.removeEventListener("click", onClick);
  }, []);
}
