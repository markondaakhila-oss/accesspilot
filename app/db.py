"""Asynchronous SQLite persistence layer for AccessPilot runs and monitoring."""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from app.schemas import (
    AccessibilityIssue,
    ApprovalRecord,
    FileChange,
    FixStatus,
    IssueVerificationStatus,
    LlmProviderName,
    MonitoringAlert,
    MonitoringComparison,
    MonitoringExecution,
    MonitoringStatus,
    MonitoringTarget,
    MonitoringTargetCreate,
    MonitoringTargetUpdate,
    OverviewMetrics,
    RunEvent,
    RunSnapshot,
    RunStatus,
    RunSummary,
    Severity,
    SeverityBreakdown,
    WcagLevel,
    WorkflowState,
    utc_now,
)
from app.services.safety import redact_text
from app.settings import get_settings

_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS assessment_runs (
    run_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    orchestrator TEXT NOT NULL DEFAULT 'langgraph',
    target TEXT NOT NULL,
    target_kind TEXT,
    wcag_level TEXT NOT NULL,
    llm_provider TEXT NOT NULL,
    branch_name TEXT,
    workspace_path TEXT,
    app_url TEXT,
    repair_round INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_assessment_runs_created
    ON assessment_runs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_assessment_runs_status
    ON assessment_runs(status);

CREATE TABLE IF NOT EXISTS run_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES assessment_runs(run_id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    at TEXT NOT NULL,
    UNIQUE(run_id, sequence)
);

CREATE INDEX IF NOT EXISTS idx_run_events_run_seq
    ON run_events(run_id, sequence);

CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES assessment_runs(run_id) ON DELETE CASCADE,
    phase TEXT NOT NULL DEFAULT 'baseline',
    issue_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    title TEXT NOT NULL,
    severity TEXT NOT NULL,
    wcag_references_json TEXT NOT NULL,
    route TEXT NOT NULL,
    selector TEXT NOT NULL,
    dom_snippet TEXT,
    explanation TEXT NOT NULL,
    suggested_fix TEXT NOT NULL,
    root_cause TEXT,
    confidence REAL NOT NULL,
    status TEXT NOT NULL,
    verification_status TEXT,
    source_locations_json TEXT NOT NULL,
    UNIQUE(run_id, phase, issue_id)
);

CREATE INDEX IF NOT EXISTS idx_findings_run_phase
    ON findings(run_id, phase);
CREATE INDEX IF NOT EXISTS idx_findings_severity
    ON findings(severity);

CREATE TABLE IF NOT EXISTS source_mappings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES assessment_runs(run_id) ON DELETE CASCADE,
    issue_id TEXT NOT NULL,
    selected_path TEXT,
    confidence REAL NOT NULL,
    rationale TEXT NOT NULL,
    candidates_json TEXT NOT NULL,
    UNIQUE(run_id, issue_id)
);

