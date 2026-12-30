import type { RecoverySession, RunDetail, RunStepEvidence, RunSummary, TrialInfo, WorkflowDetail } from "./types";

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

const RECOVERY_FAILURES: Record<string, string> = {
  NEEDS_HUMAN: "需要人工处理",
  UNRECOVERABLE: "未能恢复",
  UNKNOWN_OUTCOME: "结果未知",
};

/** Recovered means code confirmed it; the model saying so is not enough. */
export function recoveryStatus({ status, events }: RecoverySession, live: boolean): { tone: "ok" | "danger" | "live" | "warn"; text: string } {
  if (status === "RUNNING") return live ? { tone: "live", text: "进行中" } : { tone: "warn", text: "已中断" };
  if (status in RECOVERY_FAILURES) return { tone: "danger", text: RECOVERY_FAILURES[status] };
  const check = events.findLast((e) => e.type === "verified");
  if (!check) return live ? { tone: "live", text: "核验中" } : { tone: "warn", text: "未核验" };
  return check.success ? { tone: "ok", text: "已恢复" } : { tone: "danger", text: "核验未通过" };
}

/** Some known popups are closed by a fixed rule, without the model. */
export const recoveredText = (ev: RunStepEvidence) => (ev.recoveries.some((r) => r.llm_calls) ? "AI 恢复后通过" : "恢复后通过");

const pad = (n: number) => String(n).padStart(2, "0");

export function formatClock(ts: number): string {
  const d = new Date(ts * 1000);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** The day as the lists name it: 今天, 昨天, 12-05, and with its year when that is not this one. */
export function formatDay(ts: number): string {
  const d = new Date(ts * 1000);
  const midnight = new Date().setHours(0, 0, 0, 0);
  const days = Math.round((midnight - new Date(d).setHours(0, 0, 0, 0)) / 86_400_000);
  if (days === 0) return "今天";
  if (days === 1) return "昨天";
  const year = d.getFullYear() === new Date().getFullYear() ? "" : `${d.getFullYear()}-`;
  return `${year}${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

export function formatWhen(ts: number): string {
  const d = new Date(ts * 1000);
  return `${formatDay(ts)} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** The days that have runs, in the order of the list, with how many each has. */
export function runDays(runs: RunSummary[]): Array<[day: string, count: number]> {
  const days = new Map<string, number>();
  for (const { started_at } of runs) days.set(formatDay(started_at), (days.get(formatDay(started_at)) ?? 0) + 1);
  return [...days];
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
export function runFits(run: RunDetail, wf: Pick<WorkflowDetail, "version" | "revision" | "nodes" | "status">): boolean {
  const { workflow_version, workflow_revision, draft_validation } = run.manifest;
  if (workflow_version !== wf.version) return false;
  if (workflow_revision === wf.revision) return true;
  // A trial of a draft records the draft revision. Publishing that same draft rewrites only its
  // publication metadata, which changes the revision even though the steps are identical. An active
  // version is immutable, so its runs can be matched by step shape; a draft can still change under its number.
  if (draft_validation === true && wf.status !== "active") return false;
  return run.steps.every((s) => wf.nodes[s.index] && (!s.action_type || s.action_type === wf.nodes[s.index].action_type));
}
