import React, { useEffect, useState } from "react";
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

export interface ChatItem {
  id: string;
  role: "user" | "agent";
  text: string;
  proposal?: AgentProposalResponse;
  applied?: boolean;
  discarded?: boolean;
}

interface RightDrawerProps {
  workflow: WorkflowDetail | null;
  selectedStepIndex: number | null;
  diff: SemanticDiff | null;
  runs: RunSummary[];
  activeRun: RunDetail | null;
  matchingRun: RunDetail | null;
  drawerTab: "agent" | "inspector" | "review";
  setDrawerTab: (tab: "agent" | "inspector" | "review") => void;
  chatItems: ChatItem[];
  onSendAgentPrompt: (prompt: string) => Promise<void>;
  onApplyProposal: (chatId: string, proposal: AgentProposalResponse) => Promise<void>;
  onDiscardProposal: (chatId: string) => void;
  onPatchStep: (operations: PatchOperation[], rationale: string) => Promise<boolean>;
  onEditBranch: (index: number) => void;
  onSelectRun: (runId: string) => Promise<void>;
  busy: boolean;
}

export const RightDrawer: React.FC<RightDrawerProps> = ({
  workflow,
  selectedStepIndex,
  diff,
  runs,
  activeRun,
  matchingRun,
  drawerTab,
  setDrawerTab,
  chatItems,
  onSendAgentPrompt,
  onApplyProposal,
  onDiscardProposal,
  onPatchStep,
  onEditBranch,
  onSelectRun,
  busy,
}) => {
  const [promptInput, setPromptInput] = useState("");
  const [newAllowed, setNewAllowed] = useState("");
  const [simResult, setSimResult] = useState<SimulationResult | null>(null);
  const [simLoading, setSimLoading] = useState(false);
  const [simError, setSimError] = useState<string | null>(null);

  const step: StepCard | null =
    workflow && selectedStepIndex != null ? workflow.nodes[selectedStepIndex] ?? null : null;
  const isDraft = workflow?.status === "draft";

  // Editable local fields synced with selected step
  const [titleVal, setTitleVal] = useState("");
  const [targetKeyVal, setTargetKeyVal] = useState("");
  const [timeoutVal, setTimeoutVal] = useState<string>("");
  const [refreshVal, setRefreshVal] = useState<string>("");
  const [cardinalityVal, setCardinalityVal] = useState("unique");
  const [textVal, setTextVal] = useState("");
  const [notesVal, setNotesVal] = useState("");

  useEffect(() => {
    setSimResult(null);
    setSimError(null);
    if (!step) return;
    setTitleVal(step.title || "");
    setTargetKeyVal(String(step.action.target_key || ""));
    setTimeoutVal(step.timeout_s != null ? String(step.timeout_s) : "");
    setRefreshVal(step.max_refreshes != null ? String(step.max_refreshes) : "");
    setCardinalityVal(String(step.action.cardinality || "unique"));
    setTextVal(String(step.action.text || ""));
    setNotesVal(String(step.action.notes || ""));
  }, [workflow?.id, workflow?.version, selectedStepIndex, step?.title, step?.timeout_s, step?.max_refreshes]);

  const handleSend = async () => {
    const trimmed = promptInput.trim();
    if (!trimmed || busy) return;
    setPromptInput("");
    await onSendAgentPrompt(trimmed);
  };

  const handleSaveBasicFields = async () => {
    if (!step || !isDraft) return;
    const fields: Record<string, unknown> = { label: titleVal, intent: titleVal, notes: notesVal };
    if (step.action_type === "assert_scoped_field") {
      fields.target_key = targetKeyVal;
      fields.cardinality = cardinalityVal;
      if (timeoutVal !== "") fields.timeout_s = Number(timeoutVal);
      if (refreshVal !== "") fields.max_refreshes = Number(refreshVal);
    } else if (step.action_type === "verify_order_status") {
      if (timeoutVal !== "") fields.status_wait_seconds = Number(timeoutVal);
      if (refreshVal !== "") fields.refresh_retries = Number(refreshVal);
    } else if (step.action_type === "wait" && timeoutVal !== "") {
      fields.duration = Number(timeoutVal);
    } else if (step.action_type === "input_text") {
      fields.text = textVal;
    }
    await onPatchStep([{ op: "update_step", index: step.index, fields }], `微调步骤 ${step.index + 1}`);
  };

  const handleAddAllowed = async () => {
    const val = newAllowed.trim();
    if (!val || !step || !isDraft) return;
    const key = step.action_type === "verify_order_status" ? "status_texts" : "expected_values";
    const next = Array.from(new Set([...step.expected_values, val]));
    setNewAllowed("");
    await onPatchStep(
      [{ op: "update_step", index: step.index, fields: { [key]: next } }],
      `允许状态新增「${val}」`
    );
  };

  const handleRemoveAllowed = async (val: string) => {
    if (!step || !isDraft || step.expected_values.length <= 1) return;
    const key = step.action_type === "verify_order_status" ? "status_texts" : "expected_values";
    const next = step.expected_values.filter((v) => v !== val);
    await onPatchStep(
      [{ op: "update_step", index: step.index, fields: { [key]: next } }],
      `允许状态移除「${val}」`
    );
  };

  const handleRunSim = async () => {
    if (!workflow || !step) return;
    setSimLoading(true);
    setSimError(null);
    try {
      const res = await api.simulateStep(workflow.id, workflow.version, step.index);
      setSimResult(res);
    } catch (err) {
      setSimError(err instanceof Error ? err.message : String(err));
    } finally {
      setSimLoading(false);
    }
  };

  const activeStepEvidence =
    matchingRun && selectedStepIndex != null
      ? matchingRun.steps.find((s) => s.index === selectedStepIndex)
      : undefined;

  return (
    <>
      <div className="drawer-tabs">
        <button
          type="button"
          className={`drawer-tab ${drawerTab === "agent" ? "active" : ""}`}
          onClick={() => setDrawerTab("agent")}
        >
          ✦ Agent 调整
        </button>
        <button
          type="button"
          className={`drawer-tab ${drawerTab === "inspector" ? "active" : ""}`}
          onClick={() => setDrawerTab("inspector")}
        >
          ⚙ 节点微调
        </button>
        <button
          type="button"
          className={`drawer-tab ${drawerTab === "review" ? "active" : ""}`}
          onClick={() => setDrawerTab("review")}
        >
          📊 Diff/模拟/证据
        </button>
      </div>

      {/* TAB 1: Agent Natural-Language Copilot */}
      {drawerTab === "agent" && (
        <div className="drawer-content">
          <div className="banner violet" style={{ margin: "10px 12px 0", borderRadius: 8 }}>
            <div style={{ display: "flex", justifyContent: "space-between", gap: 6 }}>
              <span>
                绑定节点：<strong>{step ? `#${step.index + 1} ${step.title}` : "整条草稿"}</strong>
              </span>
              <span style={{ fontFamily: "var(--mono)", fontSize: 10.5 }}>仅提议 · 不可发布</span>
            </div>
          </div>

          <div className="chat-messages">
            {chatItems.map((item) => (
              <div
                key={item.id}
                className={`chat-msg ${item.role === "user" ? "user" : "agent"} ${
                  item.proposal?.status === "proposal"
                    ? "proposal"
                    : item.proposal?.status === "rejected"
                      ? "rejected"
                      : ""
                }`}
              >
                {item.role === "agent" && item.proposal && (
                  <div style={{ fontSize: 10.5, fontFamily: "var(--mono)", opacity: 0.75, marginBottom: 4 }}>
                    {item.proposal.status === "proposal"
                      ? `✦ 候选变更预览 (${item.proposal.mode})`
                      : item.proposal.status === "rejected"
                        ? `⛔ 安全护栏拦截 (${item.proposal.guardrail_code || "GUARDRAIL"})`
                        : `💬 需要确认 (${item.proposal.mode})`}
                  </div>
                )}
                <div>{item.text}</div>

                {item.proposal?.status === "proposal" && item.proposal.diff && (
                  <div
                    style={{
                      marginTop: 7,
                      background: "#fff",
                      border: "1px solid #ddd6fe",
                      borderRadius: 7,
                      padding: "6px 8px",
                      fontSize: 11.5,
                      color: "#5b21b6",
                    }}
                  >
                    <strong>语义变更：</strong>
                    {item.proposal.diff.summary}
                  </div>
                )}

                {item.proposal?.status === "proposal" && !item.applied && !item.discarded && (
                  <div style={{ display: "flex", gap: 7, marginTop: 8 }}>
                    <button
                      type="button"
                      className="btn sm success"
                      disabled={busy}
                      onClick={() => onApplyProposal(item.id, item.proposal!)}
                    >
                      ✓ 应用到草稿
                    </button>
                    <button
                      type="button"
                      className="btn sm"
                      onClick={() => onDiscardProposal(item.id)}
                    >
                      ✕ 放弃
                    </button>
                  </div>
                )}
                {item.applied && (
                  <div style={{ marginTop: 6 }}>
                    <span className="pill assert">✓ 已应用到草稿（线上版本不受影响）</span>
                  </div>
                )}
                {item.discarded && (
                  <div style={{ marginTop: 6 }}>
                    <span className="pill amber">已放弃预览</span>
                  </div>
                )}
              </div>
            ))}
          </div>

          <div className="quick-bar">
            <button
              type="button"
              className="qp"
              onClick={() => setPromptInput("加上允许状态「待取件」，超时改成 15 秒，刷新 2 次")}
            >
              ✨ 加允许状态+改超时
            </button>
            <button
              type="button"
              className="qp"
              onClick={() => setPromptInput("在当前步骤后面插入一个检查核对项，允许「已生效」「已完成」")}
            >
              ➕ 插检查核对项
            </button>
            <button
              type="button"
              className="qp warn"
              onClick={() => setPromptInput("直接帮我发布草稿到线上生效")}
            >
              🛡 测护栏：禁止直发
            </button>
          </div>

          <div className="chat-input-bar">
            <input
              type="text"
              placeholder={
                isDraft
                  ? "自然语言调整当前节点或插入检查项..."
                  : "当前是只读版本，请先点顶部「新建草稿」"
              }
              value={promptInput}
              onChange={(e) => setPromptInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") handleSend();
              }}
            />
            <button type="button" className="btn violet" disabled={busy} onClick={handleSend}>
              发送
            </button>
          </div>
        </div>
      )}

      {/* TAB 2: Structured Node Inspector */}
      {drawerTab === "inspector" && (
        <div className="drawer-content">
          <div className="drawer-scroll">
            {!step ? (
              <div className="banner">请在左侧画布点击任意节点进行查看或微调。</div>
            ) : (
              <>
                {!isDraft && (
                  <div className="banner amber">
                    当前版本 v{workflow?.version} 状态为 <strong>{workflow?.status}</strong>（只读不可变）。如需修改请先点击顶部「新建草稿」。
                  </div>
                )}
                {step.node_kind === "risk" && (
                  <div className="banner rose">
                    <strong>高风险副作用护栏：</strong>不可逆步骤严禁自动重试，且运行时恢复 Agent 无权调用。
                  </div>
                )}

                <div className="field">
                  <label>步骤名称（用于画布与报告审阅）</label>
                  <input
                    type="text"
                    disabled={!isDraft}
                    value={titleVal}
                    onChange={(e) => setTitleVal(e.target.value)}
                  />
                </div>

                {step.node_kind === "branch" && (
                  <div className="field">
                    <label>条件分支与汇合</label>
                    <div>{step.summary}</div>
                    {isDraft && (
                      <button type="button" className="btn sm" disabled={busy} onClick={() => onEditBranch(step.index)}>
                        配置条件分支
                      </button>
                    )}
                  </div>
                )}

                {step.node_kind === "assert" && (
                  <>
                    <div className="field">
                      <label>允许状态文案（支持 (*) 括号通配，零代码修改）</label>
                      <div className="chips">
                        {step.expected_values.map((v) => (
                          <span key={v} className="chip">
                            {v}
                            {isDraft && (
                              <button type="button" onClick={() => handleRemoveAllowed(v)}>
                                ×
                              </button>
                            )}
                          </span>
                        ))}
                      </div>
                      {isDraft && (
                        <div style={{ display: "flex", gap: 6 }}>
                          <input
                            type="text"
                            placeholder="如：已报 / 待取件 / 已签收(*)"
                            value={newAllowed}
                            onChange={(e) => setNewAllowed(e.target.value)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter") handleAddAllowed();
                            }}
                          />
                          <button type="button" className="btn sm primary" onClick={handleAddAllowed}>
                            添加
                          </button>
                        </div>
                      )}
                    </div>

                    {step.action_type === "assert_scoped_field" && (
                      <div className="field-row">
                        <div className="field">
                          <label>目标标识 target_key</label>
                          <input
                            type="text"
                            disabled={!isDraft}
                            value={targetKeyVal}
                            onChange={(e) => setTargetKeyVal(e.target.value)}
                          />
                        </div>
                        <div className="field">
                          <label>多目标策略</label>
                          <select
                            disabled={!isDraft}
                            value={cardinalityVal}
                            onChange={(e) => setCardinalityVal(e.target.value)}
                          >
                            <option value="unique">严格唯一 unique</option>
                            <option value="topmost">仅顶部最新行 topmost</option>
                          </select>
                        </div>
                      </div>
                    )}

                    <div className="field-row">
                      <div className="field">
                        <label>只读等待超时（秒）</label>
                        <input
                          type="number"
                          min={0}
                          max={60}
                          disabled={!isDraft}
                          value={timeoutVal}
                          onChange={(e) => setTimeoutVal(e.target.value)}
                        />
                      </div>
                      <div className="field">
                        <label>只读刷新上限（次）</label>
                        <input
                          type="number"
                          min={0}
                          max={3}
                          disabled={!isDraft}
                          value={refreshVal}
                          onChange={(e) => setRefreshVal(e.target.value)}
                        />
                      </div>
                    </div>
                  </>
                )}

                {step.action_type === "input_text" && (
                  <div className="field">
                    <label>输入文本（支持 {"{{param}}"} 参数占位）</label>
                    <input
                      type="text"
                      disabled={!isDraft}
                      value={textVal}
                      onChange={(e) => setTextVal(e.target.value)}
                    />
                  </div>
                )}

                {step.action_type === "wait" && (
                  <div className="field">
                    <label>等待时长（秒）</label>
                    <input
                      type="number"
                      min={0}
                      max={60}
                      disabled={!isDraft}
                      value={timeoutVal}
                      onChange={(e) => setTimeoutVal(e.target.value)}
                    />
                  </div>
                )}

                <div className="field">
                  <label>步骤备注（同时供审核与异常恢复参考）</label>
                  <input
                    type="text"
                    disabled={!isDraft}
                    value={notesVal}
                    onChange={(e) => setNotesVal(e.target.value)}
                  />
                </div>

                {isDraft && (
                  <div style={{ display: "flex", gap: 8, marginBottom: 14 }}>
                    <button
                      type="button"
                      className="btn primary"
                      disabled={busy}
                      onClick={handleSaveBasicFields}
                    >
                      保存节点微调
                    </button>
                    {workflow && workflow.nodes.length > 1 && (
                      <button
                        type="button"
                        className="btn"
                        style={{ color: "var(--risk)", borderColor: "#fecdd3" }}
                        disabled={busy}
                        onClick={() =>
                          onPatchStep(
                            [{ op: "delete_step", index: step.index }],
                            `删除步骤 ${step.index + 1}`
                          )
                        }
                      >
                        删除节点
                      </button>
                    )}
                  </div>
                )}

                <div className="field">
                  <label>节点原始结构（与 CLI / macro.json 1:1 一致）</label>
                  <pre className="code-mini">{JSON.stringify(step.action, null, 2)}</pre>
                </div>
              </>
            )}
          </div>
        </div>
      )}

      {/* TAB 3: Semantic Diff, Deterministic Rule Simulator & Trial Evidence */}
      {drawerTab === "review" && (
        <div className="drawer-content">
          <div className="drawer-scroll">
            <h4 style={{ margin: "0 0 8px", fontSize: 13 }}>1. 业务语义 Diff（零 LLM 计算）</h4>
            <div className={`banner ${diff?.has_changes ? "amber" : "emerald"}`}>
              {diff ? (
                <>
                  <div style={{ fontSize: 11, fontFamily: "var(--mono)", marginBottom: 4 }}>
                    对比 v{diff.base_version} → v{diff.target_version}
                  </div>
                  <div>{diff.summary}</div>
                </>
              ) : (
                "暂无差异信息"
              )}
            </div>

            <h4 style={{ margin: "14px 0 8px", fontSize: 13 }}>2. 断言与分支模拟</h4>
            {step && ["assert_scoped_field", "verify_order_status", "if_else"].includes(step.action_type) ? (
              <>
                <button
                  type="button"
                  className="btn sm primary"
                  disabled={simLoading}
                  onClick={handleRunSim}
                  style={{ marginBottom: 10 }}
                >
                  {simLoading ? "模拟中..." : step.node_kind === "branch"
                    ? `模拟第 ${step.index + 1} 步的分支`
                    : `运行 #${step.index + 1} [${step.title}] 正/反例校验`}
                </button>
                {simError && <div className="banner rose">{simError}</div>}
                {simResult &&
                  simResult.cases.map((c) => (
                    <div
                      key={c.id}
                      style={{
                        border: "1px solid var(--border)",
                        borderRadius: 9,
                        padding: "8px 10px",
                        marginBottom: 7,
                        background: c.behavior_changed ? "#f0fdf4" : "#fcfdff",
                      }}
                    >
                      <div style={{ fontSize: 11, fontWeight: 700, color: "var(--muted)" }}>
                        {c.tag} {c.behavior_changed ? "· ★ 本次改动生效" : ""}
                      </div>
                      <div style={{ fontSize: 12, fontWeight: 600, margin: "2px 0 5px" }}>
                        {c.title}
                      </div>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                        <span className={`pill ${c.base?.passed ? "assert" : "risk"}`}>
                          v{simResult.base_version}: {c.base?.failure_code || "无对应断言"}
                        </span>
                        <span className={`pill ${c.target.passed ? "assert" : "risk"}`}>
                          v{simResult.target_version}: {c.target.failure_code}
                        </span>
                      </div>
                    </div>
                  ))}
              </>
            ) : (
              <div className="banner">选择一个断言或条件分支来模拟。</div>
            )}

            <h4 style={{ margin: "14px 0 8px", fontSize: 13 }}>3. 试跑记录与分步证据</h4>
            {runs.length === 0 ? (
              <div className="banner">暂无运行记录。连接手机后点击顶部「真机试跑」即可在此查看截图与失败分诊。</div>
            ) : (
              <>
                <div className="field">
                  <select
                    value={activeRun?.run_id || ""}
                    onChange={(e) => {
                      if (e.target.value) onSelectRun(e.target.value);
                    }}
                  >
                    <option value="">选择一次试跑/运行记录...</option>
                    {runs.map((r) => (
                      <option key={r.run_id} value={r.run_id}>
                        {r.run_id} · v{r.workflow_version} · {r.status}
                      </option>
                    ))}
                  </select>
                </div>

                {activeRun && !matchingRun && (
                  <div className="banner amber">
                    这次运行对应其他版本或修订，已隐藏画布步骤标记。
                  </div>
                )}

                {activeStepEvidence && workflow && activeRun && (
                  <div
                    className={`banner ${
                      activeStepEvidence.status === "VERIFIED"
                        ? "emerald"
                        : activeStepEvidence.status === "UNKNOWN_OUTCOME"
                          ? "rose"
                          : "amber"
                    }`}
                  >
                    <div>
                      <strong>
                        步骤 #{activeStepEvidence.index + 1}：{activeStepEvidence.status}
                        {activeStepEvidence.failure_code ? ` (${activeStepEvidence.failure_code})` : ""}
                      </strong>
                    </div>
                    {activeStepEvidence.reason && (
                      <div style={{ marginTop: 4 }}>{activeStepEvidence.reason}</div>
                    )}
                    {activeStepEvidence.observed_value && (
                      <div style={{ marginTop: 4 }}>
                        实测值：<code>{activeStepEvidence.observed_value}</code>
                      </div>
                    )}
                    {activeStepEvidence.failure_code === "VALUE_MISMATCH" && (
                      <div style={{ marginTop: 4 }}>请先核对实测值和业务状态，再决定是否调整允许集合。</div>
                    )}
                    {Object.entries(activeStepEvidence.screenshots || {}).map(([phase, rel]) => (
                      <div key={phase} style={{ marginTop: 8 }}>
                        <div style={{ fontSize: 11, fontWeight: 700, marginBottom: 3 }}>
                          截图 ({phase})
                        </div>
                        <img
                          src={api.artifactUrl(workflow.id, activeRun.run_id, rel)}
                          alt={phase}
                          style={{
                            width: "100%",
                            maxHeight: 240,
                            objectFit: "contain",
                            borderRadius: 8,
                            border: "1px solid var(--border)",
                            background: "#0f172a",
                          }}
                        />
                      </div>
                    ))}
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      )}
    </>
  );
};
