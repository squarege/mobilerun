import type { WorkflowBranch } from "./types";

/** A tile on the track, in px from the track's top left. `x` is its centre. */
export interface Box {
  x: number;
  left: number;
  top: number;
  bottom: number;
}

export interface FlowGeometry {
  tiles: Box[];
  /** Middle of each branch side's label, by `${branch.index}-${side}`. */
  labels: Record<string, number>;
  width: number;
  /** The "add step" tile, when the flow can be edited. */
  append: Box | null;
  /** The card at the head of the scheduler's loop, and the middle of the line that closes it. */
  loop: { head: Box; tail: number } | null;
}

export type Side = "then" | "else";

export interface Wire {
  kind: "next" | "branch" | "skip" | "retry" | "loop" | "append";
  d: string;
  /** Arrow tip, with its turn in degrees from pointing down. */
  head?: [x: number, y: number, turn: number];
  from?: number;
  to?: number;
  branch?: number;
  side?: Side;
}

const [DOWN, LEFT, RIGHT] = [0, 90, -90];
const R = 8;
/** Lines stop short of the tip so they do not show through it. */
const TIP = 6;
/** Column left of a tile where detours run, clear of the step number. */
const DETOUR = 11;

/** Every line of the flow as the engine runs it: order, both ways round a condition, detours and loops. */
export function routeFlow({ tiles, labels, width, append, loop }: FlowGeometry, branches: WorkflowBranch[], rules: Array<"skip" | "retry" | null>): Wire[] {
  const wires: Wire[] = [];
  const drop = (a: Box, b: Box, extra: Partial<Wire>) =>
    wires.push({ kind: "next", d: `M${a.x} ${a.bottom}V${b.top - TIP}`, head: [b.x, b.top - 1, DOWN], ...extra });
  const chain = (from: number, end: number) => {
    for (let i = from; i + 1 < end; i++) drop(tiles[i], tiles[i + 1], { from: i, to: i + 1 });
  };

  if (loop && tiles.length) drop({ ...loop.head, x: tiles[0].x }, tiles[0], {});
  let at = 0;
  for (const b of branches) {
    chain(at, b.index + 1);
    const fork = tiles[b.index];
    const join = tiles[b.join_index];
    const sides: Array<[Side, number, number]> = [["then", b.index + 1, b.else_index], ["else", b.else_index, b.join_index]];
    const split = sides.every(([, first, end]) => first < end);
    for (const [side, first, end] of sides) {
      const tag = { kind: "branch", branch: b.index, side } as const;
      if (first >= end) {
        drop(fork, join, tag);
        continue;
      }
      const enter = tiles[first];
      const leave = tiles[end - 1];
      const y = labels[`${b.index}-${side}`];
      wires.push({
        ...tag,
        d: `M${fork.x} ${fork.bottom}V${y - R}a${R} ${R} 0 0 0 ${R} ${R}H${enter.x - R}a${R} ${R} 0 0 1 ${R} ${R}V${enter.top - TIP}`,
        head: [enter.x, enter.top - 1, DOWN],
      });
      chain(first, end);
      const out = leave.bottom + 16;
      if (split && side === "then") {
        // The other side sits below this one, so go round it on the right instead of through it.
        const edge = width - 5;
        const back = tiles[b.join_index - 1].bottom + 30;
        wires.push({
          ...tag,
          d: `M${leave.x} ${leave.bottom}V${out - R}a${R} ${R} 0 0 0 ${R} ${R}H${edge - R}a${R} ${R} 0 0 1 ${R} ${R}V${back - R}a${R} ${R} 0 0 1 ${-R} ${R}H${join.x + TIP}`,
          head: [join.x + 1, back, LEFT],
        });
      } else if (split) {
        wires.push({
          ...tag,
          d: `M${leave.x} ${leave.bottom}V${out - R}a${R} ${R} 0 0 1 ${-R} ${R}H${join.x + R}a${R} ${R} 0 0 0 ${-R} ${R}V${join.top - TIP}`,
          head: [join.x, join.top - 1, DOWN],
        });
      } else {
        wires.push({
          ...tag,
          d: `M${leave.x} ${leave.bottom}V${out - R}a${R} ${R} 0 0 1 ${-R} ${R}H${join.x + TIP}`,
          head: [join.x + 1, out, LEFT],
        });
      }
    }
    at = b.join_index;
  }
  chain(at, tiles.length);

  tiles.forEach((t, i) => {
    const x = t.left - DETOUR;
    if (rules[i] === "skip") {
      const y = t.bottom + 12;
      wires.push({
        kind: "skip",
        d: `M${t.x} ${t.top - 14}H${x + R}a${R} ${R} 0 0 0 ${-R} ${R}V${y - R}a${R} ${R} 0 0 0 ${R} ${R}H${t.x - TIP - 1}`,
        head: [t.x - 1, y, RIGHT],
      });
    } else if (rules[i] === "retry") {
      const y = (t.top + t.bottom) / 2;
      const r = 5;
      wires.push({
        kind: "retry",
        d: `M${t.left} ${y + 9}H${x + r}a${r} ${r} 0 0 1 ${-r} ${-r}V${y - 9 + r}a${r} ${r} 0 0 1 ${r} ${-r}H${t.left - TIP}`,
        head: [t.left - 1, y - 9, RIGHT],
      });
    }
  });

  const last = append ?? tiles[tiles.length - 1];
  if (append && tiles.length) wires.push({ kind: "append", d: `M${append.x} ${tiles[tiles.length - 1].bottom}V${append.top}` });
  if (loop && last) {
    const y = (loop.head.top + loop.head.bottom) / 2;
    const x = 5;
    wires.push({
      kind: "loop",
      d: `M${last.x} ${last.bottom}V${loop.tail - R}a${R} ${R} 0 0 1 ${-R} ${R}H${x + R}a${R} ${R} 0 0 1 ${-R} ${-R}V${y + R}a${R} ${R} 0 0 1 ${R} ${-R}H${loop.head.left - TIP}`,
      head: [loop.head.left - 1, y, RIGHT],
    });
  }
  return wires;
}
