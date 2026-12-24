export interface CommandEvent {
  seq: number;
  kind: "command";
  item_id: string;
  command: string;
  display_command: string;
  status: string;
  exit_code: number | null;
  output: string;
}

export interface FileChangeItem {
  path: string;
  kind: string;
}

export interface FileChangeEvent {
  seq: number;
  kind: "file_change";
  item_id: string;
  status: string;
  changes: FileChangeItem[];
}

export interface CommentaryEvent {
  seq: number;
  kind: "commentary";
  item_id: string;
  text: string;
}

export interface ErrorEvent {
  seq: number;
  kind: "error" | "log";
  message?: string;
  text?: string;
}

export interface SteerAttachments {
  images?: number;
  context_files?: string[];
}

export interface SteerTimelineEvent {
  seq?: number;
  kind: "steer" | "question_answer";
  item_id?: string;
  actor: "agent" | "user" | "broker" | string;
  disposition?: "accepted" | "rejected" | "unknown" | string;
  text: string;
  attachments?: SteerAttachments;
  ts?: number;      // Seconds relative to run.started_at.
  wall_ts?: number; // Epoch seconds, when available.
}

export type TimelineEvent =
  | CommandEvent
  | FileChangeEvent
  | CommentaryEvent
  | ErrorEvent
  | SteerTimelineEvent
  | {
      seq: number;
      kind: string;
      [k: string]: unknown;
    };

export interface UsageInfo {
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens: number;
}

export interface HandoffResult {
  kind?: "handoff";
  status?: string;
  summary?: string;
  changed_files?: string[];
  verification?: Array<{ command: string; passed: boolean; notes: string }>;
  risks?: string[];
  next_steps?: string[];
}

export interface ReverseHandoff {
  source: "observed_git" | "model_reported" | "unknown";
  artifact_ref?: string | null;
  stats?: string | null;
  truncated?: boolean;
  observed_files?: string[];
  model_reported_files?: string[];
  added_lines?: number;
  deleted_lines?: number;
  file_count?: number;
}

export interface NativeReviewResult {
  kind: "review";
  target?: Record<string, unknown>;
  verdict: "findings" | "no_findings" | "inconclusive";
  findings?: Array<{ message: string; title?: string; severity?: string; path?: string; line?: number | null }>;
  summary?: string;
  target_changed?: boolean;
}

export interface IdentityInfo {
  model?: string | null;
  provider?: string | null;
  effort?: string | null;
  original_effort?: string | null;
  preset?: string | null;
}

export interface WorktreeInfo {
  path: string;
  branch: string;
  base_repo: string;
  cleanup_command: string;
}

export interface RunImageMeta {
  path: string;
  name: string;
  size: number;
  mime: string;
}


interface RunLifecycle {
  pinned?: boolean;
  pinned_at?: number | null;
  expires_at?: number | null;
  ttl_remaining_sec?: number | null;
}

interface RunMetrics {
  context_window?: number | null;
  last_turn_usage?: UsageInfo | null;
  context_tokens?: number | null;
  context_usage_pct?: number | null;
  total_tokens?: number | null;
  total_duration_sec?: number | null;
}

// 线程摘要取自最新一轮，复用同一份续接与存储契约。
interface RunContinuity {
  session_id_seen?: boolean;
  can_steer_live?: boolean;
  can_resume_next_turn?: boolean;
  next_action?: "wait" | "steer" | "reply" | "reconcile" | "none";
  persist_requested?: boolean | "auto" | null;
  persist_effective?: boolean;
  codex_home_mode?: "private" | "shared" | "temporary";
  persist_fallback_reason?: string | null;
}

export interface ControlEvent {
  seq: number;
  actor: "agent" | "user" | string;
  kind: string;
  disposition: "accepted" | "rejected" | "unknown" | string;
  reason_code?: string | null;
  summary?: string;
  ts?: number;
  run_id?: string | null;
  turn_id?: string | null;
  prompt_preview?: string | null;
}

