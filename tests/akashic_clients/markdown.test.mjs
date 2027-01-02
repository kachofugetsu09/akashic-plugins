import assert from "node:assert/strict";
import test from "node:test";
import { build } from "esbuild";
import { JSDOM } from "jsdom";
import { getMarkdown, parseMarkdownToStructure } from "stream-markdown-parser";

const { outputFiles } = await build({
  stdin: {
    resolveDir: "frontend/plugins/akashic_clients/chat/src",
    contents: `export * from "./static-markdown";
      export { configureReadingMarkdown } from "./markdown-reading";`,
  },
  bundle: true, write: false, format: "esm",
});
globalThis.document = new JSDOM("").window.document;
const { renderStaticMarkdown, markdownPlainText, closeStreamingInline, configureReadingMarkdown } =
  await import("data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64"));

const ranges = ["**p50=465~522ms / p90=949~1171ms**", "~118ms~", "10~20 和 30~40"];
const source = [...ranges, "~~正常删除线~~"].join("\n\n");

test("静态、流式末段和纯文本预览保留单波浪号", () => {
  for (const text of [source, closeStreamingInline(source)]) {
    const root = document.createElement("div");
    root.innerHTML = renderStaticMarkdown(text);
    assert.deepEqual([...root.querySelectorAll("del")].map(el => el.textContent), ["正常删除线"]);
    assert.equal(root.querySelector("strong").textContent, ranges[0].slice(2, -2));
    assert.equal(markdownPlainText(text), "p50=465~522ms / p90=949~1171ms ~118ms~ 10~20 和 30~40 正常删除线");
  }
});

test("富文本流式与落定均只将双波浪号解析为删除线", () => {
  const md = configureReadingMarkdown(getMarkdown());
  for (const final of [false, true]) {
    const nodes = parseMarkdownToStructure(source, md, { final });
    assert.deepEqual(nodes.map(p => p.children[0].type), ["strong", "text", "text", "strikethrough"]);
    assert.equal(nodes[0].children[0].children[0].content, ranges[0].slice(2, -2));
    assert.equal(nodes[1].children[0].content, ranges[1]);
    assert.equal(nodes[2].children[0].content, ranges[2]);
    assert.equal(nodes[3].children[0].children[0].content, "正常删除线");
  }
});

test("共用落定解析器时，链接和脚注只引用本条消息", () => {
  const parser = configureReadingMarkdown(getMarkdown());
  const parse = (text, md) => parseMarkdownToStructure(text, md, { final: true });
  const first = "[链接][a] 和脚注[^1]\n\n[a]: https://example.org/a\n\n[^1]: 甲";
  for (const text of [first, "[链接][a] 和脚注[^1]", first.replace("/a", "/b").replace("甲", "乙"), first]) {
    assert.deepEqual(parse(text, parser), parse(text, configureReadingMarkdown(getMarkdown())));
  }
});
