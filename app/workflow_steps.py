"""Framework-agnostic business steps shared by LangGraph and Google ADK."""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from app.providers import LLMConfig, create_llm_model
from app.schemas import (
    AccessibilityIssue,
    AccessPilotRequest,
    AgentExecutionStep,
    ApprovalDecision,
    ApprovalRecord,
    FinalReport,
    FixStatus,
    IssueVerificationStatus,
    PatchProposal,
    PreviewInfo,
    PullRequestDraft,
    RepairAction,
    RepairPlan,
    RiskLevel,
    RunStatus,
    SourceLocation,
    WorkflowMessage,
    WorkflowState,
    utc_now,
)
from app.services.app_runner import local_app_runner
from app.services.framework import detect_framework
from app.services.git_service import git_service
from app.services.guidance import load_repository_guidance
from app.services.integration import local_integration_service
from app.services.mapper import source_mapper
from app.services.normalize import issue_set_fingerprint, normalize_scan_results
from app.services.previews import preview_service
from app.services.repair import changes_fingerprint, repair_engine
from app.services.routes import discover_routes
from app.services.safety import redact_text, safe_path, validate_editable_path
from app.services.scanner import accessibility_scanner
from app.services.verification import verification_fingerprint, verification_service
from app.services.workspace import workspace_manager
from app.settings import get_settings
from app.specialists import (
    create_auditor_agent,
    create_investigator_agent,
    create_planner_agent,
    create_pr_writer_agent,
    create_repairer_agent,
    create_verifier_agent,
)
from app.specialists.schemas import (
    AuditedIssue,
    AuditorOutput,
    CheckAssessment,
    InvestigatorOutput,
    IssueSourceMapping,
    PlannedChangeGroup,
    PlannerOutput,
    RepairerOutput,
    SourceCandidate,
    VerifierOutput,
)
from app.specialists.schemas import (
    PullRequestDraft as SpecialistPullRequestDraft,
)

logger = logging.getLogger("accesspilot.workflow")

_ROOT_CAUSES: dict[str, str] = {
    "html-has-lang": "The root <html> element is missing a valid lang attribute for screen-reader speech synthesis.",
    "document-title": "The document <head> lacks a descriptive <title> element.",
    "image-alt": "An <img> element is missing an alt attribute describing its content or marking it decorative.",
    "label": "A form input lacks a programmatically associated <label>, aria-label, or aria-labelledby.",
    "label-title-only": "A form control relies only on title or placeholder text instead of a visible associated label.",
    "heading-order": "Heading levels skip hierarchy levels (for example h1 directly to h3).",
    "button-name": "A button lacks an accessible text label.",
    "link-name": "A link lacks descriptive accessible text.",
    "color-contrast": "Foreground text and background color combination does not meet WCAG contrast thresholds.",
    "landmark-one-main": "Page content lacks a primary <main> landmark.",
    "region": "Visible page sections are placed outside semantic landmark regions.",
    "non-semantic-interactive": "A generic <div> or <span> carries interactive behavior instead of a native <button> or <a>.",
    "focus-visible": "Focus outlines are suppressed or lack sufficient contrast when navigating by keyboard.",
    "accessible-error-message": "Form validation error feedback is not linked via aria-describedby or announced via a live region.",
}


@dataclass
class StepResult:
    state: WorkflowState
    route: str | None = None


def coerce_state(value: WorkflowState | dict[str, Any]) -> WorkflowState:
    return (
        value
        if isinstance(value, WorkflowState)
        else WorkflowState.model_validate(value)
    )


def is_managed_loopback_app(state: WorkflowState) -> bool:
    """Return whether this run started the resolved loopback app itself."""
    if not (
        state.app_url
        and state.workspace()
        and state.request.allow_local_execution
        and state.request.app_url is None
    ):
        return False
    parsed = urlsplit(state.app_url)
    return parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1"}


def is_trusted_crawl_target(state: WorkflowState) -> bool:
    return (
        state.request.demo_mode
        or state.request.target == "sample://vulnerable-app"
        or is_managed_loopback_app(state)
    )


def allow_private_scan(state: WorkflowState) -> bool:
    return (
        is_trusted_crawl_target(state) or get_settings().allow_private_network_targets
    )


def record_stage(
    state: WorkflowState,
    *,
    stage: str,
    message: str,
    agent_name: str | None = None,
    step_status: str = "completed",
    progress: int | None = None,
    status: RunStatus | None = None,
    level: str = "info",
) -> WorkflowState:
    state.stage = stage
    if status is not None:
        state.status = status
    state.updated_at = utc_now()
    state.messages.append(WorkflowMessage(level=level, stage=stage, text=message))
    if agent_name:
        computed_progress = progress if progress is not None else _stage_progress(stage)
        existing = next(
            (s for s in state.agent_steps if s.agent_name == agent_name and s.stage == stage),
            None,
        )
        if existing:
            existing.status = step_status  # type: ignore[assignment]
            existing.progress = computed_progress
            existing.output_summary = message[:400]
            existing.updated_at = state.updated_at
        else:
            state.agent_steps.append(
                AgentExecutionStep(
                    agent_name=agent_name,
                    stage=stage,
                    status=step_status,  # type: ignore[arg-type]
                    progress=computed_progress,
                    output_summary=message[:400],
                    updated_at=state.updated_at,
                )
            )
    return state


def _stage_progress(stage: str) -> int:
    table = {
        "intake": 5,
        "repository_loader": 12,
        "framework_detector": 18,
        "local_app_runner": 24,
        "route_discovery": 30,
        "accessibility_scan": 40,
        "issue_normalization": 46,
        "accessibility_auditor": 52,
        "source_mapping": 58,
        "codebase_investigator": 64,
        "repairability_check": 68,
        "repair_planner": 74,
        "code_repair_agent": 78,
        "patch_validation": 82,
        "verification_scan": 88,
        "verification_agent": 90,
        "regression_check": 92,
        "preview": 94,
        "pr_writer": 96,
        "human_approval": 97,
        "revision_guard": 72,
        "pull_request": 99,
        "final_report": 100,
    }
    return table.get(stage, 50)


