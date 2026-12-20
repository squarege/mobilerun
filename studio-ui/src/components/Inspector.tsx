import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { BRANCH_FIELDS, fieldMeta, stepFields, viewStep } from "../stepView";
import type {
  AgentProposalResponse,
  RunDetail,
  RunStepEvidence,
  SemanticDiff,
  SimulationResult,
  StepCard,
  WorkflowDetail,
} from "../types";
import { ReadValue, ValueField } from "./fields";
import { KIND_LABELS } from "./StepNode";
import { Disclosure, Field, Icon, Segmented } from "./ui";

export interface ChatItem {
  id: string;
  role: "user" | "agent";
  text: string;
  proposal?: AgentProposalResponse;
  applied?: boolean;
  discarded?: boolean;
}

export type InspectorTab = "step" | "agent" | "review";

/** Unsaved field changes by step index. */
export type StepEdits = Record<number, Record<string, unknown>>;

interface InspectorProps {
  workflow: WorkflowDetail | null;
  selectedStepIndex: number | null;
  diff: SemanticDiff | null;
  matchingRun: RunDetail | null;
  tab: InspectorTab;
  setTab: (tab: InspectorTab) => void;
  chatItems: ChatItem[];
  onSendAgentPrompt: (prompt: string) => Promise<void>;
  onApplyProposal: (chatId: string, proposal: AgentProposalResponse) => Promise<void>;
  onDiscardProposal: (chatId: string) => void;
  edits: StepEdits;
  onEditStep: (index: number, fields: Record<string, unknown>) => void;
  onSaveEdits: () => Promise<boolean>;
  onResetEdits: () => void;
  onRequestDelete: (index: number) => void;
  onEditBranch: (index: number) => void;
  onCollapse: () => void;
  mode: "edit" | "run";
  busy: boolean;
}

const STATUS_LABELS: Record<string, string> = {
  VERIFIED: "通过",
  FAILED: "失败",
  SKIPPED: "未经过",
  BLOCKED: "被拦截",
  UNKNOWN_OUTCOME: "结果未知",
};

const PHASE_LABELS: Record<string, string> = {
  pre: "执行前",
  post: "执行后",
  branch: "判断条件时",
  divergence: "偏离时",
  "manual-review": "停下待核对时",
};

const SUGGESTIONS = [
  "加上允许状态「待取件」，超时改成 15 秒，刷新 2 次",
  "在当前步骤后面插入一个检查核对项，允许「已生效」「已完成」",
];

export function Inspector(props: InspectorProps) {
  const { workflow, selectedStepIndex, tab, setTab, onCollapse, diff } = props;
  const step = (selectedStepIndex != null && workflow?.nodes[selectedStepIndex]) || null;

  return (
    <>
      <div className="insp-tabs">
        <Segmented
          ariaLabel="面板内容"
          value={tab}
          onChange={setTab}
          options={[
            { value: "step", label: "步骤" },
            { value: "agent", label: "Agent" },
            { value: "review", label: <>审阅{diff?.has_changes && <span className="tab-dot" role="img" aria-label="有改动" />}</> },
          ]}
        />
        <button type="button" className="icon-btn" title="收起面板" aria-label="收起面板" onClick={onCollapse}>
          <Icon name="sidebar" />
        </button>
      </div>
      {tab === "step" && <StepTab key={`${workflow?.id}:${workflow?.version}:${step?.index}`} {...props} step={step} />}
      {tab === "agent" && <AgentTab {...props} step={step} />}
      {tab === "review" && <ReviewTab {...props} step={step} />}
    </>
  );
}

/* ---------------- Step tab ---------------- */