export interface PrivateOAuthState {
  ready?: boolean;
  state?: "idle" | "running" | "ready" | "error" | "cancelled" | "verification_required";
  status?: string | null;
  last_error?: string | null;
  reason_code?: string | null;
  login_url?: string | null;
  device_code?: string | null;
  message?: string | null;
  home_id?: string | null;
}

export interface PendingQuestionOption {
  label: string;
  description?: string | null;
}

export interface PendingQuestion {
  question_id: string;
  deadline_at?: number;
  turn_id?: string | null;
  header?: string | null;
  question?: string | null;
  prompt?: string | null;
  options?: Array<string | PendingQuestionOption>;
  is_other?: boolean;
}

export interface PlanStepPreview {
  step: string;
  status?: string | null;
}

export interface RunSnapshot extends RunLifecycle, RunMetrics, RunContinuity {
  run_id: string;
  source?: "mcp" | "cli";
  backend?: "broker" | "exec" | null;
  live_phase?: "starting" | "thinking" | "running_command" | "completed" | "idle" | null;
  steer_unavailable_reason?: string | null;
  ephemeral_broker?: boolean;
  origin?: "agent" | "user";
  turn_origin?: "agent" | "user";
  raw?: boolean;
  status: "running" | "done" | "partial" | "error" | "cancelled" | "blocked" | "unknown";
  active_turn_id?: string | null;
  control_seq?: number | null;
  control_events?: ControlEvent[];
  steer_count?: number;
  task_prompt?: string | null;
  context_files?: string[];
  transport_state?: "attached" | "reconciling" | "lost" | null;
  pending_question?: PendingQuestion | null;
  live_diff_preview?: string | null;
  live_plan_preview?: string | PlanStepPreview[] | null;
  forked_from_run_id?: string | null;
  cwd: string;
  mode: string;
  config_mode: string;
  model?: string | null;
  provider?: string | null;
  effort?: string | null;
  preset?: string | null;
  persist?: boolean;
  pid?: number | null;
  requested?: IdentityInfo;
  effective?: IdentityInfo;
  observed?: { model?: string | null; effort?: string | null };
  warnings?: string[];
  prompt?: string | null;
  prompt_preview?: string;
  started_at?: number | null;
  updated_at?: number;
  finished_at?: number | null;
  elapsed_sec?: number | null;
  duration_sec?: number | null;
  timeout_sec?: number;
  remaining_timeout_sec?: number | null;
  completed_commands?: number | null;
  health?: "healthy" | "stalled" | "loop_warning" | "error";
  health_reason?: string | null;
  last_activity_at?: number | null;
  idle_sec?: number | null;
  in_flight_command?: string | null;
  recent_errors?: string[];
  session_id?: string | null;
  resumable?: boolean;
  images?: RunImageMeta[];
  thread_group_id?: string;
  parent_run_id?: string | null;
  turn_index?: number | null;
  retry_of_run_id?: string | null;
  cloned_from_run_id?: string | null;
  scope_unknown?: boolean;
  tokens_used?: number | null;
  usage?: UsageInfo | null;
  worktree?: WorktreeInfo | null;
  result?: HandoffResult | NativeReviewResult | string | null;
  reverse_handoff?: ReverseHandoff | null;
  review_result?: NativeReviewResult | null;
  error?: string | null;
  reason_code?: string | null;
  exit_code?: number | null;
  handoff_failure_reason?: string | null;
  diagnostic_output?: string | null;
  last_agent_message?: string | null;
  events?: TimelineEvent[];
  latest_seq?: number;
  // v1.1 lifecycle & Antigravity linkage fields
  title?: string;
  role?: string;
  work_digest?: string;
  parent_session_id?: string | null;
  parent_session_title?: string | null;
  closed?: boolean;
  closed_at?: number | null;
  closed_by?: string | null;
  expired?: boolean;
}