def step_intake(
    request: AccessPilotRequest | dict[str, Any],
    *,
    run_id: str,
    orchestrator: str = "langgraph",
    existing_state: WorkflowState | None = None,
) -> StepResult:
    req = (
        request
        if isinstance(request, AccessPilotRequest)
        else AccessPilotRequest.model_validate(request)
    )
    settings = get_settings()
    if req.allow_local_execution and not settings.enable_local_execution:
        raise ValueError("Local application execution is disabled by server policy")
    if req.allow_dependency_install and not settings.enable_dependency_install:
        raise ValueError("Dependency installation is disabled by server policy")
    if req.execute_pull_request and not settings.enable_remote_mutations:
        raise ValueError("Remote repository mutation is disabled by server policy")
    if req.max_repair_rounds > settings.max_repair_rounds:
        raise ValueError("Requested repair rounds exceed the server policy limit")

    if existing_state is not None:
        state = existing_state
        state.request = req
        state.status = RunStatus.RUNNING
        state.orchestrator = orchestrator  # type: ignore[assignment]
    else:
        state = WorkflowState(
            run_id=run_id,
            request=req,
            status=RunStatus.RUNNING,
            orchestrator=orchestrator,  # type: ignore[assignment]
        )
    record_stage(
        state,
        stage="intake",
        message="Input validated; beginning an isolated accessibility run.",
        agent_name="Intake & Policy Validator",
    )
    return StepResult(state=state)


async def step_repository_loader(state: WorkflowState) -> StepResult:
    target, workspace = await workspace_manager.prepare(state.request, state.run_id)
    state.target = target
    state.workspace_path = str(workspace) if workspace else None
    record_stage(
        state,
        stage="repository_loader",
        message=(
            "Created an isolated source copy."
            if workspace
            else "No source was provided; this run will remain scan-only."
        ),
        agent_name="Workspace Isolation Agent",
    )
    return StepResult(state=state)


def step_framework_detector(state: WorkflowState) -> StepResult:
    state.framework = detect_framework(state.workspace()) if state.workspace() else None
    state.repository_guidance = load_repository_guidance(state.workspace())
    detail = state.framework.kind.value if state.framework else "remote URL"
    record_stage(
        state,
        stage="framework_detector",
        message=(
            f"Framework detection completed: {detail}; "
            f"loaded {len(state.repository_guidance)} repository guidance file(s)."
        ),
        agent_name="Framework & Guidance Detector",
    )
    return StepResult(state=state)


async def step_local_app_runner(state: WorkflowState) -> StepResult:
    if not state.target:
        raise RuntimeError("Repository loader did not resolve a target")
    state.app_url = await local_app_runner.resolve_or_start(
        run_id=state.run_id,
        request=state.request,
        target=state.target,
        framework=state.framework,
        workspace=state.workspace(),
    )
    if state.app_url:
        record_stage(
            state,
            stage="local_app_runner",
            message=f"Rendered application is available at {state.app_url}.",
            agent_name="Runtime Runner Agent",
        )
        return StepResult(state=state, route="scan")
    record_stage(
        state,
        stage="local_app_runner",
        message="The application could not be rendered; producing a source-only report.",
        agent_name="Runtime Runner Agent",
        step_status="skipped",
    )
    return StepResult(state=state, route="report")


def step_route_discovery(state: WorkflowState) -> StepResult:
    if not state.app_url:
        record_stage(
            state,
            stage="route_discovery",
            message="No rendered URL is available.",
            agent_name="Route Discovery Agent",
            step_status="skipped",
        )
        return StepResult(state=state, route="report")
    state.pages = discover_routes(
        state.request,
        state.framework,
        state.workspace(),
        state.app_url,
        limit=get_settings().max_routes,
        allow_network_crawl=is_trusted_crawl_target(state),
    )
    record_stage(
        state,
        stage="route_discovery",
        message=f"Discovered {len(state.pages)} route(s) for scanning.",
        agent_name="Route Discovery Agent",
    )
    return StepResult(state=state, route="scan")


async def step_accessibility_scan(state: WorkflowState) -> StepResult:
    state.baseline_scans = await accessibility_scanner.scan(
        state.pages,
        run_id=state.run_id,
        phase="baseline",
        workspace=state.workspace(),
        wcag_level=state.request.wcag_level,
        allow_private_network=allow_private_scan(state),
    )
    scan_errors = [scan.error for scan in state.baseline_scans if scan.error]
    if len(state.baseline_scans) != len(state.pages) or scan_errors:
        raise RuntimeError(
            f"Baseline evidence failed for {len(scan_errors) or 1} route(s)."
        )
    record_stage(
        state,
        stage="accessibility_scan",
        message=f"Baseline scanning completed for {len(state.baseline_scans)} page(s).",
        agent_name="Accessibility Scanning Agent",
    )
    return StepResult(state=state)


def step_issue_normalization(state: WorkflowState) -> StepResult:
    state.issues = normalize_scan_results(state.baseline_scans)
    for issue in state.issues:
        if not issue.root_cause:
            issue.root_cause = _ROOT_CAUSES.get(issue.rule_id, issue.explanation)
    fingerprint = issue_set_fingerprint(state.issues)
    state.issue_fingerprints.append(fingerprint)
    record_stage(
        state,
        stage="issue_normalization",
        message=f"Normalized {len(state.issues)} distinct accessibility issue(s).",
        agent_name="Issue Normalization Engine",
    )
    return StepResult(state=state)


def _issue_for_specialist(
    issue: AccessibilityIssue,
    *,
    include: set[str] | None = None,
) -> dict[str, Any]:
    data = issue.model_dump(mode="json", include=include)
    for key in ("dom_snippet", "explanation", "suggested_fix", "root_cause"):
        if isinstance(data.get(key), str):
            data[key] = redact_text(data[key], limit=4_000)
    return data


def _mapping_for_specialist(mapping) -> dict[str, Any]:
    data = mapping.model_dump(mode="json")
    for candidate in data.get("candidates", []):
        snippet = candidate.get("snippet")
        if isinstance(snippet, str):
            candidate["snippet"] = redact_text(snippet, limit=1_000)
    return data


