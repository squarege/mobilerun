export type NodeKind = "subflow" | "act" | "assert" | "risk" | "branch";

export interface WorkflowBranch {
  index: number;
  else_index: number;
  join_index: number;
}

export interface StepCard {
  index: number;
  step_id: string;
  action_type: string;
  node_kind: NodeKind;
  title: string;
  summary: string;
  side_effect: "none" | "irreversible";
  page: string;
  expected_values: string[];
  timeout_s: number | null;
  max_refreshes: number | null;
  action: Record<string, unknown>;
}

export interface VersionSummary {
  version: number;
  status: string;
  is_active: boolean;
  created_at?: number;
  parent_version?: number | null;
  review_note?: string;
}

export interface ValidationReport {
  workflow_id?: string;
  version?: number;
  valid: boolean;
  errors: string[];
  warnings: string[];
  action_count: number;
}

export interface WorkflowDetail {
  id: string;
  name: string;
  version: number;
  status: string;
  is_active: boolean;
  active_version: number | null;
  revision: string;
  latest_version: number;
  parent_version?: number | null;
  versions: VersionSummary[];
  capabilities: string[];
  parameters: Record<string, unknown>;
  policy: Record<string, unknown>;
  entry_check: Record<string, unknown>;
  completion_check: Record<string, unknown>;
  validation: ValidationReport;
  nodes: StepCard[];
  branches: WorkflowBranch[];
  draft_history: Array<{
    ts: number;
    actor: string;
    rationale: string;
    affected_indices?: number[];
  }>;
}

export interface WorkflowListItem {
  id: string;
  name: string;
  active_version: number | null;
  latest_version: number;
  latest_status: string;
  has_draft: boolean;
  version_count: number;
  step_count: number;
  capabilities: string[];
  last_run: RunSummary | null;
}

export interface SemanticDiff {
  workflow_id: string;
  base_version: number;
  target_version: number;
  has_changes: boolean;
  summary: string;
  summary_lines: string[];
  changes: Array<{
    index: number;
    step_id: string;
    change: "added" | "modified" | "removed";
    summary: string;
    before_expected?: string[];
    after_expected?: string[];
  }>;
  step_statuses: Record<string, "added" | "modified" | "unchanged">;
}

export interface PatchOperation {
  op: "update_step" | "insert_step" | "delete_step" | "move_step" | "update_metadata";
  index?: number;
  from_index?: number;
  to_index?: number;
  fields?: Record<string, unknown>;
  action?: Record<string, unknown>;
}

export interface AgentProposalResponse {
  status: "proposal" | "rejected" | "clarification";
  mode: "llm" | "rule_fallback" | "guardrail";
  guardrail_code?: string;
  message: string;
  rationale?: string;
  revision?: string;
  questions?: string[];
  operations: PatchOperation[];
  affected_indices?: number[];
  diff?: SemanticDiff;
  preview_nodes?: StepCard[];
  preview_branches?: WorkflowBranch[];
}

export interface SimulationStage {
  stage: number;
  name: string;
  passed: boolean;
  detail: string;
}

export interface SimulationVerdict {
  passed: boolean;
  failure_code: string;
  reason: string;
  observed_value?: string | null;
  matched_rule?: string | null;
  stages: SimulationStage[];
}

export interface SimulationResult {
  workflow_id: string;
  base_version: number;
  target_version: number;
  step_index: number;
  cases: Array<{
    id: string;
    tag: string;
    title: string;
    base: SimulationVerdict | null;
    target: SimulationVerdict;
    behavior_changed: boolean;
  }>;
}

export interface RunSummary {
  run_id: string;
  workflow_version: number;
  draft_validation: boolean;
  device: string | null;
  started_at: number;
  finished_at?: number;
  status: string;
  steps_completed: number;
  total_steps: number;
  llm_calls: number;
  recovery_attempts: number;
  failure_reason?: string | null;
  failure_code?: string | null;
}

export interface RunStepEvidence {
  index: number;
  status: string;
  action_type: string | null;
  failure_code: string | null;
  branch_taken?: "then" | "else" | null;
  reason: string | null;
  observed_value: string | null;
  expected_values: string[] | null;
  screenshots: Record<string, string>;
  recovered: boolean;

}

export interface RunDetail {
  run_id: string;
  workflow_id: string;
  manifest: Record<string, unknown>;
  result: Record<string, unknown>;
  steps: RunStepEvidence[];
}

export interface DeviceInfo {
  serial: string;
  state: string;
  error?: string;
}
