import { math, mathHtml } from "micromark-extension-math";
import type { HtmlExtension } from "micromark-util-types";

// 只生成固定的折叠标签，不接受事件、样式或其他 HTML 属性。
const folds: HtmlExtension = {
  exit: {
    htmlTextData(token) {
      const raw = this.sliceSerialize(token);
      const tag = /^<(\/?)(details|summary)\s*>$/i.exec(raw);
      if (tag) this.tag(`<${tag[1]}${tag[2].toLowerCase()}>`);
      else if (/^<details\s+open\s*>$/i.test(raw)) this.tag("<details open>");
      else this.raw(this.encode(raw));
    },
  },
};

export const fileMarkdown = {
  // 行首的 details 也按行内标签解析，保留折叠块内的 Markdown。
  extensions: [math(), { disable: { null: ["htmlFlow"] } }],
  htmlExtensions: [mathHtml({ output: "mathml", trust: false, throwOnError: false, maxSize: 20 }), folds],
};

export function revealHeading(heading: HTMLElement) {
  for (let parent = heading.parentElement; parent; parent = parent.parentElement) {
    if (parent instanceof HTMLDetailsElement) parent.open = true;
  }
  heading.scrollIntoView({ block: "start" });
}
