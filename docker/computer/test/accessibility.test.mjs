import test from "node:test";
import assert from "node:assert/strict";
import { createAccessibilityCore } from "../driver/accessibility.mjs";

const makeNode = (id, name, parentIndex, role = "button", properties = {}) => ({
  nodeID: String(id),
  backendDOMNodeID: id,
  role,
  name,
  parentIndex,
  properties,
});

function makeLargeSnapshot(count, url = "https://example.com/portal", extraNodes = []) {
  const nodes = [makeNode(1, "Portal", -1, "RootWebArea")];
  for (let i = 0; i < count; i++) {
    nodes.push(makeNode(100 + i, `Item ${i}`, 0, "button"));
  }
  for (const n of extraNodes) nodes.push(n);
  return { tab: { id: 1, url }, warnings: [], nodes };
}

test("AX text preserves tree parents and identities across a changed snapshot", () => {
  const core = createAccessibilityCore();
  const before = {
    tab: { id: 1 },
    warnings: [],
    nodes: [
      makeNode(1, "root", -1),
      makeNode(2, "left", 0),
      makeNode(3, "right", 0),
      makeNode(4, "left child", 1),
    ],
  };
  const first = core.buildRevision(null, before);
  assert.equal(
    first.text,
    "0 button root\n\t1 button left\n\t\t3 button left child\n\t2 button right\n",
  );
  const second = core.buildRevision(first, {
    ...before,
    nodes: [...before.nodes, makeNode(5, "new child", 2)],
  });
  assert.equal(first.identityForElement(3), second.identityForElement(3));
  assert.notEqual(second.identityForElement(4), second.identityForElement(3));
});

test("AX auto mode emits compact semantic diff on large page and preserves unchanged IDs", () => {
  const core = createAccessibilityCore();
  const snap1 = makeLargeSnapshot(60);
  const rev1 = core.buildRevision(null, snap1, { mode: "auto" });
  assert.equal(rev1.stats.mode, "full");

  const snap2 = makeLargeSnapshot(60, "https://example.com/portal", [
    makeNode(9001, "Confirm Renew", 0, "button"),
  ]);
  const rev2 = core.buildRevision(rev1, snap2, { mode: "auto" });
  assert.equal(rev2.stats.mode, "diff");
  assert.match(rev2.text, /^\[AX-DIFF changed=1 removed=0 total=62;/);
  assert.match(rev2.text, /\+ \t61 button Confirm Renew/);
  assert.ok(rev2.text.length < rev1.text.length * 0.2);
  // 旧 ID 映射完整保留
  assert.equal(rev2.identityForElement(10), rev1.identityForElement(10));
});

test("AX monotonic IDs never reuse deleted element index within the same document", () => {
  const core = createAccessibilityCore();
  const snap1 = makeLargeSnapshot(40);
  const rev1 = core.buildRevision(null, snap1, { mode: "auto" });
  const deletedId = rev1.entries[5].index;

  // 删除第 5 个节点并新增一个完全不同的节点
  const nodes2 = snap1.nodes.filter((_, idx) => idx !== 5);
  nodes2.push(makeNode(9999, "Danger Delete", 0, "button"));
  const rev2 = core.buildRevision(rev1, { ...snap1, nodes: nodes2 }, { mode: "auto" });

  assert.equal(rev2.identityForElement(deletedId), undefined);
  const newEntry = rev2.entries.find((e) => e.node.name === "Danger Delete");
  assert.ok(newEntry.index > deletedId);
  assert.match(rev2.text, new RegExp(`removed_ids: \\[${deletedId}\\]`));
});

test("AX auto mode falls back to full tree across navigation or explicit full mode", () => {
  const core = createAccessibilityCore();
  const rev1 = core.buildRevision(null, makeLargeSnapshot(50, "https://example.com/a"), { mode: "auto" });
  const revNav = core.buildRevision(rev1, makeLargeSnapshot(50, "https://example.com/b"), { mode: "auto" });
  assert.equal(revNav.stats.mode, "full");

  const revNoChange = core.buildRevision(revNav, makeLargeSnapshot(50, "https://example.com/b"), { mode: "auto" });
  assert.equal(revNoChange.stats.mode, "no_change");
  assert.match(revNoChange.text, /^\[AX-NO-CHANGE total=51;/);

  const revExplicitFull = core.buildRevision(revNoChange, makeLargeSnapshot(50, "https://example.com/b"), { mode: "full" });
  assert.equal(revExplicitFull.stats.mode, "full");
  assert.equal(revExplicitFull.text, revExplicitFull.fullText);
});
