import React from "react";
import { Handle, Position, type NodeProps, type Node } from "@xyflow/react";
import type { RunStepEvidence, StepCard } from "../types";

export interface StepNodeData extends Record<string, unknown> {
  step: StepCard;
  selected: boolean;
  previewHit: boolean;
  isJoin?: boolean;
  diffState?: "added" | "modified" | "unchanged";
  mode: "edit" | "run";
  runEvidence?: RunStepEvidence;
  onSelect: (index: number) => void;
}

export type StepFlowNode = Node<StepNodeData, "stepNode">;

export const KIND_LABELS: Record<string, string> = {
  subflow: "子流程",
  act: "操作",
  assert: "检查",
  risk: "高风险",
  branch: "分支",
};

type Badge = { tone: "ok" | "warn" | "danger" | "info" | "muted" | "preview"; text: string };

function badgeFor(data: StepNodeData): { badge: Badge | null; runCls: string } {
  const { mode, runEvidence: ev, previewHit, diffState } = data;
  if (mode === "run" && ev) {
    if (ev.recovered && ev.status === "VERIFIED") return { badge: { tone: "info", text: "恢复后通过" }, runCls: "run-ok" };
    if (ev.status === "SKIPPED") return { badge: { tone: "muted", text: "未经过" }, runCls: "run-skipped" };
    if (ev.branch_taken)
      return {
        badge: { tone: "info", text: ev.branch_taken === "then" ? "走「满足」" : "走「否则」" },
        runCls: "run-ok",
      };
    if (ev.status === "VERIFIED") return { badge: { tone: "ok", text: "通过" }, runCls: "run-ok" };
    if (ev.status === "UNKNOWN_OUTCOME" || ev.status === "BLOCKED")
      return { badge: { tone: "danger", text: ev.failure_code || ev.status }, runCls: "run-blocked" };
    if (ev.status === "FAILED") return { badge: { tone: "warn", text: ev.failure_code || "失败" }, runCls: "run-failed" };
    return { badge: null, runCls: "" };
  }
  if (previewHit) return { badge: { tone: "preview", text: "Agent 拟修改" }, runCls: "" };
  if (diffState === "added") return { badge: { tone: "ok", text: "新增" }, runCls: "" };
  if (diffState === "modified") return { badge: { tone: "warn", text: "已修改" }, runCls: "" };
  return { badge: null, runCls: "" };
}

export const StepNode: React.FC<NodeProps<StepFlowNode>> = ({ data }) => {
  const { step, selected, previewHit, isJoin, diffState, mode, onSelect } = data;
  const { badge, runCls } = badgeFor(data);

  const meta =
    step.node_kind === "assert" && step.expected_values.length > 0
      ? `允许 ${step.expected_values.length} 项${step.max_refreshes != null ? ` · 刷新 ≤${step.max_refreshes}` : ""}`
      : step.node_kind === "risk"
        ? "不可逆 · 禁止自动重试"
        : step.timeout_s != null
          ? `超时 ${step.timeout_s}s`
          : step.action_type;

  const cls = [
    "step",
    `kind-${step.node_kind}`,
    selected && "is-selected",
    previewHit && "is-preview",
    diffState === "modified" && mode === "edit" && "is-modified",
    diffState === "added" && mode === "edit" && "is-added",
    runCls,
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <div
      className={cls}
      role="button"
      tabIndex={-1}
      aria-pressed={selected}
      aria-label={`第 ${step.index + 1} 步 ${step.title}`}
      onClick={() => onSelect(step.index)}
    >
      <Handle type="target" position={Position.Top} />
      <div className="step-row1">
        <span className="step-idx">{String(step.index + 1).padStart(2, "0")}</span>
        <span className="step-title" title={step.title}>
          {step.title}
        </span>
        {badge && <span className={`badge ${badge.tone}`}>{badge.text}</span>}
      </div>
      <div className="step-summary" title={step.summary}>
        {step.summary}
      </div>
      <div className="step-meta">
        <span className="step-kind">{KIND_LABELS[step.node_kind] ?? step.node_kind}</span>
        {isJoin && <span className="step-join">汇合点</span>}
        <span className="step-meta-text">{meta}</span>
      </div>
      <Handle type="source" position={Position.Bottom} />
    </div>
  );
};

export interface AppendNodeData extends Record<string, unknown> {
  onAppend: (x: number, y: number) => void;
}
export type AppendFlowNode = Node<AppendNodeData, "appendNode">;

export const AppendNode: React.FC<NodeProps<AppendFlowNode>> = ({ data }) => (
  <div className="append-node">
    <Handle type="target" position={Position.Top} />
    <button
      type="button"
      className="nodrag nopan"
      onClick={(event) => {
        event.stopPropagation();
        const bounds = event.currentTarget.getBoundingClientRect();
        data.onAppend(bounds.left + bounds.width / 2, bounds.bottom);
      }}
    >
      + 添加步骤
    </button>
  </div>
);
