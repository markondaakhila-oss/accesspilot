"""AccessPilot's ADK 2 compatibility graph delegating to shared workflow steps."""

from __future__ import annotations

from typing import Any

from google.adk.agents.context import Context
from google.adk.events import Event, EventActions, RequestInput
from google.adk.workflow import FunctionNode, RetryConfig, Workflow
from google.genai import types

from app.providers import LLMConfig, create_llm_model
from app.schemas import AccessPilotRequest, FinalReport, RunStatus, WorkflowState
from app.specialists import create_specialist_agents
from app.workflow_steps import (
    allow_private_scan as _allow_private_scan,
)
from app.workflow_steps import (
    apply_planner_stop_policy as _apply_planner_stop_policy,
)
from app.workflow_steps import (
    build_approval_record,
    build_auditor_input,
    build_investigator_input,
    build_planner_input,
    build_pr_writer_input,
    build_repairer_input,
    build_verifier_input,
    coerce_state,
    fallback_auditor_output,
    fallback_investigator_output,
    fallback_planner_output,
    fallback_pr_writer_output,
    fallback_repairer_output,
    fallback_verifier_output,
    merge_auditor_output,
    merge_investigator_output,
    merge_planner_output,
    merge_pr_writer_output,
    merge_repairer_output,
    merge_verifier_output,
    step_accessibility_scan,
    step_final_report,
    step_framework_detector,
    step_intake,
    step_issue_normalization,
    step_local_app_runner,
    step_patch_validation,
    step_preview,
    step_pull_request,
    step_regression_check,
    step_repairability_check,
    step_repository_loader,
    step_revision_guard,
    step_route_discovery,
    step_source_mapping,
    step_verification_scan,
)
from app.workflow_steps import (
    is_managed_loopback_app as _is_managed_loopback_app,
)
from app.workflow_steps import (
    is_trusted_crawl_target as _is_trusted_crawl_target,
)
from app.workflow_steps import (
    record_stage,
)
from app.services.app_runner import local_app_runner


def _state_from_context(ctx: Context) -> WorkflowState:
    value = ctx.state.get("workflow_state")
    if not value:
        raise RuntimeError("Workflow state is unavailable")
    return coerce_state(value)


def _event(
    state: WorkflowState,
    *,
    route: str | None = None,
) -> Event:
    data = state.model_dump(mode="json")
    actions = EventActions(route=route)
    actions.state_delta["workflow_state"] = data
    return Event(output=data, actions=actions)


def _state_event_only(state: WorkflowState) -> Event:
    actions = EventActions()
    actions.state_delta["workflow_state"] = state.model_dump(mode="json")
    return Event(actions=actions)


def intake_node(ctx: Context, node_input: AccessPilotRequest | dict[str, Any]) -> Event:
    result = step_intake(node_input, run_id=ctx.session.id, orchestrator="adk")
    return _event(result.state, route=result.route)


async def repository_loader_node(node_input: dict[str, Any]) -> Event:
    result = await step_repository_loader(coerce_state(node_input))
    return _event(result.state, route=result.route)


def framework_detector_node(node_input: dict[str, Any]) -> Event:
    result = step_framework_detector(coerce_state(node_input))
    return _event(result.state, route=result.route)


async def local_app_runner_node(node_input: dict[str, Any]) -> Event:
    result = await step_local_app_runner(coerce_state(node_input))
    return _event(result.state, route=result.route)


def route_discovery_node(node_input: dict[str, Any]) -> Event:
    result = step_route_discovery(coerce_state(node_input))
    route = result.route if result.route == "report" else None
    return _event(result.state, route=route)


async def accessibility_scan_node(node_input: dict[str, Any]) -> Event:
    result = await step_accessibility_scan(coerce_state(node_input))
    return _event(result.state, route=result.route)


def issue_normalization_node(node_input: dict[str, Any]) -> Event:
    result = step_issue_normalization(coerce_state(node_input))
    return _event(result.state, route=result.route)


