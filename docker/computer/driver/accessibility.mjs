/** 将原版 Chromium snapshot 转成带身份校验与语义差分的 AX 文本；不加载闭源 WASM。 */
const roleNames = new Map(
  Object.entries({
    RootWebArea: "AXWebArea",
    WebArea: "AXWebArea",
    button: "button",
    link: "link",
    textbox: "text field",
    searchbox: "search text field",
    spinbutton: "stepper",
    slider: "slider",
    combobox: "combo box",
    MenuListPopup: "menu",
    menu: "menu",
    menuitem: "menu item",
    menuitemcheckbox: "menu item",
    menuitemradio: "menu item",
    StaticText: "text",
    InlineTextBox: "text",
    heading: "heading",
    list: "content list",
    checkbox: "checkbox",
    radio: "radio button",
    switch: "switch",
    table: "table",
    grid: "table",
    row: "row",
    cell: "cell",
    gridcell: "cell",
    columnheader: "column header",
    rowheader: "row header",
    image: "image",
    progressbar: "progress indicator",
    separator: "splitter",
    tab: "tab",
    tablist: "tab group",
    tree: "outline",
    treeitem: "row",
    option: "option",
  }),
);
const value = (node, name) => node.properties[name]?.value;
const text = (input) =>
  String(input).replaceAll("\n", "\\n").replaceAll("\t", "\\t");

const DIFF_MIN_NODES = 30;
const DIFF_MAX_CHANGE_RATIO = 0.45;

/** 使用与原版 Qy 完全相同的 UTF-8 长度前缀，避免 iframe 身份碰撞。 */
export function elementIdentity(tabId, node) {
  return [
    String(tabId),
    node.targetID ?? "",
    node.backendDOMNodeID == null ? node.nodeID : String(node.backendDOMNodeID),
  ]
    .map((part) => `${Buffer.byteLength(part)}:${part}`)
    .join("|");
}

/** 文档边界键：跨 tab 或跨页面路径导航时强制回退全量，避免 stale diff。 */
function documentKey(tab) {
  const rawUrl = typeof tab?.url === "string" ? tab.url : "";
  let normalized = rawUrl;
  try {
    const u = new URL(rawUrl);
    normalized = `${u.origin}${u.pathname}`;
  } catch {
    // 非标准 URL（如 about:blank）保持原串。
  }
  return `${tab?.id ?? ""}|${normalized}`;
}

/** 原版只把 settable 的文本/组合框公开为可直接赋值；其他控件使用其动作 API。 */
function isSettable(node) {
  return (
    ["textbox", "searchbox", "combobox"].includes(node.role) &&
    value(node, "settable") === true
  );
}

/** 渲染不含数字 ID 的语义主体，用于节点内容展示与差分比对。 */
function renderNodeBody(node, tab) {
  const role = roleNames.get(node.role) ?? "container";
  const flags = [];
  for (const name of [
    "disabled",
    "focused",
    "selected",
    "required",
    "readonly",
    "multiline",
  ]) {
    if (value(node, name) === true) flags.push(name);
  }
  if (value(node, "expanded") != null)
    flags.push(value(node, "expanded") ? "expanded" : "collapsed");
  if (isSettable(node)) flags.push("settable");
  const parts = [];
  if (node.name) parts.push(`Description: ${text(node.name)}`);
  if (role === "AXWebArea" && tab.url)
    parts.push(`URL: ${text(tab.url.replace(/^https?:\/\//, ""))}`);
  if (node.description) parts.push(`Help: ${text(node.description)}`);
  const current = value(node, "valuetext") ?? node.value;
  if (current != null && current !== "") parts.push(`Value: ${text(current)}`);
  for (const name of [
    "checked",
    "pressed",
    "level",
    "valuemin",
    "valuemax",
    "orientation",
    "placeholder",
  ]) {
    const propVal = value(node, name);
    if (propVal != null) parts.push(`${name}: ${text(propVal)}`);
  }
  if (value(node, "expanded") != null)
    parts.push(
      `Secondary Actions: ${value(node, "expanded") ? "Collapse" : "Expand"}`,
    );
  let detail = parts.join(", ");
  if (parts.length === 1 && parts[0].startsWith("Description: "))
    detail = text(node.name);
  return `${role}${flags.length ? ` (${flags.join(", ")})` : ""}${detail ? ` ${detail}` : ""}`;
}

