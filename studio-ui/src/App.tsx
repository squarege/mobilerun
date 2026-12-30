import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type PointerEvent, type ReactNode } from "react";
import { api, ApiError } from "./api";
import { AgentDock, type ChatItem } from "./components/AgentDock";
import { BranchEditor } from "./components/BranchEditor";
import { FlowRail } from "./components/FlowRail";
import { HowItWorks } from "./components/HowItWorks";
import { RunReplay, ScreenPreview, shotsOf } from "./components/PhoneStage";
import { Elapsed, RunPanel } from "./components/RunPanel";
import { SchedulePage } from "./components/SchedulePage";
import { Sidebar } from "./components/Sidebar";
import { StepPanel, type StepEdits } from "./components/StepPanel";
import { TrialDialog, type TrialLaunchOptions } from "./components/TrialDialog";
import { Dialog, Icon, Menu, Segmented, StatusDot, type IconName } from "./components/ui";
import { VersionsView, versionState } from "./components/VersionsView";
import { WorkflowSettings } from "./components/WorkflowSettings";
import { classifyTrialState, formatWhen, isOpenStep, isProblemStep, runFits, runStatusLabel } from "./runs";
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
  StepCard,
  TrialInfo,
  TrialLogEntry,
  TrialProfileOption,
  WorkflowDetail,
  WorkflowListItem,
} from "./types";

interface ToastAction {
  label: string;
  run: () => void;
}

type View = "compose" | "run" | "versions" | "schedule";
const VIEWS: View[] = ["compose", "run", "versions", "schedule"];

/** Below this width the sidebar covers the page instead of sitting beside it; matches styles.css. */
const NARROW = window.matchMedia("(max-width: 760px)");
const PANEL_WIDTH = { base: 340, min: 300, max: 640 };
const STAGE_LABELS: Record<string, string> = { login: "预登录", place: "下单", cancel: "撤单", verify: "核验" };

type InsertKind = "assert_scoped_field" | "tap_selector" | "input_text" | "wait";

const INSERT_OPTIONS: Array<{ kind: InsertKind; icon: IconName; title: string; desc: string }> = [
  { kind: "tap_selector", icon: "tap", title: "点击控件", desc: "点击页面上唯一的控件" },
  { kind: "input_text", icon: "input", title: "输入文本", desc: "向输入框填入内容" },
  { kind: "assert_scoped_field", icon: "verify", title: "检查字段", desc: "在限定范围内核对业务状态" },
  { kind: "wait", icon: "clock", title: "等待", desc: "等待界面稳定" },
];

type DialogState =
  | null
  | { kind: "publish" }
  | { kind: "rollback"; version: number }
  | { kind: "trial" }
  | { kind: "cancelTrial"; id: string }
  | { kind: "deleteStep"; index: number }
  | { kind: "create" }
  | { kind: "settings" }
  | { kind: "how" };

/** `#view/workflow-id`, so a reload returns to the same place. */
function readHash(): { view: View; id: string | null } {
  const [view, id] = window.location.hash.slice(1).split("/");
  return { view: VIEWS.find((v) => v === view) ?? "compose", id: id ? decodeURIComponent(id) : null };
}

/** A run older than the list the server returns still needs its one-line summary. */
function summaryOf(run: RunDetail): RunSummary {
  const base = { steps_completed: 0, total_steps: 0, llm_calls: 0, recovery_attempts: 0, status: "RUNNING" };
  const { broker_name } = (run.manifest.parameters ?? {}) as { broker_name?: string };
  return { ...base, ...run.manifest, ...run.result, broker_name, run_id: run.run_id } as unknown as RunSummary;
}

