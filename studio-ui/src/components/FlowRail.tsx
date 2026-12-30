import { Fragment, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { routeFlow, type Box, type FlowGeometry, type Wire } from "../flowWires";
import { isOpenStep, recoveredText, runStatusLabel } from "../runs";
import { RISK_NOTE, retryRule, skipRule, viewStep } from "../stepView";
import type { RunStepEvidence, SemanticDiff, StepCard, WorkflowBranch } from "../types";
import type { StepEdits } from "./StepPanel";
import { Icon, useReorder } from "./ui";

export const KIND_LABELS: Record<string, string> = {
  subflow: "子流程",
  act: "操作",
  assert: "检查",
  risk: "高风险",
  branch: "分支",
};

interface FlowRailProps {
  steps: StepCard[];
  branches: WorkflowBranch[];
  selected: number | null;
  onSelect: (index: number) => void;
  mode: "edit" | "run";
  /** Insert and reorder controls are offered. */
  editable: boolean;
  /** The shown run is still going. */
  live: boolean;
  evidence: Map<number, RunStepEvidence>;
  previewHits: Set<number>;
  edits: StepEdits;
  diff: SemanticDiff | null;
  loop: { title: string; detail: string } | null;
  onOpenSchedule: () => void;
  onInsert: (index: number, x: number, y: number) => void;
  onMove: (from: number, to: number) => Promise<unknown>;
}

type Status = { tone: "ok" | "warn" | "danger" | "info" | "muted" | "live"; text: string; quiet?: boolean };

function runStatus(ev: RunStepEvidence | undefined, live: boolean): Status | null {
  if (!ev) return null;
  const recovering = ev.recoveries.at(-1)?.status === "RUNNING";
  if (isOpenStep(ev)) return live ? { tone: "live", text: recovering ? "AI 恢复中" : "进行中" } : { tone: "warn", text: "未完成" };
  if (ev.status === "SKIPPED") return { tone: "muted", text: "未经过" };
  if (ev.status === "VERIFIED") {
    if (ev.recovered) return { tone: "info", text: recoveredText(ev) };
    if (ev.branch_taken) return { tone: "info", text: ev.branch_taken === "then" ? "走「满足」" : "走「否则」" };
    return { tone: "ok", text: "通过", quiet: true };
  }
  return { tone: "danger", text: runStatusLabel(ev.status) };
}

/** Where the tiles, branch labels and loop card ended up, for the lines between them. */
function measure(flow: HTMLElement): FlowGeometry {
  const base = flow.getBoundingClientRect();
  const box = (el: Element): Box => {
    const r = el.getBoundingClientRect();
    const [left, top] = [r.left - base.left, r.top - base.top];
    return { x: Math.round(left + r.width / 2), left: Math.round(left), top: Math.round(top), bottom: Math.round(top + r.height) };
  };
  const middle = (el: Element) => Math.round((box(el).top + box(el).bottom) / 2);
  const [head, tail, append] = [".floop", ".floop-end", ".fappend .fstep-tile"].map((q) => flow.querySelector(q));
  return {
    tiles: Array.from(flow.querySelectorAll("[data-index] .fstep-tile"), box),
    labels: Object.fromEntries(Array.from(flow.querySelectorAll<HTMLElement>("[data-side]"), (el) => [el.dataset.side!, middle(el)])),
    width: Math.round(base.width),
    append: append && box(append),
    loop: head && tail && { head: box(head), tail: middle(tail) },
  };
}

export function FlowRail(props: FlowRailProps) {
  const { steps, branches, selected, onSelect, mode, editable, live, evidence, previewHits, edits, diff, loop } = props;
  const flowRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const [geometry, setGeometry] = useState<FlowGeometry | null>(null);
  const cursorRef = useRef<HTMLDivElement | null>(null);

  // Branches point at their "else" and join steps by id, so those stay put and steps move only between them.
  const pins = new Set(branches.flatMap((b) => [b.index, b.else_index, b.join_index]));
  const range = (from: number): [number, number] => {
    let lo = from;
    let hi = from;
    while (lo > 0 && !pins.has(lo - 1)) lo--;
    while (hi < steps.length - 1 && !pins.has(hi + 1)) hi++;
    return [lo, hi];
  };
  const { dragging, handle, shift } = useReorder(props.onMove, range);

  const remeasure = useRef(() => {});
  useLayoutEffect(() => {
    remeasure.current = () => {
      if (!flowRef.current || dragging != null) return;
      const next = measure(flowRef.current);
      setGeometry((prev) => (JSON.stringify(prev) === JSON.stringify(next) ? prev : next));
    };
    remeasure.current();
  });
  useEffect(() => {
    const observer = new ResizeObserver(() => remeasure.current());
    observer.observe(flowRef.current!);
    return () => observer.disconnect();
  }, []);

  // One highlight glides between rows instead of each row lighting up on its own.
  useLayoutEffect(() => {
    const list = listRef.current;
    const cursor = cursorRef.current;
    if (!list || !cursor) return;
    const row = list.querySelector<HTMLElement>(`[data-index="${selected}"] > .fstep-main`);
    cursor.hidden = !row || dragging != null;
    if (!row || dragging != null) return;
    const base = list.getBoundingClientRect();
    const box = row.getBoundingClientRect();
    cursor.style.left = `${box.left - base.left}px`;
    cursor.style.height = `${box.height}px`;
    cursor.style.transform = `translateY(${box.top - base.top}px)`;
  });

  useLayoutEffect(() => {
    const row = listRef.current?.querySelector<HTMLElement>(`[data-index="${selected}"]`);
    row?.scrollIntoView({ block: live ? "center" : "nearest" });
    if (document.activeElement?.classList.contains("fstep-main")) row?.querySelector<HTMLElement>(".fstep-main")?.focus({ preventScroll: true });
  }, [selected, live]);

  const row = (index: number) => {
    const step = steps[index];
    const view = viewStep(step);
    const risky = step.node_kind === "risk";
    const ev = evidence.get(index);
    const diffState = diff?.step_statuses?.[String(index)];
    const status: Status | null =
      mode === "run"
        ? runStatus(ev, live)
        : previewHits.has(index)
          ? { tone: "info", text: "拟修改" }
          : index in edits
            ? { tone: "warn", text: "未保存" }
            : diffState === "added"
              ? { tone: "ok", text: "新增" }
              : diffState === "modified"
                ? { tone: "info", text: "已修改" }
                : null;
    const detail = risky ? (view.detail ? `${view.detail} · 不可逆` : RISK_NOTE) : view.detail;
    const skip = skipRule(step.action);
    const retry = skip ? null : retryRule(step);
    const compact = step.action_type === "wait" && !skip;
    const cls = [
      "fstep",
      `kind-${step.node_kind}`,
      compact && "is-wait",
      skip && "is-optional",
      selected === index && "is-selected",
      previewHits.has(index) && "is-preview",
      dragging === index && "is-dragging",
      mode === "run" && status && `run-${status.tone}`,
    ]
      .filter(Boolean)
      .join(" ");

    return (
      <div key={step.step_id} className={cls} data-index={index} style={shift(index)}>
        <button
          type="button"
          className="fstep-main"
          tabIndex={selected === index || (selected == null && index === 0) ? 0 : -1}
          aria-pressed={selected === index}
          aria-label={[`第 ${index + 1} 步`, KIND_LABELS[step.node_kind], view.title, detail, skip ?? retry, status?.text].filter(Boolean).join("，")}
          onClick={() => onSelect(index)}
        >
          <span className="fstep-idx">{index + 1}</span>
          <span className="fstep-tile">
            {status?.tone === "live" && <span className="ring" />}
            <Icon name={view.icon} size={compact ? 12 : 16} />
          </span>
          <span className="fstep-text">
            <span className="fstep-title" title={view.title}>{view.title}</span>
            {detail && <span className="fstep-detail" title={detail}>{detail}</span>}
            {(skip || retry) && (
              <span className="fstep-rule">
                <Icon name={skip ? "skip" : "refresh"} size={12} />
                {skip ?? retry}
              </span>
            )}
          </span>
          {status &&
            (status.quiet ? (
              <span className="fstep-ok"><Icon name="check" size={14} /></span>
            ) : (
              <span className={`badge ${status.tone}`}>{status.text}</span>
            ))}
        </button>
        {editable && !pins.has(index) && steps.length > 1 && (
          <button type="button" className="grip" title="拖动调整顺序" aria-label={`移动第 ${index + 1} 步，按上下键调整`} {...handle(index)}>
            <Icon name="grip" size={16} />
          </button>
        )}
      </div>
    );
  };

  const gap = (at: number, key: string) => (
    <div key={key} className="fgap">
      {editable && (
        <button
          type="button"
          className="fplus"
          title="在此处插入步骤"
          aria-label={`在第 ${at + 1} 步前插入步骤`}
          onClick={(e) => {
            const box = e.currentTarget.getBoundingClientRect();
            props.onInsert(at, box.left, box.bottom);
          }}
        >
          <Icon name="plus" size={12} />
        </button>
      )}
    </div>
  );

  /** Rows from..to-1. A lane's edges take no insert button: a step added there would belong to neither side clearly. */
  const run = (from: number, to: number) =>
    Array.from({ length: Math.max(0, to - from) }, (_, i) => (
      <Fragment key={steps[from + i].step_id}>
        {i > 0 && gap(from + i, "gap")}
        {row(from + i)}
      </Fragment>
    ));

  const lane = (branch: WorkflowBranch, side: "then" | "else", from: number, to: number) => {
    const taken = mode === "run" ? evidence.get(branch.index)?.branch_taken : null;
    const state = taken ? (taken === side ? " is-taken" : " is-missed") : "";
    const name = side === "then" ? "满足" : "否则";
    return (
      <div key={side} className={`flane${from < to ? "" : " is-direct"}${state}`} role="group" aria-label={side === "then" ? "满足时" : "否则"}>
        <p className="flane-label" data-side={`${branch.index}-${side}`}>{from < to ? name : `${name}，直接到第 ${branch.join_index + 1} 步`}</p>
        {run(from, to)}
      </div>
    );
  };

  /** In a run, a line lights up once the run has gone along it. */
  const wireState = ({ kind, from, to, branch, side }: Wire) => {
    if (mode !== "run") return "";
    if (side) {
      const taken = evidence.get(branch!)?.branch_taken;
      return taken ? (taken === side ? " is-done" : " is-missed") : "";
    }
    const next = to == null ? undefined : evidence.get(to);
    return kind === "next" && from != null && evidence.get(from)?.status === "VERIFIED" && next && next.status !== "SKIPPED" ? " is-done" : "";
  };
  // Measured one render late, so a step just added or removed has no box for a moment.
  const wires =
    geometry?.tiles.length === steps.length && branches.every((b) => geometry.labels[`${b.index}-else`] != null)
      ? routeFlow(geometry, branches, steps.map((s) => (skipRule(s.action) ? "skip" : retryRule(s) ? "retry" : null)))
      : [];

  const body: ReactNode[] = [];
  let at = 0;
  for (const branch of branches) {
    body.push(run(at, branch.index + 1));
    body.push(
      <div key={`branch-${branch.index}`} className={`fbranch${branch.index + 1 < branch.else_index && branch.else_index < branch.join_index ? " is-split" : ""}`}>
        {lane(branch, "then", branch.index + 1, branch.else_index)}
        {lane(branch, "else", branch.else_index, branch.join_index)}
      </div>
    );
    at = branch.join_index;
  }
  body.push(run(at, steps.length));

  return (
    <div ref={flowRef} className={`flow${loop ? " has-loop" : ""}${dragging != null ? " is-sorting" : ""}`}>
      {loop && (
        <button type="button" className="floop" title="打开定时计划" onClick={props.onOpenSchedule}>
          <Icon name="repeat" size={15} />
          <span>
            <strong>{loop.title}</strong>
            <span className="fstep-detail">{loop.detail}</span>
          </span>
          <Icon name="chevronRight" size={14} />
        </button>
      )}
      <div ref={listRef} className="flow-list" data-reorder>
        <div ref={cursorRef} className="flow-cursor" aria-hidden="true" />
        {body}
      </div>
      {editable && (
        <button
          type="button"
          className="fappend"
          onClick={(e) => {
            const box = e.currentTarget.getBoundingClientRect();
            props.onInsert(steps.length, box.left, box.bottom);
          }}
        >
          <span className="fstep-tile"><Icon name="plus" size={15} /></span>
          添加步骤
        </button>
      )}
      {loop && (
        <p className="floop-end">换下一家，从头执行</p>
      )}
      <svg className="wires" aria-hidden="true">
        {wires.map((wire, i) => (
          <g key={i} className={`wire wire-${wire.kind}${wireState(wire)}`}>
            <path d={wire.d} />
            {wire.head && <path className="wire-head" d="M0 0L-4.5-8h9z" transform={`translate(${wire.head[0]} ${wire.head[1]}) rotate(${wire.head[2]})`} />}
          </g>
        ))}
      </svg>
    </div>
  );
}