function buildSemanticDiff(previous, current, warnings) {
  const prevByIdentity = previous.byIdentity;
  const currLines = current.dfsRows;
  const currIdentities = current.byIdentity;
  const changedRowIdx = new Set();
  let changedCount = 0;

  for (let i = 0; i < currLines.length; i++) {
    const row = currLines[i];
    const prevRow = prevByIdentity.get(row.identity);
    if (
      !prevRow ||
      prevRow.body !== row.body ||
      prevRow.parentIdentity !== row.parentIdentity
    ) {
      changedRowIdx.add(i);
      changedCount++;
    }
  }

  const removedIds = [];
  for (const [identity, prevRow] of prevByIdentity.entries()) {
    if (!currIdentities.has(identity)) removedIds.push(prevRow.index);
  }

  const total = currLines.length;
  const changeRatio = (changedCount + removedIds.length) / Math.max(1, total);
  if (changeRatio > DIFF_MAX_CHANGE_RATIO) {
    return null;
  }

  if (changedCount === 0 && removedIds.length === 0) {
    const warnLines = warnings.map((w) => `Warning: ${w}`);
    return {
      text: [
        `[AX-NO-CHANGE total=${total}; all element IDs unchanged]`,
        ...warnLines,
      ].join("\n") + "\n",
      stats: { mode: "no_change", changedCount: 0, removedCount: 0, total, changeRatio: 0 },
    };
  }

  // 为每个变化节点补齐祖先路径，保证模型看得懂所处容器/弹窗层级。
  const keep = new Set(changedRowIdx);
  for (const idx of changedRowIdx) {
    let d = currLines[idx].depth;
    for (let j = idx - 1; j >= 0 && d > 0; j--) {
      if (currLines[j].depth < d) {
        keep.add(j);
        d = currLines[j].depth;
      }
    }
  }

  const out = [
    `[AX-DIFF changed=${changedCount} removed=${removedIds.length} total=${total}; unchanged IDs remain valid, call tab.ax.write("full") if needed]`,
  ];
  let lastKept = -1;
  for (let i = 0; i < currLines.length; i++) {
    if (!keep.has(i)) continue;
    if (lastKept !== -1 && i > lastKept + 1) {
      const skipped = i - lastKept - 1;
      out.push(`${"\t".repeat(Math.max(0, currLines[i].depth - 1))}... (${skipped} unchanged)`);
    }
    const row = currLines[i];
    const marker = changedRowIdx.has(i)
      ? prevByIdentity.has(row.identity)
        ? "~ "
        : "+ "
      : "  ";
    out.push(`${marker}${"\t".repeat(row.depth)}${row.index} ${row.body}`);
    lastKept = i;
  }
  if (removedIds.length > 0) {
    const preview = removedIds.slice(0, 16).join(",");
    out.push(
      `- removed_ids: [${preview}${removedIds.length > 16 ? `, ...+${removedIds.length - 16}` : ""}]`,
    );
  }
  for (const w of warnings) out.push(`Warning: ${w}`);

  return {
    text: out.join("\n") + "\n",
    stats: {
      mode: "diff",
      changedCount,
      removedCount: removedIds.length,
      total,
      changeRatio,
    },
  };
}