def auditor_input_node(node_input: dict[str, Any]) -> dict[str, Any]:
    return build_auditor_input(coerce_state(node_input))


def investigator_input_node(node_input: dict[str, Any]) -> dict[str, Any]:
    return build_investigator_input(coerce_state(node_input))


def planner_input_node(node_input: dict[str, Any]) -> dict[str, Any]:
    return build_planner_input(coerce_state(node_input))


def repairer_input_node(node_input: dict[str, Any]) -> dict[str, Any]:
    return build_repairer_input(coerce_state(node_input))


def verifier_input_node(node_input: dict[str, Any]) -> dict[str, Any]:
    return build_verifier_input(coerce_state(node_input))


def pr_writer_input_node(node_input: dict[str, Any]) -> dict[str, Any]:
    return build_pr_writer_input(coerce_state(node_input))


def source_mapping_node(node_input: dict[str, Any]) -> Event:
    result = step_source_mapping(coerce_state(node_input))
    return _event(result.state, route=result.route)


def merge_auditor_node(ctx: Context, node_input: dict[str, Any]) -> Event:
    result = merge_auditor_output(_state_from_context(ctx), node_input)
    return _event(result.state, route=result.route)


def merge_investigator_node(ctx: Context, node_input: dict[str, Any]) -> Event:
    result = merge_investigator_output(_state_from_context(ctx), node_input)
    return _event(result.state, route=result.route)


def repairability_router_node(node_input: dict[str, Any]) -> Event:
    result = step_repairability_check(coerce_state(node_input))
    return _event(result.state, route=result.route)


def merge_planner_node(ctx: Context, node_input: dict[str, Any]) -> Event:
    result = merge_planner_output(_state_from_context(ctx), node_input)
    return _event(result.state, route=result.route)


def merge_repairer_node(ctx: Context, node_input: dict[str, Any]) -> Event:
    result = merge_repairer_output(_state_from_context(ctx), node_input)
    return _event(result.state, route=result.route)


def patch_validation_node(node_input: dict[str, Any]) -> Event:
    result = step_patch_validation(coerce_state(node_input))
    return _event(result.state, route=result.route)


async def verification_scan_node(node_input: dict[str, Any]) -> Event:
    result = await step_verification_scan(coerce_state(node_input))
    return _event(result.state, route=result.route)


def merge_verifier_node(ctx: Context, node_input: dict[str, Any]) -> Event:
    result = merge_verifier_output(_state_from_context(ctx), node_input)
    return _event(result.state, route=result.route)


def regression_check_node(node_input: dict[str, Any]) -> Event:
    result = step_regression_check(coerce_state(node_input))
    return _event(result.state, route=result.route)


def preview_node(node_input: dict[str, Any]) -> Event:
    result = step_preview(coerce_state(node_input))
    return _event(result.state, route=result.route)


def merge_pr_writer_node(ctx: Context, node_input: dict[str, Any]) -> Event:
    result = merge_pr_writer_output(_state_from_context(ctx), node_input)
    return _event(result.state, route=result.route)


async def human_approval_node(ctx: Context, node_input: dict[str, Any]):
    state = (
        _state_from_context(ctx)
        if ctx.state.get("workflow_state")
        else coerce_state(node_input)
    )
    if not state.verification:
        record_stage(
            state,
            stage="human_approval",
            message="Approval cannot proceed without verification.",
            agent_name="Human Approval Gate",
        )
        yield _event(state, route="reject")
        return
    interrupt_id = f"pr_{state.run_id}_{state.verification.diff_sha256[:12]}"
    response = ctx.resume_inputs.get(interrupt_id)
    if response is None:
        await local_app_runner.supervisor.stop(state.run_id)
        record_stage(
            state,
            stage="human_approval",
            message="Waiting for explicit approval bound to the current verified diff.",
            agent_name="Human Approval Gate",
            step_status="running",
            status=RunStatus.WAITING_FOR_APPROVAL,
        )
        yield _state_event_only(state)
        yield RequestInput(
            interrupt_id=interrupt_id,
            message=(
                "Review original issues, fixes, remaining issues, tests, diff, and PR draft. "
                "Respond with decision approve, reject, or revise and the expected diff hash."
            ),
            response_schema={
                "type": "object",
                "properties": {
                    "decision": {
                        "type": "string",
                        "enum": ["approve", "reject", "revise"],
                    },
                    "expected_diff_sha256": {"type": "string"},
                    "reviewer_note": {"type": "string"},
                },
                "required": ["decision", "expected_diff_sha256"],
            },
        )
        return

    state, route = build_approval_record(state, response)
    yield _event(state, route=route)