def build_auditor_input(state: WorkflowState) -> dict[str, Any]:
    return {
        "wcag_level": state.request.wcag_level.value,
        "issues": [
            _issue_for_specialist(
                issue,
                include={
                    "id",
                    "rule_id",
                    "title",
                    "severity",
                    "wcag_references",
                    "page_url",
                    "route",
                    "selector",
                    "dom_snippet",
                    "explanation",
                    "suggested_fix",
                    "confidence",
                    "tags",
                },
            )
            for issue in state.issues
        ],
    }


def merge_auditor_output(state: WorkflowState, raw_output: dict[str, Any]) -> StepResult:
    output = AuditorOutput.model_validate(raw_output)
    by_id = {issue.id: issue for issue in state.issues}
    for audited in output.issues:
        issue = by_id.get(audited.issue_id)
        if not issue:
            continue
        issue.title = audited.title
        issue.explanation = audited.explanation
        issue.root_cause = audited.affected_user_experience or issue.root_cause
        issue.suggested_fix = audited.suggested_fix_strategy
        issue.confidence = min(issue.confidence, audited.confidence)
    for caveat in output.caveats:
        state.messages.append(
            WorkflowMessage(level="warning", stage="accessibility_auditor", text=caveat)
        )
    record_stage(
        state,
        stage="accessibility_auditor",
        message="Accessibility Diagnosis Agent analyzed deterministic findings and root causes.",
        agent_name="Accessibility Diagnosis Agent",
    )
    return StepResult(state=state)


def step_source_mapping(state: WorkflowState) -> StepResult:
    current = state.verification_issues or state.issues
    if state.workspace():
        state.mappings = source_mapper.map_issues(state.workspace(), current)
    else:
        state.mappings = []
    record_stage(
        state,
        stage="source_mapping",
        message=f"Mapped {sum(bool(mapping.selected_path) for mapping in state.mappings)} issue(s) to source candidates.",
        agent_name="Source Code Mapper",
    )
    return StepResult(state=state)


def build_investigator_input(state: WorkflowState) -> dict[str, Any]:
    return {
        "framework": state.framework.model_dump(mode="json")
        if state.framework
        else None,
        "issues": [
            _issue_for_specialist(
                issue,
                include={"id", "rule_id", "route", "selector", "dom_snippet"},
            )
            for issue in (state.verification_issues or state.issues)
        ],
        "deterministic_mappings": [
            _mapping_for_specialist(mapping) for mapping in state.mappings
        ],
        "repository_guidance": state.repository_guidance,
    }


def merge_investigator_output(
    state: WorkflowState, raw_output: dict[str, Any]
) -> StepResult:
    output = InvestigatorOutput.model_validate(raw_output)
    workspace = state.workspace()
    mapping_by_id = {mapping.issue_id: mapping for mapping in state.mappings}
    current = state.verification_issues or state.issues
    issue_by_id = {issue.id: issue for issue in current}
    if workspace:
        for proposed in output.mappings:
            mapping = mapping_by_id.get(proposed.issue_id)
            if not mapping:
                continue
            for candidate in proposed.candidates:
                if candidate.confidence < 0.6:
                    continue
                try:
                    path = safe_path(workspace, candidate.path, must_exist=True)
                except Exception:
                    continue
                if not path.is_file():
                    continue
                relative = path.relative_to(workspace).as_posix()
                if any(item.path == relative for item in mapping.candidates):
                    continue
                mapping.candidates.append(
                    SourceLocation(
                        path=relative,
                        snippet=candidate.evidence[:500],
                        confidence=candidate.confidence,
                    )
                )
            mapping.candidates.sort(key=lambda value: value.confidence, reverse=True)
            if mapping.candidates and mapping.candidates[0].confidence >= 0.6:
                mapping.selected_path = mapping.candidates[0].path
                mapping.confidence = mapping.candidates[0].confidence
            else:
                mapping.selected_path = None
                mapping.confidence = 0.0
            if proposed.issue_id in issue_by_id:
                issue_by_id[proposed.issue_id].source_locations = mapping.candidates
    record_stage(
        state,
        stage="codebase_investigator",
        message="Codebase Investigator ranked source evidence without expanding the workspace boundary.",
        agent_name="Codebase Investigation Agent",
    )
    return StepResult(state=state)


def step_repairability_check(state: WorkflowState) -> StepResult:
    if not state.issues:
        record_stage(
            state,
            stage="repairability_check",
            message="No scanner findings require repair.",
            agent_name="Repairability Guard",
        )
        return StepResult(state=state, route="report")
    if not state.workspace():
        state.unresolved_issue_ids = [issue.id for issue in state.issues]
        for issue in state.issues:
            issue.verification_status = (
                IssueVerificationStatus.NOT_AUTOMATICALLY_REPAIRABLE
            )
        record_stage(
            state,
            stage="repairability_check",
            message="Source is unavailable, so findings remain report-only.",
            agent_name="Repairability Guard",
        )
        return StepResult(state=state, route="report")
    record_stage(
        state,
        stage="repairability_check",
        message="Source and mapped findings are available for repair planning.",
        agent_name="Repairability Guard",
    )
    return StepResult(state=state, route="repair")


def build_planner_input(state: WorkflowState) -> dict[str, Any]:
    return {
        "framework": state.framework.model_dump(mode="json")
        if state.framework
        else None,
        "issues": [
            _issue_for_specialist(issue)
            for issue in (state.verification_issues or state.issues)
        ],
        "mappings": [_mapping_for_specialist(mapping) for mapping in state.mappings],
        "repository_guidance": state.repository_guidance,
        "repair_round": state.repair_round,
        "max_repair_rounds": state.request.max_repair_rounds,
        "reviewer_note": state.revision_feedback,
    }


def apply_planner_stop_policy(
    plan: RepairPlan,
    output: PlannerOutput,
    *,
    known_issue_ids: set[str],
) -> RepairPlan:
    """Resolve contradictory planner output without weakening policy boundaries."""
    if not output.stop_reason:
        return plan
    if not output.change_groups:
        return plan.model_copy(
            update={
                "actions": [],
                "unresolved_issue_ids": sorted(known_issue_ids),
                "summary": (
                    f"Planner stopped safely; {len(known_issue_ids)} issue(s) "
                    "require human review."
                ),
            }
        )

    actions = [action for action in plan.actions if action.automatic]
    covered_issue_ids = {
        issue_id for action in actions for issue_id in action.issue_ids
    }
    unresolved_issue_ids = sorted(
        set(plan.unresolved_issue_ids) | (known_issue_ids - covered_issue_ids)
    )
    return plan.model_copy(
        update={
            "actions": actions,
            "unresolved_issue_ids": unresolved_issue_ids,
            "summary": (
                f"Apply {len(actions)} policy-constrained repair group(s); "
                f"leave {len(unresolved_issue_ids)} issue(s) for human review."
            ),
        }
    )


