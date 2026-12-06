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

const ICONS: Record<string, string> = {
  subflow: "⊞",
  act: "▶",
  assert: "✓",
  risk: "!",
  branch: "◇",
};

export const StepNode: React.FC<NodeProps<StepFlowNode>> = ({ data }) => {
  const { step, selected, previewHit, isJoin, diffState, mode, runEvidence, onSelect } = data;

  let badge: { cls: string; text: string } | null = null;
  let runCls = "";
  if (mode === "run" && runEvidence) {
    if (runEvidence.recovered && runEvidence.status === "VERIFIED") {
      badge = { cls: "rec", text: "🛡 恢复后复核" };
      runCls = "run-verified";
    } else if (runEvidence.status === "SKIPPED") {
      badge = { cls: "skipped", text: "未走此路径" };
      runCls = "run-skipped";
    } else if (runEvidence.branch_taken) {
      badge = { cls: "rec", text: runEvidence.branch_taken === "then" ? "条件满足" : "走否则路径" };
      runCls = "run-verified";
    } else if (runEvidence.status === "VERIFIED") {
      badge = { cls: "pass", text: "✓ PASS" };
      runCls = "run-verified";
    } else if (runEvidence.status === "UNKNOWN_OUTCOME" || runEvidence.status === "BLOCKED") {
      badge = { cls: "risk", text: `⛔ ${runEvidence.failure_code || runEvidence.status}` };
      runCls = "run-blocked";
    } else if (runEvidence.status === "FAILED") {
      badge = { cls: "fail", text: `⚠ ${runEvidence.failure_code || "FAILED"}` };
      runCls = "run-failed";
    }
  } else if (previewHit) {
    badge = { cls: "preview", text: "✦ Agent 拟调整" };
  } else if (diffState === "added") {
    badge = { cls: "pass", text: "+ 新增" };
  } else if (diffState === "modified") {
    badge = { cls: "mod", text: "草稿已改" };
  }

  const footLeft =
    step.node_kind === "assert"
      ? `允许 ${step.expected_values.length} 项${
          step.max_refreshes != null ? ` · 刷新≤${step.max_refreshes}` : ""
        }`
      : step.node_kind === "risk"
        ? "高风险 · 禁自动重试"
        : step.timeout_s != null
          ? `超时 ${step.timeout_s}s`
          : step.node_kind === "branch" ? "条件分支" : step.action_type;

  const pageShort = step.page.includes("/")
    ? step.page.split("/").slice(-1)[0]
    : step.page.split(".").slice(-1)[0] || "";

  return (
    <div
      className={`step-node kind-${step.node_kind} ${selected ? "selected" : ""} ${
        previewHit ? "preview-hit" : ""
      } ${diffState === "modified" && mode === "edit" ? "diff-modified" : ""} ${runCls}`}
      onClick={() => onSelect(step.index)}
    >
      <Handle type="target" position={Position.Top} />
      {badge && <span className={`step-badge ${badge.cls}`}>{badge.text}</span>}
      <div className="step-head">
        <span className="step-icon">{ICONS[step.node_kind] || "•"}</span>
        {isJoin && <span className="step-join">汇合</span>}
        <span className="step-id">
          #{step.index + 1} · {step.step_id}
        </span>
      </div>
      <div className="step-title" title={step.title}>{step.title}</div>
      <div className="step-summary">{step.summary}</div>
      <div className="step-foot">
        <span>{footLeft}</span>
        <span style={{ fontFamily: "var(--mono)" }}>{pageShort}</span>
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
      + 追加检查/步骤
    </button>
  </div>
);