export interface ThreadGroupSummary extends RunLifecycle, RunMetrics, RunContinuity {
  thread_group_id: string;
  head_run_id: string;
  turn_count: number;
  session_id?: string | null;
  parent_session_id?: string | null;
  parent_session_title?: string | null;
  origin?: "agent" | "user" | string | null;
  title?: string | null;
  role?: string | null;
  status: RunSnapshot["status"];
  resumable?: boolean;
  closed?: boolean;
  closed_at?: number | null;
  closed_by?: string | null;
  issue_count?: number;
  turns: string[];
  runs: RunSnapshot[];
}

export interface RunTransitionError {
  ok: false;
  run_id: string;
  thread_group_id?: string | null;
  status?: "expired" | string;
  resumable?: boolean;
  reason_code?: string | null;
  model?: string;
  active_for_model?: number;
  model_limit?: number;
  active_run_ids?: string[];
  error: string;
}

export type SteerRunReceipt = {
  control_events?: ControlEvent[];
} & (
  | { ok: true; disposition: "accepted"; run_id: string; turn_id: string; request_id: string; control_seq: number; actor: "user"; reason_code: null }
  | { ok: false; disposition: "rejected" | "unknown"; run_id?: string; turn_id?: string; request_id?: string;
      reason_code: "turn_already_completed" | "stale_head" | "control_conflict" | "delivery_unknown" | "steer_unavailable" | "sidecar_required"
        | "closed" | "user_thread_forbidden" | "session_scope_mismatch" | "disabled" | "invalid_handoff" | "rpc_error";
      control_seq?: number; error?: string }
);

export type RetryRunPayload = (RunSnapshot & { ok: true; reason_code?: null; error?: null }) | RunTransitionError;
export type SendFollowupPayload =
  | (RunSnapshot & { ok: true; resumable?: boolean; reason_code?: null; error?: null; active_runs?: number; max_concurrent_runs?: number })
  | RunTransitionError;

export interface HistorySessionGroup {
  session_id: string;
  title: string;
  project_name?: string | null;
  workspace?: string;
  updated_at?: number | string | null;
  active_count: number;
  closed_count: number;
  pinned_count?: number;
  runs: RunSnapshot[];
  groups?: ThreadGroupSummary[];
}

export interface HistoryPayload {
  sessions: HistorySessionGroup[];
  pinned_count?: number;
  temporary_count?: number;
  total_runs: number;
  matched_runs?: number;
  returned_runs?: number;
  retention_hours?: number;
  groups?: ThreadGroupSummary[];
}

export interface RuntimeVersion {
  server_version?: string | null;
  server_commit?: string | null;
  disk_version?: string | null;
  disk_commit?: string | null;
  host_mcp_status?: {
    server_name: "agy-codex_codex";
    status: string;
    ready: boolean | null;
    checked_at: number;
  } | null;
  broker_version_mismatch?: {
    running_version?: string | null;
    running_commit?: string | null;
    expected_version?: string | null;
    expected_commit?: string | null;
    active_runs?: number;
  } | null;
}

export interface PrivatePersistence {
  subagent_storage_mode?: "private" | "shared";
  private_persist_eligible?: boolean;
  private_eligible?: boolean;
  private_persist_reason?: string | null;
}

export interface ActiveSessionSummary {
  session_id: string;
  title: string;
  project_name?: string | null;
  running_count: number;
  total_count: number;
  group_count: number;
  latest_ts?: number;
}

export interface AttentionRunItem {
  run_id: string;
  thread_group_id: string;
  parent_session_id: string;
  parent_session_title: string;
  project_name?: string | null;
  title: string;
  role: string;
  kind: "question_pending" | "blocked" | "stalled" | "loop_warning" | "error" | "transport_lost";
  label: string;
  detail?: string | null;
  updated_at?: number | null;
}

export interface DiffPreviewPayload {
  ok: boolean;
  run_id: string;
  available: boolean;
  diff: string;
  truncated?: boolean;
  stats?: string | null;
  observed_files?: string[];
  byte_length?: number;
}

