"""LangGraph primary orchestration workflow with durable SQLite checkpointing."""

from __future__ import annotations

from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy, interrupt

from app.providers import LLMConfig
from app.schemas import RunStatus, WorkflowState
from app.services.app_runner import local_app_runner
from app.workflow_steps import (
    build_approval_record,
    build_auditor_input,
    build_investigator_input,
    build_planner_input,
    build_pr_writer_input,
    build_repairer_input,
    build_verifier_input,
    coerce_state,
    invoke_specialist,
    merge_auditor_output,
    merge_investigator_output,
    merge_planner_output,
    merge_pr_writer_output,
    merge_repairer_output,
    merge_verifier_output,
    record_stage,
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


class AccessPilotGraphState(TypedDict, total=False):
    """Typed LangGraph state wrapping AccessPilot's serializable WorkflowState."""

    run_id: str
    request: dict[str, Any]
    workflow_state: dict[str, Any]
    route: str
    final_report: dict[str, Any] | None


def _retry_policy() -> RetryPolicy:
    return RetryPolicy(
        max_attempts=2,
        initial_interval=0.25,
        backoff_factor=2.0,
        max_interval=2.0,
        jitter=True,
    )


def _load_state(graph_state: AccessPilotGraphState) -> WorkflowState:
    raw = graph_state.get("workflow_state")
    if not raw:
        raise RuntimeError("LangGraph workflow_state is missing")
    return coerce_state(raw)


def _pack(state: WorkflowState, route: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": state.run_id,
        "workflow_state": state.model_dump(mode="json"),
    }
    if route is not None:
        payload["route"] = route
    return payload


def build_langgraph_workflow(
    *,
    llm_config: LLMConfig | None = None,
    deterministic_specialists: bool = False,
    checkpointer: Any | None = None,
):
    """Build and compile the AccessPilot LangGraph StateGraph."""

    async def intake_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        existing = (
            coerce_state(graph_state["workflow_state"])
            if graph_state.get("workflow_state")
            else None
        )
        result = step_intake(
            graph_state["request"],
            run_id=graph_state["run_id"],
            orchestrator="langgraph",
            existing_state=existing,
        )
        return _pack(result.state)

    async def repository_loader_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = await step_repository_loader(_load_state(graph_state))
        return _pack(result.state)

    def framework_detector_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = step_framework_detector(_load_state(graph_state))
        return _pack(result.state)

    async def local_app_runner_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = await step_local_app_runner(_load_state(graph_state))
        return _pack(result.state, route=result.route or "report")

    def route_discovery_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = step_route_discovery(_load_state(graph_state))
        return _pack(result.state, route=result.route or "scan")

    async def accessibility_scan_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = await step_accessibility_scan(_load_state(graph_state))
        return _pack(result.state)

    def issue_normalization_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = step_issue_normalization(_load_state(graph_state))
        return _pack(result.state)

    async def auditor_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        state = _load_state(graph_state)
        raw = await invoke_specialist(
            "auditor",
            payload=build_auditor_input(state),
            state=state,
            llm_config=llm_config,
            deterministic=deterministic_specialists,
        )
        result = merge_auditor_output(state, raw)
        return _pack(result.state)

    def source_mapping_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = step_source_mapping(_load_state(graph_state))
        return _pack(result.state)

    async def investigator_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        state = _load_state(graph_state)
        raw = await invoke_specialist(
            "investigator",
            payload=build_investigator_input(state),
            state=state,
            llm_config=llm_config,
            deterministic=deterministic_specialists,
        )
        result = merge_investigator_output(state, raw)
        return _pack(result.state)

    def repairability_check_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = step_repairability_check(_load_state(graph_state))
        return _pack(result.state, route=result.route or "report")

    async def planner_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        state = _load_state(graph_state)
        raw = await invoke_specialist(
            "planner",
            payload=build_planner_input(state),
            state=state,
            llm_config=llm_config,
            deterministic=deterministic_specialists,
        )
        result = merge_planner_output(state, raw)
        return _pack(result.state)

    async def repairer_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        state = _load_state(graph_state)
        raw = await invoke_specialist(
            "repairer",
            payload=build_repairer_input(state),
            state=state,
            llm_config=llm_config,
            deterministic=deterministic_specialists,
        )
        result = merge_repairer_output(state, raw)
        return _pack(result.state)

    def patch_validation_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = step_patch_validation(_load_state(graph_state))
        return _pack(result.state, route=result.route or "report")

    async def verification_scan_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = await step_verification_scan(_load_state(graph_state))
        return _pack(result.state)

    async def verifier_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        state = _load_state(graph_state)
        raw = await invoke_specialist(
            "verifier",
            payload=build_verifier_input(state),
            state=state,
            llm_config=llm_config,
            deterministic=deterministic_specialists,
        )
        result = merge_verifier_output(state, raw)
        return _pack(result.state)

    def regression_check_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = step_regression_check(_load_state(graph_state))
        return _pack(result.state, route=result.route or "review")

    def preview_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = step_preview(_load_state(graph_state))
        return _pack(result.state)

    async def pr_writer_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        state = _load_state(graph_state)
        raw = await invoke_specialist(
            "pr_writer",
            payload=build_pr_writer_input(state),
            state=state,
            llm_config=llm_config,
            deterministic=deterministic_specialists,
        )
        result = merge_pr_writer_output(state, raw)
        return _pack(result.state)

    async def prepare_approval_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        state = _load_state(graph_state)
        if not state.verification:
            record_stage(
                state,
                stage="human_approval",
                message="Approval cannot proceed without verification.",
                agent_name="Human Approval Gate",
            )
            return _pack(state, route="reject")
        await local_app_runner.supervisor.stop(state.run_id)
        record_stage(
            state,
            stage="human_approval",
            message="Waiting for explicit approval bound to the current verified diff.",
            agent_name="Human Approval Gate",
            step_status="running",
            status=RunStatus.WAITING_FOR_APPROVAL,
        )
        return _pack(state, route="await")

    def human_approval_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        state = _load_state(graph_state)
        if not state.verification:
            return _pack(state, route="reject")
        interrupt_id = f"pr_{state.run_id}_{state.verification.diff_sha256[:12]}"
        response = interrupt(
            {
                "interrupt_id": interrupt_id,
                "run_id": state.run_id,
                "expected_diff_sha256": state.verification.diff_sha256,
                "message": (
                    "Review original issues, fixes, remaining issues, tests, diff, and PR draft. "
                    "Respond with decision approve, reject, or revise and the expected diff hash."
                ),
            }
        )
        state, decision_route = build_approval_record(state, response)
        return _pack(state, route=decision_route)

    def revision_guard_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = step_revision_guard(_load_state(graph_state))
        return _pack(result.state, route=result.route or "report")

    def pull_request_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        result = step_pull_request(_load_state(graph_state))
        return _pack(result.state)

    async def final_report_node(graph_state: AccessPilotGraphState) -> dict[str, Any]:
        state, report = await step_final_report(_load_state(graph_state))
        payload = _pack(state, route="done")
        payload["final_report"] = report.model_dump(mode="json")
        return payload

    def _route_from_state(graph_state: AccessPilotGraphState) -> str:
        return graph_state.get("route", "report")

    builder = StateGraph(AccessPilotGraphState)
    retry = _retry_policy()

    builder.add_node("intake", intake_node)
    builder.add_node("repository_loader", repository_loader_node, retry_policy=retry)
    builder.add_node("framework_detector", framework_detector_node)
    builder.add_node("local_app_runner", local_app_runner_node, retry_policy=retry)
    builder.add_node("route_discovery", route_discovery_node)
    builder.add_node("accessibility_scan", accessibility_scan_node, retry_policy=retry)
    builder.add_node("issue_normalization", issue_normalization_node)
    builder.add_node("auditor", auditor_node)
    builder.add_node("source_mapping", source_mapping_node)
    builder.add_node("investigator", investigator_node)
    builder.add_node("repairability_check", repairability_check_node)
    builder.add_node("planner", planner_node)
    builder.add_node("repairer", repairer_node)
    builder.add_node("patch_validation", patch_validation_node)
    builder.add_node("verification_scan", verification_scan_node, retry_policy=retry)
    builder.add_node("verifier", verifier_node)
    builder.add_node("regression_check", regression_check_node)
    builder.add_node("preview", preview_node)
    builder.add_node("pr_writer", pr_writer_node)
    builder.add_node("prepare_approval", prepare_approval_node)
    builder.add_node("human_approval", human_approval_node)
    builder.add_node("revision_guard", revision_guard_node)
    builder.add_node("pull_request", pull_request_node)
    builder.add_node("final_report", final_report_node)

    builder.add_edge(START, "intake")
    builder.add_edge("intake", "repository_loader")
    builder.add_edge("repository_loader", "framework_detector")
    builder.add_edge("framework_detector", "local_app_runner")
    builder.add_conditional_edges(
        "local_app_runner",
        _route_from_state,
        {"scan": "route_discovery", "report": "final_report"},
    )
    builder.add_conditional_edges(
        "route_discovery",
        _route_from_state,
        {"scan": "accessibility_scan", "report": "final_report"},
    )
    builder.add_edge("accessibility_scan", "issue_normalization")
    builder.add_edge("issue_normalization", "auditor")
    builder.add_edge("auditor", "source_mapping")
    builder.add_edge("source_mapping", "investigator")
    builder.add_edge("investigator", "repairability_check")
    builder.add_conditional_edges(
        "repairability_check",
        _route_from_state,
        {"repair": "planner", "report": "final_report"},
    )
    builder.add_edge("planner", "repairer")
    builder.add_edge("repairer", "patch_validation")
    builder.add_conditional_edges(
        "patch_validation",
        _route_from_state,
        {"verify": "verification_scan", "report": "final_report"},
    )
    builder.add_edge("verification_scan", "verifier")
    builder.add_edge("verifier", "regression_check")
    builder.add_conditional_edges(
        "regression_check",
        _route_from_state,
        {"retry": "source_mapping", "review": "preview", "report": "final_report"},
    )
    builder.add_edge("preview", "pr_writer")
    builder.add_edge("pr_writer", "prepare_approval")
    builder.add_conditional_edges(
        "prepare_approval",
        _route_from_state,
        {"await": "human_approval", "reject": "final_report"},
    )
    builder.add_conditional_edges(
        "human_approval",
        _route_from_state,
        {
            "approve": "pull_request",
            "revise": "revision_guard",
            "reject": "final_report",
        },
    )
    builder.add_conditional_edges(
        "revision_guard",
        _route_from_state,
        {"repair": "planner", "report": "final_report"},
    )
    builder.add_edge("pull_request", "final_report")
    builder.add_edge("final_report", END)

    return builder.compile(checkpointer=checkpointer)


__all__ = ["AccessPilotGraphState", "build_langgraph_workflow"]
