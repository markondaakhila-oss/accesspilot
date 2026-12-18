export type Severity = "critical" | "serious" | "moderate" | "minor" | "unknown";

export type ApprovalDecision = "approve" | "revise" | "reject";

export type IssueStatus = "open" | "planned" | "fixed" | "unresolved" | "regression";

export type IssueVerificationStatus =
  | "repaired_and_verified"
  | "repair_attempted_verification_failed"
  | "requires_human_review"
  | "not_automatically_repairable";

export interface SelectOption {
  value: string;
  label: string;
  description?: string;
}

export interface AppConfig {
  providers: SelectOption[];
  wcagLevels: SelectOption[];
  defaultProvider: string;
  defaultWcagLevel: string;
  defaultScanDepth: number;
  maxScanDepth: number;
  sampleTarget: string;
  localExecutionEnabled: boolean;
  dependencyInstallEnabled: boolean;
  remoteMutationsEnabled: boolean;
  orchestrator?: string;
}

export interface RunRequest {
  target: string;
  branch_name?: string;
  wcag_level: string;
  routes: string[];
  scan_depth: number;
  llm_provider: string;
  authentication_instructions?: string;
  app_url?: string;
  allow_local_execution: boolean;
  allow_dependency_install: boolean;
  execute_pull_request: boolean;
}

export interface SourceLocation {
  path: string;
  line?: number;
  column?: number;
  snippet?: string;
  confidence: number;
}

export interface Issue {
  id: string;
  ruleId?: string;
  title: string;
  severity: Severity;
  wcag: string[];
  route: string;
  selector: string;
  explanation: string;
  rootCause?: string;
  suggestedFix: string;
  confidence?: number;
  evidence?: string;
  screenshotUrl?: string;
  sourceLocations?: SourceLocation[];
  status: IssueStatus;
  verificationStatus?: IssueVerificationStatus;
  fixed: boolean;
}

export interface RepairPlanItem {
  id: string;
  title: string;
  issueIds: string[];
  strategy: string;
  files: string[];
  confidence?: number;
  risk: "low" | "medium" | "high" | "unknown";
  status: string;
}

export interface ChangedFile {
  path: string;
  issueIds?: string[];
  additions?: number;
  deletions?: number;
  summary?: string;
  diff?: string;
  originalContent?: string;
  modifiedContent?: string;
  verificationStatus?: IssueVerificationStatus;
}

export interface TestResult {
  name: string;
  status: "passed" | "failed" | "skipped" | "running" | "unknown";
  command?: string;
  detail?: string;
  duration?: string;
}

export interface PreviewDetails {
  originalUrl?: string;
  fixedUrl?: string;
  originalScreenshotUrl?: string;
  fixedScreenshotUrl?: string;
}

export interface PullRequestDraft {
  title: string;
  body: string;
  commitMessage?: string;
  branch?: string;
  url?: string;
}

export interface AgentExecutionStep {
  agentName: string;
  stage: string;
  status: "pending" | "running" | "completed" | "failed" | "skipped";
  progress: number;
  outputSummary: string;
  updatedAt?: string;
}

export interface ApprovalRecord {
  decision: ApprovalDecision;
  diffSha256: string;
  approvedHead?: string;
  reviewerNote?: string;
  integrationMode?: "remote_pr" | "local_source" | "dry_run";
  integrationStatus?: string;
  backupPath?: string;
  rollbackAvailable: boolean;
  rolledBack: boolean;
  decidedAt: string;
}

export interface RunView {
  id: string;
  status: string;
  stage: string;
  orchestrator?: string;
  targetKind?: string;
  message: string;
  progress?: number;
  target: string;
  createdAt?: string;
  updatedAt?: string;
  issues: Issue[];
  repairPlan: RepairPlanItem[];
  changedFiles: ChangedFile[];
  tests: TestResult[];
  preview: PreviewDetails;
  prDraft?: PullRequestDraft;
  agentSteps: AgentExecutionStep[];
  beforeCount: number;
  afterCount?: number;
  fixedCount: number;
  remainingCount: number;
  diffSummary?: string;
  diffHash?: string;
  remotePublicationRequested: boolean;
  approvalRequired: boolean;
  approvalDecision?: ApprovalDecision;
  approval?: ApprovalRecord;
  error?: string;
}

export interface ApprovalRequest {
  decision: ApprovalDecision;
  reviewer_note?: string;
  expected_diff_sha256: string;
  integrate_local_source?: boolean;
}

export interface SeverityBreakdown {
  critical: number;
  serious: number;
  moderate: number;
  minor: number;
  unknown: number;
}

export interface OverviewMetrics {
  total_assessments: number;
  total_issues: number;
  severity_breakdown: SeverityBreakdown;
  verified_repairs: number;
  unresolved_issues: number;
  compliance_progress_pct: number;
  active_monitors: number;
  unacknowledged_alerts: number;
}

export interface RunSummary {
  run_id: string;
  status: string;
  stage: string;
  orchestrator: string;
  target: string;
  wcag_level: string;
  llm_provider: string;
  baseline_issue_count: number;
  fixed_issue_count: number;
  remaining_issue_count: number;
  changed_file_count: number;
  verification_passed?: boolean | null;
  created_at: string;
  updated_at: string;
}

export interface MonitoringTargetCreate {
  name: string;
  target: string;
  routes: string[];
  wcag_level: string;
  frequency_seconds: number;
  allow_private_network: boolean;
}

export interface MonitoringTargetUpdate {
  name?: string;
  routes?: string[];
  wcag_level?: string;
  frequency_seconds?: number;
  allow_private_network?: boolean;
}

export interface MonitoringComparison {
  new_issue_ids: string[];
  resolved_issue_ids: string[];
  recurring_issue_ids: string[];
  persistent_issue_ids: string[];
  severity_escalated_ids: string[];
  regressed_after_repair_ids: string[];
}

export interface MonitoringTarget {
  target_id: string;
  name: string;
  target: string;
  routes: string[];
  wcag_level: string;
  frequency_seconds: number;
  status: "active" | "paused" | "stopped";
  allow_private_network: boolean;
  last_scan_at?: string | null;
  next_scan_at?: string | null;
  last_run_status?: string | null;
  last_error?: string | null;
  consecutive_failures: number;
  created_at: string;
  updated_at: string;
}

export interface MonitoringExecution {
  execution_id: string;
  target_id: string;
  status: "running" | "completed" | "failed";
  started_at: string;
  completed_at?: string | null;
  total_issues: number;
  severity_breakdown: SeverityBreakdown;
  comparison: MonitoringComparison;
  issues: unknown[];
  error?: string | null;
}

export interface MonitoringAlert {
  alert_id: string;
  target_id: string;
  execution_id: string;
  alert_type:
    | "new_violation"
    | "recurring_violation"
    | "severity_increased"
    | "regression_after_repair"
    | "scan_failed";
  severity: Severity;
  title: string;
  message: string;
  issue_ids: string[];
  acknowledged: boolean;
  created_at: string;
}

export interface ApiEnvelope<T> {
  data: T;
  message?: string;
}
