from __future__ import annotations

import asyncio
import functools
import http.server
import socketserver
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import AccessPilotDatabase
from app.schemas import (
    MonitoringStatus,
    MonitoringTargetCreate,
    MonitoringTargetUpdate,
)
from app.services.monitoring import ContinuousMonitoringService


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        del format, args


@pytest.fixture
def local_site(tmp_path: Path):
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    index = site_dir / "index.html"
    index.write_text(
        "<!doctype html><html><head><title>Monitored</title></head>"
        "<body><h1>Demo</h1><img src='logo.png'></body></html>\n",
        encoding="utf-8",
        newline="\n",
    )
    handler = functools.partial(_QuietHandler, directory=str(site_dir))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/", index
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.asyncio
async def test_continuous_monitoring_executes_scheduled_cycles_and_detects_deltas(
    tmp_path: Path,
    local_site: tuple[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(__file__).resolve().parents[2]
    if not (root / "scanner" / "node_modules" / "@axe-core" / "playwright").exists():
        pytest.skip("scanner dependencies are not installed")

    url, index_file = local_site
    monkeypatch.setenv("ACCESSPILOT_ALLOW_PRIVATE_NETWORK_TARGETS", "true")
    monkeypatch.setenv("ACCESSPILOT_MONITORING_POLL_SECONDS", "0.3")
    from app.settings import get_settings

    get_settings.cache_clear()

    db = AccessPilotDatabase(tmp_path / "monitoring.db")
    await db.initialize()
    service = ContinuousMonitoringService(database=db)

    target = await service.register_target(
        MonitoringTargetCreate(
            name="Local Test Site",
            target=url,
            routes=["/"],
            wcag_level="AA",
            frequency_seconds=5,
            allow_private_network=True,
        )
    )
    assert target.status == MonitoringStatus.ACTIVE

    # Cycle 1: baseline scan via scheduler due execution.
    execs_1 = await service.run_due_once()
    assert len(execs_1) == 1
    assert execs_1[0].status == "completed"
    assert execs_1[0].total_issues >= 2  # html-has-lang + image-alt

    # Pause -> due runner must NOT execute while paused.
    paused = await service.set_status(target.target_id, MonitoringStatus.PAUSED)
    assert paused.status == MonitoringStatus.PAUSED
    assert await service.run_due_once() == []

    # Fix image-alt, introduce unlabelled input -> resume -> Cycle 2!
    index_file.write_text(
        '<!doctype html><html><head><title>Monitored</title></head>'
        '<body><main><h1>Demo</h1><img src="logo.png" alt="Logo">'
        '<input id="email" type="email"></main></body></html>\n',
        encoding="utf-8",
        newline="\n",
    )
    await service.set_status(target.target_id, MonitoringStatus.ACTIVE)
    execs_2 = await service.run_due_once()
    assert len(execs_2) == 1
    cycle2 = execs_2[0]
    assert cycle2.status == "completed"
    assert len(cycle2.comparison.resolved_issue_ids) >= 1
    assert len(cycle2.comparison.new_issue_ids) >= 1
    assert len(cycle2.comparison.persistent_issue_ids) >= 1

    alerts_after_2 = await service.list_alerts(target.target_id)
    assert any(a.alert_type == "new_violation" for a in alerts_after_2)

    # Re-introduce image-alt in Cycle 3 -> detects recurring violation!
    index_file.write_text(
        '<!doctype html><html><head><title>Monitored</title></head>'
        '<body><main><h1>Demo</h1><img src="logo.png">'
        '<input id="email" type="email"></main></body></html>\n',
        encoding="utf-8",
        newline="\n",
    )
    await db.update_monitoring_target(
        target.target_id,
        MonitoringTargetUpdate(frequency_seconds=5),
    )
    # Force next_scan_at to now by resuming, then wait briefly via background scheduler!
    await service.set_status(target.target_id, MonitoringStatus.ACTIVE)
    await service.start_scheduler()
    try:
        for _ in range(40):
            history = await service.list_executions(target.target_id)
            if len(history) >= 3 and history[0].status == "completed":
                break
            await asyncio.sleep(0.5)
    finally:
        await service.stop_scheduler()

    history = await service.list_executions(target.target_id)
    assert len(history) >= 3
    cycle3 = history[0]
    assert len(cycle3.comparison.recurring_issue_ids) >= 1
    alerts_after_3 = await service.list_alerts(target.target_id)
    assert any(a.alert_type == "recurring_violation" for a in alerts_after_3)
    get_settings.cache_clear()


def test_monitoring_and_overview_rest_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACCESSPILOT_DATABASE_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("ACCESSPILOT_CHECKPOINT_DB_PATH", str(tmp_path / "cp.db"))
    from app.settings import get_settings

    get_settings.cache_clear()
    from app.fast_api_app import app

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        overview = client.get("/api/overview")
        assert overview.status_code == 200
        assert "total_assessments" in overview.json()

        runs = client.get("/api/runs")
        assert runs.status_code == 200
        assert isinstance(runs.json(), list)

        reg = client.post(
            "/api/monitoring/targets",
            json={
                "name": "Demo Monitor",
                "target": "sample://vulnerable-app",
                "routes": ["/"],
                "wcag_level": "AA",
                "frequency_seconds": 60,
                "allow_private_network": True,
            },
        )
        assert reg.status_code == 201
        target_id = reg.json()["target_id"]

        paused = client.post(f"/api/monitoring/targets/{target_id}/pause")
        assert paused.status_code == 200
        assert paused.json()["status"] == "paused"

        resumed = client.post(f"/api/monitoring/targets/{target_id}/resume")
        assert resumed.status_code == 200
        assert resumed.json()["status"] == "active"

        stopped = client.post(f"/api/monitoring/targets/{target_id}/stop")
        assert stopped.status_code == 200
        assert stopped.json()["status"] == "stopped"
    get_settings.cache_clear()


def test_adk_orchestrator_and_diagnosis_changes_endpoints(
    tmp_path: Path,
) -> None:
    import os
    import socket
    import subprocess
    import sys
    import time
    import httpx

    root = Path(__file__).resolve().parents[2]
    if not (root / "scanner" / "node_modules" / "@axe-core" / "playwright").exists():
        pytest.skip("scanner dependencies are not installed")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "ACCESSPILOT_DATABASE_PATH": str(tmp_path / "adk.db"),
            "ACCESSPILOT_CHECKPOINT_DB_PATH": str(tmp_path / "adk_cp.db"),
            "ACCESSPILOT_WORKSPACE_ROOT": str(tmp_path / "ws"),
            "ACCESSPILOT_ARTIFACT_ROOT": str(tmp_path / "art"),
            "ACCESSPILOT_DETERMINISTIC_SPECIALISTS": "true",
            "ACCESSPILOT_ORCHESTRATOR": "adk",
            "ACCESSPILOT_PUBLIC_BASE_URL": url,
        }
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.fast_api_app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=root,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{url}/api/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        else:
            raise RuntimeError("ADK test server did not start")

        resp = httpx.post(
            f"{url}/api/runs",
            json={
                "target": "sample://vulnerable-app",
                "demo_mode": True,
                "routes": ["/"],
                "llm_provider": "deterministic",
            },
            timeout=10,
        )
        assert resp.status_code == 202
        run_id = resp.json()["run_id"]

        deadline = time.monotonic() + 90
        state = None
        while time.monotonic() < deadline:
            snap = httpx.get(f"{url}/api/runs/{run_id}", timeout=5).json()
            if snap["state"]["status"] in {"waiting_for_approval", "failed"}:
                state = snap["state"]
                break
            time.sleep(0.3)
        assert state is not None
        assert state["error"] is None
        assert state["orchestrator"] == "adk"
        assert state["verification"]["passed"] is True

        diag = httpx.get(f"{url}/api/runs/{run_id}/diagnosis", timeout=5)
        assert diag.status_code == 200
        assert len(diag.json()["findings"]) > 0
        assert diag.json()["findings"][0]["root_cause"]

        changes = httpx.get(f"{url}/api/runs/{run_id}/changes", timeout=5)
        assert changes.status_code == 200
        assert len(changes.json()) >= 1
        assert changes.json()[0]["original_content"] is not None
        assert changes.json()[0]["modified_content"] is not None

        diff_hash = state["verification"]["diff_sha256"]
        app_resp = httpx.post(
            f"{url}/api/runs/{run_id}/approval",
            json={
                "decision": "approve",
                "expected_diff_sha256": diff_hash,
                "reviewer_note": "ADK dry run approval",
            },
            timeout=10,
        )
        assert app_resp.status_code == 202

        deadline = time.monotonic() + 30
        snap = {}
        while time.monotonic() < deadline:
            snap = httpx.get(f"{url}/api/runs/{run_id}", timeout=5).json()
            if snap["state"]["status"] in {"completed", "failed"}:
                break
            time.sleep(0.25)
        assert snap["state"]["status"] == "completed"

        approvals = httpx.get(f"{url}/api/runs/{run_id}/approvals", timeout=5)
        assert approvals.status_code == 200
        assert len(approvals.json()) == 1
        assert approvals.json()[0]["decision"] == "approve"
    finally:
        proc.terminate()
        proc.wait(timeout=10)
