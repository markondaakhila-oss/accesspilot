"""Combined ADK API, AccessPilot REST API, previews, and built web UI."""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import os
from collections.abc import AsyncIterator

from a2a.server.tasks import InMemoryTaskStore
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from google.adk.agents import BaseAgent
from google.adk.cli.fast_api import get_fast_api_app
from google.adk.runners import Runner

from app.app_utils import services
from app.app_utils.a2a import attach_a2a_routes
from app.app_utils.telemetry import setup_telemetry
from app.app_utils.typing import Feedback
from app.db import get_db
from app.providers import LLMConfig
from app.run_manager import run_manager
from app.schemas import (
    AccessPilotRequest,
    ApprovalRecord,
    ApprovalRequest,
    FileChange,
    LlmProviderName,
    MonitoringAlert,
    MonitoringComparison,
    MonitoringExecution,
    MonitoringStatus,
    MonitoringTarget,
    MonitoringTargetCreate,
    MonitoringTargetUpdate,
    OverviewMetrics,
    ProviderAvailability,
    PublicConfig,
    RunAccepted,
    RunSnapshot,
    RunSummary,
)
from app.services.errors import AccessPilotError, SafetyViolation
from app.services.monitoring import monitoring_service
from app.services.previews import preview_service
from app.services.process import process_supervisor
from app.settings import PROJECT_ROOT, get_settings

load_dotenv()
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("accesspilot")
setup_telemetry()
settings = get_settings()

allow_origins = (
    os.getenv("ALLOW_ORIGINS", "").split(",")
    if os.getenv("ALLOW_ORIGINS")
    else ["http://127.0.0.1:5173", "http://localhost:5173"]
)
AGENT_DIR = str(PROJECT_ROOT)


def _configured_env(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    lowered = value.lower()
    if not value or lowered.startswith(
        ("replace-", "replace_", "provided-", "provided_", "your-", "your_")
    ):
        return None
    return value


def _truthy(value: str | None) -> bool:
    return bool(value and value.strip().lower() in {"1", "true", "yes", "on"})


def _loopback_client(scope: dict) -> bool:
    client = scope.get("client")
    host = client[0] if client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


class LocalClientPolicyMiddleware:
    """Apply the local-only default to HTTP and native ADK WebSockets."""

    def __init__(self, app, *, allow_remote: bool = False) -> None:
        self.app = app
        self.allow_remote = allow_remote

    async def __call__(self, scope, receive, send) -> None:
        protected = scope["type"] in {"http", "websocket"}
        health = scope["type"] == "http" and scope.get("path") in {
            "/health",
            "/api/health",
        }
        if (
            protected
            and not health
            and not self.allow_remote
            and not _loopback_client(scope)
        ):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = JSONResponse(
                status_code=403,
                content={
                    "detail": "AccessPilot accepts loopback clients only by default."
                },
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


@contextlib.asynccontextmanager
async def lifespan(api: FastAPI) -> AsyncIterator[None]:
    from app.agent import app as adk_app
    from app.agent import root_agent

    runner = Runner(
        app=adk_app,
        session_service=services.get_session_service(),
        artifact_service=services.get_artifact_service(),
        auto_create_session=True,
    )
    api.state.runner = runner
    api.state.agent_app_name = adk_app.name
    if isinstance(root_agent, BaseAgent):
        await attach_a2a_routes(
            api,
            agent=root_agent,
            runner=runner,
            task_store=InMemoryTaskStore(),
            rpc_path=f"/a2a/{adk_app.name}",
        )
    else:
        logger.info("A2A routes are skipped because ADK Workflow is a BaseNode")
    await get_db().initialize()
    await monitoring_service.start_scheduler()
    try:
        yield
    finally:
        await monitoring_service.stop_scheduler()
        await process_supervisor.stop_all()


app: FastAPI = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=False,
    artifact_service_uri=services.ARTIFACT_SERVICE_URI,
    allow_origins=allow_origins,
    session_service_uri=services.SESSION_SERVICE_URI,
    otel_to_cloud=False,
    lifespan=lifespan,
)
app.title = "AccessPilot"
app.description = "Autonomous accessibility scan, repair, verification, and review API"
app.add_middleware(
    LocalClientPolicyMiddleware,
    allow_remote=settings.allow_remote_clients,
)


@app.get("/health")
@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "healthy", "service": "accesspilot"}


