import assert from "node:assert/strict";
import test from "node:test";
import { routeFlow } from "../src/flowWires.ts";

const tile = (i) => ({ x: 60, left: 43, top: i * 90, bottom: i * 90 + 34 });
const geometry = (count, labels = {}) => ({ tiles: Array.from({ length: count }, (_, i) => tile(i)), labels, width: 340, append: null, loop: null });
const next = (wires) => wires.filter((w) => w.kind === "next").map((w) => `${w.from}>${w.to}`);

test("the last step of one side never leads into the other side", () => {
  const wires = routeFlow(geometry(6, { "1-then": 150, "1-else": 240 }), [{ index: 1, else_index: 3, join_index: 5 }], []);
  assert.deepEqual(next(wires), ["0>1", "3>4"]);
  const tips = (side) => wires.filter((w) => w.side === side).map((w) => w.head[1]);
  assert.equal(tips("then")[0], tile(2).top - 1);
  assert.equal(tips("else")[0], tile(3).top - 1);
  // Both sides come back between the last branch step and the join step, or onto the join step itself.
  for (const side of ["then", "else"]) assert.ok(tips(side)[1] > tile(4).bottom && tips(side)[1] < tile(5).top);
});

test("a side without steps goes straight to the join", () => {
  const wires = routeFlow(geometry(4, { "0-then": 40, "0-else": 60 }), [{ index: 0, else_index: 1, join_index: 3 }], []);
  const [then] = wires.filter((w) => w.side === "then");
  assert.equal(then.head[1], tile(3).top - 1);
  assert.deepEqual(next(wires), ["1>2"]);
});

test("detours, retries and the scheduler loop are drawn only where they exist", () => {
  const g = { ...geometry(3), loop: { head: { x: 170, left: 24, top: -80, bottom: -20 }, tail: 220 } };
  const kinds = routeFlow(g, [], [null, "skip", "retry"]).map((w) => w.kind);
  assert.deepEqual(kinds, ["next", "next", "next", "skip", "retry", "loop"]);
  assert.deepEqual(routeFlow(geometry(0), [], []), []);
});
