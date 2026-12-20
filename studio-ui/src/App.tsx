import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  Controls,
  MarkerType,
  PanOnScrollMode,
  ReactFlow,
  useReactFlow,
  useStore,
  type EdgeTypes,
  type NodeOrigin,
  type NodeTypes,
} from "@xyflow/react";
import { api, ApiError } from "./api";
import { BranchEditor } from "./components/BranchEditor";
import { Inspector, type ChatItem, type InspectorTab, type StepEdits } from "./components/Inspector";
import { PlusEdge, type PlusFlowEdge } from "./components/PlusEdge";
import { ScheduleModal } from "./components/ScheduleModal";
import { TrialDialog, type TrialLaunchOptions } from "./components/TrialDialog";
import { classifyTrialState, runStatusLabel, TrialLogPanel } from "./components/TrialLogPanel";
import { Dialog, Icon, Menu, Segmented, StatusDot, type IconName } from "./components/ui";
import { WorkflowSettings } from "./components/WorkflowSettings";
import { BYPASS_OFFSET, layoutFlow, STEP_GAP, STEP_HEIGHT, STEP_WIDTH } from "./flowLayout";
import {
  AppendNode,
  LoopNode,
  noteWidth,
  StepNode,
  type AppendFlowNode,
  type LoopFlowNode,
  type StepFlowNode,
} from "./components/StepNode";
import { viewStep } from "./stepView";
import type {
  AgentProposalResponse,
  DeviceInfo,
  PatchOperation,
  RunDetail,
  RunSummary,
  SchedulesConfig,
  SchedulesPayload,
  SemanticDiff,
  TrialInfo,
  TrialLogEntry,
  TrialProfileOption,
  WorkflowDetail,
  WorkflowListItem,
} from "./types";

const nodeTypes: NodeTypes = { stepNode: StepNode, appendNode: AppendNode, loopNode: LoopNode };
const edgeTypes: EdgeTypes = { plusEdge: PlusEdge };
const NODE_ORIGIN: NodeOrigin = [0.5, 0];

const DEFAULT_RIGHT_WIDTH = 380;
const MIN_RIGHT_WIDTH = 300;
const MAX_RIGHT_WIDTH = 720;
const COLLAPSE_RIGHT_THRESHOLD = 160;
const MIN_CANVAS_WIDTH = 320;
const DEFAULT_LOG_HEIGHT = 260;
const MIN_LOG_HEIGHT = 140;
const CANVAS_TOP = 68;
const LOOP_HEAD_HEIGHT = 44;
const EDGE_COLOR = "#aeaeb2";
const EDGE_TAKEN_COLOR = "#0066cc";
const CONTROL_LABELS = {
  "controls.ariaLabel": "画布缩放",
  "controls.zoomIn.ariaLabel": "放大",
  "controls.zoomOut.ariaLabel": "缩小",
  "controls.fitView.ariaLabel": "显示全部",
};
const STAGE_LABELS: Record<string, string> = { login: "预登录", place: "下单", cancel: "撤单", verify: "核验" };

type InsertKind = "assert_scoped_field" | "tap_selector" | "input_text" | "wait";

const INSERT_OPTIONS: Array<{ kind: InsertKind; icon: IconName; title: string; desc: string }> = [
  { kind: "assert_scoped_field", icon: "verify", title: "检查字段", desc: "在限定范围内核对业务状态" },
  { kind: "tap_selector", icon: "tap", title: "点击控件", desc: "点击页面上唯一的控件" },
  { kind: "input_text", icon: "input", title: "输入文本", desc: "向输入框填入内容" },
  { kind: "wait", icon: "clock", title: "等待", desc: "等待界面稳定" },
];

/* Keeps the canvas fitted to width when the panel resizes or the workflow changes. */
function CanvasViewport({ workflowKey, left, right }: { workflowKey: string; left: number; right: number }) {
  const width = useStore((state) => state.width);
  const { getViewport, setViewport, viewportInitialized } = useReactFlow();
  const previous = useRef<{ width: number; key: string; fitZoom: number } | null>(null);

  useLayoutEffect(() => {
    if (!viewportInitialized || width <= 0) return;
    const last = previous.current;
    const key = `${workflowKey}:${left}:${right}`;
    const fitZoom = Math.max(0.05, Math.min(1, (width - 48) / (left + right)));
    previous.current = { width, key, fitZoom };
    if (last?.key !== key) {
      // Steps stay on the centre line while there is room for the longer side.
      const centred = 2 * Math.max(left, right) <= width - 48;
      const x = width / 2 + (centred ? 0 : ((left - right) / 2) * fitZoom);
      const keepScroll = last?.key.startsWith(`${workflowKey}:`);
      void setViewport({ x, y: keepScroll ? getViewport().y : CANVAS_TOP, zoom: fitZoom });
    } else if (width !== last.width) {
      const viewport = getViewport();
      const zoom = Math.abs(viewport.zoom - last.fitZoom) < 0.001 ? fitZoom : viewport.zoom;
      const scale = zoom / viewport.zoom;
      void setViewport({
        x: width / 2 + (viewport.x - last.width / 2) * scale,
        y: CANVAS_TOP + (viewport.y - CANVAS_TOP) * scale,
        zoom,
      });
    }
  }, [left, right, getViewport, setViewport, viewportInitialized, width, workflowKey]);

  return null;
}