export interface ListRunsPayload extends RuntimeVersion, PrivatePersistence {
  default_cwd?: string;
  runs: RunSnapshot[];
  scope_session_id?: string | null;
  scope_session_title?: string | null;
  scope_session_project?: string | null;
  scope_mode?: "session" | "all";
  active_sessions?: ActiveSessionSummary[];
  latest_session_id?: string | null;
  latest_session_title?: string | null;
  latest_session_project?: string | null;
  latest_session_seq?: number | null;
  total_unclosed_runs?: number;
  other_sessions_runs?: number;
  global_active_runs?: number;
  active_runs: number;
  closed_24h_count?: number;
  max_concurrent_runs: number;
  enabled?: boolean;
  intercept_native_subagents?: boolean;
  exclude_orchestrator_models?: boolean;
  retention_hours?: number;
  groups?: ThreadGroupSummary[];
  attention_runs?: AttentionRunItem[];
}

export interface CloseRunPayload {
  closed_ids?: string[];
  attention_runs?: AttentionRunItem[];
  runs?: RunSnapshot[];
  scope_session_id?: string | null;
  active_sessions?: ActiveSessionSummary[];
  latest_session_id?: string | null;
  latest_session_title?: string | null;
  latest_session_project?: string | null;
  latest_session_seq?: number | null;
  total_unclosed_runs?: number;
  other_sessions_runs?: number;
  global_active_runs?: number;
  active_runs?: number;
  closed_24h_count?: number;
  groups?: ThreadGroupSummary[];
}

export type StatsBucketCounts = Record<"done" | "blocked" | "partial" | "error" | "cancelled", number>;
export type StatsStatusCounts = StatsBucketCounts & Record<"running" | "unknown", number>;

export interface StatsRatio {
  numerator: number;
  denominator: number;
  pct: number | null;
}

export interface StatsFirstPass extends StatsRatio {
  unknown_groups: number;
}

export interface StatsRecentIssue {
  run_id: string;
  model: string;
  ts: number;
  error: string;
  status?: "error" | "blocked" | "partial";
}

export interface StatsOverview {
  total_items: number;
  plugin_run_count: number;
  running_count: number;
  done_count: number;
  error_count: number;
  cancelled_count: number;
  success_rate: number | null;
  total_tokens: number;
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens: number;
  cache_hit_rate: number | null;
  cache_coverage_count?: number;
  avg_duration_sec: number | null;
  total_duration_sec: number;
  session_count?: number;
  archive_24h_count?: number;
  archive_storage_bytes?: number;
  local_user_session_count?: number;
  local_subagent_count?: number;
  counts_by_status?: StatsStatusCounts;
  blocked_count?: number;
  partial_count?: number;
  technical_error_count?: number;
  unknown_count?: number;
  execution_reliability?: StatsRatio;
  first_pass?: StatsFirstPass;
  user_direct_count?: number;
  raw_count?: number;
  corrupt_ledger_lines?: number;
}

interface StatsBucketMetrics {
  counts_by_status?: StatsBucketCounts;
  execution_reliability_pct?: number | null;
}

export interface StatsDimRow extends StatsBucketMetrics {
  name: string;
  count: number;
  tokens: number;
  input_tokens: number;
  cached_tokens: number;
  output_tokens: number;
  cache_hit_rate: number | null;
  errors: number;
  done_count?: number;
  avg_duration_sec: number | null;
  success_rate?: number | null;
}

export interface StatsPayload {
  stats_version?: number;
  scope: "antigravity" | "codex_local" | "all";
  range: "today" | "7d" | "30d" | "all";
  overview: StatsOverview;
  daily: Array<StatsBucketMetrics & {
    date: string;
    count: number;
    plugin_count?: number;
    local_count?: number;
    tokens: number;
    cached_tokens: number;
    errors: number;
  }>;
  by_model: StatsDimRow[];
  by_role?: StatsDimRow[];
  by_provider: StatsDimRow[];
  by_effort: StatsDimRow[];
  recent_errors: StatsRecentIssue[];
  recent_technical_errors?: Array<StatsRecentIssue & { status: "error" }>;
  recent_blocked?: Array<StatsRecentIssue & { status: "blocked" | "partial" }>;
  warnings?: string[];
}

