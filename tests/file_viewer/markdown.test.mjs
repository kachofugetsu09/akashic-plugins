import assert from "node:assert/strict";
import test from "node:test";
import { build } from "esbuild";
import { JSDOM } from "jsdom";

const { outputFiles } = await build({
  stdin: {
    contents: `export { renderMarkdownProse } from "./packages/akashic-plugin-kit/src/markdown-prose.ts";
               export { fileMarkdown } from "./plugins/file_viewer/web/src/file-markdown.ts";`,
    resolveDir: process.cwd(),
  },
  bundle: true, write: false, format: "esm", loader: { ".css": "empty" },
});
globalThis.document = new JSDOM("<!doctype html>").window.document;
const { renderMarkdownProse, fileMarkdown } = await import("data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64"));

test("相邻折叠块中的公式与标题", () => {
  const doc = renderMarkdownProse(String.raw`<details><summary>课后复盘</summary>

### 决策

概率 $p(x)$，阈值 $$p^*=\frac{R(x)}{R(x)+C}$$。

</details> <details open> <summary>自检</summary>

$$
\Delta V(x) = \mathbb{E}[R(1)-R(0)]
$$

</details>`, fileMarkdown);
  assert.equal(doc.querySelectorAll("details").length, 2);
  assert.equal(doc.querySelector("details > summary")?.textContent, "课后复盘");
  assert.equal(doc.querySelector("details h3")?.textContent, "决策");
  assert.equal(doc.querySelectorAll("details math").length, 3);
  assert.ok(doc.querySelector("mfrac"));
  assert.ok(doc.querySelector("details[open] math"));
});

test("代码和其他 HTML 保留原文", () => {
  const doc = renderMarkdownProse("`<details>$x$</details>`\n\n<details onclick='bad()'>\n<script>bad()</script>\n\n~~~\n$y$\n~~~", fileMarkdown);
  assert.equal(doc.querySelector("math, details, script, [onclick]"), null);
  assert.equal(doc.querySelector("code").textContent, "<details>$x$</details>");
});