def _planner_change_kind(path: Path, *, test_update: bool) -> str | None:
    relative_parts = {part.lower() for part in path.parts}
    test_like = test_update or bool(
        relative_parts.intersection({"test", "tests", "__tests__"})
        or ".test." in path.name.lower()
        or ".spec." in path.name.lower()
    )
    if test_like:
        return "test"
    return {
        ".html": "html",
        ".htm": "html",
        ".css": "css",
        ".scss": "css",
        ".jsx": "jsx",
        ".tsx": "tsx",
        ".js": "routing",
        ".ts": "routing",
        ".vue": "html",
        ".svelte": "html",
        ".py": "routing",
    }.get(path.suffix.lower())


def reconcile_planner_output(
    deterministic: RepairPlan,
    output: PlannerOutput,
    *,
    known_issue_ids: set[str],
    workspace: Path,
) -> RepairPlan:
    """Use agent grouping/order while retaining deterministic path ownership."""
    unresolved = set(deterministic.unresolved_issue_ids)
    unresolved.update(
        issue_id
        for issue_id in output.unresolved_issue_ids
        if issue_id in known_issue_ids
    )
    groups_by_id = {group.group_id: group for group in output.change_groups}
    ordered_ids = [
        group_id for group_id in output.execution_order if group_id in groups_by_id
    ]
    ordered_ids.extend(
        group_id for group_id in groups_by_id if group_id not in ordered_ids
    )
    consumed: set[str] = set()
    approved_paths: set[str] = set()
    actions: list[RepairAction] = []
    for group_id in ordered_ids:
        group = groups_by_id[group_id]
        group_issues = {
            issue_id
            for issue_id in group.issue_ids
            if issue_id in known_issue_ids and issue_id not in unresolved
        }
        candidates = [
            action
            for action in deterministic.actions
            if action.id not in consumed
            and group_issues.intersection(action.issue_ids)
            and (not group.files or action.file_path in group.files)
        ]
        by_file: dict[tuple[str, str], list[RepairAction]] = {}
        for action in candidates:
            by_file.setdefault((action.file_path, action.change_kind), []).append(
                action
            )
        for index, ((file_path, change_kind), grouped) in enumerate(by_file.items()):
            consumed.update(action.id for action in grouped)
            issue_ids = sorted(
                {
                    issue_id
                    for action in grouped
                    for issue_id in action.issue_ids
                    if issue_id not in unresolved
                }
            )
            actions.append(
                RepairAction(
                    id=f"{group_id}-{index + 1}",
                    issue_ids=issue_ids,
                    file_path=file_path,
                    strategy=group.strategy or grouped[0].strategy,
                    rationale=(
                        "Agent-grouped change constrained to deterministic source mappings."
                    ),
                    change_kind=change_kind,
                    risk=RiskLevel(group.risk),
                    confidence=min(action.confidence for action in grouped),
                    expected_result="Resolve the grouped scanner findings without unrelated edits.",
                    automatic=True,
                )
            )
            approved_paths.add(file_path)
        group_issue_ids = sorted(group_issues)
        for relative in dict.fromkeys([*group.files, *group.test_updates]):
            if relative in approved_paths or not group_issue_ids:
                continue
            try:
                path = validate_editable_path(workspace, relative)
            except (OSError, RuntimeError, ValueError):
                continue
            kind = _planner_change_kind(
                path,
                test_update=relative in group.test_updates,
            )
            if kind is None:
                continue
            approved_paths.add(relative)
            actions.append(
                RepairAction(
                    id=f"{group_id}-proposal-{len(actions) + 1}",
                    issue_ids=group_issue_ids,
                    file_path=relative,
                    strategy=group.strategy,
                    rationale=(
                        "Planner-authorized existing file; requires a validated "
                        "repairer unified diff."
                    ),
                    change_kind=kind,
                    risk=RiskLevel(group.risk),
                    confidence=0.5,
                    expected_result="Add the focused related source or test update.",
                    automatic=False,
                )
            )
    actions.extend(
        action
        for action in deterministic.actions
        if action.id not in consumed and not unresolved.intersection(action.issue_ids)
    )
    overall_risk = (
        RiskLevel.HIGH
        if any(action.risk == RiskLevel.HIGH for action in actions)
        else RiskLevel.MEDIUM
        if any(action.risk == RiskLevel.MEDIUM for action in actions)
        else RiskLevel.LOW
    )
    return RepairPlan(
        summary=(
            f"Apply {len(actions)} ordered, policy-constrained repair group(s); "
            f"leave {len(unresolved)} issue(s) for human review."
        ),
        actions=actions,
        unresolved_issue_ids=sorted(unresolved),
        overall_risk=overall_risk,
        generated_by="repair-planner-agent + deterministic-policy",
    )


def merge_planner_output(state: WorkflowState, raw_output: dict[str, Any]) -> StepResult:
    output = PlannerOutput.model_validate(raw_output)
    current = state.verification_issues or state.issues
    known_issue_ids = {issue.id for issue in current}
    if not state.workspace():
        raise RuntimeError("Repair planning requires a workspace")
    deterministic_plan = repair_engine.plan(state.workspace(), current, state.mappings)
    state.repair_plan = reconcile_planner_output(
        deterministic_plan,
        output,
        known_issue_ids=known_issue_ids,
        workspace=state.workspace(),
    )
    state.repair_plan.generated_by = "repair-planner-agent + deterministic-policy"
    state.revision_feedback = None
    if output.stop_reason:
        state.messages.append(
            WorkflowMessage(
                level="warning", stage="repair_planner", text=output.stop_reason
            )
        )
        contradictory = bool(output.change_groups)
        state.repair_plan = apply_planner_stop_policy(
            state.repair_plan,
            output,
            known_issue_ids=known_issue_ids,
        )
        if contradictory and state.repair_plan.actions:
            state.messages.append(
                WorkflowMessage(
                    level="warning",
                    stage="repair_planner",
                    text=(
                        "Planner returned repair groups with a stop reason; "
                        "AccessPilot retained only deterministic-policy-backed actions."
                    ),
                )
            )
    state.unresolved_issue_ids = sorted(
        set(state.repair_plan.unresolved_issue_ids + output.unresolved_issue_ids)
    )
    unresolved = set(state.unresolved_issue_ids)
    for issue in current:
        if issue.id in unresolved:
            issue.status = FixStatus.UNRESOLVED
    record_stage(
        state,
        stage="repair_planner",
        message=state.repair_plan.summary,
        agent_name="Repair Planning Agent",
    )
    return StepResult(state=state)