export interface ModelProbeState {
  status: "verified" | "failed" | "untested";
  latency_ms: number | null;
  observed_model: string | null;
  error_category: string | null;
  error_summary: string | null;
  checked_at: number | null;
  fingerprint: string;
}

export interface CatalogModel {
  probe?: ModelProbeState;
  slug: string;
  display_name: string;
  visibility?: string;
  provider?: string | null;
  default_reasoning_level?: string | null;
  supported_reasoning_levels: string[];
  context_window?: number | null;
  source: string;
  excluded?: boolean;
  tool_mode?: string | null;
  supports_search_tool?: boolean | null;
  orchestrator_excluded?: boolean;
}

export interface ProviderInfo {
  id: string;
  name: string;
  base_url?: string | null;
  wire_api?: string | null;
  requires_openai_auth?: boolean;
  env_key?: string | null;
  has_auth_token?: boolean;
  is_builtin?: boolean;
}

export interface McpServerInfo {
  id: string;
  type: string;
  command?: string | null;
  url?: string | null;
  enabled: boolean;
  forwarded: boolean;
}

export interface PresetEntry {
  label: string;
  model?: string | null;
  provider?: string | null;
  effort?: string | null;
  mode: "write" | "read-only";
  when_to_use?: string;
}

export interface WorkbenchConfig {
  private_oauth?: PrivateOAuthState | null;
  enabled?: boolean;
  intercept_native_subagents?: boolean;
  exclude_orchestrator_models?: boolean;
  retention_hours?: number;
  limits?: {
    model_concurrency_limits?: Record<string, number>;
  };
  defaults: {
    model?: string | null;
    provider?: string | null;
    effort?: string | null;
    config_mode: "isolated" | "profile" | "inherit";
    mode: "write" | "read-only";
  };
  mapping: {
    catalog_mode: "auto" | "custom" | "off";
    catalog_path_override?: string | null;
    include_models_cache?: boolean;
    effort_policy: "clamp_with_warning" | "passthrough";
    context_window_policy: "same_model_only" | "always_forward" | "never_forward";
    extra_whitelist_keys: string[];
    forwarded_mcp_servers: string[];
    native_passthrough_subagents?: string[];
    allow_nested_subagents: boolean;
    max_concurrent_runs: number;
    retention_hours?: number;
    worker_timeout_sec?: number;
    idle_timeout_sec?: number;
    auto_check_updates?: boolean;
    subagent_storage_mode?: "private" | "shared";
  };
  excluded_models: string[];
  custom_models: Array<{
    slug: string;
    display_name: string;
    visibility?: "list" | "hide";
    provider?: string | null;
    default_reasoning_level?: string | null;
    supported_reasoning_levels: string[];
    context_window?: number | null;
  }>;
  // 配置始终保留全量定义，启停状态独立保存。
  presets: Record<string, PresetEntry>;
  disabled_presets?: string[];
}

export interface DoctorCheckItem {
  ok: boolean;
  required: boolean;
  version?: string;
  path?: string | null;
  error?: string | null;
  hint?: string | null;
  [k: string]: unknown;
}

export interface CliOnboardingInfo {
  status: "ready" | "missing_cli" | "outdated_cli" | "missing_auth" | "config_error";
  title: string;
  detail: string;
  npm_available: boolean;
  npm_path: string | null;
  install_command: string;
  upgrade_command: string;
  docs_url: string;
}

export interface CliInstallStatus {
  ok: boolean;
  status: "idle" | "running" | "completed" | "failed";
  exit_code?: number | null;
  logs?: string[];
  doctor?: DoctorReport;
  doctor_error?: string;
  error?: string;
  already_running?: boolean;
}

