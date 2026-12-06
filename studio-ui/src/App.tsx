import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  BackgroundVariant,
  Controls,
  MarkerType,
  MiniMap,
  PanOnScrollMode,
  ReactFlow,
  useReactFlow,
  useStore,
  type EdgeTypes,
  type NodeOrigin,
  type NodeTypes,
} from "@xyflow/react";
import { api } from "./api";
import { BranchEditor } from "./components/BranchEditor";
import { PlusEdge, type PlusFlowEdge } from "./components/PlusEdge";
import { RightDrawer, type ChatItem } from "./components/RightDrawer";
import { SidePanel } from "./components/SidePanel";
import { BRANCHED_WIDTH, layoutFlow, STEP_HEIGHT, STEP_WIDTH } from "./flowLayout";
import {
  AppendNode,
  StepNode,
  type AppendFlowNode,
  type StepFlowNode,
} from "./components/StepNode";
import type {
  AgentProposalResponse,
  DeviceInfo,
  PatchOperation,
  RunDetail,
  RunSummary,
  SemanticDiff,
  WorkflowDetail,
  WorkflowListItem,
} from "./types";

const nodeTypes: NodeTypes = {
  stepNode: StepNode,
  appendNode: AppendNode,
};

const edgeTypes: EdgeTypes = {
  plusEdge: PlusEdge,
};

const NODE_ORIGIN: NodeOrigin = [0.5, 0];

function CanvasViewport({ workflowKey, contentWidth }: { workflowKey: string; contentWidth: number }) {
  const width = useStore((state) => state.width);
  const { getViewport, setViewport, viewportInitialized } = useReactFlow();
  const previous = useRef<{ width: number; workflowKey: string; contentWidth: number; fitZoom: number } | null>(null);

  useLayoutEffect(() => {
    if (!viewportInitialized || width <= 0) return;
    const last = previous.current;
    const fitZoom = Math.max(0.05, Math.min(1, (width - 16) / contentWidth));
    previous.current = { width, workflowKey, contentWidth, fitZoom };
    if (last?.workflowKey !== workflowKey || last.contentWidth !== contentWidth) {
      void setViewport({ x: width / 2, y: 72, zoom: fitZoom });
    } else if (width !== last.width) {
      const viewport = getViewport();
      const zoom = Math.abs(viewport.zoom - last.fitZoom) < 0.001 ? fitZoom : viewport.zoom;
      const scale = zoom / viewport.zoom;
      void setViewport({
        x: width / 2 + (viewport.x - last.width / 2) * scale,
        y: 72 + (viewport.y - 72) * scale,
        zoom,
      });
    }
  }, [contentWidth, getViewport, setViewport, viewportInitialized, width, workflowKey]);

  return null;
}

const WELCOME_MSG: ChatItem = {
  id: "welcome",
  role: "agent",
  text: "直接用自然语言描述修改（如「加上允许状态『待取件』，超时改成 15 秒」或「插入一个检查核对项」）。我会先生成候选预览并在画布紫框高亮受影响节点，由你确认后再应用到草稿。",
};