def build_repairer_input(state: WorkflowState) -> dict[str, Any]:
    workspace = state.workspace()
    source_files: list[dict[str, str]] = []
    remaining = 120_000
    if workspace and state.repair_plan:
        for relative in dict.fromkeys(
            action.file_path for action in state.repair_plan.actions
        ):
            if remaining <= 0:
                break
            try:
                path = validate_editable_path(workspace, relative)
                text = path.read_text(encoding="utf-8")[: min(40_000, remaining)]
            except (OSError, UnicodeDecodeError, RuntimeError, ValueError):
                continue
            text = redact_text(text)
            source_files.append({"path": relative, "content": text})
            remaining -= len(text)
    return {
        "repair_plan": state.repair_plan.model_dump(mode="json")
        if state.repair_plan
        else None,
        "source_files": source_files,
        "repository_guidance": state.repository_guidance,
    }


def merge_repairer_output(state: WorkflowState, raw_output: dict[str, Any]) -> StepResult:
    output = RepairerOutput.model_validate(raw_output)
    allowed_by_path: dict[str, set[str]] = {}
    for action in state.repair_plan.actions if state.repair_plan else []:
        allowed_by_path.setdefault(action.file_path, set()).update(action.issue_ids)
    proposals: list[PatchProposal] = []
    for edit in output.edits:
        allowed_issue_ids = allowed_by_path.get(edit.path, set())
        if not edit.issue_ids or not set(edit.issue_ids) <= allowed_issue_ids:
            state.messages.append(
                WorkflowMessage(
                    level="warning",
                    stage="code_repair_agent",
                    text=f"Ignored an out-of-plan patch proposal for {edit.path}.",
                )
            )
            continue
        proposals.append(PatchProposal.model_validate(edit.model_dump()))
    state.patch_proposals = proposals
    state.unresolved_issue_ids = sorted(
        set(state.unresolved_issue_ids + output.skipped_issue_ids)
    )
    for warning in output.warnings:
        state.messages.append(
            WorkflowMessage(level="warning", stage="code_repair_agent", text=warning)
        )
    record_stage(
        state,
        stage="code_repair_agent",
        message=(
            f"Code Repair Agent proposed {len(output.edits)} patch(es); "
            f"{len(proposals)} passed plan-bound validation."
        ),
        agent_name="Automatic Code Repair Agent",
    )
    return StepResult(state=state)


def step_patch_validation(state: WorkflowState) -> StepResult:
    if not state.workspace() or not state.repair_plan:
        record_stage(
            state,
            stage="patch_validation",
            message="No safe repair plan is available.",
            agent_name="Patch Validation Guard",
            step_status="skipped",
        )
        return StepResult(state=state, route="report")
    git_service.ensure_local_branch(state.workspace(), state.request.branch_name)
    current = state.verification_issues or state.issues
    new_changes = repair_engine.apply(
        state.workspace(),
        state.repair_plan,
        current,
        state.patch_proposals,
    )
    state.repair_round += 1
    if new_changes:
        by_path = {change.path: change for change in state.changes}
        for change in new_changes:
            previous = by_path.get(change.path)
            if previous:
                change = change.model_copy(
                    update={
                        "issue_ids": sorted(set(previous.issue_ids + change.issue_ids)),
                        "summary": "; ".join(
                            dict.fromkeys(
                                part
                                for part in (
                                    *previous.summary.split("; "),
                                    *change.summary.split("; "),
                                )
                                if part
                            )
                        ),
                        "before_sha256": previous.before_sha256,
                        "original_content": previous.original_content
                        if previous.original_content is not None
                        else change.original_content,
                        "additions": previous.additions + change.additions,
                        "deletions": previous.deletions + change.deletions,
                        "diff": f"{previous.diff.rstrip()}\n{change.diff.lstrip()}",
                    }
                )
            by_path[change.path] = change
        state.changes = list(by_path.values())
        fingerprint = changes_fingerprint(state.changes)
        state.diff_fingerprints.append(fingerprint)
        record_stage(
            state,
            stage="patch_validation",
            message=f"Applied and hash-validated {len(new_changes)} source file change(s).",
            agent_name="Patch Validation Guard",
        )
        return StepResult(state=state, route="verify")
    record_stage(
        state,
        stage="patch_validation",
        message="No supported source edit changed the working copy.",
        agent_name="Patch Validation Guard",
        step_status="skipped",
    )
    return StepResult(state=state, route="report")


def _verification_pages(state: WorkflowState):
    workspace = state.workspace()
    if (
        state.request.demo_mode or state.request.target == "sample://vulnerable-app"
    ) and workspace:
        pages = []
        for page in state.pages:
            relative = page.route.lstrip("/") or "index.html"
            candidate = workspace / relative
            if candidate.is_dir():
                candidate /= "index.html"
            if not candidate.exists():
                candidate = workspace / "index.html"
            pages.append(page.model_copy(update={"url": candidate.resolve().as_uri()}))
        return pages
    return state.pages