export interface DoctorReport {
  onboarding?: CliOnboardingInfo;
  ok: boolean;
  recommended_config_mode: string;
  checks: Record<string, DoctorCheckItem>;
}

export interface WorkbenchPayload extends RuntimeVersion, PrivatePersistence {
  private_oauth?: PrivateOAuthState | null;
  default_cwd?: string;
  plugin_version?: string;
  models: CatalogModel[];
  hidden_models?: CatalogModel[];
  catalog_writable?: boolean;
  catalog_writable_reason?: string | null;
  catalog_filename?: string | null;
  all_models_count: number;
  visible_models_count: number;
  hidden_models_count: number;
  excluded_models: string[];
  providers: ProviderInfo[];
  mcp_servers?: McpServerInfo[];
  // 只包含当前启用的生效预设。
  presets: Record<string, PresetEntry>;
  max_concurrent_runs: number;
  retention_hours?: number;
  enabled?: boolean;
  intercept_native_subagents?: boolean;
  exclude_orchestrator_models?: boolean;
  native_passthrough_subagents?: string[];
  catalog_mode: string;
  catalog_path?: string | null;
  catalog_loaded: boolean;
  models_cache_loaded: boolean;
  effective_defaults: Record<string, unknown>;
  workbench_config: WorkbenchConfig;
  standard_efforts: string[];
  warnings?: string[];
  doctor?: DoctorReport;
  cli_install?: CliInstallStatus;
}

export type CatalogSyncTarget = "codex_catalog" | "workbench_only";
export type CatalogSyncEffortPreset = "standard" | "extended" | "full";

export interface CatalogSyncAddInput {
  slug: string;
  display_name: string;
  context_window: number;
  default_reasoning_level: string;
  supported_reasoning_levels: string[];
}

export interface CatalogSyncAddedItem extends CatalogSyncAddInput {
  owned_by?: string | null;
}

export interface CatalogSyncUnhiddenItem {
  slug: string;
  display_name: string;
  context_window?: number | null;
  default_reasoning_level?: string | null;
  supported_reasoning_levels: string[];
  current_visibility: string;
}

export interface CatalogSyncMissingItem {
  slug: string;
  display_name: string;
  context_window?: number | null;
  default_reasoning_level?: string | null;
  supported_reasoning_levels: string[];
  is_active_default?: boolean;
}

export interface CatalogSyncPreviewInput {
  provider?: string;
  timeout?: number;
}

export interface CatalogSyncPreviewPayload {
  ok: boolean;
  provider: string;
  endpoint?: string | null;
  catalog_path?: string | null;
  catalog_filename?: string | null;
  catalog_writable: boolean;
  catalog_writable_reason?: string | null;
  remote_count: number;
  remote_models?: CatalogSyncAddedItem[];
  unchanged_count: number;
  added: CatalogSyncAddedItem[];
  unhidden: CatalogSyncUnhiddenItem[];
  missing_upstream: CatalogSyncMissingItem[];
  warnings?: string[];
  error?: string | null;
}

export interface CatalogSyncUpdateInput {
  slug: string;
  display_name?: string;
  context_window?: number;
  default_reasoning_level?: string;
  supported_reasoning_levels?: string[];
}

export interface CatalogSyncApplyInput {
  target: CatalogSyncTarget;
  provider?: string;
  add: CatalogSyncAddInput[];
  unhide: string[];
  hide: string[];
  update?: CatalogSyncUpdateInput[];
  remove_custom?: string[];
}

export interface CatalogSyncApplyPayload {
  ok: boolean;
  target: CatalogSyncTarget;
  provider?: string | null;
  catalog_path?: string | null;
  backup_path?: string | null;
  added_count: number;
  unhidden_count: number;
  hidden_count: number;
  updated_count?: number;
  removed_custom_count?: number;
  workbench?: WorkbenchPayload;
  error?: string | null;
}

export type ModelManagerFilter = "all" | "on" | "off" | "limited" | `prefix:${string}`;