function StepTab({
  workflow,
  step,
  busy,
  edits,
  onEditStep,
  onSaveEdits,
  onResetEdits,
  onRequestDelete,
  onEditBranch,
  matchingRun,
  mode,
}: InspectorProps & { step: StepCard | null }) {
  const [invalid, setInvalid] = useState<Record<string, boolean>>({});
  // Fields keep their own half-typed text, so undoing has to mount them again.
  const [resets, setResets] = useState(0);

  if (!workflow || !step) {
    return (
      <div className="insp-empty">
        <p>{workflow ? "在画布上选择一个步骤" : "未选择工作流"}</p>
        {workflow && <p className="muted-text">用 ↑ ↓ 键在步骤间移动</p>}
      </div>
    );
  }

  const editable = workflow.status === "draft" && mode === "edit";
  const view = viewStep(step);
  const { basic, advanced } = stepFields(step);
  const changes = edits[step.index] ?? {};
  const evidence = mode === "run" ? matchingRun?.steps.find((s) => s.index === step.index) : undefined;
  const condition = step.action.condition as Record<string, unknown> | undefined;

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
      <dl className="kv">
        {keys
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
    <div className="insp-body">
      <div className="insp-scroll">
        <div className="step-head">
          <p className="muted-text">
            第 {step.index + 1} 步 · {KIND_LABELS[step.node_kind] ?? step.node_kind}
          </p>
          <h2>{view.title}</h2>
          {view.detail && <p className="muted-text">{view.detail}</p>}
        </div>

        {step.node_kind === "risk" && (
          <p className="risk-note">
            <Icon name="alert" size={14} />
            <span>不可逆步骤。运行时不会自动重试，恢复 Agent 也不能执行。</span>
          </p>
        )}

        {evidence && <Evidence workflowId={workflow.id} runId={matchingRun!.run_id} evidence={evidence} />}

        {step.node_kind === "branch" && (
          <>
            <dl className="kv">
              {Object.entries(BRANCH_FIELDS).map(([key, meta]) => (
                <div key={key}>
                  <dt>{meta.label}</dt>
                  <dd><ReadValue meta={fieldMeta(key, condition?.[key], meta)} value={condition?.[key]} /></dd>
                </div>
              ))}
            </dl>
            {editable && (
              <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => onEditBranch(step.index)}>
                修改条件与路径
              </button>
            )}
          </>
        )}

        {rows(basic)}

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

        {editable && workflow.nodes.length > 1 && (
          <button type="button" className="btn btn-plain danger-text" disabled={busy} onClick={() => onRequestDelete(step.index)}>
            删除此步骤
          </button>
        )}
      </div>

      {editable && (unsaved > 0 || broken) && (
        <div className="insp-savebar">
          <span className="muted-text">{broken ? "有一项填写不正确" : unsaved > 1 ? `${unsaved} 个步骤未保存` : "未保存的修改"}</span>
          <button
            type="button"
            className="btn btn-ghost sm"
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
    </div>
  );
}

function Evidence({ workflowId, runId, evidence }: { workflowId: string; runId: string; evidence: RunStepEvidence }) {
  const tone = evidence.status === "VERIFIED" ? "ok" : evidence.status === "SKIPPED" ? "muted" : "bad";
  return (
    <section className="evidence" aria-label="运行结果">
      <p className={`evidence-head ${tone}`}>
        <Icon name={tone === "ok" ? "check" : tone === "bad" ? "alert" : "chevronRight"} size={14} />
        <strong title={evidence.status}>{STATUS_LABELS[evidence.status] ?? evidence.status}</strong>
        {evidence.failure_code && <code>{evidence.failure_code}</code>}
      </p>
      {evidence.reason && <p>{evidence.reason}</p>}
      {evidence.observed_value && <p>实测值 <code>{evidence.observed_value}</code></p>}
      {evidence.failure_code === "VALUE_MISMATCH" && (
        <p className="muted-text">先核对实测值与业务状态，再决定是否放宽允许值。</p>
      )}
      {Object.entries(evidence.screenshots || {}).map(([phase, rel]) => (
        <figure key={phase} className="shot">
          <a href={api.artifactUrl(workflowId, runId, rel)} target="_blank" rel="noreferrer">
            <img src={api.artifactUrl(workflowId, runId, rel)} alt={`运行截图：${PHASE_LABELS[phase] ?? phase}`} loading="lazy" />
          </a>
          <figcaption>{PHASE_LABELS[phase] ?? phase}</figcaption>
        </figure>
      ))}
    </section>
  );
}

/* ---------------- Agent tab ---------------- */

function AgentTab({
  workflow,
  step,
  chatItems,
  busy,
  onSendAgentPrompt,
  onApplyProposal,
  onDiscardProposal,
}: InspectorProps & { step: StepCard | null }) {
  const [input, setInput] = useState("");
  const listRef = useRef<HTMLDivElement | null>(null);
  const isDraft = workflow?.status === "draft";

  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight, behavior: "smooth" });
  }, [chatItems.length]);

  const send = async (text = input) => {
    const t = text.trim();
    if (!t || busy) return;
    setInput("");
    await onSendAgentPrompt(t);
  };

  const conversation = chatItems.filter((c) => c.id !== "welcome");

  return (
    <div className="insp-body">
      <div className="chat" ref={listRef}>
        {conversation.length === 0 ? (
          <div className="chat-intro">
            <p>
              用自然语言描述修改。Agent 先生成<strong>预览</strong>并在画布上标出受影响的步骤，确认后才会写入草稿。
            </p>
            {isDraft && (
              <div className="chat-suggest">
                {SUGGESTIONS.map((s) => (
                  <button key={s} type="button" onClick={() => setInput(s)}>
                    {s}
                  </button>
                ))}
              </div>
            )}
          </div>
        ) : (
          conversation.map((item) => {
            const p = item.proposal;
            return (
              <div key={item.id} className={`msg ${item.role}`}>
                {item.role === "agent" && p && (
                  <div className={`msg-kind ${p.status}`}>
                    {p.status === "proposal"
                      ? "修改预览"
                      : p.status === "rejected"
                        ? `已拦截 · ${p.guardrail_code || "安全护栏"}`
                        : "需要补充信息"}
                  </div>
                )}
                <div className="msg-text">{item.text}</div>
                {p?.status === "proposal" && p.diff && <div className="msg-diff">{p.diff.summary}</div>}
                {p?.status === "proposal" && !item.applied && !item.discarded && (
                  <div className="msg-actions">
                    <button type="button" className="btn btn-primary sm" disabled={busy} onClick={() => onApplyProposal(item.id, p)}>
                      应用到草稿
                    </button>
                    <button type="button" className="btn btn-ghost sm" onClick={() => onDiscardProposal(item.id)}>
                      放弃
                    </button>
                  </div>
                )}
                {item.applied && <div className="msg-state ok"><Icon name="check" size={12} /> 已应用</div>}
                {item.discarded && <div className="msg-state">已放弃</div>}
              </div>
            );
          })
        )}
      </div>

      <div className="composer">
        <div className="composer-ctx">
          作用于：<strong>{step ? `第 ${step.index + 1} 步 ${viewStep(step).title}` : "整个工作流"}</strong>
        </div>
        {isDraft ? (
          <div className="composer-box">
            <textarea
              rows={2}
              aria-label="描述你想怎么改"
              placeholder="描述你想怎么改，Enter 发送"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void send();
                }
              }}
            />
            <button type="button" className="btn btn-primary sm" disabled={busy || !input.trim()} onClick={() => send()}>
              {busy ? "生成中…" : "发送"}
            </button>
          </div>
        ) : (
          <p className="muted-text">只能修改草稿。先创建草稿，再让 Agent 修改。</p>
        )}
      </div>
    </div>
  );
}