/* Scrolls the selected step into view when it is selected from outside the visible area. */
function FocusSelected({ index, positions }: { index: number | null; positions: Array<{ x: number; y: number }> }) {
  const height = useStore((state) => state.height);
  const { getViewport, setViewport, viewportInitialized } = useReactFlow();
  const aim = useRef({ x: 0, y: 0, zoom: 1, until: 0 });
  useEffect(() => {
    if (!viewportInitialized || index == null || height <= 0) return;
    const p = positions[index];
    if (!p) return;
    // While a pan is still running, judge from where it will end, not from the half-way position.
    const { x, y, zoom } = performance.now() < aim.current.until ? aim.current : getViewport();
    const top = p.y * zoom + y;
    const bottom = (p.y + STEP_HEIGHT) * zoom + y;
    if (top < 12 || bottom > height - 12) {
      const duration = window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 200;
      aim.current = { x, y: height / 2 - (p.y + STEP_HEIGHT / 2) * zoom, zoom, until: performance.now() + duration };
      void setViewport(aim.current, { duration, interpolate: "linear" });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [index, viewportInitialized]);
  return null;
}

const WELCOME_MSG: ChatItem = { id: "welcome", role: "agent", text: "" };

type DialogState =
  | null
  | { kind: "publish" }
  | { kind: "rollback" }
  | { kind: "trial" }
  | { kind: "cancelTrial"; id: string }
  | { kind: "deleteStep"; index: number }
  | { kind: "create" }
  | { kind: "settings" };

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
  const [trials, setTrials] = useState<TrialInfo[]>([]);
  const [activeTrialId, setActiveTrialId] = useState<string | null>(null);
  const [runningTrialId, setRunningTrialId] = useState<string | null>(null);
  const [trialLogs, setTrialLogs] = useState<TrialLogEntry[]>([]);
  const [logPanelOpen, setLogPanelOpen] = useState(false);
  const [cancellingTrial, setCancellingTrial] = useState(false);
  const requestSequence = useRef(0);
  const selectedWfIdRef = useRef<string | null>(null);
  const workflowVersionRef = useRef<number | undefined>(undefined);
  const activeTrialIdRef = useRef<string | null>(null);
  const runningTrialIdRef = useRef<string | null>(null);
  const trialsRef = useRef<TrialInfo[]>([]);
  const trialDeviceRef = useRef<string | null>(null);
  const lastLogSeqRef = useRef(0);
  const notifiedFinishedTrialsRef = useRef<Set<string>>(new Set());

  const [rightCollapsed, setRightCollapsed] = useState(() => window.matchMedia("(max-width: 860px)").matches);
  const [rightWidth, setRightWidth] = useState(() =>
    window.matchMedia("(max-width: 1180px)").matches ? 340 : DEFAULT_RIGHT_WIDTH
  );
  const [logHeight, setLogHeight] = useState(DEFAULT_LOG_HEIGHT);
  const [resizing, setResizing] = useState<"right" | "log" | null>(null);
  const mainRef = useRef<HTMLDivElement | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);

  const [mode, setMode] = useState<"edit" | "run">("edit");
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("step");
  const [selectedStepIndex, setSelectedStepIndex] = useState<number | null>(null);
  const [chatItems, setChatItems] = useState<ChatItem[]>([WELCOME_MSG]);
  const [previewProposal, setPreviewProposal] = useState<{ chatId: string; proposal: AgentProposalResponse } | null>(
    null
  );

  const [openMenu, setOpenMenu] = useState<"workflows" | "more" | null>(null);
  const [wfQuery, setWfQuery] = useState("");
  const [insertPopup, setInsertPopup] = useState<{ insertIndex: number; x: number; y: number } | null>(null);
  const [branchEditor, setBranchEditor] = useState<{
    index: number;
    revision: string;
    action?: Record<string, unknown>;
  } | null>(null);
  const [dialog, setDialog] = useState<DialogState>(null);
  const [publishNote, setPublishNote] = useState("");
  const [rollbackTarget, setRollbackTarget] = useState<number | null>(null);

  const [showScheduleModal, setShowScheduleModal] = useState(false);
  const [schedulesPayload, setSchedulesPayload] = useState<SchedulesPayload | null>(null);
  const [schedulesLoading, setSchedulesLoading] = useState(false);
  const [schedulesError, setSchedulesError] = useState<string | null>(null);
  const [savingSchedules, setSavingSchedules] = useState(false);
  const [trialProfilesBySource, setTrialProfilesBySource] = useState<Record<string, TrialProfileOption[]>>({});
  const [trialProfilesLoading, setTrialProfilesLoading] = useState(false);
  const [newWfId, setNewWfId] = useState("logistics-waybill-check");
  const [newWfName, setNewWfName] = useState("查询指定物流单并核查状态");
  const [newWfTemplate, setNewWfTemplate] = useState<"logistics_demo" | "blank">("logistics_demo");
  const [newWfPkg, setNewWfPkg] = useState("");

  // Unsaved step edits per workflow revision, so switching steps or versions never drops them.
  const [editsByRevision, setEditsByRevision] = useState<Record<string, StepEdits>>({});

  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<{ tone: "ok" | "danger" | "warn"; text: string; id: number } | null>(null);
  const [lastCli, setLastCli] = useState("uv run mobilerun workflow studio --port 8765");
  const [cliCopied, setCliCopied] = useState(false);

  const notify = useCallback((cls: "emerald" | "rose" | "amber", text: string) => {
    const tone = cls === "emerald" ? "ok" : cls === "rose" ? "danger" : "warn";
    const id = Date.now();
    setToast({ tone, text, id });
    window.setTimeout(() => setToast((t) => (t?.id === id ? null : t)), tone === "danger" ? 8000 : 4000);
  }, []);

  /* ---------------- trial plumbing (unchanged behaviour) ---------------- */

  const upsertTrial = useCallback((info: TrialInfo) => {
    setTrials((prev) => {
      const existing = prev.find((item) => item.trial_id === info.trial_id);
      const merged: TrialInfo = existing
        ? { ...existing, ...info, log_count: Math.max(existing.log_count ?? 0, info.log_count ?? 0) }
        : info;
      if (existing) return prev.map((item) => (item.trial_id === info.trial_id ? merged : item));
      return [merged, ...prev].slice(0, 30);
    });
  }, []);

  const mergeTrialLogs = useCallback((incoming: TrialLogEntry[], targetId: string) => {
    if (!incoming.length || activeTrialIdRef.current !== targetId) return;
    setTrialLogs((prev) => {
      const bySeq = new Map<number, TrialLogEntry>();
      for (const item of prev) bySeq.set(item.seq, item);
      for (const item of incoming) if (item.trial_id === targetId) bySeq.set(item.seq, item);
      const sorted = Array.from(bySeq.values()).sort((a, b) => a.seq - b.seq);
      return sorted.length > 2000 ? sorted.slice(sorted.length - 2000) : sorted;
    });
    lastLogSeqRef.current = incoming.reduce((acc, item) => Math.max(acc, item.seq), lastLogSeqRef.current);
  }, []);

  const fetchTrialLogs = useCallback(
    async (id: string, after = 0, replace = false) => {
      const res = await api.getTrialLogs(id, after);
      upsertTrial(res.trial);
      if (activeTrialIdRef.current === id) {
        if (replace) {
          setTrialLogs(res.logs);
          lastLogSeqRef.current = res.next_seq;
        } else {
          mergeTrialLogs(res.logs, id);
          lastLogSeqRef.current = Math.max(lastLogSeqRef.current, res.next_seq);
        }
      }
      return res;
    },
    [upsertTrial, mergeTrialLogs]
  );

  const activateTrialView = useCallback(
    (info: TrialInfo, openPanel: boolean) => {
      upsertTrial(info);
      const switching = activeTrialIdRef.current !== info.trial_id;
      activeTrialIdRef.current = info.trial_id;
      setActiveTrialId(info.trial_id);
      if (switching) {
        lastLogSeqRef.current = 0;
        setTrialLogs([]);
      }
      if (openPanel) setLogPanelOpen(true);
      void fetchTrialLogs(info.trial_id, switching ? 0 : lastLogSeqRef.current, false).catch(() => {});
    },
    [upsertTrial, fetchTrialLogs]
  );

  const refreshDevices = useCallback(async () => {
    try {
      const res = await api.listDevices();
      const valid = res.devices.filter((d) => d.serial && d.state === "device");
      setDevices(valid);
      setSelectedDevice((cur) => {
        if (valid.some((d) => d.serial === cur)) return cur;
        return valid.length === 1 ? valid[0].serial : "";
      });
    } catch {
      // Ignore transient device poll errors
    }
  }, []);

  const loadWorkflowDetail = useCallback(async (wfId: string, version?: number) => {
    const request = ++requestSequence.current;
    // Update refs immediately so an SSE-triggered refresh that lands mid-flight targets the same version.
    selectedWfIdRef.current = wfId;
    workflowVersionRef.current = version;
    const [wfRes, runsRes] = await Promise.all([api.getWorkflow(wfId, version), api.listRuns(wfId)]);
    if (requestSequence.current !== request) return;
    setWorkflow(wfRes);
    setRuns(runsRes.runs);
    setPreviewProposal((prev) => (prev?.proposal.revision === wfRes.revision ? prev : null));
    setSelectedStepIndex((prev) => {
      if (prev != null && prev < wfRes.nodes.length) return prev;
      return wfRes.nodes.length > 0 ? 0 : null;
    });
    const latestRun = runsRes.runs.find((run) => run.workflow_version === wfRes.version) ?? runsRes.runs[0];
    const [diffRes, detail] = await Promise.all([
      api.getDiff(wfId, wfRes.version).catch(() => null),
      latestRun ? api.getRunDetail(wfId, latestRun.run_id).catch(() => null) : Promise.resolve(null),
    ]);
    if (requestSequence.current !== request) return;
    setDiff(diffRes);
    setActiveRun(detail);
  }, []);

  const refreshList = useCallback(
    async (preferWfId?: string, preferVersion?: number) => {
      const res = await api.listWorkflows();
      setWorkflows(res.workflows);
      const targetId = preferWfId || selectedWfIdRef.current || res.workflows[0]?.id || null;
      setSelectedWfId(targetId);
      if (targetId) await loadWorkflowDetail(targetId, preferVersion);
      else setWorkflow(null);
    },
    [loadWorkflowDetail]
  );

  const applyTrialFinished = useCallback(
    (data: TrialInfo) => {
      upsertTrial(data);
      if (runningTrialIdRef.current === data.trial_id) {
        runningTrialIdRef.current = null;
        setRunningTrialId(null);
        setTrialDevice(null);
        setCancellingTrial(false);
      }
      if (activeTrialIdRef.current === data.trial_id) {
        void fetchTrialLogs(data.trial_id, lastLogSeqRef.current, false).catch(() => {});
      }
      if (notifiedFinishedTrialsRef.current.has(data.trial_id)) return;
      notifiedFinishedTrialsRef.current.add(data.trial_id);
      const state = classifyTrialState(data);
      if (state === "success") {
        notify("emerald", `试跑完成（${data.status}）`);
      } else {
        notify("rose", `试跑已中断（${data.status}）${data.failure_reason ? `：${data.failure_reason}` : ""}`);
        setLogPanelOpen(true);
      }
      if (data.workflow_id === selectedWfIdRef.current && data.version === workflowVersionRef.current) {
        loadWorkflowDetail(data.workflow_id, data.version).catch((err) => notify("rose", String(err)));
        setMode("run");
        setInspectorTab("step");
      }
    },
    [upsertTrial, fetchTrialLogs, notify, loadWorkflowDetail]
  );

  useEffect(() => void (selectedWfIdRef.current = selectedWfId), [selectedWfId]);
  useEffect(() => void (workflowVersionRef.current = workflow?.version), [workflow?.version]);
  useEffect(() => void (activeTrialIdRef.current = activeTrialId), [activeTrialId]);
  useEffect(() => void (runningTrialIdRef.current = runningTrialId), [runningTrialId]);
  useEffect(() => void (trialsRef.current = trials), [trials]);
  useEffect(() => void (trialDeviceRef.current = trialDevice), [trialDevice]);

  const refreshListRef = useRef(refreshList);
  const activateTrialViewRef = useRef(activateTrialView);
  const applyTrialFinishedRef = useRef(applyTrialFinished);
  const mergeTrialLogsRef = useRef(mergeTrialLogs);
  const fetchTrialLogsRef = useRef(fetchTrialLogs);
  const notifyRef = useRef(notify);
  useEffect(() => {
    refreshListRef.current = refreshList;
    activateTrialViewRef.current = activateTrialView;
    applyTrialFinishedRef.current = applyTrialFinished;
    mergeTrialLogsRef.current = mergeTrialLogs;
    fetchTrialLogsRef.current = fetchTrialLogs;
    notifyRef.current = notify;
  }, [refreshList, activateTrialView, applyTrialFinished, mergeTrialLogs, fetchTrialLogs, notify]);

  const refreshTrialProfiles = useCallback(async () => {
    setTrialProfilesLoading(true);
    try {
      const res = await api.listTrialProfiles();
      setTrialProfilesBySource(res.sources || {});
    } catch {
      // ignore transient errors; manual parameter entry remains available
    } finally {
      setTrialProfilesLoading(false);
    }
  }, []);

  const refreshSchedules = useCallback(async () => {
    setSchedulesLoading(true);
    try {
      setSchedulesPayload(await api.getSchedules());
      setSchedulesError(null);
    } catch (err) {
      setSchedulesError(
        err instanceof ApiError && err.status === 404
          ? "当前运行的 Studio 后端是旧版本（没有 /api/schedules 接口）。请重启 Studio 后端后重试。"
          : err instanceof Error
            ? err.message
            : String(err)
      );
    } finally {
      setSchedulesLoading(false);
    }
  }, []);

  const handleSaveSchedules = async (config: SchedulesConfig) => {
    setSavingSchedules(true);
    try {
      setSchedulesPayload(await api.saveSchedules(config));
      setLastCli("uv run mobilerun workflow schedule list");
      notify("emerald", "定时计划已保存，调度进程会自动重新加载");
      return true;
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      setSavingSchedules(false);
    }
  };

  const handleResumeSchedule = async (scheduleId: string) => {
    try {
      await api.resumeSchedule(scheduleId, "Studio 人工确认核账后解除熔断");
      await refreshSchedules();
      notify("emerald", `已解除计划 ${scheduleId} 的熔断暂停`);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    }
  };

  useEffect(() => {
    refreshList().catch((err) => notify("rose", String(err)));
    void refreshDevices();
    void refreshSchedules();
    api
      .listTrials()
      .then((res) => {
        if (!res.trials.length) return;
        setTrials(res.trials);
        const running = res.trials.find((item) => item.status === "RUNNING");
        const target = running ?? res.trials[0];
        if (running) {
          runningTrialIdRef.current = running.trial_id;
          setRunningTrialId(running.trial_id);
          setTrialDevice(running.device);
        }
        activateTrialViewRef.current(target, Boolean(running));
      })
      .catch(() => {});
    const onFocus = () => void refreshDevices();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Single persistent SSE connection for live updates and real-time trial logs
  useEffect(() => {
    const es = new EventSource("./api/events");
    es.onopen = () => {
      if (activeTrialIdRef.current) {
        void fetchTrialLogsRef.current(activeTrialIdRef.current, lastLogSeqRef.current, false).catch(() => {});
      }
    };
    es.addEventListener("registry_updated", () => {
      refreshListRef
        .current(selectedWfIdRef.current || undefined, workflowVersionRef.current)
        .catch((err) => notifyRef.current("rose", String(err)));
    });
    es.addEventListener("schedules_updated", () => {
      void api.getSchedules().then(setSchedulesPayload).catch(() => {});
    });
    es.addEventListener("trial_started", (evt) => {
      try {
        const data = JSON.parse((evt as MessageEvent).data) as TrialInfo;
        runningTrialIdRef.current = data.trial_id;
        setRunningTrialId(data.trial_id);
        setTrialDevice(data.device);
        setCancellingTrial(false);
        activateTrialViewRef.current(data, true);
      } catch {
        // ignore
      }
    });
    es.addEventListener("trial_log", (evt) => {
      try {
        const entry = JSON.parse((evt as MessageEvent).data) as TrialLogEntry;
        mergeTrialLogsRef.current([entry], entry.trial_id);
        setTrials((prev) =>
          prev.map((item) =>
            item.trial_id === entry.trial_id ? { ...item, log_count: Math.max(item.log_count ?? 0, entry.seq) } : item
          )
        );
      } catch {
        // ignore
      }
    });
    es.addEventListener("trial_finished", (evt) => {
      try {
        applyTrialFinishedRef.current(JSON.parse((evt as MessageEvent).data) as TrialInfo);
      } catch {
        // ignore
      }
    });
    return () => es.close();
  }, []);

  // Fallback polling while a trial is active: catches missed logs and detects server restart / abrupt loss
  useEffect(() => {
    if (!runningTrialId) return;
    const interval = window.setInterval(async () => {
      try {
        const res = await fetchTrialLogs(
          runningTrialId,
          activeTrialIdRef.current === runningTrialId ? lastLogSeqRef.current : 0,
          false
        );
        if (res.trial.status !== "RUNNING") applyTrialFinished(res.trial);
      } catch (err) {
        if (err instanceof ApiError && err.status === 404) {
          const lost: TrialInfo = {
            ...(trialsRef.current.find((item) => item.trial_id === runningTrialId) ?? {
              trial_id: runningTrialId,
              workflow_id: selectedWfIdRef.current || "",
              version: workflowVersionRef.current ?? 0,
              device: trialDeviceRef.current || "",
              started_at: Date.now() / 1000,
            }),
            status: "INTERRUPTED",
            interrupted: true,
            failure_reason: "后端服务已重启或试跑会话丢失，试跑已中断",
            finished_at: Date.now() / 1000,
          };
          if (activeTrialIdRef.current === runningTrialId) {
            mergeTrialLogs(
              [
                {
                  trial_id: runningTrialId,
                  seq: lastLogSeqRef.current + 1,
                  ts: Date.now() / 1000,
                  level: "ERROR",
                  logger: "studio.ui",
                  message: "试跑已中断：后端服务已重启或试跑记录已不存在",
                },
              ],
              runningTrialId
            );
          }
          applyTrialFinished(lost);
        }
      }
    }, 2000);
    return () => window.clearInterval(interval);
  }, [runningTrialId, fetchTrialLogs, applyTrialFinished, mergeTrialLogs]);

  /* ---------------- actions ---------------- */

  const handleSelectWorkflow = async (wfId: string) => {
    setOpenMenu(null);
    setWfQuery("");
    setSelectedWfId(wfId);
    setPreviewProposal(null);
    setChatItems([WELCOME_MSG]);
    setSelectedStepIndex(null);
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
      setDialog(null);
      await refreshList(wf.id, wf.version);
      notify("emerald", `已创建工作流 ${wf.id}（草稿 v1）`);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCreateDraft = async () => {
    if (!workflow) return;
    setOpenMenu(null);
    setBusy(true);
    try {
      const draft = await api.createDraft(workflow.id, workflow.version);
      await refreshList(draft.id, draft.version);
      setMode("edit");
      setLastCli(`mobilerun workflow draft create ${workflow.id} --from-version ${workflow.version}`);
      notify("emerald", `已基于 v${workflow.version} 创建草稿 v${draft.version}，线上版本不受影响`);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const draftKey = workflow ? `${workflow.id}:${workflow.version}:` : "";
  const editsKey = draftKey + (workflow?.revision ?? "");
  const edits = editsByRevision[editsKey] ?? {};
  const unsavedCount = Object.keys(edits).length;
  const clearEdits = () => setEditsByRevision(({ [editsKey]: _, ...rest }) => rest);

  const handleEditStep = (index: number, fields: Record<string, unknown>) => {
    const saved = workflow?.nodes[index]?.action ?? {};
    const isBlank = (value: unknown) => value == null || value === "" || value === false;
    const next = { ...edits[index], ...fields };
    for (const key of Object.keys(fields)) {
      const same = JSON.stringify(next[key]) === JSON.stringify(saved[key]) || (!(key in saved) && isBlank(next[key]));
      if (same) delete next[key];
    }
    setEditsByRevision((prev) => {
      const { [index]: _, ...others } = prev[editsKey] ?? {};
      return { ...prev, [editsKey]: Object.keys(next).length ? { ...others, [index]: next } : others };
    });
  };

  // Step indexes may mean other steps once the draft moved on elsewhere, so those edits cannot be kept.
  useEffect(() => {
    const stale = Object.keys(editsByRevision).filter(
      (key) => draftKey && key.startsWith(draftKey) && key !== editsKey && Object.keys(editsByRevision[key]).length
    );
    if (!stale.length) return;
    setEditsByRevision((prev) => Object.fromEntries(Object.entries(prev).filter(([key]) => !stale.includes(key))));
    notify("amber", "草稿已在别处更新，未保存的修改没有保留");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editsKey]);

  useEffect(() => {
    if (!unsavedCount) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [unsavedCount]);

  const handlePatch = async (
    ownOperations: PatchOperation[],
    rationale: string,
    actor = "tester",
    revision = workflow?.revision
  ) => {
    if (!workflow || !revision) return false;
    // Unsaved edits go first: their indexes are only valid before an insert or delete.
    const operations: PatchOperation[] = [
      ...Object.entries(edits).map(([index, fields]) => ({ op: "update_step" as const, index: Number(index), fields })),
      ...ownOperations,
    ];
    if (!operations.length) return true;
    setBusy(true);
    try {
      const res = await api.applyPatch(workflow.id, workflow.version, operations, revision, rationale, actor);
      clearEdits();
      setWorkflow(res.workflow);
      setDiff(res.diff);
      setPreviewProposal(null);
      setLastCli(
        `mobilerun workflow draft patch ${workflow.id} --version ${workflow.version} --ops-json '${JSON.stringify(operations)}'`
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

  const handleSaveEdits = () => {
    const indexes = Object.keys(edits).map((index) => Number(index) + 1);
    return handlePatch([], `修改第 ${indexes.join("、")} 步`);
  };

  const handleInsertStep = async (insertIndex: number, kind: InsertKind) => {
    setInsertPopup(null);
    if (!workflow || workflow.status !== "draft") return;
    const pkg = String(workflow.entry_check?.package || "");
    const preState = pkg ? { phone_state: { package: pkg }, nodes: [] } : { phone_state: {}, nodes: [] };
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
        pre_state: preState,
      };
    } else if (kind === "tap_selector") {
      action = { action_type: "tap_selector", label: "点击唯一控件", intent: "点击页面上的唯一按钮", selector: { text: "确定" }, pre_state: preState };
    } else if (kind === "input_text") {
      action = { action_type: "input_text", label: "输入文本", intent: "向输入框输入内容", text: "示例输入", clear: true, pre_state: preState };
    } else {
      action = { action_type: "wait", label: "等待 2 秒", intent: "等待界面加载稳定", duration: 2.0, pre_state: { phone_state: {}, nodes: [] } };
    }
    if (!(await handlePatch([{ op: "insert_step", index: insertIndex, action }], `插入步骤「${action.label}」`))) return;
    setSelectedStepIndex(insertIndex);
    setInspectorTab("step");
    setRightCollapsed(false);
  };

  const handleSendAgentPrompt = async (prompt: string) => {
    if (!workflow) return;
    setChatItems((prev) => [...prev, { id: `u_${Date.now()}`, role: "user", text: prompt }]);
    setBusy(true);
    try {
      const proposal = await api.agentPropose(workflow.id, workflow.version, prompt, selectedStepIndex, workflow.revision);
      const agentId = `a_${Date.now()}`;
      setChatItems((prev) => [...prev, { id: agentId, role: "agent", text: proposal.message, proposal }]);
      setPreviewProposal(proposal.status === "proposal" ? { chatId: agentId, proposal } : null);
    } catch (err) {
      setChatItems((prev) => [
        ...prev,
        { id: `e_${Date.now()}`, role: "agent", text: `请求失败：${err instanceof Error ? err.message : String(err)}` },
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
    if (!(await handlePatch(proposal.operations, proposal.rationale || "应用 Agent 的修改", "agent", proposal.revision))) return;
    setChatItems((prev) => prev.map((c) => (c.id === chatId ? { ...c, applied: true } : c)));
  };

  const handleDiscardProposal = (chatId: string) => {
    if (previewProposal?.chatId === chatId) setPreviewProposal(null);
    setChatItems((prev) => prev.map((c) => (c.id === chatId ? { ...c, discarded: true } : c)));
  };

  const handlePublish = async () => {
    if (!workflow) return;
    setBusy(true);
    try {
      const pub = await api.publish(workflow.id, workflow.version, workflow.revision, publishNote);
      setDialog(null);
      setPublishNote("");
      await refreshList(pub.id, pub.version);
      setLastCli(`mobilerun workflow activate ${workflow.id} --version ${workflow.version}`);
      notify("emerald", `v${pub.version} 已发布为线上版本`);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const rollbackCandidates = workflow?.versions.filter((v) => v.status === "active" && !v.is_active) ?? [];

  const handleRollback = async () => {
    if (!workflow || rollbackTarget == null) return;
    setBusy(true);
    try {
      const rolled = await api.rollback(workflow.id, rollbackTarget, "Studio 人工一键回滚");
      setDialog(null);
      await refreshList(rolled.id, rolled.version);
      setLastCli(`mobilerun workflow rollback ${workflow.id} --version ${rollbackTarget}`);
      notify("amber", `线上版本已回滚到 v${rollbackTarget}`);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleTrialRun = async (options: TrialLaunchOptions = {}) => {
    if (!workflow || !selectedDevice || trialDevice) return;
    setDialog(null);
    setBusy(true);
    setTrialDevice(selectedDevice);
    setLogPanelOpen(true);
    try {
      const res = await api.startTrial(workflow.id, workflow.version, {
        device: selectedDevice,
        revision: workflow.revision,
        profile_source: options.profile_source,
        profile_id: options.profile_id,
        params: options.params,
      });
      runningTrialIdRef.current = res.trial_id;
      setRunningTrialId(res.trial_id);
      setCancellingTrial(false);
      activateTrialView(res, true);
      const draftFlag = workflow.status === "draft" ? " --allow-draft" : "";
      setLastCli(
        options.profile_source === "broker_profiles" && options.profile_id
          ? `mobilerun workflow broker-run --workflow ${workflow.id} --version ${workflow.version} --broker ${options.profile_id} --device ${selectedDevice}${draftFlag} --confirm-side-effect`
          : `mobilerun workflow run ${workflow.id} --version ${workflow.version}${draftFlag} --device ${selectedDevice}`
      );
      notify("emerald", "试跑已开始，下方日志实时更新");
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
      setTrialDevice(null);
    } finally {
      setBusy(false);
    }
  };

  const handleSelectTrial = async (id: string) => {
    activeTrialIdRef.current = id;
    setActiveTrialId(id);
    lastLogSeqRef.current = 0;
    setTrialLogs([]);
    try {
      await fetchTrialLogs(id, 0, true);
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    }
  };

  const handleCancelTrial = async (id: string) => {
    setDialog(null);
    setCancellingTrial(true);
    try {
      await api.cancelTrial(id);
      notify("amber", "已请求中止，等待当前设备操作结束…");
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
      setCancellingTrial(false);
    }
  };

  const activeTrial = useMemo(() => trials.find((item) => item.trial_id === activeTrialId) ?? null, [trials, activeTrialId]);

  const handleDryRun = async () => {
    if (!workflow) return;
    setOpenMenu(null);
    try {
      await api.dryRun(workflow.id, workflow.version);
      notify("emerald", "离线校验通过，可直接点击「试跑」");
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    }
  };

  const handleSelectRun = async (runId: string) => {
    if (!workflow) return;
    try {
      // Results only make sense on the version that produced them.
      const version = runs.find((run) => run.run_id === runId)?.workflow_version;
      if (version != null && version !== workflow.version) await loadWorkflowDetail(workflow.id, version);
      setActiveRun(await api.getRunDetail(workflow.id, runId));
      setMode("run");
    } catch (err) {
      notify("rose", err instanceof Error ? err.message : String(err));
    }
  };

  const matchingRun =
    activeRun?.workflow_id === workflow?.id &&
    activeRun?.manifest.workflow_version === workflow?.version &&
    (activeRun?.manifest.workflow_revision === workflow?.revision ||
      (!activeRun?.manifest.workflow_revision && activeRun?.manifest.draft_validation === false && workflow?.status === "active"))
      ? activeRun
      : null;

  const isDraft = workflow?.status === "draft";
  const problemStep = matchingRun?.steps.find((s) => s.status !== "VERIFIED" && s.status !== "SKIPPED");
  const trialBlockReason = !workflow
    ? "未选择工作流"
    : trialDevice
      ? "试跑进行中"
      : !workflow.validation.valid
        ? "工作流校验未通过"
        : unsavedCount
          ? "有未保存的修改"
          : !selectedDevice
            ? "请先选择一台设备"
            : null;

  const displayedBranches = previewProposal?.proposal.preview_branches ?? workflow?.branches;
  const canInsertBranch = (index: number) =>
    workflow?.status === "draft" &&
    workflow.nodes.length >= index + 2 &&
    !(workflow.branches ?? []).some((branch) => index > branch.index && index <= branch.join_index) &&
    workflow.nodes[index]?.node_kind !== "branch";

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
    setInspectorTab("step");
    setRightCollapsed(false);
    return true;
  };

  const selectStep = useCallback((index: number) => {
    setSelectedStepIndex(index);
    setInsertPopup(null);
    setRightCollapsed(false);
  }, []);

  /* keyboard: ↑/↓ moves between steps, ⌘S saves them */
  const nodeCount = (previewProposal?.proposal.preview_nodes || workflow?.nodes || []).length;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || document.querySelector("dialog[open]")) return;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        if (unsavedCount && !busy && !document.querySelector(".inspector :invalid, .inspector [aria-invalid=true]")) void handleSaveEdits();
        return;
      }
      if (e.target instanceof Element && e.target.closest("input, textarea, select, [role=radio], [role=separator]")) return;
      if ((e.key !== "ArrowDown" && e.key !== "ArrowUp") || !nodeCount) return;
      e.preventDefault();
      setSelectedStepIndex((cur) =>
        cur == null ? 0 : Math.max(0, Math.min(nodeCount - 1, cur + (e.key === "ArrowDown" ? 1 : -1)))
      );
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  /* ---------------- resizing ---------------- */

  const startRightResize = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      if (event.button !== 0) return;
      event.preventDefault();
      setResizing("right");
      document.body.classList.add("is-resizing-col");
      const onMove = (e: PointerEvent) => {
        const rect = mainRef.current?.getBoundingClientRect();
        if (!rect) return;
        const raw = rect.right - e.clientX;
        if (raw <= COLLAPSE_RIGHT_THRESHOLD) {
          setRightCollapsed(true);
          return;
        }
        setRightCollapsed(false);
        const max = Math.min(MAX_RIGHT_WIDTH, rect.width - MIN_CANVAS_WIDTH);
        setRightWidth(Math.round(Math.max(MIN_RIGHT_WIDTH, Math.min(max, raw))));
      };
      const finish = () => {
        setResizing(null);
        document.body.classList.remove("is-resizing-col");
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", finish);
        window.removeEventListener("pointercancel", finish);
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", finish);
      window.addEventListener("pointercancel", finish);
    },
    []
  );

  const startLogResize = useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    setResizing("log");
    document.body.classList.add("is-resizing-row");
    const onMove = (e: PointerEvent) => {
      const rect = stageRef.current?.getBoundingClientRect();
      if (!rect) return;
      const max = Math.max(MIN_LOG_HEIGHT, rect.height - 180);
      setLogHeight(Math.round(Math.max(MIN_LOG_HEIGHT, Math.min(max, rect.bottom - e.clientY))));
    };
    const finish = () => {
      setResizing(null);
      document.body.classList.remove("is-resizing-row");
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", finish);
      window.removeEventListener("pointercancel", finish);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", finish);
    window.addEventListener("pointercancel", finish);
  }, []);

  /* ---------------- flow graph ---------------- */

  // The scheduler runs a stage workflow once per broker. Draw that loop only when an enabled plan does it.
  const brokerLoop = useMemo(() => {
    for (const plan of schedulesPayload?.config.schedules ?? []) {
      const count = plan.brokers?.length ?? 0;
      const stage = Object.entries(plan.stages ?? {}).find(([, s]) => s?.workflow_id === workflow?.id);
      if (!plan.enabled || !stage || count < 2) continue;
      const retries = stage[0] === "cancel" && plan.stages?.cancel.defer_unready_once;
      return {
        title: `对 ${count} 家券商依次执行`,
        detail: `${STAGE_LABELS[stage[0]] ?? stage[0]}阶段${retries ? " · 未就绪的移到队尾再试一次" : " · 定时巡检"}`,
      };
    }
    return null;
  }, [schedulesPayload, workflow?.id]);

  const openSchedules = useCallback(() => {
    void refreshSchedules();
    setShowScheduleModal(true);
  }, [refreshSchedules]);

  const flow = useMemo(() => {
    if (!workflow) return null;
    const steps = previewProposal?.proposal.preview_nodes || workflow.nodes;
    const previewIndices = new Set(previewProposal?.proposal.affected_indices || []);
    const top = brokerLoop ? LOOP_HEAD_HEIGHT + STEP_GAP : 0;
    const layout = layoutFlow(steps.length, displayedBranches ?? [], top, (i) => noteWidth(steps[i]));
    const evidenceByIndex = new Map(matchingRun?.steps.map((step) => [step.index, step]));
    const editable = mode === "edit" && isDraft && !previewProposal;
    const arrow = (taken = false) => ({
      type: MarkerType.ArrowClosed,
      color: taken ? EDGE_TAKEN_COLOR : EDGE_COLOR,
      width: 14,
      height: 14,
    });
    const requestInsert = (insertIndex: number, x: number, y: number) => setInsertPopup({ insertIndex, x, y });

    const nodes: Array<StepFlowNode | AppendFlowNode | LoopFlowNode> = steps.map((step, idx) => ({
      id: `step-${idx}`,
      type: "stepNode",
      position: layout.positions[idx],
      width: STEP_WIDTH,
      height: STEP_HEIGHT,
      data: {
        step,
        selected: selectedStepIndex === idx,
        previewHit: previewIndices.has(idx),
        unsaved: editable && idx in edits,
        side: layout.positions[idx].x < 0 ? "left" : "right",
        diffState: diff?.step_statuses?.[String(idx)],
        mode,
        runEvidence: evidenceByIndex.get(idx),
        onSelect: selectStep,
      },
    }));

    const edges: PlusFlowEdge[] = layout.links.map((link) => {
      const taken = Boolean(link.choice && mode === "run" && evidenceByIndex.get(link.from)?.branch_taken === link.choice);
      return {
        id: `edge-${link.from}-${link.to}-${link.choice ?? "next"}`,
        source: `step-${link.from}`,
        target: `step-${link.to}`,
        type: "plusEdge",
        markerEnd: arrow(taken),
        data: {
          insertIndex: editable ? link.insertIndex : undefined,
          choice: link.choice,
          bypassX: link.bypassX,
          taken,
          onRequestInsert: requestInsert,
        },
      };
    });

    let tail = `step-${steps.length - 1}`;
    if (editable) {
      nodes.push({
        id: "append",
        type: "appendNode",
        position: layout.appendPosition,
        width: 120,
        height: 32,
        data: { onAppend: (x, y) => requestInsert(steps.length, x, y) },
      });
      if (steps.length) edges.push({ id: "edge-append", source: tail, target: "append", type: "plusEdge", data: {} });
      tail = "append";
    }

    let { left } = layout;
    if (brokerLoop && steps.length) {
      const loopX = -(left + BYPASS_OFFSET - STEP_WIDTH / 2);
      left = -loopX + 12;
      nodes.push({
        id: "loop",
        type: "loopNode",
        position: { x: 0, y: 0 },
        width: STEP_WIDTH,
        height: LOOP_HEAD_HEIGHT,
        data: { ...brokerLoop, onOpen: openSchedules },
      });
      edges.push(
        { id: "edge-loop-in", source: "loop", target: "step-0", type: "plusEdge", markerEnd: arrow(), data: {} },
        { id: "edge-loop-back", source: tail, target: "loop", type: "plusEdge", markerEnd: arrow(), data: { loopX } }
      );
    }
    // Without `measured`, React Flow drops every connector for a frame each time the nodes are rebuilt.
    const sized = nodes.map((node) => ({ ...node, measured: { width: node.width, height: node.height } }) as typeof node);
    return { nodes: sized, edges, positions: layout.positions, left, right: layout.right };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workflow, previewProposal, displayedBranches, selectedStepIndex, diff, mode, matchingRun, isDraft, selectStep, brokerLoop, openSchedules, editsByRevision]);

  /* ---------------- derived UI bits ---------------- */

  const schedulePaused = Object.values(schedulesPayload?.states || {}).some((s) => s.paused_for_review);
  const scheduleTone = schedulePaused ? "danger" : schedulesPayload?.daemon.running ? "ok" : "idle";
  const scheduleState = schedulePaused ? "有计划已熔断暂停" : schedulesPayload?.daemon.running ? "调度进程运行中" : "调度进程未运行";
  const filteredWorkflows = workflows.filter((w) => {
    const q = wfQuery.trim().toLowerCase();
    return !q || w.name.toLowerCase().includes(q) || w.id.toLowerCase().includes(q);
  });
  const changeCount = diff?.changes?.length ?? 0;
  const openInspector = (tab: InspectorTab) => {
    setInspectorTab(tab);
    setRightCollapsed(false);
  };
  const closeMenu = () => setOpenMenu(null);

  const copyCli = async () => {
    try {
      await navigator.clipboard.writeText(lastCli);
      setCliCopied(true);
      window.setTimeout(() => setCliCopied(false), 1500);
    } catch {
      // ignore
    }
  };

  const startTrial = () => {
    const spec = workflow?.trial_spec;
    const usesProfiles = Boolean(spec?.profile_source || workflow?.capabilities.includes("broker_inspection"));
    if (!usesProfiles && !spec?.parameters?.length) {
      void handleTrialRun();
      return;
    }
    if (usesProfiles) void refreshTrialProfiles();
    setDialog({ kind: "trial" });
  };

  let canvasBar: React.ReactNode = null;
  if (workflow && previewProposal) {
    canvasBar = (
      <>
        <span>预览 Agent 的修改，应用后才写入草稿</span>
        <button type="button" className="btn btn-ghost sm" onClick={() => handleDiscardProposal(previewProposal.chatId)}>
          放弃
        </button>
        <button
          type="button"
          className="btn btn-primary sm"
          disabled={busy}
          onClick={() => handleApplyProposal(previewProposal.chatId, previewProposal.proposal)}
        >
          应用
        </button>
      </>
    );
  } else if (workflow && mode === "run") {
    canvasBar = !runs.length ? (
      <span>还没有运行记录。选择设备后点击「试跑」。</span>
    ) : (
      <>
        <select
          className="inp run-select"
          aria-label="选择运行记录"
          value={matchingRun?.run_id ?? ""}
          onChange={(e) => e.target.value && void handleSelectRun(e.target.value)}
        >
          {!matchingRun && <option value="">选择一次运行</option>}
          {runs.map((r) => (
            <option key={r.run_id} value={r.run_id}>
              {new Date(r.started_at * 1000).toLocaleString("zh-CN", { dateStyle: "short", timeStyle: "short" })} · v{r.workflow_version} · {runStatusLabel(r.status)}
            </option>
          ))}
        </select>
        {!matchingRun && <span>{activeRun?.manifest.workflow_version === workflow.version ? "这次运行用的是草稿的较早内容" : "这个版本没有运行记录"}</span>}
        {problemStep && (
          <button type="button" className="btn btn-ghost sm" onClick={() => selectStep(problemStep.index)}>
            <Icon name="alert" size={13} /> 第 {problemStep.index + 1} 步未通过
          </button>
        )}
      </>
    );
  } else if (workflow && !isDraft) {
    canvasBar = <span>只读，创建草稿后可修改</span>;
  } else if (workflow) {
    const { errors, valid } = workflow.validation;
    canvasBar = (
      <>
        <span>{workflow.parent_version != null ? `草稿，基于 v${workflow.parent_version}` : "草稿"}</span>
        {changeCount > 0 ? (
          <button type="button" className="linkish" onClick={() => openInspector("review")}>
            {changeCount} 处改动
          </button>
        ) : (
          <span>暂无改动</span>
        )}
        {unsavedCount > 0 && <span className="warn-text">{unsavedCount} 步未保存</span>}
        {!valid && (
          <details className="bar-errors">
            <summary>{errors.length} 个校验错误</summary>
            <ul>
              {errors.map((text) => (
                <li key={text}>{text}</li>
              ))}
            </ul>
          </details>
        )}
      </>
    );
  }

  /* ---------------- render ---------------- */

  return (
    <div className="app">
      <header className="appbar">
        <div className="appbar-left">
          <span className="brand-mark" title="Mobilerun Workflow Studio" aria-hidden="true">M</span>

          <div className="menu-anchor wf-anchor">
            <button
              type="button"
              className="wf-switch"
              aria-haspopup="dialog"
              aria-expanded={openMenu === "workflows"}
              onClick={() => setOpenMenu("workflows")}
            >
              <span className="wf-switch-name">{workflow?.name || "选择工作流"}</span>
              <Icon name="chevronDown" size={14} />
            </button>
            {openMenu === "workflows" && (
              <Menu className="wf-menu" role="dialog" label="切换工作流" onClose={closeMenu}>
                <div className="wf-menu-search">
                  <Icon name="search" size={14} />
                  <input
                    name="workflow-search"
                    aria-label="搜索工作流"
                    placeholder="搜索"
                    value={wfQuery}
                    onChange={(e) => setWfQuery(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !e.nativeEvent.isComposing && filteredWorkflows[0]) void handleSelectWorkflow(filteredWorkflows[0].id);
                    }}
                  />
                </div>
                <div className="wf-menu-list" role="listbox" aria-label="工作流">
                  {filteredWorkflows.map((item) => (
                    <button
                      key={item.id}
                      type="button"
                      role="option"
                      aria-selected={item.id === selectedWfId}
                      className="wf-option"
                      onClick={() => handleSelectWorkflow(item.id)}
                    >
                      <span className="wf-option-check">{item.id === selectedWfId && <Icon name="check" size={14} />}</span>
                      <span className="wf-option-text">
                        <span className="wf-option-name">{item.name}</span>
                        <span className="muted-text">
                          {item.id} · {item.step_count} 步{item.has_draft && " · 有草稿"}
                          {item.active_version == null && " · 未发布"}
                        </span>
                      </span>
                    </button>
                  ))}
                </div>
                {filteredWorkflows.length === 0 && <p className="menu-empty">没有匹配的工作流</p>}
                <div className="menu-sep" />
                <button
                  type="button"
                  className="menu-item"
                  onClick={() => {
                    closeMenu();
                    setDialog({ kind: "create" });
                  }}
                >
                  <Icon name="plus" size={14} /> 新建工作流
                </button>
              </Menu>
            )}
          </div>

          {workflow && (
            <label className="version-select" title="切换版本">
              <select
                aria-label="版本"
                name="version"
                value={workflow.version}
                onChange={(e) => loadWorkflowDetail(workflow.id, Number(e.target.value)).catch((err) => notify("rose", String(err)))}
              >
                {workflow.versions
                  .slice()
                  .sort((a, b) => b.version - a.version)
                  .map((v) => (
                    <option key={v.version} value={v.version}>
                      v{v.version} · {v.is_active ? "线上" : v.status === "draft" ? "草稿" : "历史"}
                    </option>
                  ))}
              </select>
              <span>
                v{workflow.version} {workflow.is_active ? "线上" : isDraft ? "草稿" : "历史"}
              </span>
              <Icon name="chevronDown" size={12} />
            </label>
          )}
        </div>

        <div className="appbar-center">
          {workflow && (
            <Segmented
              ariaLabel="视图"
              value={mode}
              onChange={(m) => {
                setMode(m);
                if (m === "run") setInspectorTab("step");
              }}
              options={[
                { value: "edit", label: "编排" },
                { value: "run", label: "运行结果" },
              ]}
            />
          )}
        </div>

        <div className="appbar-right">
          <button type="button" className="btn btn-plain" onClick={openSchedules} title={scheduleState} aria-label={`定时巡检，${scheduleState}`}>
            <Icon name="clock" size={14} />
            <span className="btn-label">定时巡检</span>
            <StatusDot tone={scheduleTone} />
          </button>

          <div className="run-group">
            <label className="device-select" title="试跑使用的设备">
              <Icon name="phone" size={14} />
              <select
                value={selectedDevice}
                onChange={(e) => setSelectedDevice(e.target.value)}
                onMouseDown={() => void refreshDevices()}
                aria-label="试跑设备"
                name="device"
              >
                <option value="">{devices.length ? "选择设备" : "未检测到设备"}</option>
                {devices.map((d) => (
                  <option key={d.serial} value={d.serial}>
                    {d.serial}
                  </option>
                ))}
              </select>
            </label>
            <span title={trialBlockReason ?? undefined}>
              <button type="button" className="btn btn-plain" disabled={!!trialBlockReason || busy} onClick={startTrial}>
                {trialDevice ? <StatusDot tone="live" /> : <Icon name="play" size={13} />}
                {trialDevice ? "试跑中" : "试跑"}
              </button>
            </span>
          </div>

          {workflow &&
            (isDraft ? (
              <span title={!workflow.validation.valid ? "校验未通过，无法发布" : unsavedCount ? "先保存修改，再发布" : undefined}>
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={busy || !workflow.validation.valid || unsavedCount > 0}
                  onClick={() => setDialog({ kind: "publish" })}
                >
                  发布
                </button>
              </span>
            ) : (
              <button type="button" className="btn btn-primary" disabled={busy} onClick={handleCreateDraft}>
                创建草稿
              </button>
            ))}

          <div className="menu-anchor">
            <button
              type="button"
              className="icon-btn"
              aria-label="更多操作"
              title="更多操作"
              aria-haspopup="menu"
              aria-expanded={openMenu === "more"}
              onClick={() => setOpenMenu("more")}
            >
              <Icon name="more" />
            </button>
            {openMenu === "more" && (
              <Menu className="menu-right" label="更多操作" onClose={closeMenu}>
                <button
                  type="button"
                  role="menuitem"
                  className="menu-item"
                  disabled={!workflow}
                  onClick={() => {
                    closeMenu();
                    setDialog({ kind: "settings" });
                  }}
                >
                  <Icon name="sliders" size={14} /> 工作流设置…
                </button>
                <button type="button" role="menuitem" className="menu-item" disabled={!workflow} onClick={handleDryRun}>
                  <Icon name="check" size={14} /> 离线校验
                </button>
                {isDraft && (
                  <button type="button" role="menuitem" className="menu-item" disabled={busy} onClick={handleCreateDraft}>
                    <Icon name="copy" size={14} /> 复制为新草稿
                  </button>
                )}
                <button
                  type="button"
                  role="menuitem"
                  className="menu-item"
                  disabled={rollbackCandidates.length === 0 || busy}
                  onClick={() => {
                    closeMenu();
                    setRollbackTarget(rollbackCandidates[0]?.version ?? null);
                    setDialog({ kind: "rollback" });
                  }}
                >
                  <Icon name="rotate" size={14} /> 回滚线上版本…
                </button>
                <div className="menu-sep" />
                <button type="button" role="menuitem" className="menu-item" title={lastCli} onClick={copyCli}>
                  <Icon name={cliCopied ? "check" : "terminal"} size={14} /> {cliCopied ? "已复制" : "复制等效命令"}
                </button>
              </Menu>
            )}
          </div>
        </div>
      </header>

      <div className="stage" ref={stageRef}>
        <div
          ref={mainRef}
          className={`main${rightCollapsed ? " right-collapsed" : ""}`}
          style={{ "--right-width": `${rightWidth}px` } as React.CSSProperties}
        >
          <main className="canvas">
            {canvasBar && <div className="canvas-bar">{canvasBar}</div>}
            {rightCollapsed && workflow && (
              <button type="button" className="icon-btn canvas-panel-btn" title="显示面板" aria-label="显示面板" onClick={() => setRightCollapsed(false)}>
                <Icon name="sidebar" />
              </button>
            )}
            {workflow && flow ? (
              <ReactFlow
                nodes={flow.nodes}
                edges={flow.edges}
                nodeTypes={nodeTypes}
                edgeTypes={edgeTypes}
                nodeOrigin={NODE_ORIGIN}
                ariaLabelConfig={CONTROL_LABELS}
                panOnScroll
                panOnScrollMode={PanOnScrollMode.Vertical}
                zoomOnScroll={false}
                minZoom={0.2}
                maxZoom={1.5}
                nodesDraggable={false}
                nodesConnectable={false}
                nodesFocusable={false}
                edgesFocusable={false}
                proOptions={{ hideAttribution: true }}
              >
                <CanvasViewport workflowKey={`${workflow.id}:${workflow.version}`} left={flow.left} right={flow.right} />
                <FocusSelected index={selectedStepIndex} positions={flow.positions} />
                <Controls showInteractive={false} position="bottom-left" />
              </ReactFlow>
            ) : (
              <div className="empty-state">
                <p>{workflows.length ? "从左上角选择一个工作流" : "还没有工作流"}</p>
                <button type="button" className="btn btn-primary" onClick={() => setDialog({ kind: "create" })}>
                  新建工作流
                </button>
              </div>
            )}
          </main>

          {!rightCollapsed && (
            <aside className="inspector" aria-label="检查器">
              <div
                className={`col-resizer${resizing === "right" ? " active" : ""}`}
                role="separator"
                aria-orientation="vertical"
                aria-label="调整面板宽度"
                aria-valuenow={rightWidth}
                aria-valuemin={MIN_RIGHT_WIDTH}
                aria-valuemax={MAX_RIGHT_WIDTH}
                tabIndex={0}
                title="拖动调整宽度，拖到最右可收起；双击恢复默认"
                onPointerDown={startRightResize}
                onDoubleClick={() => setRightWidth(DEFAULT_RIGHT_WIDTH)}
                onKeyDown={(e) => {
                  const step = e.key === "ArrowLeft" ? 20 : e.key === "ArrowRight" ? -20 : 0;
                  if (step) setRightWidth((w) => Math.max(MIN_RIGHT_WIDTH, Math.min(MAX_RIGHT_WIDTH, w + step)));
                }}
              />
              <Inspector
                workflow={workflow}
                selectedStepIndex={selectedStepIndex}
                diff={diff}
                matchingRun={matchingRun}
                tab={inspectorTab}
                setTab={setInspectorTab}
                chatItems={chatItems}
                onSendAgentPrompt={handleSendAgentPrompt}
                onApplyProposal={handleApplyProposal}
                onDiscardProposal={handleDiscardProposal}
                edits={edits}
                onEditStep={handleEditStep}
                onSaveEdits={handleSaveEdits}
                onResetEdits={clearEdits}
                onRequestDelete={(index) => setDialog({ kind: "deleteStep", index })}
                onEditBranch={(index) => openBranchEditor(index, workflow?.nodes[index]?.action)}
                onCollapse={() => setRightCollapsed(true)}
                mode={mode}
                busy={busy}
              />
            </aside>
          )}
        </div>

        <TrialLogPanel
          open={logPanelOpen}
          height={logHeight}
          resizing={resizing === "log"}
          trial={activeTrial}
          trials={trials}
          logs={trialLogs}
          cancelling={cancellingTrial}
          onToggleOpen={() => setLogPanelOpen((v) => !v)}
          onResizeStart={startLogResize}
          onResizeReset={() => setLogHeight(DEFAULT_LOG_HEIGHT)}
          onSelectTrial={handleSelectTrial}
          onCancelTrial={(id) => setDialog({ kind: "cancelTrial", id })}
          onClearLogs={() => setTrialLogs([])}
          onViewEvidence={async () => {
            if (!activeTrial?.workflow_id || !activeTrial.run_id) return;
            try {
              if (activeTrial.workflow_id !== workflow?.id || activeTrial.version !== workflow?.version) {
                setSelectedWfId(activeTrial.workflow_id);
                await loadWorkflowDetail(activeTrial.workflow_id, activeTrial.version);
              }
              setActiveRun(await api.getRunDetail(activeTrial.workflow_id, activeTrial.run_id));
              setMode("run");
              openInspector("step");
            } catch (err) {
              notify("rose", err instanceof Error ? err.message : String(err));
            }
          }}
        />
      </div>

      {insertPopup && (
        <Menu
          className="insert-menu"
          label={`插入为第 ${insertPopup.insertIndex + 1} 步`}
          style={{
            left: Math.min(window.innerWidth - 252, Math.max(12, insertPopup.x - 120)),
            top: Math.min(window.innerHeight - 260, Math.max(60, insertPopup.y + 8)),
          }}
          onClose={() => setInsertPopup(null)}
        >
          {INSERT_OPTIONS.map((opt) => (
            <button
              key={opt.kind}
              type="button"
              role="menuitem"
              className="menu-item"
              title={opt.desc}
              onClick={() => handleInsertStep(insertPopup.insertIndex, opt.kind)}
            >
              <Icon name={opt.icon} size={14} /> {opt.title}
            </button>
          ))}
          <div className="menu-sep" />
          <button
            type="button"
            role="menuitem"
            className="menu-item"
            disabled={!canInsertBranch(insertPopup.insertIndex)}
            onClick={() => openBranchEditor(insertPopup.insertIndex)}
          >
            <Icon name="branch" size={14} /> 条件分支
          </button>
          {!canInsertBranch(insertPopup.insertIndex) && <p className="menu-empty">分支后面至少要有两步，且不能嵌套</p>}
        </Menu>
      )}

      {/* A popover sits in the top layer, so messages stay visible over an open dialog. */}
      {toast && (
        <div
          key={toast.id}
          ref={(el) => {
            if (el && !el.matches(":popover-open")) el.showPopover();
          }}
          popover="manual"
          className={`toast ${toast.tone}`}
          role={toast.tone === "danger" ? "alert" : "status"}
        >
          <Icon name={toast.tone === "ok" ? "check" : "alert"} size={15} />
          <span>{toast.text}</span>
          <button type="button" aria-label="关闭提示" onClick={() => setToast(null)}>
            <Icon name="x" size={13} />
          </button>
        </div>
      )}

      {workflow && branchEditor && (
        <BranchEditor
          steps={workflow.nodes}
          startingIndex={branchEditor.index + (branchEditor.action ? 1 : 0)}
          action={branchEditor.action}
          packageName={String(workflow.entry_check.package ?? workflow.nodes.find((n) => n.action_type === "start_app")?.action.package ?? "")}
          busy={busy}
          onSave={handleSaveBranch}
          onCancel={() => setBranchEditor(null)}
        />
      )}

      {showScheduleModal && (
        <ScheduleModal
          payload={schedulesPayload}
          loading={schedulesLoading}
          error={schedulesError}
          devices={devices}
          workflows={workflows}
          saving={savingSchedules}
          onClose={() => setShowScheduleModal(false)}
          onRefresh={() => void refreshSchedules()}
          onSave={handleSaveSchedules}
          onResume={handleResumeSchedule}
        />
      )}

      {/* ---------- Dialogs ---------- */}
      {dialog?.kind === "trial" && workflow && (
        <TrialDialog
          workflow={workflow}
          device={selectedDevice}
          busy={busy}
          profilesBySource={trialProfilesBySource}
          profilesLoading={trialProfilesLoading}
          onRefreshProfiles={() => void refreshTrialProfiles()}
          onClose={() => setDialog(null)}
          onStart={handleTrialRun}
        />
      )}

      {dialog?.kind === "cancelTrial" && (
        <Dialog
          title="中止试跑？"
          description="会在当前设备操作结束后停止，已执行的操作不会撤销。"
          onClose={() => setDialog(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setDialog(null)}>
                继续运行
              </button>
              <button type="button" className="btn btn-danger" onClick={() => handleCancelTrial(dialog.id)}>
                中止
              </button>
            </>
          }
        />
      )}

      {dialog?.kind === "publish" && workflow && (
        <Dialog
          title={`发布 v${workflow.version} 为线上版本？`}
          description={
            workflow.active_version != null
              ? `线上版本将从 v${workflow.active_version} 切换到 v${workflow.version}。之后可在「更多」菜单中回滚。`
              : "这将是该工作流的第一个线上版本。"
          }
          width={500}
          onClose={() => setDialog(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setDialog(null)}>
                取消
              </button>
              <button type="button" className="btn btn-primary" disabled={busy} onClick={handlePublish}>
                {busy ? "发布中…" : "发布"}
              </button>
            </>
          }
        >
          {diff?.has_changes && (
            <div className="publish-diff">
              <div className="fld-label">本次改动</div>
              <ul className="diff-list">
                {(diff.summary_lines?.length ? diff.summary_lines : [diff.summary]).map((l, i) => (
                  <li key={i}>{l}</li>
                ))}
              </ul>
            </div>
          )}
          <div className="fld">
            <label className="fld-label" htmlFor="publish-note">
              审阅备注（可选）
            </label>
            <textarea
              id="publish-note"
              className="inp"
              rows={3}
              placeholder="例如：放宽物流状态允许值，已在目标设备试跑通过"
              value={publishNote}
              onChange={(e) => setPublishNote(e.target.value)}
            />
          </div>
        </Dialog>
      )}

      {dialog?.kind === "rollback" && workflow && (
        <Dialog
          title="回滚线上版本"
          description={`当前线上为 v${workflow.active_version ?? "-"}。选择要切回的版本：`}
          onClose={() => setDialog(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setDialog(null)}>
                取消
              </button>
              <button type="button" className="btn btn-danger" disabled={busy || rollbackTarget == null} onClick={handleRollback}>
                回滚到 v{rollbackTarget}
              </button>
            </>
          }
        >
          <div className="radio-list">
            {rollbackCandidates.map((v) => (
              <label key={v.version} className={`radio-row${rollbackTarget === v.version ? " on" : ""}`}>
                <input
                  type="radio"
                  name="rollback"
                  checked={rollbackTarget === v.version}
                  onChange={() => setRollbackTarget(v.version)}
                />
                <span className="mono">v{v.version}</span>
                {v.created_at && <span className="muted-text">{new Date(v.created_at * 1000).toLocaleString()}</span>}
                {v.review_note && <span className="muted-text radio-note">{v.review_note}</span>}
              </label>
            ))}
          </div>
        </Dialog>
      )}

      {dialog?.kind === "deleteStep" && workflow && (
        <Dialog
          title={`删除第 ${dialog.index + 1} 步？`}
          description={`「${workflow.nodes[dialog.index] ? viewStep(workflow.nodes[dialog.index]).title : ""}」将从草稿中移除。`}
          onClose={() => setDialog(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setDialog(null)}>
                取消
              </button>
              <button
                type="button"
                className="btn btn-danger"
                disabled={busy}
                onClick={async () => {
                  const idx = dialog.index;
                  setDialog(null);
                  if (await handlePatch([{ op: "delete_step", index: idx }], `删除第 ${idx + 1} 步`)) {
                    setSelectedStepIndex(Math.max(0, idx - 1));
                  }
                }}
              >
                删除
              </button>
            </>
          }
        />
      )}

      {dialog?.kind === "settings" && workflow && (
        <WorkflowSettings workflow={workflow} busy={busy} onPatch={handlePatch} onClose={() => setDialog(null)} />
      )}

      {dialog?.kind === "create" && (
        <Dialog
          title="新建工作流"
          description="会创建一个草稿 v1，发布前不会影响任何线上流程。"
          width={500}
          onClose={() => setDialog(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setDialog(null)}>
                取消
              </button>
              <button type="button" className="btn btn-primary" disabled={busy || !newWfId.trim()} onClick={handleCreateWorkflow}>
                创建
              </button>
            </>
          }
        >
          <div className="fld">
            <span className="fld-label">起点</span>
            <div className="choice-cards">
              {(
                [
                  ["logistics_demo", "物流单查询示例", "完整的非交易示例，适合上手"],
                  ["blank", "空白工作流", "从零开始编排"],
                ] as const
              ).map(([value, title, desc]) => (
                <label key={value} className={`choice-card${newWfTemplate === value ? " on" : ""}`}>
                  <input
                    type="radio"
                    name="tpl"
                    checked={newWfTemplate === value}
                    onChange={() => {
                      setNewWfTemplate(value);
                      if (value === "logistics_demo") {
                        setNewWfId("logistics-waybill-check");
                        setNewWfName("查询指定物流单并核查状态");
                      } else {
                        setNewWfId("my-mobile-flow");
                        setNewWfName("自定义移动端测试流程");
                      }
                    }}
                  />
                  <strong>{title}</strong>
                  <span>{desc}</span>
                </label>
              ))}
            </div>
          </div>
          <div className="fld">
            <label className="fld-label" htmlFor="new-wf-name">名称</label>
            <input id="new-wf-name" className="inp" value={newWfName} onChange={(e) => setNewWfName(e.target.value)} />
          </div>
          <div className="fld">
            <label className="fld-label" htmlFor="new-wf-id">ID</label>
            <input id="new-wf-id" className="inp mono" value={newWfId} onChange={(e) => setNewWfId(e.target.value)} />
            <div className="fld-hint">字母、数字和短横线，创建后不可修改</div>
          </div>
          {newWfTemplate === "blank" && (
            <div className="fld">
              <label className="fld-label" htmlFor="new-wf-pkg">目标 App 包名（可选）</label>
              <input
                id="new-wf-pkg"
                className="inp mono"
                value={newWfPkg}
                placeholder="com.example.app"
                onChange={(e) => setNewWfPkg(e.target.value)}
              />
            </div>
          )}
        </Dialog>
      )}
    </div>
  );
}
