import type { RunDetail, RunStepEvidence, TrialInfo, WorkflowDetail } from "./types";

const SUCCESS_STATUSES = new Set(["MACRO_SUCCESS", "RECOVERED_AND_RESUMED", "FALLBACK_COMPLETED"]);

const RUN_LABELS: Record<string, string> = {
  MACRO_SUCCESS: "成功",
  RECOVERED_AND_RESUMED: "恢复后成功",
  FALLBACK_COMPLETED: "由 Agent 兜底完成",
  BLOCKED: "被拦截",
  FAILED: "失败",
  UNKNOWN_OUTCOME: "结果未知",
  INTERRUPTED: "已中断",
  CANCELLED: "已取消",
  RUNNING: "运行中",
};
export const runStatusLabel = (status: string) => RUN_LABELS[status] ?? status;

export type Tone = "ok" | "warn" | "danger" | "idle" | "live";

export function runTone(status: string): Tone {
  if (SUCCESS_STATUSES.has(status)) return "ok";
  if (status === "RUNNING") return "live";
  return status === "CANCELLED" || status === "INTERRUPTED" ? "warn" : "danger";
}

export function classifyTrialState(trial: TrialInfo | null): "idle" | "running" | "success" | "interrupted" {
  if (!trial) return "idle";
  if (trial.status === "RUNNING") return "running";
  return SUCCESS_STATUSES.has(trial.status) && !trial.interrupted ? "success" : "interrupted";
}

/** The journal writes PENDING and STARTED before a step has an outcome. */
export const isOpenStep = (ev: RunStepEvidence) => ev.status === "PENDING" || ev.status === "STARTED";
export const isProblemStep = (ev: RunStepEvidence) => !isOpenStep(ev) && ev.status !== "VERIFIED" && ev.status !== "SKIPPED";

const pad = (n: number) => String(n).padStart(2, "0");

export function formatClock(ts: number): string {
  const d = new Date(ts * 1000);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function formatWhen(ts: number): string {
  const d = new Date(ts * 1000);
  const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const midnight = new Date().setHours(0, 0, 0, 0);
  const days = Math.round((midnight - new Date(d).setHours(0, 0, 0, 0)) / 86_400_000);
  if (days === 0) return `今天 ${time}`;
  if (days === 1) return `昨天 ${time}`;
  const year = d.getFullYear() === new Date().getFullYear() ? "" : `${d.getFullYear()}-`;
  return `${year}${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${time}`;
}

export function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} 秒`;
  return s % 60 ? `${Math.floor(s / 60)} 分 ${s % 60} 秒` : `${s / 60} 分`;
}

/**
 * Whether a run went through the steps of this very version. The number alone does not say so: a draft changes under
 * its number, and a sync with another machine can bring other steps, or only new publish dates, for the same one.
 */
export function runFits(run: RunDetail, wf: Pick<WorkflowDetail, "version" | "revision" | "nodes">): boolean {
  const { workflow_version, workflow_revision, draft_validation } = run.manifest;
  if (workflow_version !== wf.version) return false;
  if (workflow_revision === wf.revision) return true;
  return draft_validation === false && run.steps.every((s) => wf.nodes[s.index] && (!s.action_type || s.action_type === wf.nodes[s.index].action_type));
}