/* ---------------- Review tab ---------------- */

function ReviewTab({ workflow, step, diff }: InspectorProps & { step: StepCard | null }) {
  const [sim, setSim] = useState<SimulationResult | null>(null);
  const [simLoading, setSimLoading] = useState(false);
  const [simError, setSimError] = useState<string | null>(null);

  useEffect(() => {
    setSim(null);
    setSimError(null);
  }, [workflow?.id, workflow?.revision, step?.index]);

  const runSim = async () => {
    if (!workflow || !step) return;
    setSimLoading(true);
    setSimError(null);
    try {
      setSim(await api.simulateStep(workflow.id, workflow.version, step.index));
    } catch (err) {
      setSimError(err instanceof Error ? err.message : String(err));
    } finally {
      setSimLoading(false);
    }
  };

  const simulatable = step && ["assert_scoped_field", "verify_order_status", "if_else"].includes(step.action_type);

  return (
    <div className="insp-body">
      <div className="insp-scroll">
        <section className="rsec">
          <h3>版本改动</h3>
          {!diff ? (
            <p className="muted-text">暂无对比信息</p>
          ) : (
            <>
              <p className="muted-text">{diff.base_version === diff.target_version ? "与创建时相比" : `v${diff.base_version} → v${diff.target_version}`}</p>
              {diff.has_changes ? (
                <ul className="diff-list">
                  {(diff.summary_lines?.length ? diff.summary_lines : [diff.summary]).map((l, i) => (
                    <li key={i}>{l}</li>
                  ))}
                </ul>
              ) : (
                <p className="muted-text">两个版本内容相同</p>
              )}
            </>
          )}
        </section>

        <section className="rsec">
          <h3>规则模拟</h3>
          {simulatable ? (
            <>
              <p className="muted-text">用正例与反例离线检验第 {step.index + 1} 步，不连接设备。</p>
              <button type="button" className="btn btn-secondary" disabled={simLoading} onClick={runSim}>
                {simLoading ? "模拟中…" : "运行模拟"}
              </button>
              {simError && <p className="callout danger" role="alert">{simError}</p>}
              {sim && (
                <ul className="sim-list">
                  {sim.cases.map((c) => (
                    <li key={c.id}>
                      <div className="sim-title">
                        <span className="muted-text">{c.tag}</span> {c.title}
                        {c.behavior_changed && <span className="badge info">本次改动影响</span>}
                      </div>
                      <div className="sim-verdicts">
                        <span className={`badge ${!c.base ? "muted" : c.base.passed ? "ok" : "danger"}`}>
                          v{sim.base_version}：{c.base?.failure_code || "无对应断言"}
                        </span>
                        <span className={`badge ${c.target.passed ? "ok" : "danger"}`}>
                          v{sim.target_version}：{c.target.failure_code}
                        </span>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </>
          ) : (
            <p className="muted-text">选择一个「检查」或「分支」步骤后可模拟</p>
          )}
        </section>
      </div>
    </div>
  );
}