def revision_guard_node(node_input: dict[str, Any]) -> Event:
    result = step_revision_guard(coerce_state(node_input))
    return _event(result.state, route=result.route)


def pull_request_node(node_input: dict[str, Any]) -> Event:
    result = step_pull_request(coerce_state(node_input))
    return _event(result.state, route=result.route)


async def final_report_node(node_input: dict[str, Any]):
    state, report = await step_final_report(coerce_state(node_input))
    yield _state_event_only(state)
    summary = (
        f"AccessPilot completed run {state.run_id}: "
        f"{len(state.issues)} original issue(s), {len(state.changes)} changed file(s)."
    )
    yield Event(
        content=types.Content(role="model", parts=[types.Part.from_text(text=summary)]),
        output=report.model_dump(mode="json"),
    )


def _fallback_auditor(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    del node_input
    return fallback_auditor_output(_state_from_context(ctx))


def _fallback_investigator(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    del node_input
    return fallback_investigator_output(_state_from_context(ctx))


def _fallback_planner(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    del node_input
    return fallback_planner_output(_state_from_context(ctx))


def _fallback_repairer(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    del node_input
    return fallback_repairer_output(_state_from_context(ctx))


def _fallback_verifier(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    del node_input
    return fallback_verifier_output(_state_from_context(ctx))


def _fallback_pr_writer(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    del node_input
    return fallback_pr_writer_output(_state_from_context(ctx))


def _function_node(
    func,
    name: str,
    *,
    retry: bool = False,
    rerun_on_resume: bool = False,
    wait_for_output: bool = False,
) -> FunctionNode:
    node = FunctionNode(
        func=func,
        name=name,
        retry_config=(
            RetryConfig(max_attempts=2, initial_delay=0.25, max_delay=2.0, jitter=0.1)
            if retry
            else None
        ),
        timeout=600
        if name
        in {"LocalAppRunnerNode", "AccessibilityScanNode", "VerificationScanNode"}
        else 180,
        rerun_on_resume=rerun_on_resume,
    )
    node.wait_for_output = wait_for_output
    return node


def build_accesspilot_workflow(
    *,
    llm_config: LLMConfig | None = None,
    deterministic_specialists: bool = False,
) -> Workflow:
    """Build a fresh executable ADK workflow so graph nodes never share parents."""
    if deterministic_specialists:
        specialists = {
            "auditor": _function_node(
                _fallback_auditor, "AccessibilityAuditorAgentNode"
            ),
            "investigator": _function_node(
                _fallback_investigator, "CodebaseInvestigatorAgentNode"
            ),
            "planner": _function_node(_fallback_planner, "RepairPlanningAgentNode"),
            "repairer": _function_node(_fallback_repairer, "CodeRepairAgentNode"),
            "verifier": _function_node(_fallback_verifier, "VerificationAgentNode"),
            "pr_writer": _function_node(_fallback_pr_writer, "PRAgentNode"),
        }
    else:
        specialists = create_specialist_agents(create_llm_model(llm_config))

    intake = _function_node(intake_node, "IntakeNode")
    intake.input_schema = AccessPilotRequest
    loader = _function_node(repository_loader_node, "RepositoryLoaderNode", retry=True)
    detector = _function_node(framework_detector_node, "FrameworkDetectorNode")
    runner = _function_node(local_app_runner_node, "LocalAppRunnerNode", retry=True)
    routes = _function_node(route_discovery_node, "RouteDiscoveryNode")
    scan = _function_node(accessibility_scan_node, "AccessibilityScanNode", retry=True)
    normalize = _function_node(issue_normalization_node, "IssueNormalizationNode")
    audit_input = _function_node(auditor_input_node, "AuditorInputNode")
    merge_audit = _function_node(merge_auditor_node, "AuditorMergeNode")
    source_map = _function_node(source_mapping_node, "SourceMappingNode")
    investigator_input = _function_node(
        investigator_input_node, "InvestigatorInputNode"
    )
    merge_investigator = _function_node(
        merge_investigator_node, "InvestigatorMergeNode"
    )
    repairable = _function_node(repairability_router_node, "RepairabilityGuardNode")
    planner_input = _function_node(planner_input_node, "PlannerInputNode")
    merge_planner = _function_node(merge_planner_node, "RepairPlanPolicyNode")
    repairer_input = _function_node(repairer_input_node, "RepairerInputNode")
    merge_repairer = _function_node(merge_repairer_node, "RepairProposalGuardNode")
    patch = _function_node(patch_validation_node, "PatchValidationNode")
    verify_scan = _function_node(
        verification_scan_node, "VerificationScanNode", retry=True
    )
    verifier_input = _function_node(verifier_input_node, "VerifierInputNode")
    merge_verifier = _function_node(merge_verifier_node, "VerificationMergeNode")
    regression = _function_node(regression_check_node, "RegressionCheckNode")
    preview = _function_node(preview_node, "PreviewNode")
    pr_input = _function_node(pr_writer_input_node, "PRWriterInputNode")
    merge_pr = _function_node(merge_pr_writer_node, "PRDraftGuardNode")
    approval = _function_node(
        human_approval_node,
        "HumanApprovalNode",
        rerun_on_resume=True,
        wait_for_output=True,
    )
    pull_request = _function_node(pull_request_node, "PullRequestNode")
    revision_guard = _function_node(revision_guard_node, "RevisionGuardNode")
    final = _function_node(final_report_node, "FinalReportNode")

    return Workflow(
        name="accesspilot_workflow",
        description="Detect, repair, verify, review, and publish accessibility fixes.",
        input_schema=AccessPilotRequest,
        output_schema=FinalReport,
        timeout=1800,
        max_concurrency=4,
        edges=[
            ("START", intake, loader, detector, runner),
            (runner, {"scan": routes, "report": final}),
            (
                routes,
                scan,
                normalize,
                audit_input,
                specialists["auditor"],
                merge_audit,
                source_map,
                investigator_input,
                specialists["investigator"],
                merge_investigator,
                repairable,
            ),
            (repairable, {"repair": planner_input, "report": final}),
            (
                planner_input,
                specialists["planner"],
                merge_planner,
                repairer_input,
                specialists["repairer"],
                merge_repairer,
                patch,
            ),
            (patch, {"verify": verify_scan, "report": final}),
            (
                verify_scan,
                verifier_input,
                specialists["verifier"],
                merge_verifier,
                regression,
            ),
            (
                regression,
                {"retry": source_map, "review": preview, "report": final},
            ),
            (preview, pr_input, specialists["pr_writer"], merge_pr, approval),
            (
                approval,
                {
                    "approve": pull_request,
                    "revise": revision_guard,
                    "reject": final,
                },
            ),
            (revision_guard, {"repair": planner_input, "report": final}),
            (pull_request, final),
        ],
    )


__all__ = [
    "_allow_private_scan",
    "_apply_planner_stop_policy",
    "_is_managed_loopback_app",
    "_is_trusted_crawl_target",
    "build_accesspilot_workflow",
]
