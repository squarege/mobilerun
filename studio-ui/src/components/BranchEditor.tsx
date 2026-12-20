import { useId, useState, type FormEvent } from "react";
import { selectorText, viewStep } from "../stepView";
import type { StepCard } from "../types";
import { SelectorInput } from "./fields";
import { Dialog, Disclosure, Field } from "./ui";

interface BranchEditorProps {
  steps: StepCard[];
  startingIndex: number;
  action?: Record<string, unknown>;
  packageName: string;
  busy: boolean;
  onSave: (action: Record<string, unknown>) => Promise<boolean>;
  onCancel: () => void;
}

const trimmed = (selector: unknown) =>
  Object.fromEntries(Object.entries((selector ?? {}) as Record<string, unknown>).map(([key, text]) => [key, String(text).trim()]));

export function BranchEditor({ steps, startingIndex, action, packageName, busy, onSave, onCancel }: BranchEditorProps) {
  const formId = useId();
  const condition = action?.condition as Record<string, unknown> | undefined;
  const nextBranch = steps.findIndex((step, index) => index >= startingIndex && step.node_kind === "branch");
  const following = steps.slice(startingIndex, nextBranch >= 0 ? nextBranch + 1 : undefined);
  const reference = (step: StepCard) => String(step.action.step_id || `idx_${step.index}`);
  const labelOf = (step: StepCard) => `第 ${step.index + (action ? 1 : 2)} 步 · ${viewStep(step).title}`;
  const joinChoices = following.slice(1);
  const firstJoin = joinChoices[0] ? reference(joinChoices[0]) : "";
  const [joinId, setJoinId] = useState(String(action?.join_step_id || firstJoin));
  const [elseId, setElseId] = useState(String(action?.else_step_id || firstJoin));
  const [pkg, setPkg] = useState(String(condition?.package || packageName));
  const [anchor, setAnchor] = useState<unknown>(condition?.page_anchor);
  const [target, setTarget] = useState<unknown>(condition?.selector);
  const [saveFailed, setSaveFailed] = useState(false);

  const joinIndex = following.findIndex((step) => reference(step) === joinId);
  const elseChoices = joinIndex > 0 ? following.slice(0, joinIndex) : [];
  const selectedElse = elseChoices.some((step) => reference(step) === elseId) ? elseId : joinId;
  const ready = joinIndex > 0 && pkg.trim() && selectorText(anchor).trim() && selectorText(target).trim();

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || !ready) return;
    setSaveFailed(false);
    const saved = await onSave({
      condition: { package: pkg.trim(), page_anchor: trimmed(anchor), selector: trimmed(target) },
      else_step_id: selectedElse,
      join_step_id: joinId,
    });
    if (saved) onCancel();
    else setSaveFailed(true);
  };

  return (
    <Dialog
      title={action ? "条件分支" : "插入条件分支"}
      description="按控件是否出现，走「满足」或「否则」两条路径，之后汇合继续。"
      width={480}
      onClose={onCancel}
      footer={
        <>
          <button type="button" className="btn btn-ghost" onClick={onCancel}>取消</button>
          <button type="submit" form={formId} className="btn btn-primary" disabled={busy || !ready}>保存</button>
        </>
      }
    >
      <form id={formId} onSubmit={submit}>
        <Field label="判断这个控件是否出现" htmlFor={`${formId}-target`}>
          <SelectorInput id={`${formId}-target`} single label="判断控件" value={target} onChange={setTarget} />
        </Field>
        <Field label="所在页面的标志" hint="先看到这个控件，才判断条件；看不到就停下等待核对" htmlFor={`${formId}-anchor`}>
          <SelectorInput id={`${formId}-anchor`} single label="页面标志" value={anchor} onChange={setAnchor} />
        </Field>
        <Field label="否则（控件未出现）从哪一步开始" htmlFor={`${formId}-else`}>
          <select id={`${formId}-else`} className="inp" value={selectedElse} onChange={(event) => setElseId(event.target.value)}>
            <option value={joinId}>不执行任何步骤，直接汇合</option>
            {elseChoices.map((step) => <option key={reference(step)} value={reference(step)}>{labelOf(step)}</option>)}
          </select>
        </Field>
        <Field label="两条路径在哪一步汇合" htmlFor={`${formId}-join`}>
          <select id={`${formId}-join`} className="inp" value={joinId} onChange={(event) => setJoinId(event.target.value)}>
            {joinChoices.map((step) => <option key={reference(step)} value={reference(step)}>{labelOf(step)}</option>)}
          </select>
        </Field>
        <Disclosure label="高级设置" open={!pkg}>
          <Field label="应用包名" htmlFor={`${formId}-package`}>
            <input id={`${formId}-package`} className="inp" required value={pkg} onChange={(event) => setPkg(event.target.value)} />
          </Field>
        </Disclosure>
        {saveFailed && <p role="alert" className="callout danger">分支未保存。请检查草稿修订及分支起止步骤。</p>}
      </form>
    </Dialog>
  );
}
