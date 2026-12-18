from __future__ import annotations

from pathlib import Path

import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from app.langgraph_workflow import build_langgraph_workflow
from app.schemas import (
    AccessPilotRequest,
    ApprovalDecision,
    ApprovalRecord,
    FileChange,
    FixStatus,
    IssueVerificationStatus,
    PageScanResult,
    PageTarget,
    ResolvedTarget,
    RunStatus,
    Severity,
    TargetKind,
    VerificationReport,
    WorkflowState,
)
from app.services.integration import LocalIntegrationService
from app.services.verification import verification_fingerprint
from app.settings import AccessPilotSettings
from app.workflow_steps import (
    step_issue_normalization,
    step_repairability_check,
)


def test_shared_steps_handle_source_unavailable_and_root_cause() -> None:
    state = WorkflowState(
        run_id="shared-1",
        request=AccessPilotRequest(target="https://example.com"),
        pages=[PageTarget(route="/", url="https://example.com/")],
        baseline_scans=[
            PageScanResult(
                url="https://example.com/",
                route="/",
                violations=[
                    {
                        "id": "html-has-lang",
                        "impact": "serious",
                        "tags": ["wcag2a", "wcag311"],
                        "help": "html element must have a lang attribute",
                        "nodes": [{"html": "<html>", "target": ["html"]}],
                    }
                ],
            )
        ],
    )
    norm = step_issue_normalization(state)
    assert len(norm.state.issues) == 1
    assert norm.state.issues[0].root_cause

    guard = step_repairability_check(norm.state)
    assert guard.route == "report"
    assert guard.state.issues[0].verification_status == (
        IssueVerificationStatus.NOT_AUTOMATICALLY_REPAIRABLE
    )


@pytest.mark.asyncio
async def test_langgraph_checkpoint_interrupt_and_resume_across_restarts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkpoint_db = tmp_path / "checkpoints.db"
    repo_dir = tmp_path / "local-site"
    repo_dir.mkdir()
    (repo_dir / "index.html").write_text(
        "<!doctype html><html><head><title>Test</title></head>"
        "<body><h1>Hello</h1><img src='hero.png'></body></html>\n",
        encoding="utf-8",
        newline="\n",
    )

    monkeypatch.setenv("ACCESSPILOT_ALLOWED_SOURCE_ROOTS", str(tmp_path))
    monkeypatch.setenv("ACCESSPILOT_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("ACCESSPILOT_BACKUP_ROOT", str(tmp_path / "backups"))
    monkeypatch.setenv("ACCESSPILOT_ALLOW_PRIVATE_NETWORK_TARGETS", "true")
    from app.settings import get_settings

    get_settings.cache_clear()

    async def fake_scan(pages, *, run_id, phase, workspace=None, wcag_level=None, allow_private_network=False):
        del run_id, wcag_level, allow_private_network
        html = (workspace / "index.html").read_text(encoding="utf-8") if workspace else ""
        violations = []
        if 'lang="' not in html:
            violations.append(
                {
                    "id": "html-has-lang",
                    "impact": "serious",
                    "tags": ["wcag2a", "wcag311"],
                    "help": "html element must have a lang attribute",
                    "nodes": [{"html": "<html>", "target": ["html"]}],
                }
            )
        if 'alt="' not in html:
            violations.append(
                {
                    "id": "image-alt",
                    "impact": "critical",
                    "tags": ["wcag2a", "wcag111"],
                    "help": "Images must have alternate text",
                    "nodes": [{"html": "<img src='hero.png'>", "target": ["img"]}],
                }
            )
        return [
            PageScanResult(
                url=pages[0].url,
                route=pages[0].route,
                violations=violations,
            )
        ]

    from app.services.scanner import accessibility_scanner

    monkeypatch.setattr(accessibility_scanner, "scan", fake_scan)

    req = AccessPilotRequest(
        target=str(repo_dir),
        app_url="http://127.0.0.1:9999/",
        routes=["/"],
        scan_depth=0,
        llm_provider="deterministic",
    )
    config = {"configurable": {"thread_id": "lg-run-1"}, "recursion_limit": 100}

    # Run 1: executes up to human_approval interrupt and persists checkpoint.
    async with AsyncSqliteSaver.from_conn_string(str(checkpoint_db)) as cp1:
        graph1 = build_langgraph_workflow(
            deterministic_specialists=True, checkpointer=cp1
        )
        last_chunk = None
        async for chunk in graph1.astream(
            {"run_id": "lg-run-1", "request": req.model_dump(mode="json")},
            config=config,
            stream_mode="values",
        ):
            last_chunk = chunk
        assert last_chunk is not None
        assert "__interrupt__" in last_chunk
        paused_state = WorkflowState.model_validate(last_chunk["workflow_state"])
        assert paused_state.status == RunStatus.WAITING_FOR_APPROVAL
        assert paused_state.verification is not None
        assert paused_state.verification.passed is True
        assert paused_state.verification.fixed_issue_count == 2
        assert all(
            i.verification_status == IssueVerificationStatus.REPAIRED_AND_VERIFIED
            for i in paused_state.issues
        )
        diff_hash = paused_state.verification.diff_sha256

    # Run 2: fresh graph & checkpointer instance simulates server restart + approval resume.
    async with AsyncSqliteSaver.from_conn_string(str(checkpoint_db)) as cp2:
        graph2 = build_langgraph_workflow(
            deterministic_specialists=True, checkpointer=cp2
        )
        final_chunk = None
        async for chunk in graph2.astream(
            Command(
                resume={
                    "decision": "approve",
                    "expected_diff_sha256": diff_hash,
                    "integrate_local_source": True,
                    "reviewer_note": "Verified and approved",
                }
            ),
            config=config,
            stream_mode="values",
        ):
            final_chunk = chunk
        assert final_chunk is not None
        done_state = WorkflowState.model_validate(final_chunk["workflow_state"])
        assert done_state.status == RunStatus.COMPLETED
        assert done_state.approval is not None
        assert done_state.approval.decision == ApprovalDecision.APPROVE
        assert done_state.approval.integration_mode == "local_source"
        assert done_state.approval.rollback_available is True

    # Verify original local directory now has repaired HTML and rollback restores it.
    updated_html = (repo_dir / "index.html").read_text(encoding="utf-8")
    assert 'lang="en"' in updated_html
    assert "alt=" in updated_html

    settings = AccessPilotSettings(
        allowed_source_roots=str(tmp_path),
        backup_root=tmp_path / "backups",
    )
    rolled_back = LocalIntegrationService(settings).rollback(done_state)
    assert rolled_back.rolled_back is True
    restored_html = (repo_dir / "index.html").read_text(encoding="utf-8")
    assert 'lang="en"' not in restored_html
    get_settings.cache_clear()
