import React, { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import type {
  AgentProposalResponse,
  PatchOperation,
  RunDetail,
  RunSummary,
  SemanticDiff,
  SimulationResult,
  StepCard,
  WorkflowDetail,
} from "../types";
import { KIND_LABELS } from "./StepNode";
import { Field, Icon } from "./ui";

export interface ChatItem {
  id: string;
  role: "user" | "agent";
  text: string;
  proposal?: AgentProposalResponse;
  applied?: boolean;
  discarded?: boolean;
}

export type InspectorTab = "step" | "agent" | "review";

interface InspectorProps {
  workflow: WorkflowDetail | null;
  selectedStepIndex: number | null;
  diff: SemanticDiff | null;
  runs: RunSummary[];
  activeRun: RunDetail | null;
  matchingRun: RunDetail | null;
  tab: InspectorTab;
  setTab: (tab: InspectorTab) => void;
  chatItems: ChatItem[];
  onSendAgentPrompt: (prompt: string) => Promise<void>;
  onApplyProposal: (chatId: string, proposal: AgentProposalResponse) => Promise<void>;
  onDiscardProposal: (chatId: string) => void;
  onPatchStep: (operations: PatchOperation[], rationale: string) => Promise<boolean>;
  onRequestDelete: (index: number) => void;
  onEditBranch: (index: number) => void;
  onSelectRun: (runId: string) => Promise<void>;
  onCreateDraft: () => void;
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
const statusLabel = (s: string) => STATUS_LABELS[s] ? `${STATUS_LABELS[s]}（${s}）` : s;

const SUGGESTIONS = [
  "加上允许状态「待取件」，超时改成 15 秒，刷新 2 次",
  "在当前步骤后面插入一个检查核对项，允许「已生效」「已完成」",
];

export const Inspector: React.FC<InspectorProps> = (props) => {
  const { workflow, selectedStepIndex, tab, setTab, onCollapse } = props;
  const step: StepCard | null =
    workflow && selectedStepIndex != null ? workflow.nodes[selectedStepIndex] ?? null : null;

  return (
    <>
      <div className="insp-tabs" role="tablist">
        <button type="button" role="tab" aria-selected={tab === "step"} className={tab === "step" ? "on" : ""} onClick={() => setTab("step")}>
          <Icon name="sliders" size={14} /> 步骤
        </button>
        <button type="button" role="tab" aria-selected={tab === "agent"} className={tab === "agent" ? "on" : ""} onClick={() => setTab("agent")}>
          <Icon name="sparkles" size={14} /> Agent
        </button>
        <button type="button" role="tab" aria-selected={tab === "review"} className={tab === "review" ? "on" : ""} onClick={() => setTab("review")}>
          <Icon name="layers" size={14} /> 审阅
          {props.diff?.has_changes && <span className="tab-dot" aria-label="有改动" />}
        </button>
        <button type="button" className="icon-btn insp-collapse" title="收起面板" aria-label="收起面板" onClick={onCollapse}>
          <Icon name="chevronRight" size={16} />
        </button>
      </div>
      {tab === "step" && <StepTab {...props} step={step} />}
      {tab === "agent" && <AgentTab {...props} step={step} />}
      {tab === "review" && <ReviewTab {...props} step={step} />}
    </>
  );
};

/* ---------------- Step tab ---------------- */

function StepTab({
  workflow,
  step,
  busy,
  onPatchStep,
  onRequestDelete,
  onEditBranch,
  onCreateDraft,
  matchingRun,
  mode,
}: InspectorProps & { step: StepCard | null }) {
  const isDraft = workflow?.status === "draft";

  const initial = useMemo(
    () =>
      step
        ? {
            title: step.title || "",
            targetKey: String(step.action.target_key || ""),
            timeout: step.timeout_s != null ? String(step.timeout_s) : "",
            refresh: step.max_refreshes != null ? String(step.max_refreshes) : "",
            cardinality: String(step.action.cardinality || "unique"),
            text: String(step.action.text || ""),
            notes: String(step.action.notes || ""),
          }
        : null,
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [workflow?.id, workflow?.version, workflow?.revision, step?.index]
  );
  const [form, setForm] = useState(initial);
  const [newAllowed, setNewAllowed] = useState("");
  useEffect(() => setForm(initial), [initial]);

  if (!workflow) return <div className="insp-empty">未选择工作流</div>;
  if (!step || !form) {
    return (
      <div className="insp-empty">
        <Icon name="sliders" size={24} />
        <p>在画布上点击一个步骤查看详情。</p>
        <p className="muted-text">提示：可以用 ↑ ↓ 键在步骤间移动。</p>
      </div>
    );
  }

  const dirty = initial != null && JSON.stringify(form) !== JSON.stringify(initial);
  const set = (k: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) =>
    setForm({ ...form, [k]: e.target.value });

  const save = async () => {
    const fields: Record<string, unknown> = { label: form.title, intent: form.title, notes: form.notes };
    if (step.action_type === "assert_scoped_field") {
      fields.target_key = form.targetKey;
      fields.cardinality = form.cardinality;
      if (form.timeout !== "") fields.timeout_s = Number(form.timeout);
      if (form.refresh !== "") fields.max_refreshes = Number(form.refresh);
    } else if (step.action_type === "verify_order_status") {
      if (form.timeout !== "") fields.status_wait_seconds = Number(form.timeout);
      if (form.refresh !== "") fields.refresh_retries = Number(form.refresh);
    } else if (step.action_type === "wait" && form.timeout !== "") {
      fields.duration = Number(form.timeout);
    } else if (step.action_type === "input_text") {
      fields.text = form.text;
    }
    await onPatchStep([{ op: "update_step", index: step.index, fields }], `修改第 ${step.index + 1} 步`);
  };

  const allowedKey = step.action_type === "verify_order_status" ? "status_texts" : "expected_values";
  const addAllowed = async () => {
    const val = newAllowed.trim();
    if (!val) return;
    setNewAllowed("");
    const next = Array.from(new Set([...step.expected_values, val]));
    await onPatchStep([{ op: "update_step", index: step.index, fields: { [allowedKey]: next } }], `允许值新增「${val}」`);
  };
  const removeAllowed = async (val: string) => {
    if (step.expected_values.length <= 1) return;
    const next = step.expected_values.filter((v) => v !== val);
    await onPatchStep([{ op: "update_step", index: step.index, fields: { [allowedKey]: next } }], `允许值移除「${val}」`);
  };

  const evidence = mode === "run" ? matchingRun?.steps.find((s) => s.index === step.index) : undefined;
  const isAssert = step.node_kind === "assert";
  const hasTimeout = isAssert || step.action_type === "wait";

  const readRows: Array<[string, React.ReactNode]> = [];
  if (!isDraft) {
    if (step.action.target_key) readRows.push(["目标标识", <code key="tk">{String(step.action.target_key)}</code>]);
    if (step.action_type === "assert_scoped_field") readRows.push(["多目标策略", form.cardinality === "topmost" ? "仅顶部最新行" : "严格唯一"]);
    if (step.timeout_s != null) readRows.push([step.action_type === "wait" ? "等待时长" : "等待超时", `${step.timeout_s} 秒`]);
    if (step.max_refreshes != null) readRows.push(["刷新上限", `${step.max_refreshes} 次`]);
    if (step.action_type === "input_text") readRows.push(["输入文本", <code key="tx">{form.text}</code>]);
    if (step.page) readRows.push(["页面", <code key="pg">{step.page}</code>]);
    if (form.notes) readRows.push(["备注", form.notes]);
  }

  return (
    <div className="insp-body">
      <div className="insp-scroll">
        <div className="step-head">
          <div className="step-head-meta">
            <span className={`kind-chip kind-${step.node_kind}`}>{KIND_LABELS[step.node_kind] ?? step.node_kind}</span>
            <span className="mono muted-text">
              #{step.index + 1} · {step.step_id}
            </span>
          </div>
          <h2 className="step-head-title">{step.title}</h2>
          {step.summary && step.summary !== step.title && <p className="muted-text">{step.summary}</p>}
        </div>

        {!isDraft && (
          <div className="callout neutral">
            <Icon name="shield" size={15} />
            <div className="callout-main">
              <p>
                线上版本 v{workflow.version} 只读。
              </p>
            </div>
            <button type="button" className="btn btn-ghost sm" disabled={busy} onClick={onCreateDraft}>
              创建草稿以修改
            </button>
          </div>
        )}
        {step.node_kind === "risk" && (
          <div className="callout danger">
            <Icon name="alert" size={15} />
            <div className="callout-main">
              <p>
                <strong>不可逆步骤。</strong>运行时禁止自动重试，恢复 Agent 也无权调用。
              </p>
            </div>
          </div>
        )}

        {evidence && (
          <div className={`evidence ${evidence.status === "VERIFIED" ? "ok" : evidence.status === "SKIPPED" ? "muted" : "bad"}`}>
            <div className="evidence-head">
              <strong>运行结果：{statusLabel(evidence.status)}</strong>
              {evidence.failure_code && <code>{evidence.failure_code}</code>}
            </div>
            {evidence.reason && <p>{evidence.reason}</p>}
            {evidence.observed_value && (
              <p>
                实测值 <code>{evidence.observed_value}</code>
              </p>
            )}
          </div>
        )}

        {/* Allowed values */}
        {isAssert && (
          <Field label="允许的值" hint={isDraft ? "支持 (*) 括号通配，例如 已签收(*)" : undefined}>
            <div className="tags">
              {step.expected_values.length === 0 && <span className="muted-text">未设置</span>}
              {step.expected_values.map((v) => (
                <span key={v} className="tag ok">
                  {v}
                  {isDraft && step.expected_values.length > 1 && (
                    <button type="button" aria-label={`移除 ${v}`} disabled={busy} onClick={() => removeAllowed(v)}>
                      <Icon name="x" size={12} />
                    </button>
                  )}
                </span>
              ))}
            </div>
            {isDraft && (
              <div className="inline-add">
                <input
                  className="inp"
                  placeholder="添加允许值，回车确认"
                  value={newAllowed}
                  onChange={(e) => setNewAllowed(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && addAllowed()}
                />
                <button type="button" className="btn btn-ghost sm" disabled={!newAllowed.trim() || busy} onClick={addAllowed}>
                  添加
                </button>
              </div>
            )}
          </Field>
        )}

        {step.node_kind === "branch" && (
          <Field label="条件分支">
            <p className="muted-text" style={{ margin: "0 0 8px" }}>{step.summary}</p>
            {isDraft && (
              <button type="button" className="btn btn-ghost sm" disabled={busy} onClick={() => onEditBranch(step.index)}>
                <Icon name="git" size={14} /> 配置分支条件
              </button>
            )}
          </Field>
        )}

        {isDraft ? (
          <>
            <Field label="步骤名称" htmlFor="insp-title">
              <input id="insp-title" className="inp" value={form.title} onChange={set("title")} />
            </Field>
            {step.action_type === "assert_scoped_field" && (
              <div className="grid g2">
                <Field label="目标标识" hint="target_key">
                  <input className="inp mono" value={form.targetKey} onChange={set("targetKey")} />
                </Field>
                <Field label="多目标时">
                  <select className="inp" value={form.cardinality} onChange={set("cardinality")}>
                    <option value="unique">严格唯一</option>
                    <option value="topmost">仅顶部最新行</option>
                  </select>
                </Field>
              </div>
            )}
            {hasTimeout && (
              <div className="grid g2">
                <Field label={step.action_type === "wait" ? "等待时长（秒）" : "等待超时（秒）"}>
                  <input type="number" min={0} max={60} className="inp" value={form.timeout} onChange={set("timeout")} />
                </Field>
                {isAssert && (
                  <Field label="刷新上限（次）">
                    <input type="number" min={0} max={3} className="inp" value={form.refresh} onChange={set("refresh")} />
                  </Field>
                )}
              </div>
            )}
            {step.action_type === "input_text" && (
              <Field label="输入文本" hint="支持 {{param}} 参数占位">
                <input className="inp mono" value={form.text} onChange={set("text")} />
              </Field>
            )}
            <Field label="备注" hint="供审阅与异常恢复参考">
              <textarea className="inp" rows={2} value={form.notes} onChange={set("notes")} />
            </Field>
          </>
        ) : (
          readRows.length > 0 && (
            <dl className="kv">
              {readRows.map(([k, v]) => (
                <React.Fragment key={k}>
                  <dt>{k}</dt>
                  <dd>{v}</dd>
                </React.Fragment>
              ))}
            </dl>
          )
        )}

        <details className="raw">
          <summary>原始定义（与 macro.json 一致）</summary>
          <pre className="code">{JSON.stringify(step.action, null, 2)}</pre>
        </details>

        {isDraft && workflow.nodes.length > 1 && (
          <button type="button" className="btn btn-ghost danger-text sm" disabled={busy} onClick={() => onRequestDelete(step.index)}>
            <Icon name="trash" size={14} /> 删除此步骤
          </button>
        )}
      </div>

      {isDraft && dirty && (
        <div className="insp-savebar">
          <span className="muted-text">未保存的修改</span>
          <span>
            <button type="button" className="btn btn-ghost sm" onClick={() => setForm(initial)}>
              还原
            </button>
            <button type="button" className="btn btn-primary sm" disabled={busy} onClick={save}>
              保存
            </button>
          </span>
        </div>
      )}
    </div>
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
  onCreateDraft,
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
            <Icon name="sparkles" size={22} />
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
          作用于：<strong>{step ? `#${step.index + 1} ${step.title}` : "整个工作流"}</strong>
        </div>
        {isDraft ? (
          <div className="composer-box">
            <textarea
              rows={2}
              placeholder="描述你想怎么改…（Enter 发送，Shift+Enter 换行）"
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
          <div className="callout neutral">
            <div className="callout-main">
              <p>线上版本只读，Agent 只能修改草稿。</p>
            </div>
            <button type="button" className="btn btn-ghost sm" disabled={busy} onClick={onCreateDraft}>
              创建草稿
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

/* ---------------- Review tab ---------------- */

function ReviewTab({
  workflow,
  step,
  diff,
  runs,
  activeRun,
  matchingRun,
  onSelectRun,
}: InspectorProps & { step: StepCard | null }) {
  const [sim, setSim] = useState<SimulationResult | null>(null);
  const [simLoading, setSimLoading] = useState(false);
  const [simError, setSimError] = useState<string | null>(null);

  useEffect(() => {
    setSim(null);
    setSimError(null);
  }, [workflow?.id, workflow?.version, step?.index]);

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

  const evidence = matchingRun && step ? matchingRun.steps.find((s) => s.index === step.index) : undefined;
  const simulatable = step && ["assert_scoped_field", "verify_order_status", "if_else"].includes(step.action_type);

  return (
    <div className="insp-body">
      <div className="insp-scroll">
        <section className="rsec">
          <h3>版本改动</h3>
          {!diff ? (
            <p className="muted-text">暂无对比信息。</p>
          ) : (
            <>
              <p className="muted-text mono">
                v{diff.base_version} → v{diff.target_version}
              </p>
              {diff.has_changes ? (
                <ul className="diff-list">
                  {(diff.summary_lines?.length ? diff.summary_lines : [diff.summary]).map((l, i) => (
                    <li key={i}>{l}</li>
                  ))}
                </ul>
              ) : (
                <p className="muted-text">与基线版本相同。</p>
              )}
            </>
          )}
        </section>

        <section className="rsec">
          <h3>规则模拟</h3>
          {simulatable && step ? (
            <>
              <p className="muted-text">用正例与反例离线检验第 {step.index + 1} 步，不连接设备。</p>
              <button type="button" className="btn btn-ghost sm" disabled={simLoading} onClick={runSim}>
                <Icon name="play" size={12} /> {simLoading ? "模拟中…" : "运行模拟"}
              </button>
              {simError && <div className="callout danger"><p>{simError}</p></div>}
              {sim && (
                <ul className="sim-list">
                  {sim.cases.map((c) => (
                    <li key={c.id} className={c.behavior_changed ? "changed" : ""}>
                      <div className="sim-title">
                        <span className="muted-text">{c.tag}</span> {c.title}
                        {c.behavior_changed && <span className="badge info">本次改动影响</span>}
                      </div>
                      <div className="sim-verdicts">
                        <span className={`badge ${c.base?.passed ? "ok" : "danger"}`}>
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
            <p className="muted-text">选择一个「检查」或「分支」步骤后可模拟。</p>
          )}
        </section>

        <section className="rsec">
          <h3>运行记录</h3>
          {runs.length === 0 ? (
            <p className="muted-text">还没有运行记录。连接设备后点击顶部「试跑」。</p>
          ) : (
            <>
              <select
                className="inp"
                value={activeRun?.run_id || ""}
                onChange={(e) => e.target.value && onSelectRun(e.target.value)}
              >
                <option value="">选择一次运行…</option>
                {runs.map((r) => (
                  <option key={r.run_id} value={r.run_id}>
                    {new Date(r.started_at * 1000).toLocaleString()} · v{r.workflow_version} · {r.status}
                  </option>
                ))}
              </select>
              {activeRun && !matchingRun && (
                <p className="muted-text" style={{ marginTop: 8 }}>
                  这次运行来自其他版本，画布上不显示其结果。
                </p>
              )}
              {matchingRun && !step && <p className="muted-text">点击画布上的步骤查看该步证据。</p>}
              {evidence && workflow && activeRun && (
                <div className={`evidence ${evidence.status === "VERIFIED" ? "ok" : evidence.status === "SKIPPED" ? "muted" : "bad"}`}>
                  <div className="evidence-head">
                    <strong>
                      第 {evidence.index + 1} 步 · {statusLabel(evidence.status)}
                    </strong>
                    {evidence.failure_code && <code>{evidence.failure_code}</code>}
                  </div>
                  {evidence.reason && <p>{evidence.reason}</p>}
                  {evidence.observed_value && (
                    <p>
                      实测值 <code>{evidence.observed_value}</code>
                    </p>
                  )}
                  {evidence.failure_code === "VALUE_MISMATCH" && (
                    <p className="muted-text">先核对实测值与业务状态，再决定是否放宽允许值。</p>
                  )}
                  {Object.entries(evidence.screenshots || {}).map(([phase, rel]) => (
                    <figure key={phase} className="shot">
                      <a href={api.artifactUrl(workflow.id, activeRun.run_id, rel)} target="_blank" rel="noreferrer">
                        <img src={api.artifactUrl(workflow.id, activeRun.run_id, rel)} alt={phase} />
                      </a>
                      <figcaption>{phase}</figcaption>
                    </figure>
                  ))}
                </div>
              )}
            </>
          )}
        </section>
      </div>
    </div>
  );
}
