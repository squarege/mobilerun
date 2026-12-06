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
  listDevices: () => req<{ devices: DeviceInfo[] }>("/api/devices"),
  listWorkflows: () => req<{ workflows: WorkflowListItem[] }>("/api/workflows"),
  createWorkflow: (payload: {
    id: string;
    name?: string;
    app_package?: string;
    template?: "blank" | "logistics_demo";
  }) => req<WorkflowDetail>("/api/workflows", { method: "POST", body: JSON.stringify(payload) }),
  getWorkflow: (id: string, version?: number) =>
    req<WorkflowDetail>(
      `/api/workflows/${encodeURIComponent(id)}${version != null ? `?version=${version}` : ""}`
    ),
  createDraft: (id: string, sourceVersion?: number) =>
    req<WorkflowDetail>(`/api/workflows/${encodeURIComponent(id)}/drafts`, {
      method: "POST",
      body: JSON.stringify(sourceVersion != null ? { source_version: sourceVersion } : {}),
    }),
  applyPatch: (
    id: string,
    version: number,
    operations: PatchOperation[],
    rationale = "",
    actor = "tester"
  ) =>
    req<{ workflow: WorkflowDetail; diff: SemanticDiff }>(
      `/api/workflows/${encodeURIComponent(id)}/versions/${version}/patch`,
      {
        method: "POST",
        body: JSON.stringify({ operations, rationale, actor }),
      }
    ),
  getDiff: (id: string, version: number, base?: number) =>
    req<SemanticDiff>(
      `/api/workflows/${encodeURIComponent(id)}/versions/${version}/diff${
        base != null ? `?base=${base}` : ""
      }`
    ),
  simulateStep: (id: string, version: number, stepIndex: number) =>
    req<SimulationResult>(
      `/api/workflows/${encodeURIComponent(id)}/versions/${version}/simulate`,
      {
        method: "POST",
        body: JSON.stringify({ step_index: stepIndex }),
      }
    ),
  agentPropose: (id: string, version: number, prompt: string, selectedStepIndex: number | null) =>
    req<AgentProposalResponse>(
      `/api/workflows/${encodeURIComponent(id)}/versions/${version}/agent-propose`,
      {
        method: "POST",
        body: JSON.stringify({
          prompt,
          selected_step_index: selectedStepIndex,
        }),
      }
    ),
  publish: (id: string, version: number, reviewNote = "") =>
    req<WorkflowDetail>(
      `/api/workflows/${encodeURIComponent(id)}/versions/${version}/publish`,
      {
        method: "POST",
        body: JSON.stringify({ review_note: reviewNote, actor: "tester" }),
      }
    ),
  rollback: (id: string, targetVersion: number, reason = "") =>
    req<WorkflowDetail>(`/api/workflows/${encodeURIComponent(id)}/rollback`, {
      method: "POST",
      body: JSON.stringify({ target_version: targetVersion, reason, actor: "tester" }),
    }),
  startTrial: (
    id: string,
    version: number,
    payload: { device?: string; on_divergence?: "stop" | "recover"; params?: Record<string, string> }
  ) =>
    req<{ trial_id: string; status: string }>(
      `/api/workflows/${encodeURIComponent(id)}/versions/${version}/trial`,
      {
        method: "POST",
        body: JSON.stringify(payload),
      }
    ),
  listRuns: (id: string) =>
    req<{ runs: RunSummary[] }>(`/api/workflows/${encodeURIComponent(id)}/runs`),
  getRunDetail: (id: string, runId: string) =>
    req<RunDetail>(
      `/api/workflows/${encodeURIComponent(id)}/runs/${encodeURIComponent(runId)}`
    ),
  artifactUrl: (id: string, runId: string, relPath: string) =>
    `/api/workflows/${encodeURIComponent(id)}/runs/${encodeURIComponent(runId)}/artifacts/${relPath}`,
};
