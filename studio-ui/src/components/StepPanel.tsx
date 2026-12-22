import { useEffect, useState } from "react";
import { api } from "../api";
import { BRANCH_FIELDS, fieldMeta, stepFields, viewStep } from "../stepView";
import type { SimulationResult, StepCard, WorkflowDetail } from "../types";
import { ReadValue, ValueField } from "./fields";
import { KIND_LABELS } from "./FlowRail";
import { Disclosure, Field, Icon } from "./ui";

/** Unsaved field changes by step index. */
export type StepEdits = Record<number, Record<string, unknown>>;

const SIMULATABLE = ["assert_scoped_field", "verify_order_status", "if_else"];

export function StepHead({ step }: { step: StepCard }) {
  const view = viewStep(step);
  return (
    <header className={`step-head kind-${step.node_kind}`}>
      <span className="fstep-tile"><Icon name={view.icon} size={18} /></span>
      <div>
        <p className="muted-text">第 {step.index + 1} 步 · {KIND_LABELS[step.node_kind] ?? step.node_kind}</p>
        <h2>{view.title}</h2>
        {view.detail && <p className="step-head-detail">{view.detail}</p>}
      </div>
    </header>
  );
}

/** Parameters as text, for published versions and run results. */
export function StepFacts({ step, keys }: { step: StepCard; keys?: string[] }) {
  const { basic, advanced } = stepFields(step);
  return (
    <dl className="kv">
      {(keys ?? [...basic, ...advanced])
        .filter((key) => key in step.action || basic.includes(key))
        .map((key) => {
          const meta = fieldMeta(key, step.action[key]);
          return (
            <div key={key}>
              <dt>{meta.label}</dt>
              <dd><ReadValue meta={meta} value={step.action[key]} /></dd>
            </div>
          );
        })}
    </dl>
  );
}

function BranchFacts({ step }: { step: StepCard }) {
  const condition = step.action.condition as Record<string, unknown> | undefined;
  return (
    <dl className="kv">
      {Object.entries(BRANCH_FIELDS).map(([key, meta]) => (
        <div key={key}>
          <dt>{meta.label}</dt>
          <dd><ReadValue meta={fieldMeta(key, condition?.[key], meta)} value={condition?.[key]} /></dd>
        </div>
      ))}
    </dl>
  );
}

interface StepPanelProps {
  workflow: WorkflowDetail;
  step: StepCard;
  editable: boolean;
  busy: boolean;
  edits: StepEdits;
  onEditStep: (index: number, fields: Record<string, unknown>) => void;
  onSaveEdits: () => Promise<boolean>;
  onResetEdits: () => void;
  onRequestDelete: (index: number) => void;
  onEditBranch: (index: number) => void;
}

