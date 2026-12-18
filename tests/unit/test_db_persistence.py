from __future__ import annotations

from pathlib import Path

import pytest

from app.db import AccessPilotDatabase
from app.schemas import (
    AccessibilityIssue,
    AccessPilotRequest,
    ApprovalDecision,
    ApprovalRecord,
    FileChange,
    FixStatus,
    IssueVerificationStatus,
    RepairAction,
    RepairPlan,
    RiskLevel,
    RunEvent,
    RunStatus,
    Severity,
    SourceLocation,
    SourceMapping,
    VerificationReport,
    WorkflowState,
)


@pytest.mark.asyncio
async def test_sqlite_persists_and_recovers_full_run_across_restarts(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "accesspilot.db"
    db1 = AccessPilotDatabase(db_path)
    await db1.initialize()

    issue = AccessibilityIssue(
        id="a11y-1",
        rule_id="image-alt",
        title="Images must have alternate text",
        severity=Severity.CRITICAL,
        wcag_references=["1.1.1"],
        page_url="http://127.0.0.1:8000/",
        route="/",
        selector="img.hero",
        explanation="Image lacks alt attribute.",
        root_cause="Missing alt attribute on hero image.",
        suggested_fix="Add meaningful alt text.",
        source_locations=[
            SourceLocation(path="index.html", line=37, snippet="<img src='hero.svg'>", confidence=0.95)
        ],
        status=FixStatus.FIXED,
        verification_status=IssueVerificationStatus.REPAIRED_AND_VERIFIED,
    )
    change = FileChange(
        path="index.html",
        issue_ids=["a11y-1"],
        summary="image-alt",
        before_sha256="before123",
        after_sha256="after456",
        additions=1,
        deletions=1,
        diff="--- a/index.html\n+++ b/index.html\n-<img>\n+<img alt='Hero'>\n",
        original_content="<html><img src='hero.svg'></html>",
        modified_content="<html><img alt='Hero' src='hero.svg'></html>",
        verification_status=IssueVerificationStatus.REPAIRED_AND_VERIFIED,
    )
    state = WorkflowState(
        run_id="run-persist-1",
        request=AccessPilotRequest(target="sample://vulnerable-app", demo_mode=True),
        status=RunStatus.WAITING_FOR_APPROVAL,
        stage="human_approval",
        orchestrator="langgraph",
        issues=[issue],
        mappings=[
            SourceMapping(
                issue_id="a11y-1",
                candidates=issue.source_locations,
                selected_path="index.html",
                confidence=0.95,
            )
        ],
        repair_plan=RepairPlan(
            summary="Apply 1 repair.",
            actions=[
                RepairAction(
                    id="act-1",
                    issue_ids=["a11y-1"],
                    file_path="index.html",
                    strategy="Add alt",
                    rationale="Deterministic",
                    change_kind="html",
                    risk=RiskLevel.LOW,
                    confidence=0.95,
                    expected_result="Fixed",
                )
            ],
        ),
        changes=[change],
        verification=VerificationReport(
            baseline_issue_count=1,
            fixed_issue_count=1,
            remaining_issue_count=0,
            current_issue_count=0,
            fixed_issue_ids=["a11y-1"],
            scan_evidence_valid=True,
            passed=True,
            summary="1 fixed",
            diff_sha256="diffhash123",
        ),
    )
    events = [
        RunEvent(
            sequence=1,
            run_id="run-persist-1",
            stage="intake",
            status=RunStatus.RUNNING,
            message="Started",
        )
    ]
    await db1.save_run(state, events)
    await db1.record_approval(
        "run-persist-1",
        ApprovalRecord(
            decision=ApprovalDecision.APPROVE,
            diff_sha256="diffhash123",
            verification_fingerprint="vf1",
            publication_fingerprint="pf1",
            integration_mode="dry_run",
            integration_status="recorded",
            reviewer_note="Looks good",
        ),
    )

    # Simulate server restart with a brand-new database instance.
    db2 = AccessPilotDatabase(db_path)
    loaded = await db2.get_run("run-persist-1")
    assert loaded is not None
    assert loaded.state.run_id == "run-persist-1"
    assert loaded.state.orchestrator == "langgraph"
    assert loaded.state.issues[0].verification_status == IssueVerificationStatus.REPAIRED_AND_VERIFIED
    assert loaded.state.changes[0].original_content == "<html><img src='hero.svg'></html>"
    assert loaded.state.changes[0].modified_content == "<html><img alt='Hero' src='hero.svg'></html>"
    assert len(loaded.events) == 1

    runs = await db2.list_runs()
    assert len(runs) == 1
    assert runs[0].fixed_issue_count == 1

    approvals = await db2.list_approvals("run-persist-1")
    assert len(approvals) == 1
    assert approvals[0].reviewer_note == "Looks good"

    overview = await db2.overview_metrics()
    assert overview.total_assessments == 1
    assert overview.total_issues == 1
    assert overview.severity_breakdown.critical == 1
    assert overview.verified_repairs == 1
    assert overview.compliance_progress_pct == 100.0