export default function App() {
  const [workflows, setWorkflows] = useState<WorkflowListItem[]>([]);
  const [selectedWfId, setSelectedWfId] = useState<string | null>(null);
  const [workflow, setWorkflow] = useState<WorkflowDetail | null>(null);
  const [diff, setDiff] = useState<SemanticDiff | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [activeRun, setActiveRun] = useState<RunDetail | null>(null);
  const [devices, setDevices] = useState<DeviceInfo[]>([]);
  const [selectedDevice, setSelectedDevice] = useState<string>("");
  const [trialDevice, setTrialDevice] = useState<string | null>(null);
  const [trialId, setTrialId] = useState<string | null>(null);
  const requestSequence = useRef(0);
  const [leftCollapsed, setLeftCollapsed] = useState(() => window.matchMedia("(max-width: 800px)").matches);
  const [rightCollapsed, setRightCollapsed] = useState(() => window.matchMedia("(max-width: 800px)").matches);

  const [mode, setMode] = useState<"edit" | "run">("edit");
  const [drawerTab, setDrawerTab] = useState<"agent" | "inspector" | "review">("agent");
  const [selectedStepIndex, setSelectedStepIndex] = useState<number | null>(null);
  const [chatItems, setChatItems] = useState<ChatItem[]>([WELCOME_MSG]);
  const [previewProposal, setPreviewProposal] = useState<{
    chatId: string;
    proposal: AgentProposalResponse;
  } | null>(null);

  const [insertPopup, setInsertPopup] = useState<{
    insertIndex: number;
    x: number;
    y: number;
  } | null>(null);
  const [branchEditor, setBranchEditor] = useState<{
    index: number;
    revision: string;
    action?: Record<string, unknown>;
  } | null>(null);
  const [showCreateModal, setShowCreateModal] = useState(false);
  const [newWfId, setNewWfId] = useState("logistics-waybill-check");
  const [newWfName, setNewWfName] = useState("查询指定物流单并核查状态");
  const [newWfTemplate, setNewWfTemplate] = useState<"logistics_demo" | "blank">("logistics_demo");
  const [newWfPkg, setNewWfPkg] = useState("");

  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<{ cls: "emerald" | "rose" | "amber"; text: string } | null>(
    null
  );
  const [lastCli, setLastCli] = useState("uv run mobilerun workflow studio --port 8765");

  const notify = (cls: "emerald" | "rose" | "amber", text: string) => {
    setToast({ cls, text });
    window.setTimeout(() => setToast(null), 4200);
  };

  const refreshDevices = useCallback(async () => {
    try {
      const res = await api.listDevices();
      const valid = res.devices.filter((d) => d.serial && d.state === "device");
      setDevices(valid);
      if (!valid.some((device) => device.serial === selectedDevice)) {
        setSelectedDevice("");
      }
    } catch {
      // Ignore transient device poll errors
    }
  }, [selectedDevice]);

  const loadWorkflowDetail = useCallback(async (wfId: string, version?: number) => {
    const request = ++requestSequence.current;
    const [wfRes, runsRes] = await Promise.all([api.getWorkflow(wfId, version), api.listRuns(wfId)]);
    if (requestSequence.current !== request) return;
    setWorkflow(wfRes);
    setRuns(runsRes.runs);
    setPreviewProposal((prev) => prev?.proposal.revision === wfRes.revision ? prev : null);
    setSelectedStepIndex((prev) => {
      if (prev != null && prev < wfRes.nodes.length) return prev;
      const assertIdx = wfRes.nodes.findIndex((n) => n.node_kind === "assert");
      return assertIdx >= 0 ? assertIdx : wfRes.nodes.length > 0 ? 0 : null;
    });
    const [diffRes, detail] = await Promise.all([
      api.getDiff(wfId, wfRes.version).catch(() => null),
      runsRes.runs.length > 0
        ? api.getRunDetail(wfId, runsRes.runs[0].run_id).catch(() => null)
        : Promise.resolve(null),
    ]);
    if (requestSequence.current !== request) return;
    setDiff(diffRes);
    setActiveRun(detail);
  }, []);

  const refreshList = useCallback(
    async (preferWfId?: string, preferVersion?: number) => {
      const res = await api.listWorkflows();
      setWorkflows(res.workflows);
      const targetId = preferWfId || selectedWfId || res.workflows[0]?.id || null;
      setSelectedWfId(targetId);
      if (targetId) {
        await loadWorkflowDetail(targetId, preferVersion);
      } else {
        setWorkflow(null);
      }
    },
    [selectedWfId, loadWorkflowDetail]
  );

  useEffect(() => {
    refreshList().catch((err) => notify("rose", String(err)));
    refreshDevices();
  }, []);

  // SSE live sync (terminal CLI / external Agent / background trial runs)
  useEffect(() => {
    const es = new EventSource("./api/events");
    es.addEventListener("registry_updated", () => {
      refreshList(selectedWfId || undefined, workflow?.version).catch((err) => notify("rose", String(err)));
    });
    es.addEventListener("trial_finished", (evt) => {
      try {
        const data = JSON.parse((evt as MessageEvent).data);
        if (data.trial_id === trialId) {
          setTrialDevice(null);
          setTrialId(null);
        }
        notify(
          data.status === "MACRO_SUCCESS" || data.status === "RECOVERED_AND_RESUMED"
            ? "emerald"
            : "amber",
          `试跑结束 (${data.status})${data.failure_reason ? `：${data.failure_reason}` : ""}`
        );
        if (data.workflow_id === selectedWfId && data.version === workflow?.version) {
          loadWorkflowDetail(data.workflow_id, data.version).catch((err) => notify("rose", String(err)));
          setMode("run");
          setDrawerTab("review");
        }
      } catch {
        // ignore
      }
    });
    return () => es.close();
  }, [selectedWfId, workflow?.version, refreshList, loadWorkflowDetail, trialId]);

  useEffect(() => {
    if (!trialId) return;
    const interval = window.setInterval(async () => {
      try {
        const trial = await api.getTrial(trialId);
        if (trial.status !== "RUNNING") {
          setTrialId(null);
          setTrialDevice(null);
          notify(trial.status === "MACRO_SUCCESS" ? "emerald" : "amber", trial.failure_reason || `试跑结束（${trial.status}）`);
          if (selectedWfId) await loadWorkflowDetail(selectedWfId, workflow?.version);
        }
      } catch {
        // SSE reports completion when the connection is available again.
      }
    }, 2500);
    return () => window.clearInterval(interval);
  }, [trialId, selectedWfId, workflow?.version, loadWorkflowDetail]);

  const handleSelectWorkflow = async (wfId: string) => {
    setSelectedWfId(wfId);
    setPreviewProposal(null);
    setChatItems([WELCOME_MSG]);
    await loadWorkflowDetail(wfId);
    setLastCli(`mobilerun workflow inspect ${wfId}`);
  };

  const handleCreateWorkflow = async () => {
    if (!newWfId.trim()) return;
    setBusy(true);
    try {
      const wf = await api.createWorkflow({
        id: newWfId.trim(),
        name: newWfName.trim() || undefined,
        app_package: newWfPkg.trim() || undefined,
        template: newWfTemplate,
      });
      setShowCreateModal(false);
      await refreshList(wf.id, wf.version);
      notify("emerald", `已创建草稿工作流 ${wf.id} (v1)`);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCreateDraft = async () => {
    if (!workflow) return;
    setBusy(true);
    try {
      const draft = await api.createDraft(workflow.id, workflow.version);
      await refreshList(draft.id, draft.version);
      setLastCli(`mobilerun workflow draft create ${workflow.id} --from-version ${workflow.version}`);
      notify("emerald", `已基于 v${workflow.version} 新建草稿 v${draft.version}（线上版本不受影响）`);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handlePatch = async (
    operations: PatchOperation[], rationale: string, actor = "tester", revision = workflow?.revision
  ) => {
    if (!workflow || !revision) return false;
    setBusy(true);
    try {
      const res = await api.applyPatch(workflow.id, workflow.version, operations, revision, rationale, actor);
      setWorkflow(res.workflow);
      setDiff(res.diff);
      setPreviewProposal(null);
      setLastCli(
        `mobilerun workflow draft patch ${workflow.id} --version ${workflow.version} --ops-json '${JSON.stringify(
          operations
        )}'`
      );
      notify("emerald", rationale || "草稿已更新");
      return true;
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      setBusy(false);
    }
  };

  const handleInsertStep = async (
    insertIndex: number,
    kind: "assert_scoped_field" | "tap_selector" | "input_text" | "wait"
  ) => {
    setInsertPopup(null);
    if (!workflow || workflow.status !== "draft") return;
    const pkg = String(workflow.entry_check?.package || "");
    let action: Record<string, unknown>;
    if (kind === "assert_scoped_field") {
      action = {
        action_type: "assert_scoped_field",
        label: "新增检查核对项",
        intent: "在目标页面限定范围内核查业务字段",
        page_package: pkg,
        cardinality: "unique",
        expect_op: "wildcard_in_set",
        expected_values: ["正常", "已完成"],
        timeout_s: 10,
        poll_s: 1.0,
        max_refreshes: 1,
        pre_state: pkg ? { phone_state: { package: pkg }, nodes: [] } : { phone_state: {}, nodes: [] },
      };
    } else if (kind === "tap_selector") {
      action = {
        action_type: "tap_selector",
        label: "点击唯一控件",
        intent: "点击页面上的唯一按钮",
        selector: { text: "确定" },
        pre_state: pkg ? { phone_state: { package: pkg }, nodes: [] } : { phone_state: {}, nodes: [] },
      };
    } else if (kind === "input_text") {
      action = {
        action_type: "input_text",
        label: "输入文本",
        intent: "向输入框输入内容",
        text: "示例输入",
        clear: true,
        pre_state: pkg ? { phone_state: { package: pkg }, nodes: [] } : { phone_state: {}, nodes: [] },
      };
    } else {
      action = {
        action_type: "wait",
        label: "等待 2 秒",
        intent: "等待界面加载稳定",
        duration: 2.0,
        pre_state: { phone_state: {}, nodes: [] },
      };
    }
    if (!(await handlePatch([{ op: "insert_step", index: insertIndex, action }], `插入新节点 ${action.label}`))) return;
    setSelectedStepIndex(insertIndex);
    setDrawerTab("inspector");
  };

  const handleSendAgentPrompt = async (prompt: string) => {
    if (!workflow) return;
    const userId = `u_${Date.now()}`;
    setChatItems((prev) => [...prev, { id: userId, role: "user", text: prompt }]);
    setBusy(true);
    try {
      const proposal = await api.agentPropose(
        workflow.id,
        workflow.version,
        prompt,
        selectedStepIndex,
        workflow.revision
      );
      const agentId = `a_${Date.now()}`;
      setChatItems((prev) => [
        ...prev,
        { id: agentId, role: "agent", text: proposal.message, proposal },
      ]);
      if (proposal.status === "proposal") {
        setPreviewProposal({ chatId: agentId, proposal });
      } else {
        setPreviewProposal(null);
      }
    } catch (err) {
      setChatItems((prev) => [
        ...prev,
        {
          id: `e_${Date.now()}`,
          role: "agent",
          text: `请求失败：${err instanceof Error ? err.message : String(err)}`,
        },
      ]);
    } finally {
      setBusy(false);
    }
  };

  const handleApplyProposal = async (chatId: string, proposal: AgentProposalResponse) => {
    if (!proposal.revision || proposal.revision !== workflow?.revision) {
      notify("amber", "草稿已变化，请重新生成预览");
      return;
    }
    if (!(await handlePatch(proposal.operations, proposal.rationale || "应用 Agent 提议补丁", "agent", proposal.revision))) return;
    setChatItems((prev) => prev.map((c) => (c.id === chatId ? { ...c, applied: true } : c)));
  };

  const handleDiscardProposal = (chatId: string) => {
    if (previewProposal?.chatId === chatId) setPreviewProposal(null);
    setChatItems((prev) => prev.map((c) => (c.id === chatId ? { ...c, discarded: true } : c)));
  };

  const handlePublish = async () => {
    if (!workflow) return;
    const note = window.prompt(`确认将 ${workflow.id} v${workflow.version} 原子发布为线上版本？\n请填写审阅备注（可选）：`, "");
    if (note === null) return;
    setBusy(true);
    try {
      const pub = await api.publish(workflow.id, workflow.version, workflow.revision, note);
      await refreshList(pub.id, pub.version);
      setLastCli(`mobilerun workflow activate ${workflow.id} --version ${workflow.version}`);
      notify("emerald", `v${pub.version} 已原子发布生效`);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleRollback = async () => {
    if (!workflow) return;
    const otherVersions = workflow.versions.filter((v) => v.status === "active" && !v.is_active);
    if (otherVersions.length === 0) return;
    const raw = window.prompt(
      `输入要回滚到的版本号（可选：${otherVersions.map((v) => `v${v.version}`).join(", ")}）：`,
      String(otherVersions[0].version)
    );
    if (!raw) return;
    const targetV = Number(raw.replace(/^v/i, ""));
    if (!Number.isInteger(targetV)) return;
    setBusy(true);
    try {
      const rolled = await api.rollback(workflow.id, targetV, "Studio 人工一键回滚");
      await refreshList(rolled.id, rolled.version);
      setLastCli(`mobilerun workflow rollback ${workflow.id} --version ${targetV}`);
      notify("amber", `已原子回滚线上指针至 v${targetV}`);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleTrialRun = async () => {
    if (!workflow || !selectedDevice || trialDevice) return;
    if (!window.confirm(`在设备 ${selectedDevice} 执行 ${workflow.id} v${workflow.version}？`)) return;
    setBusy(true);
    setTrialDevice(selectedDevice);
    try {
      const res = await api.startTrial(workflow.id, workflow.version, {
        device: selectedDevice,
        revision: workflow.revision,
        confirm: true,
      });
      setTrialId(res.trial_id);
      setLastCli(
        `mobilerun workflow run ${workflow.id} --version ${workflow.version} --allow-draft${
          selectedDevice ? ` --device ${selectedDevice}` : ""
        }`
      );
      notify("emerald", `试跑已启动 (${res.trial_id})，完成后画布将自动亮灯刷新`);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
      setTrialDevice(null);
    } finally {
      setBusy(false);
    }
  };

  const handleDryRun = async () => {
    if (!workflow) return;
    try {
      const result = await api.dryRun(workflow.id, workflow.version);
      notify("emerald", result.live_trial_allowed ? "离线校验通过" : "离线校验通过。真机执行请使用券商或专用 CLI。");
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    }
  };

  const handleSelectRun = async (runId: string) => {
    if (!workflow) return;
    const detail = await api.getRunDetail(workflow.id, runId);
    setActiveRun(detail);
    setMode("run");
  };

  const matchingRun = activeRun?.workflow_id === workflow?.id
    && activeRun?.manifest.workflow_version === workflow?.version
    && (
      activeRun?.manifest.workflow_revision === workflow?.revision
      || (!activeRun?.manifest.workflow_revision && activeRun?.manifest.draft_validation === false && workflow?.status === "active")
    ) ? activeRun : null;
  const liveTrialAllowed = workflow?.validation.valid
    && !workflow.capabilities.includes("broker_inspection")
    && !workflow.nodes.some((node) => node.node_kind === "risk");
  const displayedBranches = previewProposal?.proposal.preview_branches ?? workflow?.branches;
  const canInsertBranch = (index: number) =>
    workflow?.status === "draft"
    && workflow.nodes.length >= index + 2
    && !(workflow.branches ?? []).some((branch) => index > branch.index && index <= branch.join_index)
    && workflow.nodes[index]?.node_kind !== "branch";

  const openBranchEditor = (index: number, action?: Record<string, unknown>) => {
    if (workflow?.status !== "draft") return;
    setInsertPopup(null);
    setBranchEditor({ index, action, revision: workflow.revision });
  };

  const handleSaveBranch = async (fields: Record<string, unknown>) => {
    if (!workflow || !branchEditor || branchEditor.revision !== workflow.revision) return false;
    const { index, action } = branchEditor;
    const operation: PatchOperation = action
      ? { op: "update_step", index, fields }
      : { op: "insert_step", index, action: { ...fields, action_type: "if_else", label: "条件分支", pre_state: {} } };
    if (!(await handlePatch([operation], "保存条件分支", "tester", branchEditor.revision))) return false;
    setSelectedStepIndex(index);
    setDrawerTab("inspector");
    if (window.innerWidth > 800) setRightCollapsed(false);
    return true;
  };

  const { flowNodes, flowEdges } = useMemo(() => {
    if (!workflow) return { flowNodes: [], flowEdges: [] };
    const displaySteps = previewProposal?.proposal.preview_nodes || workflow.nodes;
    const previewIndices = new Set(previewProposal?.proposal.affected_indices || []);
    const isDraft = workflow.status === "draft";
    const layout = layoutFlow(displaySteps.length, displayedBranches ?? []);
    const joinIndices = new Set(displayedBranches?.map((branch) => branch.join_index));
    const evidenceByIndex = new Map(matchingRun?.steps.map((step) => [step.index, step]));
    const nodesOut: Array<StepFlowNode | AppendFlowNode> = displaySteps.map((step, idx) => ({
      id: `step-${idx}`,
      type: "stepNode",
      position: layout.positions[idx],
      style: { width: STEP_WIDTH, height: STEP_HEIGHT },
      draggable: false,
      data: {
        step,
        selected: selectedStepIndex === idx,
        previewHit: previewIndices.has(idx),
        isJoin: joinIndices.has(idx),
        diffState: diff?.step_statuses?.[String(idx)],
        mode,
        runEvidence: evidenceByIndex.get(idx),
        onSelect: (index: number) => setSelectedStepIndex(index),
      },
    }));

    const edgesOut: PlusFlowEdge[] = layout.links.map((link) => ({
        id: `edge-${link.from}-${link.to}-${link.choice ?? "next"}`,
        source: `step-${link.from}`,
        target: `step-${link.to}`,
        type: "plusEdge",
        markerEnd: { type: MarkerType.ArrowClosed, color: "#64748b" },
        data: {
          insertIndex: link.insertIndex ?? link.to,
          canInsert: link.insertIndex !== undefined && mode === "edit" && isDraft && !previewProposal,
          choice: link.choice,
          taken: Boolean(link.choice && mode === "run" && evidenceByIndex.get(link.from)?.branch_taken === link.choice),
          onRequestInsert: (insertIndex, x, y) => setInsertPopup({ insertIndex, x, y }),
        },
    }));

    if (mode === "edit" && isDraft && !previewProposal) {
      const appendIdx = displaySteps.length;
      nodesOut.push({
        id: "append-node",
        type: "appendNode",
        position: layout.appendPosition,
        draggable: false,
        data: {
          onAppend: (x, y) => setInsertPopup({ insertIndex: appendIdx, x, y }),
        },
      });
      if (appendIdx > 0) {
        edgesOut.push({
          id: `edge-tail`,
          source: `step-${appendIdx - 1}`,
          target: "append-node",
          type: "plusEdge",
          data: {
            insertIndex: appendIdx,
            canInsert: false,
            onRequestInsert: () => {},
          },
        });
      }
    }

    return { flowNodes: nodesOut, flowEdges: edgesOut };
  }, [workflow, previewProposal, displayedBranches, selectedStepIndex, diff, mode, matchingRun]);

  return (
    <div className="studio-shell" onClick={() => setInsertPopup(null)}>
      {/* Top Bar */}
      <header className="topbar">
        <div className="bar-group">
          <span className="brand-dot" />
          <span className="brand-title">Mobilerun 工作流 Studio</span>
          {workflow && (
            <>
              <select
                value={workflow.version}
                onChange={(e) => loadWorkflowDetail(workflow.id, Number(e.target.value))}
                style={{
                  border: "1px solid var(--border-strong)",
                  borderRadius: 8,
                  padding: "4px 8px",
                  fontSize: 12,
                }}
              >
                {workflow.versions.map((v) => (
                  <option key={v.version} value={v.version}>
                    v{v.version} ({v.is_active ? "线上生效" : v.status})
                  </option>
                ))}
              </select>
              <span className={`pill ${workflow.is_active ? "assert" : "amber"}`}>
                {workflow.is_active ? "线上只读" : `草稿 v${workflow.version}`}
              </span>
            </>
          )}
        </div>

        <div className="bar-group">
          <div className="seg">
            <button
              type="button"
              className={mode === "edit" ? "active" : ""}
              onClick={() => setMode("edit")}
            >
              编排与微调态
            </button>
            <button
              type="button"
              className={mode === "run" ? "active" : ""}
              onClick={() => {
                setMode("run");
                setDrawerTab("review");
              }}
            >
              试跑与取证态
            </button>
          </div>
        </div>

        <div className="bar-group">
          <button
            type="button"
            className="btn sm"
            disabled={!workflow || busy}
            onClick={handleCreateDraft}
          >
            + 新建草稿
          </button>
          <button
            type="button"
            className="btn sm"
            disabled={!workflow || busy}
            onClick={handleDryRun}
          >
            离线校验
          </button>
          <button
            type="button"
            className="btn sm primary"
            disabled={!liveTrialAllowed || !selectedDevice || busy || !!trialDevice}
            onClick={handleTrialRun}
          >
            {trialDevice ? "试跑中" : "▶ 真机试跑"}
          </button>
          <button
            type="button"
            className="btn sm success"
            disabled={!workflow || workflow.status !== "draft" || busy}
            onClick={handlePublish}
          >
            ✓ 签核发布
          </button>
          <button
            type="button"
            className="btn sm"
            disabled={!workflow?.versions.some((v) => v.status === "active" && !v.is_active) || busy}
            onClick={handleRollback}
          >
            ↩ 回滚
          </button>
        </div>
      </header>

      {/* Main 3-Column Body */}
      <div className={`studio-body${leftCollapsed ? " left-collapsed" : ""}${rightCollapsed ? " right-collapsed" : ""}`}>
        {/* Left Sidebar: Workflows & ADB Devices */}
        <SidePanel
          side="left"
          title="工作流与设备"
          collapsed={leftCollapsed}
          onToggle={() => setLeftCollapsed((value) => !value)}
        >
          <div className="sidebar-section">
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 6 }}>
              <strong style={{ fontSize: 12 }}>已连接手机 (Linux ADB)</strong>
              <button type="button" className="btn sm" onClick={refreshDevices}>
                刷新
              </button>
            </div>
            <select
              value={selectedDevice}
              onChange={(e) => setSelectedDevice(e.target.value)}
              style={{
                width: "100%",
                border: "1px solid var(--border-strong)",
                borderRadius: 8,
                padding: "5px 8px",
                fontSize: 12,
              }}
            >
              {devices.length === 0 ? (
                <option value="">未检测到 ADB 设备（仍可离线编排/模拟）</option>
              ) : (
                <>
                <option value="">选择一台在线设备</option>
                {devices.map((d) => (
                  <option key={d.serial} value={d.serial}>
                    {d.serial} ({d.state})
                  </option>
                ))}
                </>
              )}
            </select>
          </div>

          <div
            className="sidebar-section"
            style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}
          >
            <strong style={{ fontSize: 12 }}>工作流列表 ({workflows.length})</strong>
            <button
              type="button"
              className="btn sm primary"
              onClick={() => setShowCreateModal(true)}
            >
              + 新建
            </button>
          </div>

          <div className="sidebar-list">
            {workflows.length === 0 ? (
              <div className="banner" style={{ fontSize: 12 }}>
                暂无工作流。点上方「+ 新建」可一键生成物流查询示例或空白工作流。
              </div>
            ) : (
              workflows.map((item) => (
                <div
                  key={item.id}
                  className={`wf-item ${item.id === selectedWfId ? "active" : ""}`}
                  title={item.name}
                  onClick={() => handleSelectWorkflow(item.id)}
                >
                  <div className="wf-item-name">{item.name}</div>
                  <div className="wf-item-meta">
                    <span style={{ fontFamily: "var(--mono)" }}>{item.id}</span>
                    {item.active_version != null && (
                      <span className="pill assert">v{item.active_version} 线上</span>
                    )}
                    {item.has_draft && <span className="pill amber">有草稿</span>}
                    <span>{item.step_count} 步</span>
                  </div>
                </div>
              ))
            )}
          </div>
        </SidePanel>

        {/* Center: Real React Flow Canvas */}
        <div className="canvas-container">
          <div className="canvas-legend">
            <span className="legend-chip">
              <i style={{ background: "var(--subflow)" }} /> 复用子流程
            </span>
            <span className="legend-chip">
              <i style={{ background: "var(--act)" }} /> 界面操作
            </span>
            <span className="legend-chip">
              <i style={{ background: "var(--assert)" }} /> 检查核对
            </span>
            <span className="legend-chip">
              <i style={{ background: "var(--risk)" }} /> 高风险副作用
            </span>
            {!!displayedBranches?.length && (
              <span className="legend-chip"><i style={{ background: "var(--branch)" }} /> 条件分支</span>
            )}
            {toast && (
              <span className={`pill ${toast.cls === "emerald" ? "assert" : toast.cls === "rose" ? "risk" : "amber"}`}>
                {toast.text}
              </span>
            )}
          </div>

          {workflow ? (
            <ReactFlow
              nodes={flowNodes}
              edges={flowEdges}
              nodeTypes={nodeTypes}
              edgeTypes={edgeTypes}
              nodeOrigin={NODE_ORIGIN}
              panOnScroll
              panOnScrollMode={PanOnScrollMode.Vertical}
              zoomOnScroll={false}
              minZoom={0.05}
              nodesDraggable={false}
              nodesConnectable={false}
              proOptions={{ hideAttribution: true }}
            >
              <CanvasViewport
                workflowKey={`${workflow.id}:${workflow.version}`}
                contentWidth={displayedBranches?.length ? BRANCHED_WIDTH : STEP_WIDTH}
              />
              <Background variant={BackgroundVariant.Dots} gap={20} size={1.2} color="#cbd5e1" />
              <Controls showInteractive={false} />
              <MiniMap nodeStrokeWidth={3} zoomable pannable />
            </ReactFlow>
          ) : (
            <div
              style={{
                height: "100%",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                flexDirection: "column",
                gap: 12,
                color: "var(--muted)",
              }}
            >
              <div>请选择左侧工作流，或新建一个工作流开始编排</div>
              <button type="button" className="btn primary" onClick={() => setShowCreateModal(true)}>
                + 新建工作流（内置物流查询模板）
              </button>
            </div>
          )}
        </div>

        {/* Right Drawer */}
        <SidePanel
          side="right"
          title="操作面板"
          collapsed={rightCollapsed}
          onToggle={() => setRightCollapsed((value) => !value)}
        >
          <RightDrawer
            workflow={workflow}
            selectedStepIndex={selectedStepIndex}
            diff={diff}
            runs={runs}
            activeRun={activeRun}
            matchingRun={matchingRun}
            drawerTab={drawerTab}
            setDrawerTab={setDrawerTab}
            chatItems={chatItems}
            onSendAgentPrompt={handleSendAgentPrompt}
            onApplyProposal={handleApplyProposal}
            onDiscardProposal={handleDiscardProposal}
            onPatchStep={handlePatch}
            onEditBranch={(index) => openBranchEditor(index, workflow?.nodes[index]?.action)}
            onSelectRun={handleSelectRun}
            busy={busy}
          />
        </SidePanel>
      </div>

      {/* Bottom AI-Native CLI Parity Bar */}
      <footer className="bottom-bar">
        <div style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
          <span className="tag">AI-NATIVE 三端同口</span>
          <span>{lastCli}</span>
        </div>
        <span style={{ color: "#94a3b8", fontSize: 11 }}>
          React Flow (MIT) · Python 单进程托管 · 零独立画布状态库
        </span>
      </footer>

      {/* Insert Node Popover */}
      {insertPopup && (
        <div
          style={{
            position: "fixed",
            left: Math.min(window.innerWidth - 260, Math.max(12, insertPopup.x - 100)),
            top: Math.min(window.innerHeight - 230, Math.max(60, insertPopup.y + 10)),
            width: 244,
            background: "var(--surface)",
            border: "1px solid var(--border-strong)",
            borderRadius: 12,
            padding: 8,
            boxShadow: "0 14px 32px rgba(15,23,42,0.18)",
            zIndex: 60,
          }}
          onClick={(e) => e.stopPropagation()}
        >
          <div style={{ fontSize: 11, fontWeight: 700, color: "var(--subtle)", padding: "4px 8px" }}>
            在第 {insertPopup.insertIndex + 1} 步位置插入
          </div>
          <button
            type="button"
            className="btn"
            style={{ width: "100%", textAlign: "left", marginBottom: 6 }}
            onClick={() => handleInsertStep(insertPopup.insertIndex, "assert_scoped_field")}
          >
            ✓ 插入检查核对项（5段断言）
          </button>
          <button
            type="button"
            className="btn"
            style={{ width: "100%", textAlign: "left", marginBottom: 6 }}
            onClick={() => handleInsertStep(insertPopup.insertIndex, "tap_selector")}
          >
            ▶ 插入唯一控件点击
          </button>
          <button
            type="button"
            className="btn"
            style={{ width: "100%", textAlign: "left", marginBottom: 6 }}
            onClick={() => handleInsertStep(insertPopup.insertIndex, "input_text")}
          >
            ⌨ 插入文本输入并核对
          </button>
          <button
            type="button"
            className="btn"
            style={{ width: "100%", textAlign: "left" }}
            onClick={() => handleInsertStep(insertPopup.insertIndex, "wait")}
          >
            ⏳ 插入等待步骤
          </button>
          <button
            type="button"
            className="btn insert-branch-button"
            disabled={!canInsertBranch(insertPopup.insertIndex)}
            title="分支后需要至少一个路径步骤和一个汇合步骤"
            onClick={() => openBranchEditor(insertPopup.insertIndex)}
          >
            ◇ 插入条件分支
          </button>
        </div>
      )}

      {workflow && branchEditor && (
        <BranchEditor
          steps={workflow.nodes}
          startingIndex={branchEditor.index + (branchEditor.action ? 1 : 0)}
          action={branchEditor.action}
          packageName={String(workflow.entry_check.package ?? "")}
          busy={busy}
          onSave={handleSaveBranch}
          onCancel={() => setBranchEditor(null)}
        />
      )}

      {/* Create Workflow Modal */}
      {showCreateModal && (
        <div className="modal-backdrop" onClick={() => setShowCreateModal(false)}>
          <div className="modal-card" onClick={(e) => e.stopPropagation()}>
            <h3 style={{ margin: "0 0 12px" }}>新建工作流（草稿 v1）</h3>
            <div className="field">
              <label>模板起点</label>
              <select
                value={newWfTemplate}
                onChange={(e) => {
                  const t = e.target.value as "logistics_demo" | "blank";
                  setNewWfTemplate(t);
                  if (t === "logistics_demo") {
                    setNewWfId("logistics-waybill-check");
                    setNewWfName("查询指定物流单并核查状态");
                  } else {
                    setNewWfId("my-mobile-flow");
                    setNewWfName("自定义移动端测试流程");
                  }
                }}
              >
                <option value="logistics_demo">物流单查询与状态核查（非交易完整示例）</option>
                <option value="blank">空白工作流</option>
              </select>
            </div>
            <div className="field">
              <label>Workflow ID（字母/数字/短横线）</label>
              <input type="text" value={newWfId} onChange={(e) => setNewWfId(e.target.value)} />
            </div>
            <div className="field">
              <label>业务名称</label>
              <input type="text" value={newWfName} onChange={(e) => setNewWfName(e.target.value)} />
            </div>
            {newWfTemplate === "blank" && (
              <div className="field">
                <label>目标 App 包名（可选，如 com.example.app）</label>
                <input
                  type="text"
                  value={newWfPkg}
                  onChange={(e) => setNewWfPkg(e.target.value)}
                  placeholder="com.example.app"
                />
              </div>
            )}
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 14 }}>
              <button type="button" className="btn" onClick={() => setShowCreateModal(false)}>
                取消
              </button>
              <button type="button" className="btn primary" disabled={busy} onClick={handleCreateWorkflow}>
                创建草稿
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
