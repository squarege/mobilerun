import React, { useEffect, useRef } from "react";
import { Handle, Position, type NodeProps, type Node } from "@xyflow/react";
import { BYPASS_OFFSET, STEP_HEIGHT, STEP_WIDTH } from "../flowLayout";
import { RISK_NOTE, retryRule, skipRule, viewStep } from "../stepView";
import type { RunStepEvidence, StepCard } from "../types";
import { Icon } from "./ui";

export interface StepNodeData extends Record<string, unknown> {
  step: StepCard;
  selected: boolean;
  previewHit: boolean;
  unsaved: boolean;
  side: "left" | "right";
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

const LINE_X = STEP_WIDTH / 2 + BYPASS_OFFSET;
const NOTE_MAX = 140;

const sideNote = (step: StepCard) => skipRule(step.action) ?? retryRule(step);

/** Room the layout keeps beside a card for its skip or retry line and the words next to it. */
export function noteWidth(step: StepCard): number {
  const text = sideNote(step);
  return text ? BYPASS_OFFSET - STEP_WIDTH / 2 + 10 + Math.min(NOTE_MAX, text.length * 12) : 0;
}

type Status = { tone: "ok" | "warn" | "danger" | "info" | "muted"; text: string; quiet?: boolean };

function statusOf({ mode, runEvidence: ev, previewHit, diffState, unsaved }: StepNodeData): Status | null {
  if (mode === "run") {
    if (!ev) return null;
    if (ev.status === "SKIPPED") return { tone: "muted", text: "未经过" };
    if (ev.recovered && ev.status === "VERIFIED") return { tone: "info", text: "恢复后通过" };
    if (ev.branch_taken) return { tone: "info", text: ev.branch_taken === "then" ? "走「满足」" : "走「否则」" };
    if (ev.status === "VERIFIED") return { tone: "ok", text: "通过", quiet: true };
    if (ev.status === "FAILED") return { tone: "warn", text: ev.failure_code || "失败" };
    if (ev.status === "UNKNOWN_OUTCOME" || ev.status === "BLOCKED") return { tone: "danger", text: ev.failure_code || ev.status };
    return null;
  }
  if (previewHit) return { tone: "info", text: "拟修改" };
  if (unsaved) return { tone: "warn", text: "未保存" };
  if (diffState === "added") return { tone: "ok", text: "新增" };
  if (diffState === "modified") return { tone: "info", text: "已修改" };
  return null;
}

export const StepNode: React.FC<NodeProps<StepFlowNode>> = ({ data }) => {
  const { step, selected, previewHit, side, mode, runEvidence, onSelect } = data;
  const ref = useRef<HTMLButtonElement | null>(null);
  const status = statusOf(data);
  const view = viewStep(step);
  const risky = step.node_kind === "risk";
  const detail = risky ? (view.detail ? `${view.detail} · 不可逆` : RISK_NOTE) : view.detail;
  const skip = skipRule(step.action);
  const note = skip ?? retryRule(step);

  // Arrow keys move the selection; keyboard focus follows when it is already on the canvas.
  useEffect(() => {
    if (selected && document.activeElement?.classList.contains("step")) ref.current?.focus({ preventScroll: true });
  }, [selected]);

  const cls = [
    "step",
    risky && "is-risk",
    selected && "is-selected",
    previewHit && "is-preview",
    mode === "run" && status && `run-${status.tone}`,
    mode === "run" && runEvidence?.status === "SKIPPED" && "is-skipped",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <>
      <Handle type="target" position={Position.Top} />
      <button
        ref={ref}
        type="button"
        className={cls}
        tabIndex={selected ? 0 : -1}
        aria-pressed={selected}
        aria-label={[`第 ${step.index + 1} 步`, KIND_LABELS[step.node_kind], view.title, detail, note, status?.text].filter(Boolean).join("，")}
        onClick={() => onSelect(step.index)}
      >
        <span className="step-idx">{step.index + 1}</span>
        <span className="step-icon">
          <Icon name={view.icon} size={15} />
        </span>
        <span className="step-text">
          <span className="step-title" title={view.title}>{view.title}</span>
          {detail && <span className="step-detail" title={detail}>{detail}</span>}
        </span>
        {status &&
          (status.quiet ? (
            <span className={`step-mark ${status.tone}`}>
              <Icon name="check" size={14} />
            </span>
          ) : (
            <span className={`badge ${status.tone}`}>{status.text}</span>
          ))}
      </button>
      {note && (
        <div className={`step-note ${side}`} aria-hidden="true">
          <svg width={LINE_X + 2} height={STEP_HEIGHT}>
            {skip ? (
              <>
                <path
                  className="skip"
                  d={`M${STEP_WIDTH / 2} -18H${LINE_X - 8}a8 8 0 0 1 8 8V${STEP_HEIGHT + 4}a8 8 0 0 1 -8 8H${STEP_WIDTH / 2 + 8}`}
                />
                <path className="head" d={`M${STEP_WIDTH / 2 + 2} ${STEP_HEIGHT + 12}l7 -4v8z`} />
              </>
            ) : (
              <>
                <path d={`M${STEP_WIDTH} 42H${LINE_X - 8}a8 8 0 0 0 8 -8V22a8 8 0 0 0 -8 -8H${STEP_WIDTH + 8}`} />
                <path className="head" d={`M${STEP_WIDTH + 2} 14l7 -4v8z`} />
              </>
            )}
          </svg>
          <span style={{ maxWidth: NOTE_MAX }}>{note}</span>
        </div>
      )}
      <Handle type="source" position={Position.Bottom} />
    </>
  );
};

export interface AppendNodeData extends Record<string, unknown> {
  onAppend: (x: number, y: number) => void;
}
export type AppendFlowNode = Node<AppendNodeData, "appendNode">;

export const AppendNode: React.FC<NodeProps<AppendFlowNode>> = ({ data }) => (
  <>
    <Handle type="target" position={Position.Top} />
    <button
      type="button"
      className="append-btn nodrag nopan"
      onClick={(event) => {
        const bounds = event.currentTarget.getBoundingClientRect();
        data.onAppend(bounds.left + bounds.width / 2, bounds.bottom);
      }}
    >
      <Icon name="plus" size={14} /> 添加步骤
    </button>
    <Handle type="source" position={Position.Bottom} />
  </>
);

export interface LoopNodeData extends Record<string, unknown> {
  title: string;
  detail: string;
  onOpen: () => void;
}
export type LoopFlowNode = Node<LoopNodeData, "loopNode">;

/** Head of the per-broker loop that the scheduler runs around a whole workflow. */
export const LoopNode: React.FC<NodeProps<LoopFlowNode>> = ({ data }) => (
  <>
    <Handle type="target" position={Position.Left} />
    <button type="button" className="loop-head" title="打开定时计划" onClick={data.onOpen}>
      <Icon name="repeat" size={15} />
      <span className="step-text">
        <span className="step-title">{data.title}</span>
        <span className="step-detail" title={data.detail}>{data.detail}</span>
      </span>
      <Icon name="chevronRight" size={14} />
    </button>
    <Handle type="source" position={Position.Bottom} />
  </>
);