export function createAccessibilityCore() {
  const runtime = {};
  class Revision {
    constructor(snapshot, previous, options = {}) {
      this.runtime = runtime;
      this.docKey = documentKey(snapshot.tab);
      const sameDoc = previous != null && previous.docKey === this.docKey;
      const mode = options.mode ?? "auto";
      const diffEnabled =
        process.env.AKASHIC_BU_AX_DIFF !== "0" && options.diff !== false;

      const identities = snapshot.nodes.map((node) =>
        elementIdentity(snapshot.tab.id, node),
      );
      const present = new Set(identities);
      const oldIds = new Map();
      if (previous) {
        for (const entry of previous.entries) {
          if (present.has(entry.identity)) oldIds.set(entry.identity, entry.index);
        }
      }

      // 同文档下采用单调递增 nextIndex，避免已删除节点的数字 ID 被新节点立刻复用导致误点击。
      // 仅在首次或跨文档重置时从 0 重新分配。
      let nextIndex = sameDoc && diffEnabled ? previous.nextIndex : 0;
      const used = new Set(oldIds.values());

      this.entries = snapshot.nodes.map((node, order) => {
        let index = oldIds.get(identities[order]);
        if (index == null) {
          while (used.has(nextIndex)) nextIndex += 1;
          index = nextIndex++;
          used.add(index);
        }
        return {
          index,
          identity: identities[order],
          parentIdentity:
            node.parentIndex >= 0 ? identities[node.parentIndex] : null,
          node,
          body: renderNodeBody(node, snapshot.tab),
        };
      });
      this.nextIndex = nextIndex;
      this.byIdentity = new Map();
      this.byIndex = new Map();
      for (const entry of this.entries) {
        this.byIdentity.set(entry.identity, entry);
        this.byIndex.set(entry.index, entry);
      }

      const children = new Map();
      for (let order = 0; order < this.entries.length; order++) {
        const parent = this.entries[order].node.parentIndex;
        if (!Number.isInteger(parent) || parent < -1 || parent >= order)
          throw new Error("AX snapshot parent must precede its child");
        if (!children.has(parent)) children.set(parent, []);
        children.get(parent).push(order);
      }

      // CDP 按广度返回节点；文本必须按深度遍历，否则缩进会把节点挂到错误父级。
      const stack = (children.get(-1) ?? [])
        .toReversed()
        .map((order) => [order, 0]);
      const lines = [];
      this.dfsRows = [];
      while (stack.length) {
        const [order, depth] = stack.pop();
        const entry = this.entries[order];
        this.dfsRows.push({
          depth,
          index: entry.index,
          identity: entry.identity,
          parentIdentity: entry.parentIdentity,
          body: entry.body,
        });
        lines.push(`${"\t".repeat(depth)}${entry.index} ${entry.body}`);
        for (const child of (children.get(order) ?? []).toReversed())
          stack.push([child, depth + 1]);
      }

      this.fullText =
        lines
          .concat(snapshot.warnings.map((warning) => `Warning: ${warning}`))
          .join("\n") + "\n";

      let diffResult = null;
      if (
        diffEnabled &&
        mode === "auto" &&
        sameDoc &&
        this.entries.length >= DIFF_MIN_NODES
      ) {
        diffResult = buildSemanticDiff(previous, this, snapshot.warnings);
      }

      if (diffResult) {
        this.text = diffResult.text;
        this.stats = diffResult.stats;
      } else {
        this.text = this.fullText;
        this.stats = {
          mode: "full",
          changedCount: this.entries.length,
          removedCount: 0,
          total: this.entries.length,
          changeRatio: 1,
        };
      }
    }
    identityForElement(index) {
      if (!Number.isSafeInteger(index))
        throw new TypeError("Accessibility element ID must be a safe integer");
      return this.byIndex.get(index)?.identity;
    }
    isValueSettableForElement(index) {
      if (!Number.isSafeInteger(index))
        throw new TypeError("Accessibility element ID must be a safe integer");
      const entry = this.byIndex.get(index);
      return entry == null ? undefined : isSettable(entry.node);
    }
  }
  return {
    buildRevision(previous, snapshot, options = {}) {
      if (
        previous != null &&
        (!(previous instanceof Revision) || previous.runtime !== runtime)
      ) {
        throw new TypeError(
          "Previous accessibility revision belongs to another runtime",
        );
      }
      if (
        !snapshot ||
        !Array.isArray(snapshot.nodes) ||
        !snapshot.tab ||
        !Array.isArray(snapshot.warnings)
      ) {
        throw new TypeError("Invalid accessibility snapshot");
      }
      if (!["auto", "full"].includes(options.mode ?? "auto"))
        throw new TypeError(
          "Accessibility rendering mode must be auto or full",
        );
      return new Revision(snapshot, previous, options);
    },
  };
}
