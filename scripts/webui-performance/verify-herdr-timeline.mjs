/** Node 22.18+ runs the same TypeScript mapper as the Herdr space. */
import assert from "node:assert/strict";
import { toTimeline } from "../../plugins/herdr/web/src/timeline.ts";

const tool = (id, done = true) => ({ id, kind: "tool", tool: { id, name: "read", input: {}, done, result: done ? "ok" : null } });
const turn = n => [{ id: "u" + n, kind: "user", text: "hello" }, tool("t" + n), tool("p" + n),
  { id: "a" + n, kind: "assistant", text: "answer" }];
const project = (items, session = "s", running = false) => {
  const rows = toTimeline(items, session, running);
  const ids = new Set();
  let previous = -1;
  for (const row of rows) {
    assert(row.session_id === session && row.id.startsWith(session + ":"));
    assert(Number.isSafeInteger(row.seq) && row.seq > previous);
    assert(!ids.has(row.id));
    if (row.body.kind === "tool_result") assert(ids.has(row.body.call_ref.message_id));
    ids.add(row.id);
    previous = row.seq;
    Object.freeze(row);
  }
  return rows;
};

for (const n of [1, 1000, 2000]) {
  const items = Array.from({ length: n }, (_, i) => turn(i)).flat();
  const rows = project(items);
  assert.equal(rows.length, 6 * n);
  const append = project([...items, ...turn(n)]);
  const older = [...turn(-1), ...items];
  const prepend = project(older);
  const twice = project([...turn(-2), ...older]);
  rows.forEach((row, i) => {
    assert.equal(append[i], row);
    assert.equal(prepend[i + 6], row);
    assert.equal(twice[i + 12], row);
  });
}

const [user, , parallel, answer] = turn(0);
const pending = project([user, tool("pending", false), parallel, answer], "s", true);
const complete = project([user, tool("pending"), parallel, answer]);
assert.equal(complete[0], pending[0]);
assert.equal(complete[3], pending[2]);
assert.equal(complete[4], pending[3]);
assert.equal(pending.at(-1).body.finish, "continue");
assert.equal(complete.at(-1).body.finish, "complete");

const gap = { kind: "notice", id: "gap", steps: [100, 60, 8, "cursor"], step_count: 2 };
const folded = project([user, gap, parallel, answer]);
const expanded = project([user, tool("one"), tool("two"), parallel, answer]);
assert.equal(folded.at(-1), expanded.at(-1));
assert.equal(folded.at(-2), expanded.at(-2));
project([user, parallel, answer], "other");
assert.equal(project([], "s").length, 0);
assert.equal(project([{ ...user, text: "replacement" }])[0].body.parts[0].value, "replacement");
console.log("Herdr prefix, append, pending, expansion and session identity passed");
