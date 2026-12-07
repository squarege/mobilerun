import React from "react";
import {
  BaseEdge,
  EdgeLabelRenderer,
  getBezierPath,
  type Edge,
  type EdgeProps,
} from "@xyflow/react";

export interface PlusEdgeData extends Record<string, unknown> {
  insertIndex: number;
  canInsert: boolean;
  choice?: "then" | "else";
  taken?: boolean;
  onRequestInsert: (insertIndex: number, anchorX: number, anchorY: number) => void;
}

export type PlusFlowEdge = Edge<PlusEdgeData, "plusEdge">;

export const PlusEdge: React.FC<EdgeProps<PlusFlowEdge>> = ({
  id,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  markerEnd,
  data,
}) => {
  const [edgePath, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    sourcePosition,
    targetX,
    targetY,
    targetPosition,
  });

  return (
    <>
      <BaseEdge
        id={id}
        path={edgePath}
        markerEnd={markerEnd}
        style={{ stroke: data?.taken ? "var(--accent)" : "var(--edge)", strokeWidth: data?.taken ? 2.5 : 1.5 }}
      />
      {data?.choice && (
        <EdgeLabelRenderer>
          <span
            className={`branch-edge-label${data.taken ? " branch-edge-taken" : ""}`}
            style={{ transform: `translate(-50%, -50%) translate(${labelX + (data.choice === "then" ? -18 : 18)}px,${labelY}px)` }}
          >
            {data.choice === "then" ? "满足" : "否则"}
          </span>
        </EdgeLabelRenderer>
      )}
      {data?.canInsert && (
        <EdgeLabelRenderer>
          <div
            style={{
              position: "absolute",
              transform: `translate(-50%, -50%) translate(${labelX}px,${labelY}px)`,
              pointerEvents: "all",
            }}
            className="nodrag nopan"
          >
            <button
              type="button"
              className="edge-plus-btn"
              title="在此处插入步骤"
              aria-label={`在第 ${data.insertIndex + 1} 步前插入步骤`}
              onClick={(evt) => {
                evt.stopPropagation();
                const bounds = evt.currentTarget.getBoundingClientRect();
                data.onRequestInsert(data.insertIndex, bounds.left + bounds.width / 2, bounds.bottom);
              }}
            >
              +
            </button>
          </div>
        </EdgeLabelRenderer>
      )}
    </>
  );
};