CREATE TABLE IF NOT EXISTS repair_plans (
    run_id TEXT PRIMARY KEY REFERENCES assessment_runs(run_id) ON DELETE CASCADE,
    summary TEXT NOT NULL,
    overall_risk TEXT NOT NULL,
    generated_by TEXT NOT NULL,
    actions_json TEXT NOT NULL,
    unresolved_issue_ids_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES assessment_runs(run_id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    issue_ids_json TEXT NOT NULL,
    summary TEXT NOT NULL,
    before_sha256 TEXT NOT NULL,
    after_sha256 TEXT NOT NULL,
    additions INTEGER NOT NULL,
    deletions INTEGER NOT NULL,
    diff TEXT NOT NULL,
    original_content TEXT,
    modified_content TEXT,
    verification_status TEXT,
    UNIQUE(run_id, path)
);

CREATE TABLE IF NOT EXISTS verification_reports (
    run_id TEXT PRIMARY KEY REFERENCES assessment_runs(run_id) ON DELETE CASCADE,
    baseline_issue_count INTEGER NOT NULL,
    fixed_issue_count INTEGER NOT NULL,
    remaining_issue_count INTEGER NOT NULL,
    current_issue_count INTEGER NOT NULL,
    passed INTEGER NOT NULL,
    scan_evidence_valid INTEGER NOT NULL,
    diff_sha256 TEXT NOT NULL,
    summary TEXT NOT NULL,
    report_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approval_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES assessment_runs(run_id) ON DELETE CASCADE,
    decision TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    approved_head TEXT,
    verification_fingerprint TEXT NOT NULL,
    publication_fingerprint TEXT NOT NULL,
    reviewer_note TEXT,
    integration_mode TEXT,
    integration_status TEXT,
    backup_path TEXT,
    rollback_available INTEGER NOT NULL DEFAULT 0,
    rolled_back INTEGER NOT NULL DEFAULT 0,
    decided_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_approval_records_run
    ON approval_records(run_id, decided_at DESC);

CREATE TABLE IF NOT EXISTS monitoring_targets (
    target_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    target TEXT NOT NULL,
    routes_json TEXT NOT NULL,
    wcag_level TEXT NOT NULL,
    frequency_seconds INTEGER NOT NULL,
    status TEXT NOT NULL,
    allow_private_network INTEGER NOT NULL DEFAULT 0,
    last_scan_at TEXT,
    next_scan_at TEXT,
    last_run_status TEXT,
    last_error TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_monitoring_targets_due
    ON monitoring_targets(status, next_scan_at);

CREATE TABLE IF NOT EXISTS monitoring_executions (
    execution_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL REFERENCES monitoring_targets(target_id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    total_issues INTEGER NOT NULL DEFAULT 0,
    critical_count INTEGER NOT NULL DEFAULT 0,
    serious_count INTEGER NOT NULL DEFAULT 0,
    moderate_count INTEGER NOT NULL DEFAULT 0,
    minor_count INTEGER NOT NULL DEFAULT 0,
    new_issue_ids_json TEXT NOT NULL,
    resolved_issue_ids_json TEXT NOT NULL,
    recurring_issue_ids_json TEXT NOT NULL,
    persistent_issue_ids_json TEXT NOT NULL,
    severity_escalated_ids_json TEXT NOT NULL,
    regressed_after_repair_ids_json TEXT NOT NULL,
    issues_json TEXT NOT NULL,
    comparison_json TEXT NOT NULL,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_monitoring_exec_target
    ON monitoring_executions(target_id, started_at DESC);

CREATE TABLE IF NOT EXISTS monitoring_alerts (
    alert_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL REFERENCES monitoring_targets(target_id) ON DELETE CASCADE,
    execution_id TEXT NOT NULL REFERENCES monitoring_executions(execution_id) ON DELETE CASCADE,
    alert_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    issue_ids_json TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_monitoring_alerts_target
    ON monitoring_alerts(target_id, created_at DESC);
"""


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class AccessPilotDatabase:
    """Async SQLite repository for runs, findings, approvals, and monitoring."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._explicit_path = db_path
        self._initialized_paths: set[Path] = set()

    @property
    def db_path(self) -> Path:
        return (self._explicit_path or get_settings().database_path).resolve()

    @asynccontextmanager
    async def _connect(self):
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(path, timeout=30.0) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys = ON")
            await conn.execute("PRAGMA busy_timeout = 30000")
            if path not in self._initialized_paths:
                await conn.executescript(_SCHEMA_SQL)
                await conn.commit()
                self._initialized_paths.add(path)
            yield conn

    async def initialize(self) -> None:
        async with self._connect():
            pass

    async def save_run(
        self,
        state: WorkflowState,
        events: list[RunEvent] | None = None,
    ) -> None:
        state_payload = state.model_dump(mode="json")
        # Strip large raw file contents from the state_json column when stored
        # separately in file_changes, while preserving change metadata and diffs.
        for change_dict in state_payload.get("changes", []):
            if isinstance(change_dict, dict):
                change_dict.pop("original_content", None)
                change_dict.pop("modified_content", None)

        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO assessment_runs (
                    run_id, status, stage, orchestrator, target, target_kind,
                    wcag_level, llm_provider, branch_name, workspace_path, app_url,
                    repair_round, error, state_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status,
                    stage = excluded.stage,
                    orchestrator = excluded.orchestrator,
                    target = excluded.target,
                    target_kind = excluded.target_kind,
                    wcag_level = excluded.wcag_level,
                    llm_provider = excluded.llm_provider,
                    branch_name = excluded.branch_name,
                    workspace_path = excluded.workspace_path,
                    app_url = excluded.app_url,
                    repair_round = excluded.repair_round,
                    error = excluded.error,
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (
                    state.run_id,
                    state.status.value,
                    state.stage,
                    state.orchestrator,
                    state.request.target,
                    state.target.kind.value if state.target else None,
                    state.request.wcag_level.value,
                    state.request.llm_provider.value,
                    state.request.branch_name,
                    state.workspace_path,
                    state.app_url,
                    state.repair_round,
                    redact_text(state.error, limit=2000) if state.error else None,
                    json.dumps(state_payload),
                    _iso(state.created_at),
                    _iso(state.updated_at),
                ),
            )

            if events is not None:
                await conn.execute(
                    "DELETE FROM run_events WHERE run_id = ?", (state.run_id,)
                )
                for event in events:
                    await conn.execute(
                        """
                        INSERT INTO run_events (
                            run_id, sequence, stage, status, message, payload_json, at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            state.run_id,
                            event.sequence,
                            event.stage,
                            event.status.value,
                            redact_text(event.message, limit=2000),
                            json.dumps(event.payload),
                            _iso(event.at),
                        ),
                    )

            await conn.execute("DELETE FROM findings WHERE run_id = ?", (state.run_id,))
            for phase, issue_list in (
                ("baseline", state.issues),
                ("verification", state.verification_issues),
            ):
                for issue in issue_list:
                    await conn.execute(
                        """
                        INSERT INTO findings (
                            run_id, phase, issue_id, rule_id, title, severity,
                            wcag_references_json, route, selector, dom_snippet,
                            explanation, suggested_fix, root_cause, confidence,
                            status, verification_status, source_locations_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            state.run_id,
                            phase,
                            issue.id,
                            issue.rule_id,
                            issue.title,
                            issue.severity.value,
                            json.dumps(issue.wcag_references),
                            issue.route,
                            issue.selector,
                            issue.dom_snippet,
                            issue.explanation,
                            issue.suggested_fix,
                            issue.root_cause,
                            issue.confidence,
                            issue.status.value,
                            issue.verification_status.value
                            if issue.verification_status
                            else None,
                            json.dumps(
                                [loc.model_dump(mode="json") for loc in issue.source_locations]
                            ),
                        ),
                    )

            await conn.execute(
                "DELETE FROM source_mappings WHERE run_id = ?", (state.run_id,)
            )
            for mapping in state.mappings:
                await conn.execute(
                    """
                    INSERT INTO source_mappings (
                        run_id, issue_id, selected_path, confidence, rationale, candidates_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        state.run_id,
                        mapping.issue_id,
                        mapping.selected_path,
                        mapping.confidence,
                        mapping.rationale,
                        json.dumps(
                            [c.model_dump(mode="json") for c in mapping.candidates]
                        ),
                    ),
                )

            if state.repair_plan is not None:
                await conn.execute(
                    """
                    INSERT INTO repair_plans (
                        run_id, summary, overall_risk, generated_by,
                        actions_json, unresolved_issue_ids_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        summary = excluded.summary,
                        overall_risk = excluded.overall_risk,
                        generated_by = excluded.generated_by,
                        actions_json = excluded.actions_json,
                        unresolved_issue_ids_json = excluded.unresolved_issue_ids_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        state.run_id,
                        state.repair_plan.summary,
                        state.repair_plan.overall_risk.value,
                        state.repair_plan.generated_by,
                        json.dumps(
                            [a.model_dump(mode="json") for a in state.repair_plan.actions]
                        ),
                        json.dumps(state.repair_plan.unresolved_issue_ids),
                        _iso(state.updated_at),
                    ),
                )

            await conn.execute(
                "DELETE FROM file_changes WHERE run_id = ?", (state.run_id,)
            )
            for change in state.changes:
                await conn.execute(
                    """
                    INSERT INTO file_changes (
                        run_id, path, issue_ids_json, summary, before_sha256,
                        after_sha256, additions, deletions, diff,
                        original_content, modified_content, verification_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        state.run_id,
                        change.path,
                        json.dumps(change.issue_ids),
                        change.summary,
                        change.before_sha256,
                        change.after_sha256,
                        change.additions,
                        change.deletions,
                        change.diff,
                        change.original_content,
                        change.modified_content,
                        change.verification_status.value
                        if change.verification_status
                        else None,
                    ),
                )

            if state.verification is not None:
                v = state.verification
                await conn.execute(
                    """
                    INSERT INTO verification_reports (
                        run_id, baseline_issue_count, fixed_issue_count,
                        remaining_issue_count, current_issue_count, passed,
                        scan_evidence_valid, diff_sha256, summary, report_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        baseline_issue_count = excluded.baseline_issue_count,
                        fixed_issue_count = excluded.fixed_issue_count,
                        remaining_issue_count = excluded.remaining_issue_count,
                        current_issue_count = excluded.current_issue_count,
                        passed = excluded.passed,
                        scan_evidence_valid = excluded.scan_evidence_valid,
                        diff_sha256 = excluded.diff_sha256,
                        summary = excluded.summary,
                        report_json = excluded.report_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        state.run_id,
                        v.baseline_issue_count,
                        v.fixed_issue_count,
                        v.remaining_issue_count,
                        v.current_issue_count,
                        1 if v.passed else 0,
                        1 if v.scan_evidence_valid else 0,
                        v.diff_sha256,
                        v.summary,
                        json.dumps(v.model_dump(mode="json")),
                        _iso(state.updated_at),
                    ),
                )

            await conn.commit()

    async def record_approval(self, run_id: str, approval: ApprovalRecord) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO approval_records (
                    run_id, decision, diff_sha256, approved_head,
                    verification_fingerprint, publication_fingerprint, reviewer_note,
                    integration_mode, integration_status, backup_path,
                    rollback_available, rolled_back, decided_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    approval.decision.value,
                    approval.diff_sha256,
                    approval.approved_head,
                    approval.verification_fingerprint,
                    approval.publication_fingerprint,
                    approval.reviewer_note,
                    approval.integration_mode,
                    approval.integration_status,
                    approval.backup_path,
                    1 if approval.rollback_available else 0,
                    1 if approval.rolled_back else 0,
                    _iso(approval.decided_at),
                ),
            )
            await conn.commit()

    async def list_approvals(self, run_id: str) -> list[ApprovalRecord]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM approval_records
                WHERE run_id = ?
                ORDER BY decided_at DESC, id DESC
                """,
                (run_id,),
            )
            rows = await cursor.fetchall()
        return [
            ApprovalRecord(
                decision=row["decision"],
                diff_sha256=row["diff_sha256"],
                approved_head=row["approved_head"],
                verification_fingerprint=row["verification_fingerprint"],
                publication_fingerprint=row["publication_fingerprint"],
                reviewer_note=row["reviewer_note"],
                integration_mode=row["integration_mode"],
                integration_status=row["integration_status"],
                backup_path=row["backup_path"],
                rollback_available=bool(row["rollback_available"]),
                rolled_back=bool(row["rolled_back"]),
                decided_at=_parse_dt(row["decided_at"]) or utc_now(),
            )
            for row in rows
        ]

    async def mark_approval_rolled_back(self, run_id: str) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                UPDATE approval_records
                SET rolled_back = 1, integration_status = 'rolled_back'
                WHERE id = (
                    SELECT id FROM approval_records
                    WHERE run_id = ?
                    ORDER BY decided_at DESC, id DESC
                    LIMIT 1
                )
                """,
                (run_id,),
            )
            await conn.commit()

    async def get_run(self, run_id: str) -> RunSnapshot | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT state_json FROM assessment_runs WHERE run_id = ?",
                (run_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            state = WorkflowState.model_validate_json(row["state_json"])
            changes_cursor = await conn.execute(
                "SELECT * FROM file_changes WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            )
            change_rows = await changes_cursor.fetchall()
            if change_rows:
                state.changes = [
                    FileChange(
                        path=c["path"],
                        issue_ids=json.loads(c["issue_ids_json"]),
                        summary=c["summary"],
                        before_sha256=c["before_sha256"],
                        after_sha256=c["after_sha256"],
                        additions=c["additions"],
                        deletions=c["deletions"],
                        diff=c["diff"],
                        original_content=c["original_content"],
                        modified_content=c["modified_content"],
                        verification_status=IssueVerificationStatus(
                            c["verification_status"]
                        )
                        if c["verification_status"]
                        else None,
                    )
                    for c in change_rows
                ]
            events_cursor = await conn.execute(
                "SELECT * FROM run_events WHERE run_id = ? ORDER BY sequence ASC",
                (run_id,),
            )
            event_rows = await events_cursor.fetchall()
        events = [
            RunEvent(
                sequence=e["sequence"],
                run_id=e["run_id"],
                stage=e["stage"],
                status=RunStatus(e["status"]),
                message=e["message"],
                at=_parse_dt(e["at"]) or utc_now(),
                payload=json.loads(e["payload_json"]),
            )
            for e in event_rows
        ]
        return RunSnapshot(state=state, events=events)

    async def get_file_changes(self, run_id: str) -> list[FileChange]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM file_changes WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            )
            rows = await cursor.fetchall()
        return [
            FileChange(
                path=row["path"],
                issue_ids=json.loads(row["issue_ids_json"]),
                summary=row["summary"],
                before_sha256=row["before_sha256"],
                after_sha256=row["after_sha256"],
                additions=row["additions"],
                deletions=row["deletions"],
                diff=row["diff"],
                original_content=row["original_content"],
                modified_content=row["modified_content"],
                verification_status=IssueVerificationStatus(row["verification_status"])
                if row["verification_status"]
                else None,
            )
            for row in rows
        ]

    async def list_runs(self, limit: int = 50, offset: int = 0) -> list[RunSummary]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT r.run_id, r.status, r.stage, r.orchestrator, r.target,
                       r.wcag_level, r.llm_provider, r.created_at, r.updated_at,
                       v.baseline_issue_count, v.fixed_issue_count,
                       v.remaining_issue_count, v.passed,
                       (SELECT COUNT(*) FROM findings f
                        WHERE f.run_id = r.run_id AND f.phase = 'baseline') AS baseline_findings,
                       (SELECT COUNT(*) FROM file_changes fc
                        WHERE fc.run_id = r.run_id) AS change_count
                FROM assessment_runs r
                LEFT JOIN verification_reports v ON v.run_id = r.run_id
                ORDER BY r.created_at DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            )
            rows = await cursor.fetchall()
        summaries: list[RunSummary] = []
        for row in rows:
            baseline = (
                row["baseline_issue_count"]
                if row["baseline_issue_count"] is not None
                else row["baseline_findings"]
            )
            fixed = row["fixed_issue_count"] or 0
            remaining = (
                row["remaining_issue_count"]
                if row["remaining_issue_count"] is not None
                else max(0, baseline - fixed)
            )
            summaries.append(
                RunSummary(
                    run_id=row["run_id"],
                    status=RunStatus(row["status"]),
                    stage=row["stage"],
                    orchestrator=row["orchestrator"] or "langgraph",
                    target=row["target"],
                    wcag_level=WcagLevel(row["wcag_level"]),
                    llm_provider=LlmProviderName(row["llm_provider"]),
                    baseline_issue_count=baseline,
                    fixed_issue_count=fixed,
                    remaining_issue_count=remaining,
                    changed_file_count=row["change_count"] or 0,
                    verification_passed=bool(row["passed"])
                    if row["passed"] is not None
                    else None,
                    created_at=_parse_dt(row["created_at"]) or utc_now(),
                    updated_at=_parse_dt(row["updated_at"]) or utc_now(),
                )
            )
        return summaries

    async def overview_metrics(self) -> OverviewMetrics:
        async with self._connect() as conn:
            runs_row = await (
                await conn.execute("SELECT COUNT(*) AS cnt FROM assessment_runs")
            ).fetchone()
            total_assessments = int(runs_row["cnt"]) if runs_row else 0

            sev_rows = await (
                await conn.execute(
                    """
                    SELECT severity, COUNT(*) AS cnt
                    FROM findings
                    WHERE phase = 'baseline'
                    GROUP BY severity
                    """
                )
            ).fetchall()
            sev_map = {row["severity"]: int(row["cnt"]) for row in sev_rows}
            breakdown = SeverityBreakdown(
                critical=sev_map.get("critical", 0),
                serious=sev_map.get("serious", 0),
                moderate=sev_map.get("moderate", 0),
                minor=sev_map.get("minor", 0),
                unknown=sev_map.get("unknown", 0),
            )
            total_issues = sum(
                (
                    breakdown.critical,
                    breakdown.serious,
                    breakdown.moderate,
                    breakdown.minor,
                    breakdown.unknown,
                )
            )

            ver_row = await (
                await conn.execute(
                    """
                    SELECT
                        COALESCE(SUM(fixed_issue_count), 0) AS fixed_sum,
                        COALESCE(SUM(remaining_issue_count), 0) AS rem_sum
                    FROM verification_reports
                    """
                )
            ).fetchone()
            verified_repairs = int(ver_row["fixed_sum"]) if ver_row else 0
            unresolved_issues = (
                int(ver_row["rem_sum"])
                if ver_row and ver_row["rem_sum"] is not None
                else max(0, total_issues - verified_repairs)
            )
            if total_issues > 0:
                progress = round((verified_repairs / total_issues) * 100.0, 1)
            else:
                progress = 100.0 if total_assessments > 0 else 0.0

            mon_row = await (
                await conn.execute(
                    "SELECT COUNT(*) AS cnt FROM monitoring_targets WHERE status = 'active'"
                )
            ).fetchone()
            alert_row = await (
                await conn.execute(
                    "SELECT COUNT(*) AS cnt FROM monitoring_alerts WHERE acknowledged = 0"
                )
            ).fetchone()
        return OverviewMetrics(
            total_assessments=total_assessments,
            total_issues=total_issues,
            severity_breakdown=breakdown,
            verified_repairs=verified_repairs,
            unresolved_issues=unresolved_issues,
            compliance_progress_pct=min(100.0, max(0.0, progress)),
            active_monitors=int(mon_row["cnt"]) if mon_row else 0,
            unacknowledged_alerts=int(alert_row["cnt"]) if alert_row else 0,
        )

    # ---- Continuous Monitoring Persistence ----

    async def create_monitoring_target(
        self, payload: MonitoringTargetCreate
    ) -> MonitoringTarget:
        now = utc_now()
        target_id = f"mon-{uuid.uuid4().hex[:12]}"
        next_scan = now
        routes = [
            r if r.startswith(("/", "http://", "https://")) else f"/{r}"
            for r in (payload.routes or ["/"])
        ]
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO monitoring_targets (
                    target_id, name, target, routes_json, wcag_level,
                    frequency_seconds, status, allow_private_network,
                    last_scan_at, next_scan_at, last_run_status, last_error,
                    consecutive_failures, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_id,
                    payload.name,
                    payload.target,
                    json.dumps(routes),
                    payload.wcag_level.value,
                    payload.frequency_seconds,
                    MonitoringStatus.ACTIVE.value,
                    1 if payload.allow_private_network else 0,
                    None,
                    _iso(next_scan),
                    None,
                    None,
                    0,
                    _iso(now),
                    _iso(now),
                ),
            )
            await conn.commit()
        target = await self.get_monitoring_target(target_id)
        assert target is not None
        return target

    async def get_monitoring_target(self, target_id: str) -> MonitoringTarget | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM monitoring_targets WHERE target_id = ?",
                (target_id,),
            )
            row = await cursor.fetchone()
        return self._row_to_target(row) if row else None

    async def list_monitoring_targets(self) -> list[MonitoringTarget]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM monitoring_targets ORDER BY created_at DESC"
            )
            rows = await cursor.fetchall()
        return [self._row_to_target(row) for row in rows]

    async def update_monitoring_target(
        self, target_id: str, patch: MonitoringTargetUpdate
    ) -> MonitoringTarget | None:
        current = await self.get_monitoring_target(target_id)
        if current is None:
            return None
        now = utc_now()
        name = patch.name if patch.name is not None else current.name
        routes = (
            [
                r if r.startswith(("/", "http://", "https://")) else f"/{r}"
                for r in patch.routes
            ]
            if patch.routes is not None
            else current.routes
        )
        wcag = patch.wcag_level if patch.wcag_level is not None else current.wcag_level
        freq = (
            patch.frequency_seconds
            if patch.frequency_seconds is not None
            else current.frequency_seconds
        )
        allow_private = (
            patch.allow_private_network
            if patch.allow_private_network is not None
            else current.allow_private_network
        )
        next_scan = (
            current.last_scan_at + timedelta(seconds=freq)
            if current.last_scan_at
            else now
        )
        async with self._connect() as conn:
            await conn.execute(
                """
                UPDATE monitoring_targets
                SET name = ?, routes_json = ?, wcag_level = ?,
                    frequency_seconds = ?, allow_private_network = ?,
                    next_scan_at = ?, updated_at = ?
                WHERE target_id = ?
                """,
                (
                    name,
                    json.dumps(routes),
                    wcag.value,
                    freq,
                    1 if allow_private else 0,
                    _iso(next_scan),
                    _iso(now),
                    target_id,
                ),
            )
            await conn.commit()
        return await self.get_monitoring_target(target_id)

    async def set_monitoring_status(
        self, target_id: str, status: MonitoringStatus
    ) -> MonitoringTarget | None:
        current = await self.get_monitoring_target(target_id)
        if current is None:
            return None
        now = utc_now()
        next_scan = now if status == MonitoringStatus.ACTIVE else None
        async with self._connect() as conn:
            await conn.execute(
                """
                UPDATE monitoring_targets
                SET status = ?, next_scan_at = ?, updated_at = ?
                WHERE target_id = ?
                """,
                (
                    status.value,
                    _iso(next_scan) if next_scan else _iso(current.next_scan_at),
                    _iso(now),
                    target_id,
                ),
            )
            await conn.commit()
        return await self.get_monitoring_target(target_id)

    async def list_due_monitoring_targets(
        self, now: datetime | None = None
    ) -> list[MonitoringTarget]:
        ref = _iso(now or utc_now())
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM monitoring_targets
                WHERE status = 'active'
                  AND (next_scan_at IS NULL OR next_scan_at <= ?)
                ORDER BY next_scan_at ASC
                """,
                (ref,),
            )
            rows = await cursor.fetchall()
        return [self._row_to_target(row) for row in rows]

    async def update_monitoring_after_scan(
        self,
        target_id: str,
        *,
        last_scan_at: datetime,
        next_scan_at: datetime,
        run_status: str,
        last_error: str | None,
        consecutive_failures: int,
    ) -> None:
        now = utc_now()
        async with self._connect() as conn:
            await conn.execute(
                """
                UPDATE monitoring_targets
                SET last_scan_at = ?, next_scan_at = ?, last_run_status = ?,
                    last_error = ?, consecutive_failures = ?, updated_at = ?
                WHERE target_id = ?
                """,
                (
                    _iso(last_scan_at),
                    _iso(next_scan_at),
                    run_status,
                    redact_text(last_error, limit=1000) if last_error else None,
                    consecutive_failures,
                    _iso(now),
                    target_id,
                ),
            )
            await conn.commit()

    async def save_monitoring_execution(self, execution: MonitoringExecution) -> None:
        sev = execution.severity_breakdown
        cmp = execution.comparison
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO monitoring_executions (
                    execution_id, target_id, status, started_at, completed_at,
                    total_issues, critical_count, serious_count, moderate_count,
                    minor_count, new_issue_ids_json, resolved_issue_ids_json,
                    recurring_issue_ids_json, persistent_issue_ids_json,
                    severity_escalated_ids_json, regressed_after_repair_ids_json,
                    issues_json, comparison_json, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(execution_id) DO UPDATE SET
                    status = excluded.status,
                    completed_at = excluded.completed_at,
                    total_issues = excluded.total_issues,
                    critical_count = excluded.critical_count,
                    serious_count = excluded.serious_count,
                    moderate_count = excluded.moderate_count,
                    minor_count = excluded.minor_count,
                    new_issue_ids_json = excluded.new_issue_ids_json,
                    resolved_issue_ids_json = excluded.resolved_issue_ids_json,
                    recurring_issue_ids_json = excluded.recurring_issue_ids_json,
                    persistent_issue_ids_json = excluded.persistent_issue_ids_json,
                    severity_escalated_ids_json = excluded.severity_escalated_ids_json,
                    regressed_after_repair_ids_json = excluded.regressed_after_repair_ids_json,
                    issues_json = excluded.issues_json,
                    comparison_json = excluded.comparison_json,
                    error = excluded.error
                """,
                (
                    execution.execution_id,
                    execution.target_id,
                    execution.status,
                    _iso(execution.started_at),
                    _iso(execution.completed_at),
                    execution.total_issues,
                    sev.critical,
                    sev.serious,
                    sev.moderate,
                    sev.minor,
                    json.dumps(cmp.new_issue_ids),
                    json.dumps(cmp.resolved_issue_ids),
                    json.dumps(cmp.recurring_issue_ids),
                    json.dumps(cmp.persistent_issue_ids),
                    json.dumps(cmp.severity_escalated_ids),
                    json.dumps(cmp.regressed_after_repair_ids),
                    json.dumps([i.model_dump(mode="json") for i in execution.issues]),
                    json.dumps(cmp.model_dump(mode="json")),
                    redact_text(execution.error, limit=2000) if execution.error else None,
                ),
            )
            await conn.commit()

    async def list_monitoring_executions(
        self, target_id: str, limit: int = 50
    ) -> list[MonitoringExecution]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM monitoring_executions
                WHERE target_id = ?
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (target_id, limit),
            )
            rows = await cursor.fetchall()
        return [self._row_to_execution(row) for row in rows]

    async def save_monitoring_alerts(self, alerts: list[MonitoringAlert]) -> None:
        if not alerts:
            return
        async with self._connect() as conn:
            for alert in alerts:
                await conn.execute(
                    """
                    INSERT INTO monitoring_alerts (
                        alert_id, target_id, execution_id, alert_type,
                        severity, title, message, issue_ids_json,
                        acknowledged, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        alert.alert_id,
                        alert.target_id,
                        alert.execution_id,
                        alert.alert_type,
                        alert.severity.value,
                        alert.title,
                        redact_text(alert.message, limit=2000),
                        json.dumps(alert.issue_ids),
                        1 if alert.acknowledged else 0,
                        _iso(alert.created_at),
                    ),
                )
            await conn.commit()

    async def list_monitoring_alerts(
        self,
        target_id: str | None = None,
        limit: int = 100,
    ) -> list[MonitoringAlert]:
        async with self._connect() as conn:
            if target_id:
                cursor = await conn.execute(
                    """
                    SELECT * FROM monitoring_alerts
                    WHERE target_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (target_id, limit),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT * FROM monitoring_alerts
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
            rows = await cursor.fetchall()
        return [self._row_to_alert(row) for row in rows]

    async def acknowledge_alert(self, alert_id: str) -> MonitoringAlert | None:
        async with self._connect() as conn:
            await conn.execute(
                "UPDATE monitoring_alerts SET acknowledged = 1 WHERE alert_id = ?",
                (alert_id,),
            )
            await conn.commit()
            cursor = await conn.execute(
                "SELECT * FROM monitoring_alerts WHERE alert_id = ?",
                (alert_id,),
            )
            row = await cursor.fetchone()
        return self._row_to_alert(row) if row else None

    async def get_known_repaired_issue_ids(self, target: str) -> set[str]:
        """Return issue IDs previously marked fixed in completed/approved runs for target."""
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT f.issue_id
                FROM findings f
                JOIN assessment_runs r ON r.run_id = f.run_id
                WHERE r.target = ?
                  AND f.phase = 'baseline'
                  AND (f.status = ? OR f.verification_status = ?)
                """,
                (
                    target,
                    FixStatus.FIXED.value,
                    IssueVerificationStatus.REPAIRED_AND_VERIFIED.value,
                ),
            )
            rows = await cursor.fetchall()
        return {row["issue_id"] for row in rows}

    @staticmethod
    def _row_to_target(row: aiosqlite.Row) -> MonitoringTarget:
        return MonitoringTarget(
            target_id=row["target_id"],
            name=row["name"],
            target=row["target"],
            routes=json.loads(row["routes_json"]),
            wcag_level=WcagLevel(row["wcag_level"]),
            frequency_seconds=int(row["frequency_seconds"]),
            status=MonitoringStatus(row["status"]),
            allow_private_network=bool(row["allow_private_network"]),
            last_scan_at=_parse_dt(row["last_scan_at"]),
            next_scan_at=_parse_dt(row["next_scan_at"]),
            last_run_status=row["last_run_status"],
            last_error=row["last_error"],
            consecutive_failures=int(row["consecutive_failures"]),
            created_at=_parse_dt(row["created_at"]) or utc_now(),
            updated_at=_parse_dt(row["updated_at"]) or utc_now(),
        )

    @staticmethod
    def _row_to_execution(row: aiosqlite.Row) -> MonitoringExecution:
        issues = [
            AccessibilityIssue.model_validate(item)
            for item in json.loads(row["issues_json"])
        ]
        comparison = MonitoringComparison.model_validate(
            json.loads(row["comparison_json"])
        )
        return MonitoringExecution(
            execution_id=row["execution_id"],
            target_id=row["target_id"],
            status=row["status"],
            started_at=_parse_dt(row["started_at"]) or utc_now(),
            completed_at=_parse_dt(row["completed_at"]),
            total_issues=int(row["total_issues"]),
            severity_breakdown=SeverityBreakdown(
                critical=int(row["critical_count"]),
                serious=int(row["serious_count"]),
                moderate=int(row["moderate_count"]),
                minor=int(row["minor_count"]),
                unknown=max(
                    0,
                    int(row["total_issues"])
                    - (
                        int(row["critical_count"])
                        + int(row["serious_count"])
                        + int(row["moderate_count"])
                        + int(row["minor_count"])
                    ),
                ),
            ),
            comparison=comparison,
            issues=issues,
            error=row["error"],
        )

    @staticmethod
    def _row_to_alert(row: aiosqlite.Row) -> MonitoringAlert:
        return MonitoringAlert(
            alert_id=row["alert_id"],
            target_id=row["target_id"],
            execution_id=row["execution_id"],
            alert_type=row["alert_type"],
            severity=Severity(row["severity"]),
            title=row["title"],
            message=row["message"],
            issue_ids=json.loads(row["issue_ids_json"]),
            acknowledged=bool(row["acknowledged"]),
            created_at=_parse_dt(row["created_at"]) or utc_now(),
        )


db = AccessPilotDatabase()


def get_db() -> AccessPilotDatabase:
    return db