async def step_verification_scan(state: WorkflowState) -> StepResult:
    if (
        state.target
        and state.workspace()
        and state.request.allow_local_execution
        and not (
            state.request.demo_mode or state.request.target == "sample://vulnerable-app"
        )
    ):
        state.app_url = await local_app_runner.resolve_or_start(
            run_id=state.run_id,
            request=state.request,
            target=state.target,
            framework=state.framework,
            workspace=state.workspace(),
        )
        if state.app_url:
            state.pages = discover_routes(
                state.request,
                state.framework,
                state.workspace(),
                state.app_url,
                limit=get_settings().max_routes,
                allow_network_crawl=is_trusted_crawl_target(state),
            )
    state.verification_scans = await accessibility_scanner.scan(
        _verification_pages(state),
        run_id=state.run_id,
        phase=f"verification-{state.repair_round}",
        workspace=state.workspace(),
        wcag_level=state.request.wcag_level,
        allow_private_network=allow_private_scan(state),
    )
    state.verification_issues = normalize_scan_results(state.verification_scans)
    checks = await verification_service.run_checks(
        state.workspace(),
        state.framework,
        allow_execution=state.request.allow_local_execution,
        allow_install=state.request.allow_dependency_install,
    )
    state.verification = verification_service.compare(
        state.issues,
        state.verification_issues,
        state.changes,
        checks,
        scan_evidence_valid=(
            len(state.verification_scans) == len(state.pages)
            and all(not scan.error for scan in state.verification_scans)
        ),
        scan_errors=[
            scan.error or "Missing verification result"
            for scan in state.verification_scans
            if scan.error
        ],
    )
    record_stage(
        state,
        stage="verification_scan",
        message=state.verification.summary,
        agent_name="Verification Scan Runner",
    )
    return StepResult(state=state)


def build_verifier_input(state: WorkflowState) -> dict[str, Any]:
    return {
        "verification": state.verification.model_dump(mode="json")
        if state.verification
        else None,
        "changes": [
            {
                **change.model_dump(
                    mode="json",
                    exclude={"diff", "original_content", "modified_content"},
                ),
                "diff": redact_text(change.diff, limit=20_000),
            }
            for change in state.changes
        ],
    }


def merge_verifier_output(state: WorkflowState, raw_output: dict[str, Any]) -> StepResult:
    output = VerifierOutput.model_validate(raw_output)
    if not state.verification:
        raise RuntimeError("Deterministic verification is unavailable")
    if set(output.regression_issue_ids) - set(state.verification.regression_issue_ids):
        state.messages.append(
            WorkflowMessage(
                level="warning",
                stage="verification_agent",
                text="Verifier suggested regressions that deterministic fingerprints did not confirm.",
            )
        )
    record_stage(
        state,
        stage="verification_agent",
        message=f"Verification Agent verdict: {output.verdict}. {output.summary}",
        agent_name="Verification & Regression Agent",
    )
    return StepResult(state=state)


def step_regression_check(state: WorkflowState) -> StepResult:
    if not state.verification:
        record_stage(
            state,
            stage="regression_check",
            message="Verification evidence is missing.",
            agent_name="Regression Check Guard",
        )
        return StepResult(state=state, route="report")
    current_fingerprint = issue_set_fingerprint(state.verification_issues)
    previous = state.issue_fingerprints[-1] if state.issue_fingerprints else None
    repeated_diff = len(state.diff_fingerprints) != len(set(state.diff_fingerprints))
    no_progress = current_fingerprint == previous or repeated_diff
    state.issue_fingerprints.append(current_fingerprint)
    if (
        not state.verification.passed
        and not no_progress
        and state.repair_round < state.request.max_repair_rounds
        and (
            state.verification.remaining_issue_ids
            or state.verification.regression_issue_ids
        )
    ):
        record_stage(
            state,
            stage="regression_check",
            message="Verification did not improve enough; returning to bounded repair planning.",
            agent_name="Regression Check Guard",
        )
        return StepResult(state=state, route="retry")
    if no_progress and not state.verification.passed:
        state.messages.append(
            WorkflowMessage(
                level="warning",
                stage="regression_check",
                text="The same issue/diff fingerprint repeated; the repair loop was stopped.",
            )
        )
    record_stage(
        state,
        stage="regression_check",
        message="Verification is ready for human review.",
        agent_name="Regression Check Guard",
    )
    return StepResult(state=state, route="review")


def step_preview(state: WorkflowState) -> StepResult:
    base_url = os.getenv("ACCESSPILOT_PUBLIC_BASE_URL", "http://127.0.0.1:8000")
    state.preview = preview_service.build(state, base_url)
    record_stage(
        state,
        stage="preview",
        message="Before/after screenshots, issue counts, and preview links are ready.",
        agent_name="Before/After Preview Builder",
    )
    return StepResult(state=state)


def build_pr_writer_input(state: WorkflowState) -> dict[str, Any]:
    return {
        "branch_name": state.request.branch_name,
        "draft": state.request.draft_pull_request,
        "issues": [
            issue.model_dump(
                mode="json",
                include={"id", "title", "wcag_references", "route", "status"},
            )
            for issue in state.issues
        ],
        "changes": [
            change.model_dump(
                mode="json",
                exclude={"diff", "original_content", "modified_content"},
            )
            for change in state.changes
        ],
        "verification": state.verification.model_dump(mode="json")
        if state.verification
        else None,
    }


def merge_pr_writer_output(
    state: WorkflowState, raw_output: dict[str, Any]
) -> StepResult:
    output = SpecialistPullRequestDraft.model_validate(raw_output)
    deterministic = git_service.build_pr_draft(state)
    proposed_title = redact_text(output.title, limit=120).strip()
    safe_title = (
        proposed_title
        if proposed_title == output.title.strip() and "\n" not in proposed_title
        else deterministic.title
    )
    state.pr_draft = PullRequestDraft(
        title=safe_title or deterministic.title,
        body=deterministic.body,
        branch_name=state.request.branch_name,
        base_branch=deterministic.base_branch,
        commit_message=deterministic.commit_message,
        draft=state.request.draft_pull_request,
        remote_url=deterministic.remote_url,
    )
    record_stage(
        state,
        stage="pr_writer",
        message="PR Agent prepared commit and pull-request text for review; nothing was pushed.",
        agent_name="PR Drafting Agent",
    )
    return StepResult(state=state)


