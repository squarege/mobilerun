import type {
  AgentProposalResponse,
  DeviceInfo,
  PatchOperation,
  RunDetail,
  RunSummary,
  SemanticDiff,
  SimulationResult,
  WorkflowDetail,
  WorkflowListItem,
} from "./types";

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers || {}),
    },
    ...init,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.message || data.error || `HTTP ${resp.status}`);
  }
  return data as T;
}

export const api = {
  listDevices: () => req<{ devices: DeviceInfo[] }>("./api/devices"),
  listWorkflows: () => req<{ workflows: WorkflowListItem[] }>("./api/workflows"),
  createWorkflow: (payload: {
    id: string;
    name?: string;
    app_package?: string;
    template?: "blank" | "logistics_demo";
  }) => req<WorkflowDetail>("./api/workflows", { method: "POST", body: JSON.stringify(payload) }),
  getWorkflow: (id: string, version?: number) =>
    req<WorkflowDetail>(
      `./api/workflows/${encodeURIComponent(id)}${version != null ? `?version=${version}` : ""}`
    ),
  createDraft: (id: string, sourceVersion?: number) =>
    req<WorkflowDetail>(`./api/workflows/${encodeURIComponent(id)}/drafts`, {
      method: "POST",
      body: JSON.stringify(sourceVersion != null ? { source_version: sourceVersion } : {}),
    }),
  applyPatch: (
    id: string,
    version: number,
    operations: PatchOperation[],
    revision: string,
    rationale = "",
    actor = "tester"
  ) =>
    req<{ workflow: WorkflowDetail; diff: SemanticDiff }>(
      `./api/workflows/${encodeURIComponent(id)}/versions/${version}/patch`,
      {
        method: "POST",
        body: JSON.stringify({ operations, revision, rationale, actor }),
      }
    ),
  getDiff: (id: string, version: number, base?: number) =>
    req<SemanticDiff>(
      `./api/workflows/${encodeURIComponent(id)}/versions/${version}/diff${
        base != null ? `?base=${base}` : ""
      }`
    ),
  simulateStep: (id: string, version: number, stepIndex: number) =>
    req<SimulationResult>(
      `./api/workflows/${encodeURIComponent(id)}/versions/${version}/simulate`,
      {
        method: "POST",
        body: JSON.stringify({ step_index: stepIndex }),
      }
    ),
  agentPropose: (id: string, version: number, prompt: string, selectedStepIndex: number | null, revision: string) =>
    req<AgentProposalResponse>(
      `./api/workflows/${encodeURIComponent(id)}/versions/${version}/agent-propose`,
      {
        method: "POST",
        body: JSON.stringify({
          prompt,
          revision,
          selected_step_index: selectedStepIndex,
        }),
      }
    ),
  publish: (id: string, version: number, revision: string, reviewNote = "") =>
    req<WorkflowDetail>(
      `./api/workflows/${encodeURIComponent(id)}/versions/${version}/publish`,
      {
        method: "POST",
        body: JSON.stringify({ review_note: reviewNote, revision, confirm: true }),
      }
    ),
  rollback: (id: string, targetVersion: number, reason = "") =>
    req<WorkflowDetail>(`./api/workflows/${encodeURIComponent(id)}/rollback`, {
      method: "POST",
      body: JSON.stringify({ target_version: targetVersion, reason, confirm: true }),
    }),
  startTrial: (
    id: string,
    version: number,
    payload: { device: string; revision: string; confirm: boolean }
  ) =>
    req<{ trial_id: string; status: string }>(
      `./api/workflows/${encodeURIComponent(id)}/versions/${version}/trial`,
      {
        method: "POST",
        body: JSON.stringify(payload),
      }
    ),
  dryRun: (id: string, version: number) =>
    req<{ status: "DRY_RUN"; live_trial_allowed: boolean }>(
      `./api/workflows/${encodeURIComponent(id)}/versions/${version}/trial`,
      { method: "POST", body: JSON.stringify({ dry_run: true }) }
    ),
  getTrial: (id: string) =>
    req<{ status: string; failure_reason?: string }>(`./api/trials/${encodeURIComponent(id)}`),
  listRuns: (id: string) =>
    req<{ runs: RunSummary[] }>(`./api/workflows/${encodeURIComponent(id)}/runs`),
  getRunDetail: (id: string, runId: string) =>
    req<RunDetail>(
      `./api/workflows/${encodeURIComponent(id)}/runs/${encodeURIComponent(runId)}`
    ),
  artifactUrl: (id: string, runId: string, relPath: string) =>
    `./api/workflows/${encodeURIComponent(id)}/runs/${encodeURIComponent(runId)}/artifacts/${relPath}`,
};
