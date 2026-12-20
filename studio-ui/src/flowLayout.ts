import type { WorkflowBranch } from "./types";

export const STEP_WIDTH = 320;
export const STEP_HEIGHT = 56;
export const STEP_GAP = 36;
const FORK_GAP = 56;
const JOIN_GAP = 48;
const LANE_OFFSET = (STEP_WIDTH + 40) / 2;
export const BYPASS_OFFSET = STEP_WIDTH / 2 + 24;

export interface FlowLink {
  from: number;
  to: number;
  choice?: "then" | "else";
  insertIndex?: number;
  /** Set when a branch side has no steps: the x of the line that runs around the other side. */
  bypassX?: number;
}

/** `sideWidth(i)` is the room step i needs beside its card for a skip or retry line and its label. */
export function layoutFlow(count: number, branches: WorkflowBranch[], top: number, sideWidth: (index: number) => number) {
  const positions: Array<{ x: number; y: number }> = [];
  const links: FlowLink[] = [];
  let left = STEP_WIDTH / 2;
  let right = STEP_WIDTH / 2;
  let y = top;
  let index = 0;

  const place = (i: number, x: number, atY: number) => {
    positions[i] = { x, y: atY };
    const reach = STEP_WIDTH / 2 + sideWidth(i);
    if (x < 0) left = Math.max(left, -x + reach);
    else right = Math.max(right, x + reach);
  };

  for (const branch of branches) {
    while (index < branch.index) {
      place(index, 0, y);
      links.push({ from: index, to: index + 1, insertIndex: index + 1 });
      y += STEP_HEIGHT + STEP_GAP;
      index++;
    }
    place(branch.index, 0, y);
    const laneTop = y + STEP_HEIGHT + FORK_GAP;
    const thenCount = branch.else_index - branch.index - 1;
    const elseCount = branch.join_index - branch.else_index;
    const both = thenCount > 0 && elseCount > 0;
    const inner = Array.from({ length: thenCount + elseCount }, (_, i) => sideWidth(branch.index + 1 + i));
    const bypassX = BYPASS_OFFSET + Math.max(0, ...inner);

    const drawLane = (from: number, to: number, x: number, choice: "then" | "else") => {
      if (from === to) {
        links.push({ from: branch.index, to: branch.join_index, choice, bypassX });
        right = Math.max(right, bypassX + 32);
        return;
      }
      links.push({ from: branch.index, to: from, choice });
      for (let i = from; i < to; i++) {
        place(i, x, laneTop + (i - from) * (STEP_HEIGHT + STEP_GAP));
        const last = i + 1 === to;
        links.push({ from: i, to: last ? branch.join_index : i + 1, insertIndex: last ? undefined : i + 1 });
      }
    };
    drawLane(branch.index + 1, branch.else_index, both ? -LANE_OFFSET : 0, "then");
    drawLane(branch.else_index, branch.join_index, both ? LANE_OFFSET : 0, "else");
    y = laneTop + Math.max(thenCount, elseCount) * (STEP_HEIGHT + STEP_GAP) - STEP_GAP + JOIN_GAP;
    index = branch.join_index;
  }

  while (index < count) {
    place(index, 0, y);
    if (index + 1 < count) links.push({ from: index, to: index + 1, insertIndex: index + 1 });
    y += STEP_HEIGHT + STEP_GAP;
    index++;
  }
  return { positions, links, left, right, appendPosition: { x: 0, y } };
}