@app.get("/api/config", response_model=PublicConfig)
async def public_config() -> PublicConfig:
    config = LLMConfig.from_env()
    gemini_configured = bool(
        _configured_env("GOOGLE_API_KEY")
        or _configured_env("GEMINI_API_KEY")
        or (
            os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").lower() in {"1", "true", "yes"}
            and _configured_env("GOOGLE_CLOUD_PROJECT")
        )
    )
    proxy_configured = bool(
        _configured_env("LLMPROXY_BASE_URL") and _configured_env("LLMPROXY_API_KEY")
    )
    return PublicConfig(
        providers=[
            ProviderAvailability(
                name=LlmProviderName.DETERMINISTIC,
                label="Deterministic (no LLM)",
                configured=True,
                model="None",
                detail="Use typed local specialists without making an LLM request.",
            ),
            ProviderAvailability(
                name=LlmProviderName.GEMINI,
                label="Gemini",
                configured=gemini_configured,
                model=config.gemini.model,
                detail=(
                    "Native Gemini credentials are configured."
                    if gemini_configured
                    else "Configure Gemini credentials; deterministic fallback remains available."
                ),
            ),
            ProviderAvailability(
                name=LlmProviderName.OPENAI,
                label="OpenAI",
                configured=proxy_configured,
                model=config.openai.model,
                detail=(
                    "Enterprise LLMproxy is configured."
                    if proxy_configured
                    else "Configure LLMPROXY_BASE_URL and LLMPROXY_API_KEY."
                ),
            ),
        ],
        default_provider=(
            LlmProviderName.DETERMINISTIC
            if _truthy(os.getenv("ACCESSPILOT_DETERMINISTIC_SPECIALISTS"))
            else LlmProviderName(config.provider.value)
        ),
        max_repair_rounds=settings.max_repair_rounds,
        sample_target="sample://vulnerable-app",
        local_execution_enabled=settings.enable_local_execution,
        dependency_install_enabled=settings.enable_dependency_install,
        remote_mutations_enabled=settings.enable_remote_mutations,
        orchestrator=(
            os.getenv("ACCESSPILOT_ORCHESTRATOR", settings.orchestrator)
            if os.getenv("ACCESSPILOT_ORCHESTRATOR", "") in {"langgraph", "adk"}
            else settings.orchestrator
        ),
    )


@app.get("/api/overview", response_model=OverviewMetrics)
async def get_overview() -> OverviewMetrics:
    return await get_db().overview_metrics()


