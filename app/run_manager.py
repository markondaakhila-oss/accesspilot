"""Hybrid LangGraph + ADK run manager with SQLite persistence and resumable approval."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from google.adk.apps import App, ResumabilityConfig
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from app.db import get_db
from app.langgraph_workflow import build_langgraph_workflow
from app.providers import LLMConfig, LLMProvider
from app.schemas import (
    AccessPilotRequest,
    ApprovalRequest,
    LlmProviderName,
    RunAccepted,
    RunEvent,
    RunSnapshot,
    RunStatus,
    WorkflowMessage,
    WorkflowState,
    utc_now,
)
from app.services.integration import local_integration_service
from app.services.safety import redact_text, validate_editable_path
from app.settings import get_settings
from app.workflow import build_accesspilot_workflow

logger = logging.getLogger("accesspilot.ai")


@dataclass
class RunRecord:
    run_id: str
    request: AccessPilotRequest
    state: WorkflowState
    orchestrator: Literal["langgraph", "adk"]
    llm_config: LLMConfig
    deterministic: bool
    runner: Runner | None = None
    events: list[RunEvent] = field(default_factory=list)
    interrupt_id: str | None = None
    task: asyncio.Task[None] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class RunManager:
    def __init__(self) -> None:
        self._session_service = InMemorySessionService()
        self._runs: dict[str, RunRecord] = {}
        self._lock = asyncio.Lock()

    def _resolve_orchestrator(self) -> Literal["langgraph", "adk"]:
        raw = os.getenv("ACCESSPILOT_ORCHESTRATOR", "").strip().lower()
        if raw in {"langgraph", "adk"}:
            return raw  # type: ignore[return-value]
        return get_settings().orchestrator

    async def create(self, request: AccessPilotRequest) -> RunAccepted:
        run_id = uuid.uuid4().hex
        orchestrator = self._resolve_orchestrator()
        explicitly_deterministic = request.llm_provider is LlmProviderName.DETERMINISTIC
        forced_deterministic = _truthy(
            os.getenv("ACCESSPILOT_DETERMINISTIC_SPECIALISTS")
        )
        provider_configured = (
            False if explicitly_deterministic else _provider_configured(request)
        )
        deterministic = (
            explicitly_deterministic or forced_deterministic or not provider_configured
        )
        llm_config = LLMConfig.from_env()
        if explicitly_deterministic:
            provider_name = LlmProviderName.DETERMINISTIC.value
            model_name = "none"
            specialist_mode = "deterministic"
        else:
            llm_config = llm_config.model_copy(
                update={"provider": LLMProvider(request.llm_provider.value)}
            )
            provider_name = llm_config.provider.value
            model_name = (
                llm_config.openai.model
                if llm_config.provider is LLMProvider.OPENAI
                else llm_config.gemini.model
            ).removeprefix("openai/")
            if forced_deterministic:
                specialist_mode = "deterministic_forced"
            elif not provider_configured:
                specialist_mode = "deterministic_fallback"
            else:
                specialist_mode = "llm"

        logger.info(
            "event=ai_run_routing run_id=%s orchestrator=%s provider=%s model=%s mode=%s",
            run_id,
            orchestrator,
            provider_name,
            model_name,
            specialist_mode,
        )

        runner: Runner | None = None
        if orchestrator == "adk":
            workflow = build_accesspilot_workflow(
                llm_config=llm_config,
                deterministic_specialists=deterministic,
            )
            adk_app = App(
                name="app",
                root_agent=workflow,
                resumability_config=ResumabilityConfig(is_resumable=True),
            )
            await self._session_service.create_session(
                app_name="app", user_id="local-reviewer", session_id=run_id
            )
            runner = Runner(app=adk_app, session_service=self._session_service)

        initial = WorkflowState(
            run_id=run_id,
            request=request,
            status=RunStatus.QUEUED,
            orchestrator=orchestrator,
        )
        initial.messages.append(
            WorkflowMessage(
                level="info",
                stage="intake",
                text=(
                    f"Orchestrator={orchestrator}; AI routing: "
                    f"provider={provider_name}, model={model_name}, mode={specialist_mode}."
                ),
            )
        )
        if deterministic:
            initial.messages.append(
                WorkflowMessage(
                    level="warning",
                    stage="intake",
                    text=(
                        "Deterministic specialists were selected for this run."
                        if explicitly_deterministic
                        else (
                            "Deterministic specialists were explicitly forced by server "
                            "configuration."
                            if forced_deterministic
                            else (
                                f"{request.llm_provider.value} credentials are not "
                                "configured; the typed deterministic specialist fallback "
                                "will be used."
                            )
                        )
                    ),
                )
            )
        record = RunRecord(
            run_id=run_id,
            request=request,
            state=initial,
            orchestrator=orchestrator,
            llm_config=llm_config,
            deterministic=deterministic,
            runner=runner,
        )
        async with self._lock:
            self._runs[run_id] = record
        await get_db().save_run(record.state, record.events)
        record.task = asyncio.create_task(self._start(record))
        return RunAccepted(
            run_id=run_id,
            status=RunStatus.QUEUED,
            poll_url=f"/api/runs/{run_id}",
        )

    async def snapshot(self, run_id: str) -> RunSnapshot:
        record = self._runs.get(run_id)
        if record is not None:
            return RunSnapshot(
                state=record.state.model_copy(deep=True),
                events=[event.model_copy(deep=True) for event in record.events],
            )
        persisted = await get_db().get_run(run_id)
        if persisted is None:
            raise KeyError(f"Unknown run: {run_id}")
        return persisted

    async def state(self, run_id: str) -> WorkflowState:
        snap = await self.snapshot(run_id)
        return snap.state

    async def _get_or_restore_record(self, run_id: str) -> RunRecord:
        record = self._runs.get(run_id)
        if record is not None:
            return record
        persisted = await get_db().get_run(run_id)
        if persisted is None:
            raise KeyError(f"Unknown run: {run_id}")
        state = persisted.state
        if state.orchestrator != "langgraph":
            raise ValueError(
                "ADK in-memory run cannot be resumed after restart; start a new run or use LangGraph"
            )
        explicitly_deterministic = (
            state.request.llm_provider is LlmProviderName.DETERMINISTIC
        )
        forced = _truthy(os.getenv("ACCESSPILOT_DETERMINISTIC_SPECIALISTS"))
        configured = (
            False
            if explicitly_deterministic
            else _provider_configured(state.request)
        )
        llm_config = LLMConfig.from_env()
        if not explicitly_deterministic:
            llm_config = llm_config.model_copy(
                update={"provider": LLMProvider(state.request.llm_provider.value)}
            )
        interrupt_id = (
            f"pr_{state.run_id}_{state.verification.diff_sha256[:12]}"
            if state.verification
            else None
        )
        record = RunRecord(
            run_id=state.run_id,
            request=state.request,
            state=state,
            orchestrator="langgraph",
            llm_config=llm_config,
            deterministic=explicitly_deterministic or forced or not configured,
            events=list(persisted.events),
            interrupt_id=interrupt_id,
        )
        async with self._lock:
            self._runs[run_id] = record
        return record

    async def approve(self, run_id: str, approval: ApprovalRequest) -> RunSnapshot:
        record = await self._get_or_restore_record(run_id)
        async with record.lock:
            if (
                record.state.status != RunStatus.WAITING_FOR_APPROVAL
                or not record.interrupt_id
            ):
                raise ValueError("Run is not waiting for approval")
            if (
                not record.state.verification
                or approval.expected_diff_sha256
                != record.state.verification.diff_sha256
            ):
                raise ValueError("Approval diff hash does not match the current review")
            workspace = record.state.workspace()
            if not workspace or not record.state.changes:
                raise ValueError("Approval requires a reviewable source patch")
            for change in record.state.changes:
                try:
                    path = validate_editable_path(workspace, change.path)
                    current_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                except (OSError, RuntimeError) as exc:
                    raise ValueError(
                        "The reviewed working copy is no longer available"
                    ) from exc
                if current_hash != change.after_sha256:
                    raise ValueError(
                        "A reviewed source file changed after verification"
                    )

            record.state.status = RunStatus.RUNNING
            await get_db().save_run(record.state, record.events)

            if record.orchestrator == "langgraph":
                record.task = asyncio.create_task(
                    self._drive_langgraph(
                        record,
                        Command(resume=approval.model_dump(mode="json")),
                    )
                )
            else:
                response = types.Content(
                    role="user",
                    parts=[
                        types.Part.from_function_response(
                            name="adk_request_input",
                            response=approval.model_dump(mode="json"),
                        )
                    ],
                )
                response.parts[0].function_response.id = record.interrupt_id
                record.task = asyncio.create_task(self._drive_adk(record, response))
        return await self.snapshot(run_id)

    async def rollback(self, run_id: str) -> RunSnapshot:
        record = await self._get_or_restore_record(run_id)
        async with record.lock:
            updated_approval = local_integration_service.rollback(record.state)
            record.state.approval = updated_approval
            record.state.updated_at = utc_now()
            record.state.messages.append(
                WorkflowMessage(
                    level="warning",
                    stage="rollback",
                    text="Local source integration was rolled back from backup.",
                )
            )
            record.events.append(
                RunEvent(
                    sequence=len(record.events) + 1,
                    run_id=record.run_id,
                    stage="rollback",
                    status=record.state.status,
                    message="Approved local integration rolled back to pre-integration backup.",
                )
            )
            await get_db().save_run(record.state, record.events)
            await get_db().mark_approval_rolled_back(record.run_id)
        return await self.snapshot(run_id)

    async def _start(self, record: RunRecord) -> None:
        if record.orchestrator == "langgraph":
            initial_input: dict[str, Any] = {
                "run_id": record.run_id,
                "request": record.request.model_dump(mode="json"),
                "workflow_state": record.state.model_dump(mode="json"),
            }
            await self._drive_langgraph(record, initial_input)
        else:
            message = types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text=json.dumps(record.request.model_dump(mode="json"))
                    )
                ],
            )
            await self._drive_adk(record, message)

    async def _drive_langgraph(self, record: RunRecord, graph_input: Any) -> None:
        checkpoint_path = str(get_settings().checkpoint_db_path)
        config = {
            "configurable": {"thread_id": record.run_id},
            "recursion_limit": 120,
        }
        prev_approval = record.state.approval
        try:
            async with AsyncSqliteSaver.from_conn_string(checkpoint_path) as checkpointer:
                graph = build_langgraph_workflow(
                    llm_config=record.llm_config,
                    deterministic_specialists=record.deterministic,
                    checkpointer=checkpointer,
                )
                async for chunk in graph.astream(
                    graph_input,
                    config=config,
                    stream_mode="values",
                ):
                    if not isinstance(chunk, dict):
                        continue
                    raw_state = chunk.get("workflow_state")
                    if isinstance(raw_state, dict):
                        next_state = WorkflowState.model_validate(raw_state)
                        changed_stage = (
                            next_state.stage != record.state.stage
                            or next_state.status != record.state.status
                            or len(next_state.messages) != len(record.state.messages)
                        )
                        record.state = next_state
                        if changed_stage:
                            msg = (
                                record.state.messages[-1].text
                                if record.state.messages
                                else record.state.stage
                            )
                            record.events.append(
                                RunEvent(
                                    sequence=len(record.events) + 1,
                                    run_id=record.run_id,
                                    stage=record.state.stage,
                                    status=record.state.status,
                                    message=redact_text(msg, limit=1000),
                                )
                            )
                    if "__interrupt__" in chunk:
                        interrupts = chunk["__interrupt__"]
                        if isinstance(interrupts, (list, tuple)) and interrupts:
                            payload = getattr(interrupts[0], "value", {}) or {}
                            record.interrupt_id = str(
                                payload.get("interrupt_id")
                                or getattr(interrupts[0], "id", "")
                                or f"pr_{record.run_id}"
                            )
                        record.state.status = RunStatus.WAITING_FOR_APPROVAL
                        record.events.append(
                            RunEvent(
                                sequence=len(record.events) + 1,
                                run_id=record.run_id,
                                stage="human_approval",
                                status=RunStatus.WAITING_FOR_APPROVAL,
                                message="Human approval is required before integration or publication.",
                            )
                        )
                    await get_db().save_run(record.state, record.events)
            if record.state.approval and record.state.approval != prev_approval:
                await get_db().record_approval(record.run_id, record.state.approval)
        except Exception as exc:
            await self._record_failure(record, exc)

    async def _drive_adk(self, record: RunRecord, message: types.Content) -> None:
        if record.runner is None:
            raise RuntimeError("ADK runner is not initialized")
        prev_approval = record.state.approval
        try:
            async for event in record.runner.run_async(
                user_id="local-reviewer",
                session_id=record.run_id,
                new_message=message,
            ):
                self._consume_adk_event(record, event)
                await get_db().save_run(record.state, record.events)
            if record.state.approval and record.state.approval != prev_approval:
                await get_db().record_approval(record.run_id, record.state.approval)
        except Exception as exc:
            await self._record_failure(record, exc)

    async def _record_failure(self, record: RunRecord, exc: Exception) -> None:
        logger.exception("Run %s failed", record.run_id)
        record.state.status = RunStatus.FAILED
        record.state.stage = "failed"
        record.state.error = redact_text(str(exc), limit=2000)
        record.state.updated_at = utc_now()
        record.events.append(
            RunEvent(
                sequence=len(record.events) + 1,
                run_id=record.run_id,
                stage="failed",
                status=RunStatus.FAILED,
                message=record.state.error or type(exc).__name__,
            )
        )
        await get_db().save_run(record.state, record.events)

    def _consume_adk_event(self, record: RunRecord, event) -> None:
        state_delta = getattr(event.actions, "state_delta", {}) or {}
        if isinstance(state_delta.get("workflow_state"), dict):
            record.state = WorkflowState.model_validate(state_delta["workflow_state"])
        if (
            isinstance(event.output, dict)
            and "run_id" in event.output
            and "request" in event.output
        ):
            record.state = WorkflowState.model_validate(event.output)
        if event.content and event.content.parts:
            for part in event.content.parts:
                function_call = part.function_call
                if function_call and function_call.name == "adk_request_input":
                    record.interrupt_id = function_call.id
                    record.state.status = RunStatus.WAITING_FOR_APPROVAL
        message = _event_message(event, record.state)
        if message:
            record.events.append(
                RunEvent(
                    sequence=len(record.events) + 1,
                    run_id=record.run_id,
                    stage=record.state.stage,
                    status=record.state.status,
                    message=message,
                )
            )


def _event_message(event, state: WorkflowState) -> str:
    if isinstance(event.output, dict) and "run_id" in event.output:
        if state.messages:
            return state.messages[-1].text
        return state.stage
    if event.content and event.content.parts:
        texts = [part.text for part in event.content.parts if part.text]
        if texts:
            return redact_text(" ".join(texts), limit=1000)
        if any(part.function_call for part in event.content.parts):
            return "Human approval is required before any push or pull request."
    return ""


def _provider_configured(request: AccessPilotRequest) -> bool:
    if request.llm_provider.value == "openai":
        base = os.getenv("LLMPROXY_BASE_URL", "").strip()
        key = os.getenv("LLMPROXY_API_KEY", "").strip()
        return _real_configuration_value(base) and _real_configuration_value(key)
    key = (
        os.getenv("GOOGLE_API_KEY", "").strip()
        or os.getenv("GEMINI_API_KEY", "").strip()
    )
    if _real_configuration_value(key):
        return True
    vertex = os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    project = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
    return vertex and _real_configuration_value(project)


def _truthy(value: str | None) -> bool:
    return bool(value and value.strip().lower() in {"1", "true", "yes", "on"})


def _real_configuration_value(value: str) -> bool:
    lowered = value.strip().lower()
    return bool(value.strip()) and not lowered.startswith(
        (
            "replace-",
            "replace_",
            "provided-",
            "provided_",
            "your-",
            "your_",
            "my-",
            "my_",
        )
    )


run_manager = RunManager()