def build_approval_record(
    state: WorkflowState, response: dict[str, Any]
) -> tuple[WorkflowState, str]:
    if isinstance(response, dict) and isinstance(response.get("result"), dict):
        response = response["result"]
    response = response if isinstance(response, dict) else {"decision": "reject"}
    try:
        decision = ApprovalDecision(str(response.get("decision", "reject")).lower())
    except ValueError:
        decision = ApprovalDecision.REJECT
    expected = str(response.get("expected_diff_sha256", ""))
    if not state.verification or expected != state.verification.diff_sha256:
        decision = ApprovalDecision.REJECT
        state.messages.append(
            WorkflowMessage(
                level="error",
                stage="human_approval",
                text="Approval was rejected because the expected diff hash did not match.",
            )
        )
    elif decision == ApprovalDecision.APPROVE and not state.verification.passed:
        decision = ApprovalDecision.REJECT
        state.messages.append(
            WorkflowMessage(
                level="error",
                stage="human_approval",
                text="Approval was rejected because deterministic verification did not pass.",
            )
        )

    integrate_local = bool(response.get("integrate_local_source", False))
    if decision != ApprovalDecision.APPROVE:
        integration_mode = None
        integration_status = None
    elif state.request.execute_pull_request and get_settings().enable_remote_mutations:
        integration_mode = "remote_pr"
        integration_status = "pending"
    elif integrate_local:
        integration_mode = "local_source"
        integration_status = "pending"
    else:
        integration_mode = "dry_run"
        integration_status = "recorded"

    state.approval = ApprovalRecord(
        decision=decision,
        diff_sha256=state.verification.diff_sha256 if state.verification else "",
        approved_head=git_service.head_sha(state.workspace())
        if state.workspace()
        else None,
        verification_fingerprint=verification_fingerprint(state.verification)
        if state.verification
        else "",
        publication_fingerprint=git_service.publication_fingerprint(state),
        reviewer_note=response.get("reviewer_note"),
        integration_mode=integration_mode,
        integration_status=integration_status,
    )
    status = {
        ApprovalDecision.APPROVE: RunStatus.APPROVED,
        ApprovalDecision.REJECT: RunStatus.REJECTED,
        ApprovalDecision.REVISE: RunStatus.RUNNING,
    }[decision]
    record_stage(
        state,
        stage="human_approval",
        message=f"Human review decision recorded: {decision.value}.",
        agent_name="Human Approval Gate",
        status=status,
    )
    return state, decision.value


def step_revision_guard(state: WorkflowState) -> StepResult:
    if not state.approval or state.approval.decision != ApprovalDecision.REVISE:
        record_stage(
            state,
            stage="revision_guard",
            message="Revision routing lacked a matching human decision.",
            agent_name="Revision Guard",
            status=RunStatus.STOPPED,
        )
        return StepResult(state=state, route="report")
    note = state.approval.reviewer_note
    if state.repair_round >= state.request.max_repair_rounds:
        record_stage(
            state,
            stage="revision_guard",
            message="The bounded repair-round limit was reached; no further revision was run.",
            agent_name="Revision Guard",
            status=RunStatus.STOPPED,
        )
        return StepResult(state=state, route="report")
    state.approval = None
    state.revision_feedback = note
    state.pr_draft = None
    state.preview = PreviewInfo()
    state.pull_request_url = None
    state.patch_proposals = []
    state.messages.append(
        WorkflowMessage(
            stage="revision_guard",
            text=f"Reviewer requested a bounded revision: {note or 'no note supplied'}",
        )
    )
    record_stage(
        state,
        stage="revision_guard",
        message="Approval-derived state was invalidated before replanning.",
        agent_name="Revision Guard",
        status=RunStatus.RUNNING,
    )
    return StepResult(state=state, route="repair")


def step_pull_request(state: WorkflowState) -> StepResult:
    if not state.approval or state.approval.decision != ApprovalDecision.APPROVE:
        raise RuntimeError("Pull-request node reached without approval")
    if state.request.execute_pull_request and get_settings().enable_remote_mutations:
        state.pull_request_url = git_service.execute_pull_request(state, state.approval)
        state.approval = state.approval.model_copy(
            update={
                "integration_mode": "remote_pr",
                "integration_status": "published",
            }
        )
        message = f"Pull request created: {state.pull_request_url}"
    elif state.approval.integration_mode == "local_source":
        state.approval = local_integration_service.integrate(state, state.approval)
        message = (
            "Approved changes were backed up and safely integrated into the authorized "
            "local source directory."
        )
    else:
        state.approval = state.approval.model_copy(
            update={
                "integration_mode": "dry_run",
                "integration_status": "recorded",
            }
        )
        message = (
            "Approval recorded; push/PR execution remained disabled for this dry run."
        )
    record_stage(
        state,
        stage="pull_request",
        message=message,
        agent_name="Approved Integration Agent",
    )
    return StepResult(state=state)


async def step_final_report(state: WorkflowState) -> tuple[WorkflowState, FinalReport]:
    await local_app_runner.supervisor.stop(state.run_id)
    if state.status not in {RunStatus.REJECTED, RunStatus.FAILED, RunStatus.STOPPED}:
        state.status = RunStatus.COMPLETED
    limitations = [
        "Automated scans do not replace screen-reader and usability testing.",
        "Subjective alternative text and complex keyboard interactions require human review.",
    ]
    if not state.target or not state.target.source_available:
        limitations.append(
            "No source was available, so AccessPilot did not apply repairs."
        )
    record_stage(
        state,
        stage="final_report",
        message=(
            f"AccessPilot completed run {state.run_id}: "
            f"{len(state.issues)} original issue(s), {len(state.changes)} changed file(s)."
        ),
        agent_name="Final Reporting Agent",
        status=state.status,
    )
    report = FinalReport(
        run_id=state.run_id,
        status=state.status,
        target=state.request.target,
        framework=state.framework,
        original_issues=state.issues,
        applied_changes=state.changes,
        remaining_issue_ids=(
            state.verification.remaining_issue_ids
            if state.verification
            else state.unresolved_issue_ids
        ),
        verification=state.verification,
        preview=state.preview,
        pr_draft=state.pr_draft,
        approval=state.approval,
        limitations=limitations,
    )
    return state, report


