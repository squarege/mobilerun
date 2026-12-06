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
        style={{ stroke: "#94a3b8", strokeWidth: 2 }}
      />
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
              title="在此处插入检查核对或操作步骤"
              onClick={(evt) => {
                evt.stopPropagation();
                data.onRequestInsert(data.insertIndex, evt.clientX, evt.clientY);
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