@app.get("/api/runs", response_model=list[RunSummary])
async def list_runs(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[RunSummary]:
    return await get_db().list_runs(limit=limit, offset=offset)


@app.post("/api/runs", response_model=RunAccepted, status_code=status.HTTP_202_ACCEPTED)
async def create_run(request: AccessPilotRequest) -> RunAccepted:
    if request.allow_local_execution and not settings.enable_local_execution:
        raise HTTPException(
            status_code=403,
            detail="Local application execution is disabled by server policy.",
        )
    if request.allow_dependency_install and not settings.enable_dependency_install:
        raise HTTPException(
            status_code=403,
            detail="Dependency installation is disabled by server policy.",
        )
    if request.execute_pull_request and not settings.enable_remote_mutations:
        raise HTTPException(
            status_code=403,
            detail="Remote Git and pull-request mutation is disabled by server policy.",
        )
    return await run_manager.create(request)


@app.get("/api/runs/{run_id}", response_model=RunSnapshot)
async def get_run(run_id: str) -> RunSnapshot:
    try:
        return await run_manager.snapshot(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/runs/{run_id}/issues")
async def get_issues(run_id: str):
    try:
        state = await run_manager.state(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"original": state.issues, "verification": state.verification_issues}


@app.get("/api/runs/{run_id}/diagnosis")
async def get_diagnosis(run_id: str):
    try:
        state = await run_manager.state(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    mapping_by_id = {m.issue_id: m for m in state.mappings}
    return {
        "run_id": run_id,
        "framework": state.framework,
        "findings": [
            {
                "issue_id": issue.id,
                "rule_id": issue.rule_id,
                "title": issue.title,
                "severity": issue.severity,
                "wcag_references": issue.wcag_references,
                "route": issue.route,
                "selector": issue.selector,
                "root_cause": issue.root_cause or issue.explanation,
                "suggested_fix": issue.suggested_fix,
                "status": issue.status,
                "verification_status": issue.verification_status,
                "source_locations": issue.source_locations,
                "mapping": mapping_by_id.get(issue.id),
            }
            for issue in state.issues
        ],
    }


@app.get("/api/runs/{run_id}/changes", response_model=list[FileChange])
async def get_changes(run_id: str) -> list[FileChange]:
    try:
        state = await run_manager.state(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    db_changes = await get_db().get_file_changes(run_id)
    return db_changes or state.changes


@app.get("/api/runs/{run_id}/plan")
async def get_plan(run_id: str):
    try:
        return (await run_manager.state(run_id)).repair_plan
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/runs/{run_id}/verification")
async def get_verification(run_id: str):
    try:
        return (await run_manager.state(run_id)).verification
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/runs/{run_id}/pr-draft")
async def get_pr_draft(run_id: str):
    try:
        return (await run_manager.state(run_id)).pr_draft
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/runs/{run_id}/approvals", response_model=list[ApprovalRecord])
async def get_approvals(run_id: str) -> list[ApprovalRecord]:
    try:
        await run_manager.state(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return await get_db().list_approvals(run_id)


@app.post(
    "/api/runs/{run_id}/approval",
    response_model=RunSnapshot,
    status_code=status.HTTP_202_ACCEPTED,
)
async def approve_run(run_id: str, approval: ApprovalRequest) -> RunSnapshot:
    try:
        return await run_manager.approve(run_id, approval)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/runs/{run_id}/rollback", response_model=RunSnapshot)
async def rollback_run(run_id: str) -> RunSnapshot:
    try:
        return await run_manager.rollback(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (AccessPilotError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post(
    "/api/monitoring/targets",
    response_model=MonitoringTarget,
    status_code=status.HTTP_201_CREATED,
)
async def register_monitoring_target(
    payload: MonitoringTargetCreate,
) -> MonitoringTarget:
    try:
        return await monitoring_service.register_target(payload)
    except (AccessPilotError, SafetyViolation, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/monitoring/targets", response_model=list[MonitoringTarget])
async def list_monitoring_targets() -> list[MonitoringTarget]:
    return await monitoring_service.list_targets()


@app.get("/api/monitoring/targets/{target_id}", response_model=MonitoringTarget)
async def get_monitoring_target(target_id: str) -> MonitoringTarget:
    try:
        return await monitoring_service.get_target(target_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.patch("/api/monitoring/targets/{target_id}", response_model=MonitoringTarget)
async def update_monitoring_target(
    target_id: str,
    patch: MonitoringTargetUpdate,
) -> MonitoringTarget:
    try:
        return await monitoring_service.update_target(target_id, patch)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (AccessPilotError, SafetyViolation, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/monitoring/targets/{target_id}/start", response_model=MonitoringTarget)
async def start_monitoring_target(target_id: str) -> MonitoringTarget:
    try:
        return await monitoring_service.set_status(target_id, MonitoringStatus.ACTIVE)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/monitoring/targets/{target_id}/pause", response_model=MonitoringTarget)
async def pause_monitoring_target(target_id: str) -> MonitoringTarget:
    try:
        return await monitoring_service.set_status(target_id, MonitoringStatus.PAUSED)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/monitoring/targets/{target_id}/resume", response_model=MonitoringTarget)
async def resume_monitoring_target(target_id: str) -> MonitoringTarget:
    try:
        return await monitoring_service.set_status(target_id, MonitoringStatus.ACTIVE)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/monitoring/targets/{target_id}/stop", response_model=MonitoringTarget)
async def stop_monitoring_target(target_id: str) -> MonitoringTarget:
    try:
        return await monitoring_service.set_status(target_id, MonitoringStatus.STOPPED)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/monitoring/targets/{target_id}/scan", response_model=MonitoringExecution)
async def trigger_monitoring_scan(target_id: str) -> MonitoringExecution:
    try:
        return await monitoring_service.execute_target_scan(target_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (AccessPilotError, SafetyViolation) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get(
    "/api/monitoring/targets/{target_id}/history",
    response_model=list[MonitoringExecution],
)
async def get_monitoring_history(
    target_id: str,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[MonitoringExecution]:
    try:
        return await monitoring_service.list_executions(target_id, limit=limit)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get(
    "/api/monitoring/targets/{target_id}/comparison",
    response_model=MonitoringComparison,
)
async def get_monitoring_comparison(target_id: str) -> MonitoringComparison:
    try:
        executions = await monitoring_service.list_executions(target_id, limit=10)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    latest = next((ex for ex in executions if ex.status == "completed"), None)
    return latest.comparison if latest else MonitoringComparison()


@app.get("/api/monitoring/alerts", response_model=list[MonitoringAlert])
async def get_monitoring_alerts(
    target_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[MonitoringAlert]:
    try:
        return await monitoring_service.list_alerts(target_id=target_id, limit=limit)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post(
    "/api/monitoring/alerts/{alert_id}/acknowledge",
    response_model=MonitoringAlert,
)
async def acknowledge_monitoring_alert(alert_id: str) -> MonitoringAlert:
    try:
        return await monitoring_service.acknowledge_alert(alert_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/previews/{run_id}/fixed/{asset_path:path}")
async def fixed_preview(run_id: str, asset_path: str) -> FileResponse:
    try:
        state = await run_manager.state(run_id)
        path = preview_service.resolve_fixed_file(state, asset_path)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Preview file not found") from exc
    return FileResponse(
        path,
        headers={
            "Content-Security-Policy": (
                "sandbox allow-same-origin; default-src 'none'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; font-src 'self'; script-src 'none'; "
                "connect-src 'none'; form-action 'none'; base-uri 'none'"
            ),
            "Cross-Origin-Resource-Policy": "same-origin",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/artifacts/{run_id}/{artifact_path:path}")
async def artifact(run_id: str, artifact_path: str) -> FileResponse:
    try:
        path = preview_service.resolve_artifact(run_id, artifact_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Artifact not found") from exc
    return FileResponse(path)


@app.post("/feedback")
def collect_feedback(feedback: Feedback) -> dict[str, str]:
    logger.info("feedback score=%s service=%s", feedback.score, feedback.service_name)
    return {"status": "success"}


app.mount(
    "/demo/original",
    StaticFiles(directory=str(settings.sample_root), html=True),
    name="vulnerable-demo",
)


if settings.frontend_dist.exists():
    app.mount(
        "/",
        StaticFiles(directory=str(settings.frontend_dist), html=True),
        name="accesspilot-ui",
    )
else:

    @app.get("/", response_class=HTMLResponse)
    async def development_index() -> str:
        return """
        <!doctype html><html lang="en"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>AccessPilot</title></head><body><main>
        <h1>AccessPilot API is running</h1>
        <p>Build the React interface with <code>npm install && npm run build</code>
        in <code>frontend/</code>, or use its Vite development server.</p>
        <p><a href="/docs">Open API documentation</a></p>
        </main></body></html>
        """


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
