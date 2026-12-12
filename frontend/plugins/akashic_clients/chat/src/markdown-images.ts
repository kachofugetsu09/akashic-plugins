import type { ConversationSurfaceState } from "@akashic/conversation-ui-v1";
import { createContext } from "react";

export type MarkdownImages = NonNullable<ConversationSurfaceState["markdownImages"]>;
export const MarkdownImageSource = createContext<MarkdownImages | undefined>(undefined);

/** 两种正文渲染器共用会话的图片读取方式。旧节点退出后迟到的结果不再写入。 */
export function loadMarkdownImage(image: HTMLImageElement, images: MarkdownImages, path: string) {
  let active = true;
  const alt = image.alt || "图片";
  image.alt = alt;
  const failed = () => {
    if (!active) return;
    image.removeAttribute("src");
    image.alt = `${alt}（图片不可用）`;
  };
  image.addEventListener("error", failed);
  void images.load(path).then((url) => {
    if (active) image.src = url;
  }, failed);
  return () => {
    active = false;
    image.removeEventListener("error", failed);
    image.alt = alt;
  };
}
