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

export interface TrialParameterSpec {
  name: string;
  label?: string;
  description?: string;
  required: boolean;
  default: string | null;
  sensitive: boolean;
  from_template: boolean;
  from_schema: boolean;
}

export interface WorkflowTrialSpec {
  profile_source: string | null;
  parameters: TrialParameterSpec[];
}

export interface TrialProfileOption {
  id: string;
  label: string;
  detail: string;
  params: Record<string, string>;
  provided_keys: string[];
}

export interface TrialProfilesResponse {
  sources: Record<string, TrialProfileOption[]>;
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
  trial_spec: WorkflowTrialSpec;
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
  broker_name?: string | null;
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

type RecoveryAction = Record<string, unknown>;
export type RecoveryEvent =
  | { type: "decision"; reason: string | null; seconds: number | null }
  | { type: "action"; action: RecoveryAction; success: boolean | null; before: string | null; after: string | null }
  | { type: "rejected"; action: RecoveryAction; reason: string | null }
  | { type: "verified"; success: boolean; reason: string | null; completed_step: boolean };

export interface RecoverySession {
  index: number;
  trigger: string | null;
  status: string;
  reason: string | null;
  started_at: number;
  finished_at: number | null;
  llm_calls: number;
  observed: { nodes: number; steps: number; lessons: number };
  lesson_saved: boolean;
  events: RecoveryEvent[];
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
  recoveries: RecoverySession[];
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

export interface TrialInfo {
  trial_id: string;
  workflow_id: string;
  version: number;
  device: string;
  profile_id?: string | null;
  profile_label?: string | null;
  on_divergence?: string | null;
  status: string;
  interrupted?: boolean;
  started_at: number;
  finished_at?: number | null;
  run_id?: string | null;
  failure_reason?: string | null;
  steps_completed?: number | null;
  total_steps?: number | null;
  log_count?: number;
}

export interface TrialLogEntry {
  trial_id: string;
  seq: number;
  ts: number;
  level: string;
  logger: string;
  message: string;
}

export interface TrialLogsResponse {
  trial: TrialInfo;
  logs: TrialLogEntry[];
  next_seq: number;
}

export interface BrokerProfileMeta {
  id: string;
  broker_name: string;
  stock_code: string;
}

export interface ScheduleNotifierConfig {
  enabled: boolean;
  module_path: string;
  summary_groups: string[];
  alert_groups: string[];
  users: string[];
}

export interface BrokerStagePlaceConfig {
  time: string;
  cutoff: string;
  workflow_id: string;
  on_divergence: "stop" | "recover";
  per_broker_timeout_s: number;
}

export interface BrokerStageCancelConfig {
  prewarm_time: string;
  time: string;
  cutoff: string;
  workflow_id: string;
  on_divergence: "stop" | "recover";
  per_broker_timeout_s: number;
  defer_unready_once: boolean;
}

export interface BrokerStageVerifyConfig {
  time: string;
  run_after_cancel: boolean;
  workflow_id: string;
  on_divergence: "stop" | "recover";
  per_broker_timeout_s: number;
}

export interface WorkflowScheduleJob {
  workflow_id: string;
  on_divergence: "stop" | "recover";
  params: Record<string, string>;
  timeout_s: number;
}

export interface ScheduleItem {
  id: string;
  name: string;
  enabled: boolean;
  kind: "staged_broker_inspection" | "workflow";
  device: string;
  calendar: "cn_trading_day" | "daily" | "weekday" | "sunday";
  exclude_dates: string[];
  include_dates: string[];
  preflight: {
    doctor: boolean;
    auto_recover_portal: boolean;
    wake_screen: boolean;
  };
  safety: {
    only_active_version: boolean;
    pause_on_unknown_outcome: boolean;
  };
  brokers?: string[];
  stages?: {
    /** Optional pass that only signs brokers in before stage 1. */
    login?: BrokerStagePlaceConfig;
    place: BrokerStagePlaceConfig;
    cancel: BrokerStageCancelConfig;
    verify: BrokerStageVerifyConfig;
  };
  time?: string;
  jobs?: WorkflowScheduleJob[];
}

export interface SchedulesConfig {
  timezone: string;
  profile_path: string;
  notifier: ScheduleNotifierConfig;
  schedules: ScheduleItem[];
}

export interface SchedulerDaemonStatus {
  running: boolean;
  pid: number | null;
  host?: string | null;
  started_at?: number | null;
  updated_at?: number | null;
  config_path?: string | null;
}

export interface ScheduleRuntimeState {
  paused_for_review: boolean;
  pause_reason?: string | null;
  paused_at?: number | null;
  paused_brokers?: string[];
  next_day?: string | null;
  last_run?: { date: string; stage?: string; status: string; ts: number } | null;
}

export interface ScheduleBatchBrokerRecord {
  broker_id: string;
  broker_name: string;
  login?: { status: string; failure_reason?: string | null; run_id?: string | null } | null;
  place?: { status: string; placed?: boolean; failure_reason?: string | null; run_id?: string | null } | null;
  cancel?: { status: string; deferred?: boolean; failure_reason?: string | null; run_id?: string | null } | null;
  verify?: { status: string; failure_reason?: string | null; run_id?: string | null } | null;
}

export interface ScheduleBatch {
  schedule_id: string;
  schedule_name: string;
  date: string;
  device: string;
  brokers: Record<string, ScheduleBatchBrokerRecord>;
  stages: Record<string, { status: string; elapsed_s?: number; summary?: Record<string, number> }>;
  report?: { html?: string; json?: string; png?: string | null } | null;
}

export interface SchedulesPayload {
  config_path: string;
  config: SchedulesConfig;
  daemon: SchedulerDaemonStatus;
  broker_profiles: BrokerProfileMeta[];
  states: Record<string, ScheduleRuntimeState>;
  latest_batches: Record<string, ScheduleBatch | null>;
}