export default function App() {
  const [workflows, setWorkflows] = useState<WorkflowListItem[]>([]);
  const [listLoaded, setListLoaded] = useState(false);
  const [agentModel, setAgentModel] = useState<string | null>();
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selectedWfId, setSelectedWfId] = useState<string | null>(() => readHash().id);
  const [workflow, setWorkflow] = useState<WorkflowDetail | null>(null);
  const [diff, setDiff] = useState<SemanticDiff | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [activeRun, setActiveRun] = useState<RunDetail | null>(null);
  /** A past run whose screens show what each step looks at while composing, with the steps it ran. */
  const [reference, setReference] = useState<{ run: RunDetail; nodes: StepCard[] } | null>(null);
  const [devices, setDevices] = useState<DeviceInfo[]>([]);
  const [selectedDevice, setSelectedDevice] = useState<string>("");
  const [trialDevice, setTrialDevice] = useState<string | null>(null);
  const [trials, setTrials] = useState<TrialInfo[]>([]);
  const [activeTrialId, setActiveTrialId] = useState<string | null>(null);
  const [runningTrialId, setRunningTrialId] = useState<string | null>(null);
  const [trialLogs, setTrialLogs] = useState<TrialLogEntry[]>([]);
  const [cancellingTrial, setCancellingTrial] = useState(false);
  const requestSequence = useRef(0);
  const selectedWfIdRef = useRef<string | null>(selectedWfId);
  const workflowVersionRef = useRef<number | undefined>(undefined);
  const activeRunRef = useRef<RunDetail | null>(null);
  const activeTrialIdRef = useRef<string | null>(null);
  const runningTrialIdRef = useRef<string | null>(null);
  const trialsRef = useRef<TrialInfo[]>([]);
  const trialDeviceRef = useRef<string | null>(null);
  const lastLogSeqRef = useRef(0);
  const notifiedFinishedTrialsRef = useRef<Set<string>>(new Set());

  const [view, setView] = useState<View>(() => readHash().view);
  const [runTab, setRunTab] = useState<"result" | "log">("result");
  /** The selection moves along with the running trial until a step is picked by hand. */
  const [follow, setFollow] = useState(false);
  const following = follow && view === "run";
  const followingRef = useRef(false);
  /** Where closing the schedule page returns to. */
  const viewBeforeSchedule = useRef<View>("compose");
  useEffect(() => {
    if (view !== "schedule") viewBeforeSchedule.current = view;
  }, [view]);
  const closeSchedule = () => setView(viewBeforeSchedule.current);
  const [navOpen, setNavOpen] = useState(!NARROW.matches);
  const [panelOpen, setPanelOpen] = useState(false);
  const [panelWidth, setPanelWidth] = useState(PANEL_WIDTH.base);

  const [selectedStepIndex, setSelectedStepIndex] = useState<number | null>(null);
  const [chatItems, setChatItems] = useState<ChatItem[]>([]);
  const [thinking, setThinking] = useState(false);
  const [previewProposal, setPreviewProposal] = useState<{ chatId: string; proposal: AgentProposalResponse } | null>(
    null
  );

  const [moreOpen, setMoreOpen] = useState(false);
  const [insertPopup, setInsertPopup] = useState<{ insertIndex: number; x: number; y: number } | null>(null);
  const [branchEditor, setBranchEditor] = useState<{
    index: number;
    revision: string;
    action?: Record<string, unknown>;
  } | null>(null);
  const [dialog, setDialog] = useState<DialogState>(null);
  const [publishNote, setPublishNote] = useState("");

  const [schedulesPayload, setSchedulesPayload] = useState<SchedulesPayload | null>(null);
  const [schedulesLoading, setSchedulesLoading] = useState(false);
  const [schedulesError, setSchedulesError] = useState<string | null>(null);
  const [savingSchedules, setSavingSchedules] = useState(false);
  const [scheduleDirty, setScheduleDirty] = useState(false);
  const [trialProfilesBySource, setTrialProfilesBySource] = useState<Record<string, TrialProfileOption[]>>({});
  const [trialProfilesLoading, setTrialProfilesLoading] = useState(false);
  const [newWfId, setNewWfId] = useState("logistics-waybill-check");
  const [newWfName, setNewWfName] = useState("查询指定物流单并核查状态");
  const [newWfTemplate, setNewWfTemplate] = useState<"logistics_demo" | "blank">("logistics_demo");
  const [newWfPkg, setNewWfPkg] = useState("");

  // Unsaved step edits per workflow revision, so switching steps or versions never drops them.
  const [editsByRevision, setEditsByRevision] = useState<Record<string, StepEdits>>({});

  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<{ tone: "ok" | "danger" | "warn"; text: string; id: number; action?: ToastAction } | null>(null);
  const [lastCli, setLastCli] = useState("uv run mobilerun workflow studio --port 8765");
  const [cliCopied, setCliCopied] = useState(false);

  const toastSeq = useRef(0);
  const notify = useCallback((tone: "ok" | "danger" | "warn", text: string, action?: ToastAction) => {
    const id = ++toastSeq.current;
    setToast({ tone, text, id, action });
    window.setTimeout(() => setToast((t) => (t?.id === id ? null : t)), tone === "danger" || action ? 8000 : 4000);
  }, []);
  const notifyError = useCallback((err: unknown) => notify("danger", err instanceof Error ? err.message : String(err)), [notify]);

  /* ---------------- trial plumbing ---------------- */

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
    (info: TrialInfo) => {
      upsertTrial(info);
      const switching = activeTrialIdRef.current !== info.trial_id;
      activeTrialIdRef.current = info.trial_id;
      setActiveTrialId(info.trial_id);
      if (switching) {
        lastLogSeqRef.current = 0;
        setTrialLogs([]);
      }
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

  const loadReference = useCallback(async (wf: WorkflowDetail, list: RunSummary[]) => {
    const usable = list.filter((run) => run.steps_completed > 0);
    const own = (run: RunSummary) => run.workflow_version === wf.version;
    const tried = new Set<number>();
    for (const run of [...usable.filter(own), ...usable.filter((r) => !own(r) && !r.draft_validation)]) {
      if (tried.has(run.workflow_version)) continue;
      tried.add(run.workflow_version);
      const [detail, source] = await Promise.all([
        api.getRunDetail(wf.id, run.run_id),
        own(run) ? wf : api.getWorkflow(wf.id, run.workflow_version).catch(() => null),
      ]);
      if (source && runFits(detail, source)) return { run: detail, nodes: source.nodes };
    }
    return null;
  }, []);

  const loadWorkflowDetail = useCallback(
    async (wfId: string, version?: number) => {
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
      // A refresh keeps the run being looked at; otherwise the newest run of this version is shown.
      const shown = activeRunRef.current;
      const keep = shown?.workflow_id === wfId && shown.manifest.workflow_version === wfRes.version;
      const latest = runsRes.runs.find((run) => run.workflow_version === wfRes.version) ?? runsRes.runs[0];
      // Versions recorded outside Studio name no parent; the server would compare them with themselves.
      const previous = Math.max(0, ...wfRes.versions.map((v) => v.version).filter((v) => v < wfRes.version));
      const base = wfRes.status !== "draft" && wfRes.parent_version == null && previous ? previous : undefined;
      const [diffRes, detail, ref] = await Promise.all([
        api.getDiff(wfId, wfRes.version, base).catch(() => null),
        keep ? shown : latest ? api.getRunDetail(wfId, latest.run_id).catch(() => null) : null,
        // Older versions are asked one by one, so only recent runs are considered.
        loadReference(wfRes, runsRes.runs.slice(0, 20)).catch(() => null),
      ]);
      if (requestSequence.current !== request) return;
      setDiff(diffRes);
      setActiveRun(detail);
      setReference(ref);
    },
    [loadReference]
  );

  const refreshList = useCallback(
    async (preferWfId?: string, preferVersion?: number) => {
      const res = await api.listWorkflows();
      setWorkflows(res.workflows);
      setAgentModel(res.agent_model);
      setListLoaded(true);
      const wanted = preferWfId || selectedWfIdRef.current;
      const targetId = res.workflows.find((w) => w.id === wanted)?.id ?? res.workflows[0]?.id ?? null;
      setSelectedWfId(targetId);
      if (targetId) await loadWorkflowDetail(targetId, targetId === wanted ? preferVersion : undefined);
      else setWorkflow(null);
    },
    [loadWorkflowDetail]
  );

  /** Opens one run on the version that produced it, at the step that went wrong if there is one. */
  const openRun = useCallback(
    async (wfId: string, runId: string) => {
      try {
        const detail = await api.getRunDetail(wfId, runId);
        const version = Number(detail.manifest.workflow_version);
        activeRunRef.current = detail;
        setActiveRun(detail);
        if (wfId !== selectedWfIdRef.current || version !== workflowVersionRef.current) {
          setSelectedWfId(wfId);
          await loadWorkflowDetail(wfId, version);
        }
        setView("run");
        setRunTab("result");
        const problem = detail.steps.find(isProblemStep);
        if (problem) setSelectedStepIndex(problem.index);
      } catch (err) {
        notifyError(err);
      }
    },
    [loadWorkflowDetail, notifyError]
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

      const watching = followingRef.current;
      setFollow(false);
      const show = data.run_id ? () => void openRun(data.workflow_id, data.run_id!) : undefined;
      const action = show && !watching ? { label: "查看结果", run: show } : undefined;
      if (classifyTrialState(data) === "success") notify("ok", "试跑完成", action);
      else notify("danger", `试跑未完成：${data.failure_reason || runStatusLabel(data.status)}`, action);

      // Someone who went back to editing is not pulled away; the message links to the result.
      if (watching && show) show();
      if (data.workflow_id === selectedWfIdRef.current) {
        api.listRuns(data.workflow_id).then((res) => selectedWfIdRef.current === data.workflow_id && setRuns(res.runs)).catch(() => {});
      }
      api.listWorkflows().then((res) => setWorkflows(res.workflows)).catch(() => {});
    },
    [upsertTrial, fetchTrialLogs, notify, openRun]
  );

  useEffect(() => void (selectedWfIdRef.current = selectedWfId), [selectedWfId]);
  useEffect(() => void (workflowVersionRef.current = workflow?.version), [workflow?.version]);
  useEffect(() => void (activeTrialIdRef.current = activeTrialId), [activeTrialId]);
  useEffect(() => void (runningTrialIdRef.current = runningTrialId), [runningTrialId]);
  useEffect(() => void (trialsRef.current = trials), [trials]);
  useEffect(() => void (trialDeviceRef.current = trialDevice), [trialDevice]);
  useEffect(() => void (activeRunRef.current = activeRun), [activeRun]);
  useEffect(() => void (followingRef.current = following), [following]);
  useEffect(() => {
    if (selectedWfId || view === "schedule") window.history.replaceState(null, "", `#${view}/${encodeURIComponent(selectedWfId ?? "")}`);
  }, [view, selectedWfId]);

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
      notify("ok", "定时计划已保存，调度进程会自动重新加载");
      return true;
    } catch (err) {
      notifyError(err);
      return false;
    } finally {
      setSavingSchedules(false);
    }
  };

  const handleResumeSchedule = async (scheduleId: string) => {
    try {
      await api.resumeSchedule(scheduleId, "Studio 人工确认核账后解除熔断");
      await refreshSchedules();
      notify("ok", `已解除计划 ${scheduleId} 的熔断暂停`);
    } catch (err) {
      notifyError(err);
    }
  };

  const loadInitial = useCallback(() => {
    setLoadError(null);
    refreshList().catch((err) => setLoadError(err instanceof Error ? err.message : String(err)));
  }, [refreshList]);

  useEffect(() => {
    loadInitial();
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
        activateTrialViewRef.current(target);
      })
      .catch(() => {});
    const onFocus = () => void refreshDevices();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // The scheduler heartbeat is written continuously, but no SSE event fires on
  // heartbeat recovery. Poll quietly so the sidebar/canvas badge recovers even
  // if a tab stayed open through a transient stale status.
  useEffect(() => {
    const id = window.setInterval(() => {
      if (document.hidden) return;
      void api.getSchedules().then(setSchedulesPayload).catch(() => {});
    }, 15000);
    return () => window.clearInterval(id);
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
        .catch((err) => notifyRef.current("danger", String(err)));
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
        activateTrialViewRef.current(data);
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

  // Crossing the width where the sidebar would cover the page closes it, and docks it again on the way back.
  useEffect(() => {
    const onChange = () => setNavOpen(!NARROW.matches);
    NARROW.addEventListener("change", onChange);
    return () => NARROW.removeEventListener("change", onChange);
  }, []);

  /* ---------------- actions ---------------- */

  const handleSelectWorkflow = async (wfId: string) => {
    if (NARROW.matches) setNavOpen(false);
    setView((v) => (v === "schedule" ? "compose" : v));
    if (wfId === selectedWfId) return;
    setSelectedWfId(wfId);
    setPreviewProposal(null);
    setChatItems([]);
    setSelectedStepIndex(null);
    setFollow(false);
    setLastCli(`mobilerun workflow inspect ${wfId}`);
    await loadWorkflowDetail(wfId).catch(notifyError);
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
      notify("ok", `已创建工作流 ${wf.id}（草稿 v1）`);
    } catch (err) {
      notifyError(err);
    } finally {
      setBusy(false);
    }
  };

  const handleCreateDraft = async () => {
    if (!workflow) return;
    setMoreOpen(false);
    setBusy(true);
    try {
      const draft = await api.createDraft(workflow.id, workflow.version);
      await refreshList(draft.id, draft.version);
      setView("compose");
      setLastCli(`mobilerun workflow draft create ${workflow.id} --from-version ${workflow.version}`);
      notify("ok", `已基于 v${workflow.version} 创建草稿 v${draft.version}，线上版本不受影响`);
    } catch (err) {
      notifyError(err);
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
    notify("warn", "草稿已在别处更新，未保存的修改没有保留");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editsKey]);

  useEffect(() => {
    if (!unsavedCount && !scheduleDirty) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [unsavedCount, scheduleDirty]);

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
      notify("ok", rationale || "草稿已更新");
      return true;
    } catch (err) {
      notifyError(err);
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
    setPanelOpen(true);
  };

  const handleSendAgentPrompt = async (prompt: string) => {
    if (!workflow) return;
    setChatItems((prev) => [...prev, { id: `u_${Date.now()}`, role: "user", text: prompt }]);
    setBusy(true);
    setThinking(true);
    try {
      const proposal = await api.agentPropose(workflow.id, workflow.version, prompt, selectedStepIndex, workflow.revision);
      const agentId = `a_${Date.now()}`;
      setChatItems((prev) => [...prev, { id: agentId, role: "agent", text: proposal.message, proposal }]);
      setPreviewProposal(proposal.status === "proposal" ? { chatId: agentId, proposal } : null);
      const first = proposal.status === "proposal" ? proposal.affected_indices?.[0] : undefined;
      if (first != null) setSelectedStepIndex(first);
    } catch (err) {
      setChatItems((prev) => [
        ...prev,
        { id: `e_${Date.now()}`, role: "agent", text: `请求失败：${err instanceof Error ? err.message : String(err)}` },
      ]);
    } finally {
      setBusy(false);
      setThinking(false);
    }
  };

  const handleApplyProposal = async (chatId: string, proposal: AgentProposalResponse) => {
    if (!proposal.revision || proposal.revision !== workflow?.revision) {
      notify("warn", "草稿已变化，请重新生成预览");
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
      notify("ok", `v${pub.version} 已发布为线上版本`);
    } catch (err) {
      notifyError(err);
    } finally {
      setBusy(false);
    }
  };

  const handleMoveStep = async (from: number, to: number) => {
    const text = `第 ${from + 1} 步移到第 ${to + 1} 步`;
    if (!(await handlePatch([{ op: "move_step", from_index: from, to_index: to }], text))) return;
    setSelectedStepIndex(to);
    notify("ok", text, { label: "撤销", run: () => void moveStepRef.current(to, from) });
  };
  const moveStepRef = useRef(handleMoveStep);
  useEffect(() => void (moveStepRef.current = handleMoveStep));

  const handleRollback = async (version: number) => {
    if (!workflow) return;
    setBusy(true);
    try {
      const rolled = await api.rollback(workflow.id, version, "Studio 人工一键回滚");
      setDialog(null);
      await refreshList(rolled.id, rolled.version);
      setLastCli(`mobilerun workflow rollback ${workflow.id} --version ${version}`);
      notify("warn", `线上版本已回滚到 v${version}`);
    } catch (err) {
      notifyError(err);
    } finally {
      setBusy(false);
    }
  };

  const handleTrialRun = async (options: TrialLaunchOptions = {}) => {
    if (!workflow || !selectedDevice || trialDevice) return;
    setDialog(null);
    setBusy(true);
    setTrialDevice(selectedDevice);
    try {
      const res = await api.startTrial(workflow.id, workflow.version, {
        device: selectedDevice,
        revision: workflow.revision,
        profile_source: options.profile_source,
        profile_id: options.profile_id,
        params: options.params,
        on_divergence: options.on_divergence,
      });
      runningTrialIdRef.current = res.trial_id;
      setRunningTrialId(res.trial_id);
      setCancellingTrial(false);
      activateTrialView(res);
      setActiveRun(null);
      setSelectedStepIndex(0);
      setFollow(true);
      setRunTab("result");
      setView("run");
      const draftFlag = workflow.status === "draft" ? " --allow-draft" : "";
      setLastCli(
        options.profile_source === "broker_profiles" && options.profile_id
          ? `mobilerun workflow broker-run --workflow ${workflow.id} --version ${workflow.version} --broker ${options.profile_id} --device ${selectedDevice}${draftFlag} --confirm-side-effect`
          : `mobilerun workflow run ${workflow.id} --version ${workflow.version}${draftFlag} --device ${selectedDevice}`
      );
    } catch (err) {
      notifyError(err);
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
      notifyError(err);
    }
  };

  const handleCancelTrial = async (id: string) => {
    setDialog(null);
    setCancellingTrial(true);
    try {
      await api.cancelTrial(id);
      if (runningTrialIdRef.current === id) notify("warn", "已请求中止，等待当前设备操作结束…");
    } catch (err) {
      notifyError(err);
      setCancellingTrial(false);
    }
  };

  const activeTrial = useMemo(() => trials.find((item) => item.trial_id === activeTrialId) ?? null, [trials, activeTrialId]);

  const handleDryRun = async () => {
    if (!workflow) return;
    setMoreOpen(false);
    try {
      await api.dryRun(workflow.id, workflow.version);
      notify("ok", "离线校验通过，可以试跑");
    } catch (err) {
      notifyError(err);
    }
  };
  /* ---------------- what is on screen ---------------- */

  const isDraft = workflow?.status === "draft";
  const runningTrial = trials.find((t) => t.trial_id === runningTrialId) ?? null;
  const live = Boolean(workflow && runningTrial?.workflow_id === workflow.id && runningTrial.version === workflow.version);

  // A trial writes finished steps and screenshots to its run directory as it goes; read them while it runs.
  const liveWorkflowId = live ? workflow?.id : undefined;
  useEffect(() => {
    if (!liveWorkflowId || !runningTrialId) return;
    let runId: string | null = null;
    let reading = false;
    let stopped = false;
    const read = async () => {
      if (reading) return;
      reading = true;
      try {
        if (!runId) {
          const res = await api.listRuns(liveWorkflowId);
          for (const item of res.runs.filter((run) => run.status === "RUNNING").slice(0, 3)) {
            const { manifest } = await api.getRunDetail(liveWorkflowId, item.run_id);
            if ((manifest.trigger as { trial_id?: string } | undefined)?.trial_id === runningTrialId) runId = item.run_id;
          }
          if (stopped || !runId) return;
          setRuns(res.runs);
        }
        const detail = await api.getRunDetail(liveWorkflowId, runId);
        if (!stopped && (followingRef.current || !activeRunRef.current || activeRunRef.current.run_id === runId)) setActiveRun(detail);
      } catch {
        // The run directory may not be there yet; the next read tries again.
      } finally {
        reading = false;
      }
    };
    void read();
    const timer = window.setInterval(read, 1000);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [liveWorkflowId, runningTrialId]);

  const matchingRun = activeRun && workflow && activeRun.workflow_id === workflow.id && runFits(activeRun, workflow) ? activeRun : null;
  const runIsLive = Boolean(live && (matchingRun?.manifest.trigger as { trial_id?: string } | undefined)?.trial_id === runningTrialId);

  useEffect(() => {
    if (!following || !runIsLive || !matchingRun) return;
    const current = matchingRun.steps.findLast((s) => s.status !== "SKIPPED");
    if (current) setSelectedStepIndex(current.index);
  }, [following, runIsLive, matchingRun]);

  const evidence = useMemo(() => new Map(matchingRun?.steps.map((s) => [s.index, s])), [matchingRun]);
  const steps = previewProposal?.proposal.preview_nodes ?? workflow?.nodes ?? [];
  const branches = previewProposal?.proposal.preview_branches ?? workflow?.branches ?? [];
  const step = (selectedStepIndex != null && steps[selectedStepIndex]) || null;
  const editable = Boolean(view === "compose" && isDraft && !previewProposal);

  const trialBlockReason = !workflow
    ? "未选择工作流"
    : !workflow.validation.valid
      ? "工作流校验未通过"
      : unsavedCount
        ? "有未保存的修改"
        : !selectedDevice
          ? devices.length
            ? "先选择一台设备"
            : "没有检测到设备"
          : null;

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
    setPanelOpen(true);
    return true;
  };

  const seekStep = useCallback((index: number) => {
    setSelectedStepIndex(index);
    setFollow(false);
  }, []);
  const selectStep = (index: number) => {
    seekStep(index);
    setInsertPopup(null);
    setPanelOpen(true);
  };

  /* keyboard: arrows move between steps, Cmd+S saves them */
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || view === "schedule" || view === "versions" || document.querySelector("dialog[open]")) return;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        if (unsavedCount && !busy && !document.querySelector(".panel :invalid, .panel [aria-invalid=true]")) void handleSaveEdits();
        return;
      }
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.target instanceof Element && e.target.closest("input, textarea, select, [role=radio], [role=separator], [role=menu], [role=log]")) return;
      const next = e.key === "ArrowDown" || (view === "run" && e.key === "ArrowRight");
      const back = e.key === "ArrowUp" || (view === "run" && e.key === "ArrowLeft");
      if ((!next && !back) || !steps.length) return;
      e.preventDefault();
      seekStep(selectedStepIndex == null ? 0 : Math.max(0, Math.min(steps.length - 1, selectedStepIndex + (next ? 1 : -1))));
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  // The scheduler runs a stage workflow once per broker. Draw that loop only when an enabled plan does it.
  const brokerLoop = useMemo(() => {
    for (const plan of schedulesPayload?.config.schedules ?? []) {
      const count = plan.brokers?.length ?? 0;
      const stage = Object.entries(plan.stages ?? {}).find(([, s]) => s?.workflow_id === workflow?.id);
      if (!plan.enabled || !stage || count < 2) continue;
      const retries = stage[0] === "cancel" && plan.stages?.cancel.defer_unready_once;
      return {
        title: `对 ${count} 家券商依次执行`,
        detail: `定时计划的${STAGE_LABELS[stage[0]] ?? stage[0]}阶段${retries ? "，未就绪的移到队尾再试一次" : ""}`,
      };
    }
    return null;
  }, [schedulesPayload, workflow?.id]);

  const screens = useMemo(() => {
    if (!reference || !step) return [];
    let at = reference.nodes.findIndex((n) => n.step_id === step.step_id && n.action_type === step.action_type);
    // A new draft renames its parent's steps to `idx_<position>`.
    const position = Number(/^idx_(\d+)$/.exec(step.step_id)?.[1] ?? -1);
    const fromParent = reference.run.manifest.workflow_version === workflow?.parent_version;
    if (at < 0 && fromParent && reference.nodes[position]?.action_type === step.action_type) at = position;
    const seen = reference.run.steps.find((s) => s.index === at);
    return shotsOf(seen, (path) => api.artifactUrl(reference.run.workflow_id, reference.run.run_id, path));
  }, [reference, step, workflow?.parent_version]);

  const runShots = (index: number) =>
    matchingRun
      ? shotsOf(evidence.get(index), (path) => api.artifactUrl(matchingRun.workflow_id, matchingRun.run_id, path))
      : [];

  const tones = steps.map((_, i) => {
    const ev = evidence.get(i);
    if (!ev) return "none";
    if (isOpenStep(ev)) return runIsLive ? "live" : "warn";
    if (ev.status === "SKIPPED") return "skipped";
    return ev.status === "VERIFIED" ? (ev.recovered ? "info" : "ok") : "danger";
  });

  const progress = useMemo(() => {
    if (!runningTrialId || activeTrialId !== runningTrialId) return null;
    for (let i = trialLogs.length - 1; i >= 0; i--) {
      const found = /Step (\d+)\/(\d+)/.exec(trialLogs[i].message);
      if (found) return { step: Number(found[1]), total: Number(found[2]) };
    }
    return null;
  }, [trialLogs, activeTrialId, runningTrialId]);

  const watchTrial = async () => {
    if (!runningTrial) return;
    activateTrialView(runningTrial);
    setFollow(true);
    setView("run");
    if (runningTrial.workflow_id !== workflow?.id || runningTrial.version !== workflow?.version) {
      setSelectedWfId(runningTrial.workflow_id);
      setActiveRun(null);
      await loadWorkflowDetail(runningTrial.workflow_id, runningTrial.version).catch(notifyError);
    }
  };

  const schedulePaused = Object.values(schedulesPayload?.states || {}).some((s) => s.paused_for_review);
  const scheduleRunning = Boolean(schedulesPayload?.daemon.running);
  const changeCount = diff?.changes?.length ?? 0;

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
    if (!spec?.profile_source && !spec?.parameters.length) {
      void handleTrialRun();
      return;
    }
    if (spec.profile_source) void refreshTrialProfiles();
    setDialog({ kind: "trial" });
  };

  const resizePanel = (e: PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const bar = e.currentTarget;
    const right = bar.parentElement!.getBoundingClientRect().right;
    bar.setPointerCapture(e.pointerId);
    const move = (ev: globalThis.PointerEvent) => setPanelWidth(Math.round(Math.max(PANEL_WIDTH.min, Math.min(PANEL_WIDTH.max, right - ev.clientX))));
    bar.addEventListener("pointermove", move);
    bar.addEventListener("lostpointercapture", () => bar.removeEventListener("pointermove", move), { once: true });
  };

  /* ---------------- render ---------------- */

  let flowBar: ReactNode = null;
  if (workflow && previewProposal) {
    flowBar = (
      <div className="flow-bar is-preview">
        <span>预览中，应用后才写入草稿</span>
        <button type="button" className="btn btn-plain sm" onClick={() => handleDiscardProposal(previewProposal.chatId)}>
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
      </div>
    );
  } else if (workflow && view === "compose") {
    const { errors, valid } = workflow.validation;
    flowBar = (
      <div className="flow-bar">
        <span>{steps.length} 步</span>
        {!isDraft && <span>只读，创建草稿后可以修改</span>}
        {isDraft && workflow.parent_version != null && <span>基于 v{workflow.parent_version}</span>}
        {isDraft && changeCount > 0 && (
          <button type="button" className="linkish" onClick={() => setView("versions")}>{changeCount} 处改动</button>
        )}
        {unsavedCount > 0 && <span className="warn-text">{unsavedCount} 步未保存</span>}
        {!valid && (
          <details className="bar-errors">
            <summary>{errors.length} 个校验错误</summary>
            <ul>{errors.map((text) => <li key={text}>{text}</li>)}</ul>
          </details>
        )}
      </div>
    );
  }

  const workspace = workflow && (
    <div className={`workspace is-${view}`} style={{ "--panel": `${panelWidth}px` } as CSSProperties}>
      <section className="flow-pane" aria-label="步骤">
        {flowBar}
        <div className="flow-scroll" data-scroll>
          <FlowRail
            key={`${workflow.id}:${workflow.version}`}
            steps={steps}
            branches={branches}
            selected={selectedStepIndex}
            onSelect={selectStep}
            mode={view === "run" ? "run" : "edit"}
            editable={editable && !busy}
            live={runIsLive}
            evidence={evidence}
            previewHits={new Set(previewProposal?.proposal.affected_indices)}
            edits={previewProposal ? {} : edits}
            diff={isDraft && !previewProposal ? diff : null}
            loop={brokerLoop}
            onOpenSchedule={() => setView("schedule")}
            onInsert={(insertIndex, x, y) => setInsertPopup({ insertIndex, x, y })}
            onMove={handleMoveStep}
          />
        </div>
        {view === "compose" && isDraft && (
          <AgentDock
            key={workflow.id}
            items={chatItems}
            target={step ? `第 ${step.index + 1} 步，或整个流程` : "这个流程"}
            model={agentModel}
            thinking={thinking}
            busy={busy}
            onSend={handleSendAgentPrompt}
            onApply={handleApplyProposal}
            onDiscard={handleDiscardProposal}
          />
        )}
      </section>

      {view === "run" ? (
        <RunReplay
          steps={steps}
          shotsAt={runShots}
          empty={
            !matchingRun
              ? live
                ? "正在连接设备…"
                : runs.length
                  ? "从右侧选择一次运行"
                  : "试跑一次后，这里可以逐步回放手机画面"
              : evidence.get(selectedStepIndex ?? 0)?.status === "SKIPPED"
                ? "这次运行没有经过这一步"
                : "这一步没有留下画面"
          }
          count={matchingRun ? steps.length : 0}
          index={selectedStepIndex}
          tones={tones}
          onSeek={seekStep}
          live={runIsLive}
          following={following}
          onFollow={() => setFollow(true)}
        />
      ) : (
        <ScreenPreview
          step={step}
          shots={screens}
          source={reference ? `${formatWhen(reference.run.manifest.started_at as number)} · v${reference.run.manifest.workflow_version}` : ""}
          empty={reference ? "上次运行没有这一步的画面" : "试跑一次后，这里显示每一步看到的手机画面"}
        />
      )}

      <aside className={`panel${panelOpen ? " is-open" : ""}`} aria-label={view === "run" ? "运行结果" : "步骤设置"}>
        <div
          className="panel-resizer"
          role="separator"
          aria-orientation="vertical"
          aria-label="调整面板宽度"
          aria-valuenow={panelWidth}
          aria-valuemin={PANEL_WIDTH.min}
          aria-valuemax={PANEL_WIDTH.max}
          tabIndex={0}
          title="拖动调整宽度，双击恢复默认"
          onPointerDown={resizePanel}
          onDoubleClick={() => setPanelWidth(PANEL_WIDTH.base)}
          onKeyDown={(e) => {
            const by = e.key === "ArrowLeft" ? 20 : e.key === "ArrowRight" ? -20 : 0;
            if (by) setPanelWidth((w) => Math.max(PANEL_WIDTH.min, Math.min(PANEL_WIDTH.max, w + by)));
          }}
        />
        <button type="button" className="icon-btn panel-close" aria-label="关闭面板" onClick={() => setPanelOpen(false)}>
          <Icon name="x" />
        </button>
        {view === "run" ? (
          <RunPanel
            runs={matchingRun && !runs.some((r) => r.run_id === matchingRun.run_id) ? [...runs, summaryOf(matchingRun)] : runs}
            run={matchingRun}
            mismatch={
              live && !matchingRun
                ? "试跑正在启动…"
                : runs.length
                  ? activeRun?.manifest.workflow_version === workflow.version
                    ? "草稿改动后还没有运行过，之前的运行："
                    : `v${workflow.version} 还没有运行过，其他版本的运行：`
                  : null
            }
            step={step}
            live={runIsLive}
            tab={runTab}
            setTab={setRunTab}
            onSelectRun={(runId) => {
              setFollow(false);
              void openRun(workflow.id, runId);
            }}
            onSelectStep={selectStep}
            trial={activeTrial}
            trials={trials}
            logs={trialLogs}
            onSelectTrial={handleSelectTrial}
            onClearLogs={() => setTrialLogs([])}
          />
        ) : step ? (
          <StepPanel
            key={`${workflow.id}:${workflow.version}:${step.step_id}`}
            workflow={workflow}
            step={step}
            editable={editable}
            busy={busy}
            edits={edits}
            onEditStep={handleEditStep}
            onSaveEdits={handleSaveEdits}
            onResetEdits={clearEdits}
            onRequestDelete={(index) => setDialog({ kind: "deleteStep", index })}
            onEditBranch={(index) => openBranchEditor(index, workflow.nodes[index]?.action)}
          />
        ) : (
          <p className="panel-scroll muted-text">还没有步骤</p>
        )}
      </aside>
    </div>
  );

  const actions = workflow && (
    <div className="topbar-actions">
      {runningTrial ? (
        <div className="live-pill">
          <button type="button" title="查看试跑进度" onClick={() => void watchTrial()}>
            <span className="ring" style={{ "--done": progress ? progress.step / progress.total : 0 } as CSSProperties} />
            试跑中
            <span className="live-count">
              {progress && `${progress.step}/${progress.total} · `}
              <Elapsed from={runningTrial.started_at} />
            </span>
          </button>
          <button type="button" className="live-stop" disabled={cancellingTrial} onClick={() => setDialog({ kind: "cancelTrial", id: runningTrial.trial_id })}>
            {cancellingTrial ? "正在中止…" : "中止"}
          </button>
        </div>
      ) : (
        <div className="run-group">
          <label className="device-select" title="试跑使用的设备">
            <Icon name="phone" size={15} />
            <select
              value={selectedDevice}
              onChange={(e) => setSelectedDevice(e.target.value)}
              onMouseDown={() => void refreshDevices()}
              aria-label="试跑设备"
              name="device"
            >
              <option value="">{devices.length ? "选择设备" : "未检测到设备"}</option>
              {devices.map((d) => (
                <option key={d.serial} value={d.serial}>{d.serial}</option>
              ))}
            </select>
          </label>
          <span title={trialBlockReason ?? undefined}>
            <button type="button" className="btn btn-run" disabled={!!trialBlockReason || !!trialDevice || busy} onClick={startTrial}>
              <Icon name="play" size={13} /> 试跑
            </button>
          </span>
        </div>
      )}
      {isDraft ? (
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
      )}
      <div className="menu-anchor">
        <button type="button" className="icon-btn" aria-label="更多操作" title="更多操作" aria-haspopup="menu" aria-expanded={moreOpen} onClick={() => setMoreOpen(true)}>
          <Icon name="more" />
        </button>
        {moreOpen && (
          <Menu className="menu-right" label="更多操作" onClose={() => setMoreOpen(false)}>
            <button
              type="button"
              role="menuitem"
              className="menu-item"
              onClick={() => {
                setMoreOpen(false);
                setDialog({ kind: "settings" });
              }}
            >
              <Icon name="sliders" size={15} /> 工作流设置…
            </button>
            <button type="button" role="menuitem" className="menu-item" onClick={handleDryRun}>
              <Icon name="check" size={15} /> 离线校验
            </button>
            {isDraft && (
              <button type="button" role="menuitem" className="menu-item" disabled={busy} onClick={handleCreateDraft}>
                <Icon name="copy" size={15} /> 复制为新草稿
              </button>
            )}
            <div className="menu-sep" />
            <button type="button" role="menuitem" className="menu-item" title={lastCli} onClick={copyCli}>
              <Icon name={cliCopied ? "check" : "terminal"} size={15} /> {cliCopied ? "已复制" : "复制等效命令"}
            </button>
          </Menu>
        )}
      </div>
    </div>
  );

  return (
    <div className={`app${navOpen ? "" : " nav-closed"}`}>
      <Sidebar
        workflows={workflows}
        selectedId={view === "schedule" ? null : selectedWfId}
        runningId={runningTrial?.workflow_id ?? null}
        schedule={{
          active: view === "schedule",
          tone: schedulePaused ? "danger" : scheduleRunning ? "ok" : "idle",
          text: schedulePaused ? "有计划已熔断暂停" : scheduleRunning ? "调度进程运行中" : "调度进程未运行",
          dirty: scheduleDirty,
        }}
        onSelect={(id) => void handleSelectWorkflow(id)}
        onCreate={() => setDialog({ kind: "create" })}
        onOpenGuide={() => setDialog({ kind: "how" })}
        onToggleSchedule={() => {
          if (NARROW.matches) setNavOpen(false);
          if (view === "schedule") return closeSchedule();
          setView("schedule");
          void refreshSchedules();
        }}
      />
      <div className="nav-shade" onClick={() => setNavOpen(false)} />

      <main className="main">
        <header className="topbar">
          <button type="button" className="icon-btn" title={navOpen ? "收起侧栏" : "展开侧栏"} aria-label="侧栏" aria-expanded={navOpen} onClick={() => setNavOpen((v) => !v)}>
            <Icon name="sidebar" />
          </button>
          {view === "schedule" ? (
            <>
              <h1>定时计划</h1>
              {schedulesPayload?.daemon.running && (
                <span className="daemon-state"><StatusDot tone="ok" /> 调度进程运行中 · PID {schedulesPayload.daemon.pid}</span>
              )}
              <button type="button" className="icon-btn push" title="重新读取配置与运行状态" aria-label="刷新" disabled={schedulesLoading} onClick={() => void refreshSchedules()}>
                <Icon name="refresh" size={15} />
              </button>
              <button type="button" className="icon-btn" title="关闭" aria-label="关闭定时计划" onClick={closeSchedule}>
                <Icon name="x" size={15} />
              </button>
            </>
          ) : (
            <>
              <div className="topbar-title">
                <h1 title={workflow?.name}>{workflow?.name ?? workflows.find((w) => w.id === selectedWfId)?.name ?? "Mobilerun Studio"}</h1>
                {workflow && (
                  <label className={`version-select${workflow.is_active ? " is-active" : isDraft ? " is-draft" : ""}`} title="切换版本">
                    <select
                      aria-label="版本"
                      name="version"
                      value={workflow.version}
                      onChange={(e) => loadWorkflowDetail(workflow.id, Number(e.target.value)).catch(notifyError)}
                    >
                      {workflow.versions
                        .slice()
                        .sort((a, b) => b.version - a.version)
                        .map((v) => (
                          <option key={v.version} value={v.version}>v{v.version} · {versionState(v)}</option>
                        ))}
                    </select>
                    <span>v{workflow.version} {versionState(workflow)}</span>
                    <Icon name="chevronDown" size={12} />
                  </label>
                )}
              </div>
              {workflow && (
                <Segmented<View>
                  ariaLabel="视图"
                  value={view}
                  onChange={setView}
                  options={[
                    { value: "compose", label: "编排" },
                    { value: "run", label: "运行" },
                    { value: "versions", label: "版本" },
                  ]}
                />
              )}
              {actions}
            </>
          )}
        </header>

        <SchedulePage
          hidden={view !== "schedule"}
          payload={schedulesPayload}
          loading={schedulesLoading}
          error={schedulesError}
          devices={devices}
          workflows={workflows}
          saving={savingSchedules}
          onRefresh={() => void refreshSchedules()}
          onSave={handleSaveSchedules}
          onResume={handleResumeSchedule}
          onOpenRun={(wfId, runId) => void openRun(wfId, runId)}
          onDirtyChange={setScheduleDirty}
        />
        {view !== "schedule" &&
          (!workflow ? (
            <div className="empty-state">
              {loadError ? (
                <>
                  <p className="empty-title">无法读取工作流</p>
                  <p>{loadError}</p>
                  <button type="button" className="btn btn-primary" onClick={loadInitial}>重试</button>
                </>
              ) : !listLoaded || workflows.length ? (
                <p className="loading" role="status">正在读取工作流…</p>
              ) : (
                <>
                  <p className="empty-title">还没有工作流</p>
                  <p>从示例开始，或者新建一个空白流程。</p>
                  <button type="button" className="btn btn-primary" onClick={() => setDialog({ kind: "create" })}>新建工作流</button>
                </>
              )}
            </div>
          ) : view === "versions" ? (
            <VersionsView
              workflow={workflow}
              diff={diff}
              busy={busy}
              onOpenVersion={(version) => loadWorkflowDetail(workflow.id, version).catch(notifyError)}
              onOpenStep={(index) => {
                selectStep(index);
                setView("compose");
              }}
              onRollback={(version) => setDialog({ kind: "rollback", version })}
            />
          ) : (
            workspace
          ))}
      </main>

      {insertPopup && (
        <Menu
          className="insert-menu"
          label={`插入为第 ${insertPopup.insertIndex + 1} 步`}
          style={{
            left: Math.min(window.innerWidth - 272, Math.max(12, insertPopup.x)),
            top: Math.min(window.innerHeight - 330, Math.max(12, insertPopup.y + 6)),
          }}
          onClose={() => setInsertPopup(null)}
        >
          {INSERT_OPTIONS.map((opt) => (
            <button key={opt.kind} type="button" role="menuitem" className="menu-item tall" onClick={() => handleInsertStep(insertPopup.insertIndex, opt.kind)}>
              <Icon name={opt.icon} size={16} />
              <span>{opt.title}<small>{opt.desc}</small></span>
            </button>
          ))}
          <button
            type="button"
            role="menuitem"
            className="menu-item tall"
            disabled={!canInsertBranch(insertPopup.insertIndex)}
            onClick={() => openBranchEditor(insertPopup.insertIndex)}
          >
            <Icon name="branch" size={16} />
            <span>
              条件分支
              <small>{canInsertBranch(insertPopup.insertIndex) ? "按控件是否出现走不同步骤" : "后面至少要有两步，且不能嵌套"}</small>
            </span>
          </button>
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
          {toast.action && (
            <button
              type="button"
              className="toast-action"
              onClick={() => {
                setToast(null);
                toast.action!.run();
              }}
            >
              {toast.action.label}
            </button>
          )}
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

      {/* ---------- Dialogs ---------- */}
      {dialog?.kind === "how" && <HowItWorks model={agentModel} onClose={() => setDialog(null)} />}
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
              ? `线上版本将从 v${workflow.active_version} 切换到 v${workflow.version}。之后可以在「版本」里回滚。`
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
          title={`把线上版本回滚到 v${dialog.version}？`}
          description={`当前线上为 v${workflow.active_version ?? "-"}。回滚后，定时计划和正式运行都会改用 v${dialog.version}。`}
          onClose={() => setDialog(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setDialog(null)}>
                取消
              </button>
              <button type="button" className="btn btn-danger" disabled={busy} onClick={() => handleRollback(dialog.version)}>
                回滚到 v{dialog.version}
              </button>
            </>
          }
        />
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