import { useState, type FormEvent } from "react";
import type { StepCard } from "../types";

const selectorFields = {
  resource_id: "控件 ID",
  text: "控件文本",
  content_description: "控件描述",
};
type SelectorField = keyof typeof selectorFields;

function readSelector(value: unknown): [SelectorField, string] {
  const entry = Object.entries((value ?? {}) as Record<string, unknown>)[0];
  if (entry && Object.prototype.hasOwnProperty.call(selectorFields, entry[0])) {
    return [entry[0] as SelectorField, String(entry[1])];
  }
  return ["resource_id", ""];
}

interface BranchEditorProps {
  steps: StepCard[];
  startingIndex: number;
  action?: Record<string, unknown>;
  packageName: string;
  busy: boolean;
  onSave: (action: Record<string, unknown>) => Promise<boolean>;
  onCancel: () => void;
}

export function BranchEditor({ steps, startingIndex, action, packageName, busy, onSave, onCancel }: BranchEditorProps) {
  const condition = action?.condition as Record<string, unknown> | undefined;
  const nextBranch = steps.findIndex((step, index) => index >= startingIndex && step.node_kind === "branch");
  const following = steps.slice(startingIndex, nextBranch >= 0 ? nextBranch + 1 : undefined);
  const reference = (step: StepCard) => String(step.action.step_id || `idx_${step.index}`);
  const labelOf = (step: StepCard) => `第 ${step.index + (action ? 1 : 2)} 步 · ${step.title}`;
  const joinChoices = following.slice(1);
  const firstJoin = joinChoices[0] ? reference(joinChoices[0]) : "";
  const [joinId, setJoinId] = useState(String(action?.join_step_id || firstJoin));
  const [elseId, setElseId] = useState(String(action?.else_step_id || firstJoin));
  const [pkg, setPkg] = useState(String(condition?.package || packageName));
  const [anchorField, setAnchorField] = useState(() => readSelector(condition?.page_anchor)[0]);
  const [anchor, setAnchor] = useState(() => readSelector(condition?.page_anchor)[1]);
  const [targetField, setTargetField] = useState(() => readSelector(condition?.selector)[0]);
  const [target, setTarget] = useState(() => readSelector(condition?.selector)[1]);
  const [saveFailed, setSaveFailed] = useState(false);

  const joinIndex = following.findIndex((step) => reference(step) === joinId);
  const elseChoices = joinIndex > 0 ? following.slice(0, joinIndex) : [];
  const selectedElse = elseChoices.some((step) => reference(step) === elseId) ? elseId : joinId;
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || joinIndex < 1 || !pkg.trim() || !anchor.trim() || !target.trim()) return;
    setSaveFailed(false);
    if (await onSave({
      condition: { package: pkg.trim(), page_anchor: { [anchorField]: anchor.trim() }, selector: { [targetField]: target.trim() } },
      else_step_id: selectedElse,
      join_step_id: joinId,
    })) onCancel();
    else setSaveFailed(true);
  };

  return (
    <div className="overlay" onMouseDown={onCancel}>
      <form className="dialog branch-editor" role="dialog" aria-modal="true" aria-label="配置条件分支" onMouseDown={(event) => event.stopPropagation()} onSubmit={submit}>
        <h3>{action ? "配置条件分支" : "插入条件分支"}</h3>
        <div className="fld">
          <label htmlFor="branch-package">目标应用包名</label>
          <input id="branch-package" value={pkg} onChange={(event) => setPkg(event.target.value)} required />
        </div>
        <div className="grid g2">
          <div className="fld">
            <label htmlFor="branch-anchor">页面锚点</label>
            <select aria-label="锚点类型" value={anchorField} onChange={(event) => setAnchorField(event.target.value as SelectorField)}>
              {Object.entries(selectorFields).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
            <input id="branch-anchor" value={anchor} onChange={(event) => setAnchor(event.target.value)} required />
          </div>
          <div className="fld">
            <label htmlFor="branch-target">判断控件</label>
            <select aria-label="判断控件类型" value={targetField} onChange={(event) => setTargetField(event.target.value as SelectorField)}>
              {Object.entries(selectorFields).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
            <input id="branch-target" value={target} onChange={(event) => setTarget(event.target.value)} required />
          </div>
        </div>
        <div className="fld">
          <label htmlFor="branch-join">汇合后执行</label>
          <select id="branch-join" value={joinId} onChange={(event) => setJoinId(event.target.value)} required>
            {joinChoices.map((step) => <option key={reference(step)} value={reference(step)}>{labelOf(step)}</option>)}
          </select>
        </div>
        <div className="fld">
          <label htmlFor="branch-else">控件不存在时</label>
          <select id="branch-else" value={selectedElse} onChange={(event) => setElseId(event.target.value)}>
            <option value={joinId}>直接进入汇合步骤</option>
            {elseChoices.map((step) => <option key={reference(step)} value={reference(step)}>{labelOf(step)}</option>)}
          </select>
        </div>
        <p className="branch-editor-hint">
          控件存在时执行条件之后到「否则入口」之前的步骤。页面锚点缺失、控件重复或观测失败时停下等待核对。
        </p>
        {saveFailed && <p role="alert" className="callout danger">分支未保存。请检查草稿修订及分支起止步骤。</p>}
        <div className="branch-editor-actions">
          <button type="button" className="btn btn-ghost" onClick={onCancel}>取消</button>
          <button type="submit" className="btn btn-primary" disabled={busy || !firstJoin}>保存分支</button>
        </div>
      </form>
    </div>
  );
}