def fallback_auditor_output(state: WorkflowState) -> dict[str, Any]:
    return AuditorOutput(
        issues=[
            AuditedIssue(
                issue_id=issue.id,
                title=issue.title,
                severity=issue.severity.value,
                wcag_references=issue.wcag_references,
                affected_user_experience=issue.root_cause or issue.explanation,
                explanation=issue.explanation,
                suggested_fix_strategy=issue.suggested_fix,
                confidence=issue.confidence,
                evidence_sufficient=True,
            )
            for issue in state.issues
        ],
        caveats=[
            "Deterministic specialist fallback was used; no LLM interpretation was added."
        ],
    ).model_dump(mode="json")


def fallback_investigator_output(state: WorkflowState) -> dict[str, Any]:
    return InvestigatorOutput(
        mappings=[
            IssueSourceMapping(
                issue_id=mapping.issue_id,
                candidates=[
                    SourceCandidate(
                        path=candidate.path,
                        symbol_or_region=candidate.snippet or "source match",
                        evidence=candidate.snippet or "deterministic source match",
                        confidence=candidate.confidence,
                    )
                    for candidate in mapping.candidates
                ],
                change_types=["html"],
                unresolved_reason=""
                if mapping.candidates
                else "No deterministic match.",
            )
            for mapping in state.mappings
        ],
        caveats=[],
    ).model_dump(mode="json")


def fallback_planner_output(state: WorkflowState) -> dict[str, Any]:
    if not state.workspace():
        return PlannerOutput(
            change_groups=[],
            execution_order=[],
            unresolved_issue_ids=[issue.id for issue in state.issues],
            stop_reason="No source workspace is available.",
        ).model_dump(mode="json")
    plan = repair_engine.plan(
        state.workspace(),
        state.verification_issues or state.issues,
        state.mappings,
    )
    groups = [
        PlannedChangeGroup(
            group_id=f"group-{action.id}",
            issue_ids=action.issue_ids,
            files=[action.file_path],
            strategy=action.strategy,
            test_updates=[],
            risk=action.risk.value,
            dependencies=[],
        )
        for action in plan.actions
    ]
    return PlannerOutput(
        change_groups=groups,
        execution_order=[group.group_id for group in groups],
        unresolved_issue_ids=plan.unresolved_issue_ids,
        stop_reason="",
    ).model_dump(mode="json")


def fallback_repairer_output(state: WorkflowState) -> dict[str, Any]:
    del state
    return RepairerOutput(
        edits=[],
        skipped_issue_ids=[],
        warnings=[
            "Deterministic repair fallback is active; policy-owned patch functions will apply supported changes."
        ],
    ).model_dump(mode="json")


def fallback_verifier_output(state: WorkflowState) -> dict[str, Any]:
    report = state.verification
    return VerifierOutput(
        resolved_issue_ids=report.fixed_issue_ids if report else [],
        remaining_issue_ids=report.remaining_issue_ids if report else [],
        regression_issue_ids=report.regression_issue_ids if report else [],
        checks=[
            CheckAssessment(
                name=" ".join(check.argv),
                status=(
                    "skipped"
                    if check.skipped_reason
                    else ("passed" if check.exit_code == 0 else "failed")
                ),
                evidence=check.skipped_reason or check.stderr or check.stdout,
            )
            for check in (report.checks if report else [])
        ],
        verdict="pass" if report and report.passed else "stop",
        summary=report.summary if report else "Verification is unavailable.",
    ).model_dump(mode="json")


def fallback_pr_writer_output(state: WorkflowState) -> dict[str, Any]:
    draft = git_service.build_pr_draft(state)
    return SpecialistPullRequestDraft(
        branch_name=draft.branch_name,
        commit_message=draft.commit_message,
        title=draft.title,
        body=draft.body,
        wcag_references=sorted(
            {reference for issue in state.issues for reference in issue.wcag_references}
        ),
        tests_run=[
            " ".join(check.argv)
            for check in (state.verification.checks if state.verification else [])
        ],
        remaining_issues=state.verification.remaining_issue_ids
        if state.verification
        else [],
        ready_for_human_review=bool(state.verification),
        warnings=[],
    ).model_dump(mode="json")


_SPECIALIST_FACTORIES = {
    "auditor": create_auditor_agent,
    "investigator": create_investigator_agent,
    "planner": create_planner_agent,
    "repairer": create_repairer_agent,
    "verifier": create_verifier_agent,
    "pr_writer": create_pr_writer_agent,
}

_FALLBACK_DISPATCH = {
    "auditor": fallback_auditor_output,
    "investigator": fallback_investigator_output,
    "planner": fallback_planner_output,
    "repairer": fallback_repairer_output,
    "verifier": fallback_verifier_output,
    "pr_writer": fallback_pr_writer_output,
}


async def invoke_specialist(
    role: str,
    *,
    payload: dict[str, Any],
    state: WorkflowState,
    llm_config: LLMConfig | None,
    deterministic: bool,
) -> dict[str, Any]:
    """Run a specialist via deterministic fallback or the shared ADK LlmAgent."""
    if deterministic:
        return _FALLBACK_DISPATCH[role](state)

    model = create_llm_model(llm_config)
    agent = _SPECIALIST_FACTORIES[role](model)
    session_service = InMemorySessionService()
    session_id = f"{state.run_id}-{role}-{uuid.uuid4().hex[:8]}"
    await session_service.create_session(
        app_name="accesspilot_specialist",
        user_id="orchestrator",
        session_id=session_id,
        state={"workflow_state": {"run_id": state.run_id}},
    )
    runner = Runner(
        agent=agent,
        app_name="accesspilot_specialist",
        session_service=session_service,
    )
    message = types.Content(
        role="user",
        parts=[types.Part.from_text(text=json.dumps(payload))],
    )
    final_output: dict[str, Any] | None = None
    async for event in runner.run_async(
        user_id="orchestrator",
        session_id=session_id,
        new_message=message,
    ):
        if isinstance(event.output, dict):
            final_output = event.output
        elif event.content and event.content.parts:
            text = "".join(p.text for p in event.content.parts if p.text).strip()
            if text.startswith("{"):
                try:
                    final_output = json.loads(text)
                except json.JSONDecodeError:
                    pass
    if final_output is None:
        logger.warning(
            "Specialist %s returned no structured output; using deterministic fallback.",
            role,
        )
        return _FALLBACK_DISPATCH[role](state)
    return final_output