export interface UnifiedModelRow extends CatalogModel {
  enabled: boolean;
  locked: boolean;
  isDefault: boolean;
  inCatalog: boolean;
  inRemote: boolean;
  isNewRemote: boolean;
  missingUpstream: boolean;
  origin: "local" | "excluded" | "hidden" | "remote";
  owned_by?: string | null;
}

export interface ModelManagerParams {
  contextWindow: string;
  effort: string;
}

export interface ModelManagerUiState {
  open: boolean;
  provider: string;
  loading: boolean;
  error: string | null;
  preview: CatalogSyncPreviewPayload | null;
  target: CatalogSyncTarget | null;
  filter: ModelManagerFilter;
  query: string;
  pendingSlugs: Set<string>;
  pendingEnabled: Map<string, boolean>;
  editing: Map<string, ModelManagerParams>;
  manual: { slug: string; contextWindow: string; effort: CatalogSyncEffortPreset };
}

export interface CommandPreviewPayload {
  command: string[];
  command_line: string;
  effective: Record<string, unknown>;
  requested: Record<string, unknown>;
  catalog_path?: string | null;
  warnings: string[];
  redacted_overrides?: Record<string, unknown>;
}

export interface ToggleExcludeOrchestratorPayload {
  enabled?: boolean;
  exclude_orchestrator_models?: boolean;
  workbench_config?: WorkbenchConfig;
}

export interface ToggleInterceptNativePayload {
  enabled?: boolean;
  intercept_native_subagents?: boolean;
  workbench_config?: WorkbenchConfig;
}

export interface UpdateCheckPayload {
  ok: boolean;
  repo: string;
  channel: "release" | "main";
  current_version: string;
  current_commit?: string | null;
  remote_version?: string | null;
  remote_commit?: string | null;
  remote_short_commit?: string | null;
  latest_id?: string | null;
  update_available: boolean;
  comparable?: boolean;
  comparison_reason?: string | null;
  dismissed_version?: string | null;
  is_dismissed: boolean;
  release_url?: string | null;
  notes?: string | null;
  published_at?: string | null;
  checked_at?: number | null;
  from_cache: boolean;
  can_self_update: boolean;
  self_update_blocked_reason?: string | null;
  error?: string | null;
}

export interface UpdateStatusPayload extends RuntimeVersion {
  status: "idle" | "checking" | "downloading" | "verifying" | "installing" | "completed" | "failed";
  phase_label: string;
  current_version: string;
  current_commit?: string | null;
  target_version?: string | null;
  target_commit?: string | null;
  channel?: "release" | "main" | null;
  started_at?: number | null;
  updated_at?: number | null;
  completed_at?: number | null;
  restart_required: boolean;
  message?: string | null;
  error?: string | null;
  can_self_update: boolean;
  self_update_blocked_reason?: string | null;
  check?: UpdateCheckPayload | null;
}

export type ServerToolName =
  | "pin_run"
  | "destroy_run"
  | "probe_model_connectivity"
  | "start_cli_install"
  | "get_cli_install_status"
  | "check_for_updates"
  | "start_plugin_update"
  | "get_update_status"
  | "get_run_events"
  | "list_runs"
  | "get_history"
  | "close_run"
  | "reopen_run"
  | "cancel_run"
  | "force_stop_broker"
  | "send_followup"
  | "steer_run"
  | "start_private_oauth_login"
  | "get_private_oauth_status"
  | "cancel_private_oauth_login"
  | "logout_private_oauth"
  | "retry_run"
  | "get_stats"
  | "get_workbench_config"
  | "save_workbench_config"
  | "sync_provider_models"
  | "apply_catalog_sync"
  | "toggle_codex_enabled"
  | "toggle_exclude_orchestrator"
  | "toggle_intercept_native_subagents"
  | "run_doctor"
  | "preview_resolved_command"
  | "get_run_diff_preview"
  | "restart_sidecar";
