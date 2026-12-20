import { useState } from "react";
import type { FieldMeta } from "../stepView";
import type { PatchOperation, WorkflowDetail } from "../types";
import { ReadValue, ValueField } from "./fields";
import { Dialog, Disclosure } from "./ui";

/* Fallbacks mirror WorkflowRegistry.replay_config in mobilerun/workflow/registry.py. */
const BASIC: Record<string, FieldMeta> = {
  "policy.on_divergence": {
    label: "页面偏离预期时",
    hint: "定时计划可以按阶段单独指定",
    kind: "choice",
    options: [["stop", "立即停止"], ["recover", "尝试恢复"]],
    fallback: "stop",
  },
  "policy.delay_between_actions": { label: "步骤间隔（秒）", kind: "number", min: 0, fallback: 1 },
  "policy.state_timeout": { label: "等待页面就绪（秒）", kind: "number", min: 0, fallback: 60 },
};
const ADVANCED: Record<string, FieldMeta> = {
  "policy.state_threshold": { label: "页面匹配度", hint: "0 到 1，越高越严格", kind: "number", min: 0, max: 1, fallback: 0.85 },
  "policy.max_recoveries": { label: "恢复次数上限", kind: "number", min: 0, fallback: 1 },
  "policy.max_agent_actions_per_recovery": { label: "每次恢复的操作上限", kind: "number", min: 0, fallback: 20 },
  "policy.max_recovery_seconds": { label: "每次恢复的时长上限（秒）", kind: "number", min: 0, fallback: 300 },
  parameters: { label: "运行参数定义", kind: "json" },
  entry_check: { label: "开始前检查", kind: "json" },
  completion_check: { label: "完成后检查", kind: "json" },
};
const NAME: FieldMeta = { label: "名称", kind: "text" };

export function WorkflowSettings({
  workflow,
  busy,
  onPatch,
  onClose,
}: {
  workflow: WorkflowDetail;
  busy: boolean;
  onPatch: (operations: PatchOperation[], rationale: string) => Promise<boolean>;
  onClose: () => void;
}) {
  const editable = workflow.status === "draft";
  const [changes, setChanges] = useState<Record<string, unknown>>({});
  const [invalid, setInvalid] = useState<Record<string, boolean>>({});

  const original = (key: string) =>
    key.startsWith("policy.")
      ? workflow.policy[key.slice(7)]
      : (workflow as unknown as Record<string, unknown>)[key];
  const blocked =
    Object.values(invalid).some(Boolean) ||
    Object.entries(changes).some(([key, value]) => value == null || (key === "name" && !String(value).trim()));

  const save = async () => {
    const fields: Record<string, unknown> = {};
    const policy: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(changes)) {
      if (key.startsWith("policy.")) policy[key.slice(7)] = value;
      else fields[key] = value;
    }
    if (Object.keys(policy).length) fields.policy = policy;
    if (await onPatch([{ op: "update_metadata", fields }], "保存工作流设置")) onClose();
  };

  const rows = (metas: Record<string, FieldMeta>) =>
    editable ? (
      Object.entries(metas).map(([key, meta]) => (
        <ValueField
          key={key}
          meta={meta}
          value={key in changes ? changes[key] : original(key)}
          onChange={(value) => setChanges((prev) => ({ ...prev, [key]: value }))}
          onValidity={(ok) => setInvalid((prev) => ({ ...prev, [key]: !ok }))}
        />
      ))
    ) : (
      <dl className="kv">
        {Object.entries(metas).map(([key, meta]) => (
          <div key={key}>
            <dt>{meta.label}</dt>
            <dd><ReadValue meta={meta} value={original(key)} /></dd>
          </div>
        ))}
      </dl>
    );

  return (
    <Dialog
      title="工作流设置"
      description={
        <>
          <span className="mono">{workflow.id}</span>
          {!editable && " · 只读，创建草稿后可修改"}
        </>
      }
      width={480}
      onClose={onClose}
      footer={
        editable ? (
          <>
            <button type="button" className="btn btn-ghost" onClick={onClose}>取消</button>
            <button type="button" className="btn btn-primary" disabled={busy || blocked || !Object.keys(changes).length} onClick={save}>
              保存
            </button>
          </>
        ) : (
          <button type="button" className="btn btn-ghost" onClick={onClose}>关闭</button>
        )
      }
    >
      {rows({ name: NAME, ...BASIC })}
      <Disclosure label="高级设置">
        {rows(ADVANCED)}
        <p className="fld-hint">不可逆步骤不会自动重试，修复结果不会自动发布。这两项固定关闭。</p>
      </Disclosure>
    </Dialog>
  );
}
