import type { WorkflowBranch } from "./types";

export const STEP_WIDTH = 340;
export const STEP_HEIGHT = 78;
export const ROW_HEIGHT = 112;
const LANE_OFFSET = (STEP_WIDTH + 56) / 2;
export const BRANCHED_WIDTH = STEP_WIDTH + LANE_OFFSET * 2;

interface Link {
  from: number;
  to: number;
  choice?: "then" | "else";
  insertIndex?: number;
}

export function layoutFlow(count: number, branches: WorkflowBranch[]) {
  const positions: Array<{ x: number; y: number }> = [];
  const links: Link[] = [];
  let row = 0;
  let index = 0;
  for (const branch of branches) {
    while (index < branch.index) {
      positions[index] = { x: 0, y: row++ * ROW_HEIGHT };
      links.push({ from: index, to: index + 1, insertIndex: index + 1 });
      index++;
    }
    positions[index] = { x: 0, y: row * ROW_HEIGHT };
    const laneStart = ++row;

    const drawLane = (from: number, to: number, x: number, choice: "then" | "else") => {
      links.push({ from: branch.index, to: from < to ? from : branch.join_index, choice });
      for (let i = from; i < to; i++) {
        positions[i] = { x, y: (laneStart + i - from) * ROW_HEIGHT };
        const continues = i + 1 < to;
        links.push({
          from: i,
          to: continues ? i + 1 : branch.join_index,
          insertIndex: continues ? i + 1 : undefined,
        });
      }
    };

    drawLane(index + 1, branch.else_index, -LANE_OFFSET, "then");
    drawLane(branch.else_index, branch.join_index, LANE_OFFSET, "else");
    row += Math.max(branch.else_index - index - 1, branch.join_index - branch.else_index);
    index = branch.join_index;
  }

  while (index < count) {
    positions[index] = { x: 0, y: row++ * ROW_HEIGHT };
    if (index + 1 < count) links.push({ from: index, to: index + 1, insertIndex: index + 1 });
    index++;
  }
  return { positions, links, appendPosition: { x: 0, y: row * ROW_HEIGHT } };
}
