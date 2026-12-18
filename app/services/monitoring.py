"""Continuous accessibility compliance monitoring agent and scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from datetime import timedelta
from pathlib import Path

from app.db import AccessPilotDatabase, get_db
from app.schemas import (
    AccessibilityIssue,
    MonitoringAlert,
    MonitoringComparison,
    MonitoringExecution,
    MonitoringStatus,
    MonitoringTarget,
    MonitoringTargetCreate,
    MonitoringTargetUpdate,
    PageTarget,
    Severity,
    SeverityBreakdown,
    WcagLevel,
    utc_now,
)
from app.services.errors import AccessPilotError, SafetyViolation
from app.services.normalize import normalize_scan_results
from app.services.safety import redact_text, validate_external_http_url, validate_http_url
from app.services.scanner import AccessibilityScanner, accessibility_scanner
from app.settings import get_settings

logger = logging.getLogger("accesspilot.monitoring")

_SEVERITY_WEIGHT = {
    Severity.CRITICAL: 4,
    Severity.SERIOUS: 3,
    Severity.MODERATE: 2,
    Severity.MINOR: 1,
    Severity.UNKNOWN: 0,
}


class ContinuousMonitoringService:
    """Persistent, non-blocking scheduled accessibility monitoring agent."""

    def __init__(
        self,
        *,
        database: AccessPilotDatabase | None = None,
        scanner: AccessibilityScanner | None = None,
    ) -> None:
        self._db = database
        self._scanner = scanner
        self._scheduler_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._in_flight: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    @property
    def db(self) -> AccessPilotDatabase:
        return self._db or get_db()

    @property
    def scanner(self) -> AccessibilityScanner:
        return self._scanner or accessibility_scanner

    async def start_scheduler(self) -> None:
        if self._scheduler_task and not self._scheduler_task.done():
            return
        self._stop_event = asyncio.Event()
        self._scheduler_task = asyncio.create_task(
            self._scheduler_loop(),
            name="accesspilot-monitoring-scheduler",
        )
        logger.info("Continuous monitoring scheduler started.")

    async def stop_scheduler(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._scheduler_task:
            self._scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scheduler_task
            self._scheduler_task = None
        logger.info("Continuous monitoring scheduler stopped.")

    async def _scheduler_loop(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            try:
                await self.run_due_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Monitoring scheduler tick failed")
            poll_seconds = get_settings().monitoring_poll_seconds
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=poll_seconds)
            except TimeoutError:
                continue

    async def run_due_once(self) -> list[MonitoringExecution]:
        due = await self.db.list_due_monitoring_targets(utc_now())
        if not due:
            return []
        tasks: list[asyncio.Task[MonitoringExecution | None]] = []
        for target in due:
            async with self._guard:
                if target.target_id in self._in_flight:
                    continue
                self._in_flight.add(target.target_id)
            tasks.append(asyncio.create_task(self._run_target_guarded(target.target_id)))
        if not tasks:
            return []
        results = await asyncio.gather(*tasks, return_exceptions=True)
        executions: list[MonitoringExecution] = []
        for item in results:
            if isinstance(item, MonitoringExecution):
                executions.append(item)
        return executions

    async def _run_target_guarded(self, target_id: str) -> MonitoringExecution | None:
        try:
            return await self.execute_target_scan(target_id)
        finally:
            async with self._guard:
                self._in_flight.discard(target_id)

    async def register_target(
        self, payload: MonitoringTargetCreate
    ) -> MonitoringTarget:
        self._authorize_target(
            payload.target, allow_private_request=payload.allow_private_network
        )
        return await self.db.create_monitoring_target(payload)

    async def list_targets(self) -> list[MonitoringTarget]:
        return await self.db.list_monitoring_targets()

    async def get_target(self, target_id: str) -> MonitoringTarget:
        target = await self.db.get_monitoring_target(target_id)
        if target is None:
            raise KeyError(f"Unknown monitoring target: {target_id}")
        return target

    async def update_target(
        self, target_id: str, patch: MonitoringTargetUpdate
    ) -> MonitoringTarget:
        current = await self.get_target(target_id)
        if patch.allow_private_network is not None:
            self._authorize_target(
                current.target, allow_private_request=patch.allow_private_network
            )
        updated = await self.db.update_monitoring_target(target_id, patch)
        assert updated is not None
        return updated

    async def set_status(
        self, target_id: str, status: MonitoringStatus
    ) -> MonitoringTarget:
        updated = await self.db.set_monitoring_status(target_id, status)
        if updated is None:
            raise KeyError(f"Unknown monitoring target: {target_id}")
        return updated

    async def list_executions(
        self, target_id: str, limit: int = 50
    ) -> list[MonitoringExecution]:
        await self.get_target(target_id)
        return await self.db.list_monitoring_executions(target_id, limit=limit)

    async def list_alerts(
        self, target_id: str | None = None, limit: int = 100
    ) -> list[MonitoringAlert]:
        if target_id:
            await self.get_target(target_id)
        return await self.db.list_monitoring_alerts(target_id=target_id, limit=limit)

    async def acknowledge_alert(self, alert_id: str) -> MonitoringAlert:
        alert = await self.db.acknowledge_alert(alert_id)
        if alert is None:
            raise KeyError(f"Unknown alert: {alert_id}")
        return alert

    async def execute_target_scan(self, target_id: str) -> MonitoringExecution:
        lock = self._locks.setdefault(target_id, asyncio.Lock())
        async with lock:
            target = await self.get_target(target_id)
            execution_id = f"monexec-{uuid.uuid4().hex[:12]}"
            started_at = utc_now()
            previous_executions = await self.db.list_monitoring_executions(
                target_id, limit=25
            )
            previous_completed = next(
                (ex for ex in previous_executions if ex.status == "completed"),
                None,
            )
            historical_seen_ids = {
                issue.id
                for ex in previous_executions
                if ex.status == "completed"
                for issue in ex.issues
            }
            known_repaired_ids = await self.db.get_known_repaired_issue_ids(
                target.target
            )

            running = MonitoringExecution(
                execution_id=execution_id,
                target_id=target_id,
                status="running",
                started_at=started_at,
            )
            await self.db.save_monitoring_execution(running)

            max_attempts = 1 + get_settings().monitoring_max_retries
            last_exc: Exception | None = None
            issues: list[AccessibilityIssue] = []

            for attempt in range(max_attempts):
                try:
                    pages, workspace, allow_private = self._resolve_pages(target)
                    scans = await self.scanner.scan(
                        pages,
                        run_id=f"monitoring-{target_id}",
                        phase=execution_id,
                        workspace=workspace,
                        wcag_level=target.wcag_level,
                        allow_private_network=allow_private,
                    )
                    scan_errors = [scan.error for scan in scans if scan.error]
                    if len(scans) != len(pages) or scan_errors:
                        raise AccessPilotError(
                            "; ".join(err for err in scan_errors if err)
                            or "Monitoring scan produced incomplete results"
                        )
                    issues = normalize_scan_results(scans)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if attempt + 1 < max_attempts:
                        await asyncio.sleep(0.5 * (attempt + 1))

            completed_at = utc_now()
            next_scan_at = completed_at + timedelta(seconds=target.frequency_seconds)

            if last_exc is not None:
                error_text = redact_text(str(last_exc), limit=1000)
                failed_exec = MonitoringExecution(
                    execution_id=execution_id,
                    target_id=target_id,
                    status="failed",
                    started_at=started_at,
                    completed_at=completed_at,
                    error=error_text,
                )
                await self.db.save_monitoring_execution(failed_exec)
                await self.db.update_monitoring_after_scan(
                    target_id,
                    last_scan_at=completed_at,
                    next_scan_at=next_scan_at,
                    run_status="failed",
                    last_error=error_text,
                    consecutive_failures=target.consecutive_failures + 1,
                )
                await self.db.save_monitoring_alerts(
                    [
                        MonitoringAlert(
                            alert_id=f"alert-{uuid.uuid4().hex[:12]}",
                            target_id=target_id,
                            execution_id=execution_id,
                            alert_type="scan_failed",
                            severity=Severity.SERIOUS,
                            title=f"Monitoring scan failed for {target.name}",
                            message=error_text,
                            issue_ids=[],
                            acknowledged=False,
                            created_at=completed_at,
                        )
                    ]
                )
                return failed_exec

            comparison = _compare_monitoring_issues(
                issues=issues,
                previous=previous_completed,
                historical_seen_ids=historical_seen_ids,
                known_repaired_ids=known_repaired_ids,
            )
            breakdown = _severity_breakdown(issues)
            completed_exec = MonitoringExecution(
                execution_id=execution_id,
                target_id=target_id,
                status="completed",
                started_at=started_at,
                completed_at=completed_at,
                total_issues=len(issues),
                severity_breakdown=breakdown,
                comparison=comparison,
                issues=issues,
            )
            await self.db.save_monitoring_execution(completed_exec)
            await self.db.update_monitoring_after_scan(
                target_id,
                last_scan_at=completed_at,
                next_scan_at=next_scan_at,
                run_status="completed",
                last_error=None,
                consecutive_failures=0,
            )
            alerts = _build_alerts(
                target=target,
                execution_id=execution_id,
                issues=issues,
                comparison=comparison,
                has_previous=previous_completed is not None,
                created_at=completed_at,
            )
            await self.db.save_monitoring_alerts(alerts)
            return completed_exec

    def _authorize_target(
        self, target: str, *, allow_private_request: bool
    ) -> None:
        settings = get_settings()
        if target == "sample://vulnerable-app":
            return
        candidate = Path(target).expanduser()
        if candidate.exists():
            resolved = candidate.resolve()
            if not resolved.is_dir():
                raise AccessPilotError("Local monitoring target must be a directory")
            if not any(
                _is_within(resolved, root)
                for root in settings.allowed_source_root_paths
            ):
                raise SafetyViolation(
                    "Local monitoring target is outside ACCESSPILOT_ALLOWED_SOURCE_ROOTS"
                )
            return
        allow_private = allow_private_request and settings.allow_private_network_targets
        validate_external_http_url(target, allow_private=allow_private)

    def _resolve_pages(
        self, target: MonitoringTarget
    ) -> tuple[list[PageTarget], Path | None, bool]:
        settings = get_settings()
        routes = target.routes or ["/"]
        if target.target == "sample://vulnerable-app":
            base = os.getenv("ACCESSPILOT_PUBLIC_BASE_URL", "http://127.0.0.1:8000")
            base_url = validate_http_url(f"{base.rstrip('/')}/demo/original/")
            pages = [
                PageTarget(
                    route=route,
                    url=base_url
                    if route == "/"
                    else f"{base_url.rstrip('/')}/{route.lstrip('/')}",
                )
                for route in routes
            ]
            return pages, settings.sample_root, True

        candidate = Path(target.target).expanduser()
        if candidate.exists():
            resolved = candidate.resolve()
            if not any(
                _is_within(resolved, root)
                for root in settings.allowed_source_root_paths
            ):
                raise SafetyViolation(
                    "Local monitoring target is outside ACCESSPILOT_ALLOWED_SOURCE_ROOTS"
                )
            pages = []
            for route in routes:
                rel = route.lstrip("/") or "index.html"
                html_path = resolved / rel
                if html_path.is_dir():
                    html_path /= "index.html"
                if not html_path.exists():
                    html_path = resolved / "index.html"
                pages.append(
                    PageTarget(route=route, url=html_path.resolve().as_uri())
                )
            return pages, resolved, False

        allow_private = (
            target.allow_private_network and settings.allow_private_network_targets
        )
        base_url = validate_external_http_url(target.target, allow_private=allow_private)
        pages = []
        for route in routes:
            if route.startswith(("http://", "https://")):
                url = validate_external_http_url(route, allow_private=allow_private)
            else:
                url = f"{base_url.rstrip('/')}/{route.lstrip('/')}" if route != "/" else base_url
            pages.append(PageTarget(route=route, url=url))
        return pages, None, allow_private


def _compare_monitoring_issues(
    *,
    issues: list[AccessibilityIssue],
    previous: MonitoringExecution | None,
    historical_seen_ids: set[str],
    known_repaired_ids: set[str],
) -> MonitoringComparison:
    current_by_id = {issue.id: issue for issue in issues}
    current_ids = set(current_by_id)
    if previous is None:
        return MonitoringComparison(
            new_issue_ids=sorted(current_ids),
            resolved_issue_ids=[],
            recurring_issue_ids=[],
            persistent_issue_ids=[],
            severity_escalated_ids=[],
            regressed_after_repair_ids=sorted(current_ids & known_repaired_ids),
        )

    prev_by_id = {issue.id: issue for issue in previous.issues}
    prev_ids = set(prev_by_id)
    appeared = current_ids - prev_ids
    recurring = sorted(appeared & historical_seen_ids)
    new_ids = sorted(appeared - historical_seen_ids)
    resolved = sorted(prev_ids - current_ids)
    persistent = sorted(current_ids & prev_ids)

    escalated: list[str] = []
    for issue_id in persistent:
        prev_sev = _SEVERITY_WEIGHT.get(prev_by_id[issue_id].severity, 0)
        curr_sev = _SEVERITY_WEIGHT.get(current_by_id[issue_id].severity, 0)
        if curr_sev > prev_sev:
            escalated.append(issue_id)

    regressed = sorted(current_ids & known_repaired_ids)
    return MonitoringComparison(
        new_issue_ids=new_ids,
        resolved_issue_ids=resolved,
        recurring_issue_ids=recurring,
        persistent_issue_ids=persistent,
        severity_escalated_ids=sorted(escalated),
        regressed_after_repair_ids=regressed,
    )


def _severity_breakdown(issues: list[AccessibilityIssue]) -> SeverityBreakdown:
    counts = {s: 0 for s in Severity}
    for issue in issues:
        counts[issue.severity] = counts.get(issue.severity, 0) + 1
    return SeverityBreakdown(
        critical=counts[Severity.CRITICAL],
        serious=counts[Severity.SERIOUS],
        moderate=counts[Severity.MODERATE],
        minor=counts[Severity.MINOR],
        unknown=counts[Severity.UNKNOWN],
    )


def _build_alerts(
    *,
    target: MonitoringTarget,
    execution_id: str,
    issues: list[AccessibilityIssue],
    comparison: MonitoringComparison,
    has_previous: bool,
    created_at,
) -> list[MonitoringAlert]:
    by_id = {issue.id: issue for issue in issues}
    alerts: list[MonitoringAlert] = []

    def _highest_severity(ids: list[str]) -> Severity:
        best = Severity.MODERATE
        for iid in ids:
            issue = by_id.get(iid)
            if issue and _SEVERITY_WEIGHT[issue.severity] > _SEVERITY_WEIGHT[best]:
                best = issue.severity
        return best

    if comparison.regressed_after_repair_ids:
        ids = comparison.regressed_after_repair_ids
        alerts.append(
            MonitoringAlert(
                alert_id=f"alert-{uuid.uuid4().hex[:12]}",
                target_id=target.target_id,
                execution_id=execution_id,
                alert_type="regression_after_repair",
                severity=_highest_severity(ids),
                title=f"Regression after previous repair on {target.name}",
                message=f"{len(ids)} previously repaired accessibility violation(s) reappeared.",
                issue_ids=ids,
                acknowledged=False,
                created_at=created_at,
            )
        )
    if comparison.recurring_issue_ids:
        ids = comparison.recurring_issue_ids
        alerts.append(
            MonitoringAlert(
                alert_id=f"alert-{uuid.uuid4().hex[:12]}",
                target_id=target.target_id,
                execution_id=execution_id,
                alert_type="recurring_violation",
                severity=_highest_severity(ids),
                title=f"Recurring accessibility violation(s) on {target.name}",
                message=f"{len(ids)} previously resolved violation(s) recurred.",
                issue_ids=ids,
                acknowledged=False,
                created_at=created_at,
            )
        )
    if comparison.severity_escalated_ids:
        ids = comparison.severity_escalated_ids
        alerts.append(
            MonitoringAlert(
                alert_id=f"alert-{uuid.uuid4().hex[:12]}",
                target_id=target.target_id,
                execution_id=execution_id,
                alert_type="severity_increased",
                severity=_highest_severity(ids),
                title=f"Severity escalated on {target.name}",
                message=f"{len(ids)} violation(s) increased in severity since the last scan.",
                issue_ids=ids,
                acknowledged=False,
                created_at=created_at,
            )
        )
    if has_previous and comparison.new_issue_ids:
        ids = comparison.new_issue_ids
        alerts.append(
            MonitoringAlert(
                alert_id=f"alert-{uuid.uuid4().hex[:12]}",
                target_id=target.target_id,
                execution_id=execution_id,
                alert_type="new_violation",
                severity=_highest_severity(ids),
                title=f"New accessibility violation(s) detected on {target.name}",
                message=f"{len(ids)} new accessibility violation(s) detected compared to the prior scan.",
                issue_ids=ids,
                acknowledged=False,
                created_at=created_at,
            )
        )
    return alerts


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


monitoring_service = ContinuousMonitoringService()
