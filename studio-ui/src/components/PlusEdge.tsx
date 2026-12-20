import React from "react";
import { BaseEdge, EdgeLabelRenderer, type Edge, type EdgeProps } from "@xyflow/react";
import { Icon } from "./ui";

export interface PlusEdgeData extends Record<string, unknown> {
  insertIndex?: number;
  choice?: "then" | "else";
  /** The run went this way. */
  taken?: boolean;
  /** x of the line that runs around the other branch side. */
  bypassX?: number;
  /** x of the line that returns to the loop head. */
  loopX?: number;
  onRequestInsert?: (insertIndex: number, anchorX: number, anchorY: number) => void;
}

export type PlusFlowEdge = Edge<PlusEdgeData, "plusEdge">;

const FORK = 22;
const JOIN = 22;
const R = 10;

function route(p: EdgeProps<PlusFlowEdge>): { path: string; x: number; y: number } {
  const { sourceX: sx, sourceY: sy, targetX: tx, targetY: ty, data } = p;
  if (data?.loopX != null) {
    const x = data.loopX;
    const low = sy + FORK;
    return {
      path: `M${sx} ${sy}V${low - R}a${R} ${R} 0 0 1 ${-R} ${R}H${x + R}a${R} ${R} 0 0 1 ${-R} ${-R}V${ty + R}a${R} ${R} 0 0 1 ${R} ${-R}H${tx}`,
      x: (sx + x) / 2,
      y: low,
    };
  }
  if (data?.bypassX != null) {
    const x = data.bypassX;
    return {
      path: `M${sx} ${sy}V${sy + FORK - R}a${R} ${R} 0 0 0 ${R} ${R}H${x - R}a${R} ${R} 0 0 1 ${R} ${R}V${ty - JOIN - R}a${R} ${R} 0 0 1 ${-R} ${R}H${tx + R}a${R} ${R} 0 0 0 ${-R} ${R}V${ty}`,
      x: (sx + x) / 2,
      y: sy + FORK,
    };
  }
  if (Math.abs(sx - tx) < 1) {
    return { path: `M${sx} ${sy}V${ty}`, x: sx, y: data?.choice ? sy + 34 : (sy + ty) / 2 };
  }
  const y = data?.choice ? sy + FORK : ty - JOIN;
  const dir = Math.sign(tx - sx);
  const sweep = dir > 0 ? [0, 1] : [1, 0];
  return {
    path: `M${sx} ${sy}V${y - R}a${R} ${R} 0 0 ${sweep[0]} ${dir * R} ${R}H${tx - dir * R}a${R} ${R} 0 0 ${sweep[1]} ${dir * R} ${R}V${ty}`,
    x: (sx + tx) / 2,
    y,
  };
}

export const PlusEdge: React.FC<EdgeProps<PlusFlowEdge>> = (props) => {
  const { id, markerEnd, data } = props;
  const { path, x, y } = route(props);
  const at = { transform: `translate(-50%, -50%) translate(${x}px,${y}px)` };
  const label = data?.choice ? (data.choice === "then" ? "满足" : "否则") : data?.loopX != null ? "下一家" : null;
  const insertIndex = data?.insertIndex;

  return (
    <>
      <BaseEdge id={id} path={path} markerEnd={markerEnd} className={data?.taken ? "edge taken" : "edge"} />
      {label && (
        <EdgeLabelRenderer>
          <span className={`edge-label${data?.taken ? " taken" : ""}`} style={at}>
            {label}
          </span>
        </EdgeLabelRenderer>
      )}
      {insertIndex != null && (
        <EdgeLabelRenderer>
          <button
            type="button"
            className="edge-plus nodrag nopan"
            style={at}
            title="在此处插入步骤"
            aria-label={`在第 ${insertIndex + 1} 步前插入步骤`}
            onClick={(event) => {
              const bounds = event.currentTarget.getBoundingClientRect();
              data?.onRequestInsert?.(insertIndex, bounds.left + bounds.width / 2, bounds.bottom);
            }}
          >
            <Icon name="plus" size={12} />
          </button>
        </EdgeLabelRenderer>
      )}
    </>
  );
};