/** Mount with a key per step: half-typed text and field errors belong to one step only. */
export function StepPanel({
  workflow,
  step,
  editable,
  busy,
  edits,
  onEditStep,
  onSaveEdits,
  onResetEdits,
  onRequestDelete,
  onEditBranch,
}: StepPanelProps) {
  const [invalid, setInvalid] = useState<Record<string, boolean>>({});
  // Fields keep their own half-typed text, so undoing has to mount them again.
  const [resets, setResets] = useState(0);

  const view = viewStep(step);
  const { basic, advanced } = stepFields(step);
  const changes = edits[step.index] ?? {};

  const rows = (keys: string[]) =>
    editable ? (
      keys.map((key) => (
        <ValueField
          key={`${key}:${resets}:${workflow.revision}`}
          meta={fieldMeta(key, step.action[key])}
          value={key in changes ? changes[key] : step.action[key]}
          onChange={(value) => onEditStep(step.index, { [key]: value })}
          onValidity={(ok) => setInvalid((prev) => ({ ...prev, [key]: !ok }))}
        />
      ))
    ) : (
      <StepFacts step={step} keys={keys} />
    );

  const name = "label" in changes ? String(changes.label ?? "") : view.name;
  const rename = (label: string) =>
    onEditStep(step.index, {
      label,
      // The recorder stores one name twice; a separately written intent is left alone.
      ...(!step.action.intent || step.action.intent === step.action.label ? { intent: label } : {}),
    });
  const unsaved = Object.keys(edits).length;
  const broken = Object.values(invalid).some(Boolean);

  return (
    <>
      <div className="panel-scroll">
        <StepHead step={step} />

        {step.node_kind === "risk" && (
          <p className="callout danger">
            <Icon name="shield" />
            <span>不可逆步骤。运行时不会自动重试，恢复 Agent 也不能执行。</span>
          </p>
        )}

        {step.node_kind === "branch" && (
          <>
            <BranchFacts step={step} />
            {editable && (
              <button type="button" className="btn btn-ghost" disabled={busy} onClick={() => onEditBranch(step.index)}>
                <Icon name="branch" size={14} /> 修改条件与路径
              </button>
            )}
          </>
        )}

        <div className="field-set">{rows(basic)}</div>

        <Disclosure label="高级设置">
          {editable && (
            <Field
              label="步骤名称"
              hint={/^[a-z0-9_]+$/.test(view.name) ? "结果汇总可能按这个标识取值，改名前请确认" : "留空则按动作自动命名"}
              htmlFor="insp-name"
            >
              <input id="insp-name" className="inp" value={name} placeholder={view.title} onChange={(e) => rename(e.target.value)} />
            </Field>
          )}
          {rows(advanced)}
          <Disclosure label="原始定义">
            <pre className="code">{JSON.stringify(step.action, null, 2)}</pre>
          </Disclosure>
        </Disclosure>

        {SIMULATABLE.includes(step.action_type) && <Simulation key={workflow.revision} workflow={workflow} step={step} />}

        {editable && workflow.nodes.length > 1 && (
          <button type="button" className="btn btn-plain danger-text flush" disabled={busy} onClick={() => onRequestDelete(step.index)}>
            <Icon name="trash" size={14} /> 删除此步骤
          </button>
        )}
      </div>

      {editable && (unsaved > 0 || broken) && (
        <div className="savebar">
          <span>{broken ? "有一项填写不正确" : unsaved > 1 ? `${unsaved} 个步骤未保存` : "未保存的修改"}</span>
          <button
            type="button"
            className="btn btn-plain sm"
            onClick={() => {
              onResetEdits();
              setInvalid({});
              setResets((n) => n + 1);
            }}
          >
            还原
          </button>
          <button type="button" className="btn btn-primary sm" title="⌘S" disabled={busy || broken} onClick={onSaveEdits}>
            保存
          </button>
        </div>
      )}
    </>
  );
}

/** Checks a rule against made-up good and bad pages. Needs no device. */
function Simulation({ workflow, step }: { workflow: WorkflowDetail; step: StepCard }) {
  const [sim, setSim] = useState<SimulationResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => setSim(null), [step.index]);

  const run = async () => {
    setLoading(true);
    setError(null);
    try {
      setSim(await api.simulateStep(workflow.id, workflow.version, step.index));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  };

  return (
    <section className="sim">
      <div className="sim-head">
        <div>
          <h3>规则模拟</h3>
          <p className="muted-text">用正例与反例离线检验，不连接设备</p>
        </div>
        <button type="button" className="btn btn-ghost sm" disabled={loading} onClick={run}>
          {loading ? "模拟中…" : sim ? "重新模拟" : "运行模拟"}
        </button>
      </div>
      {error && <p className="callout danger" role="alert">{error}</p>}
      {sim && (
        <ul className="sim-list">
          {sim.cases.map((c) => (
            <li key={c.id}>
              <p>
                <span className="muted-text">{c.tag}</span> {c.title}
              </p>
              <div className="sim-verdicts">
                <span className={`badge ${!c.base ? "muted" : c.base.passed ? "ok" : "danger"}`}>
                  v{sim.base_version}：{c.base?.failure_code || "无对应断言"}
                </span>
                <span className={`badge ${c.target.passed ? "ok" : "danger"}`}>
                  v{sim.target_version}：{c.target.failure_code}
                </span>
                {c.behavior_changed && <span className="badge info">本次改动影响</span>}
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
