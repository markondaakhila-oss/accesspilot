import { useCallback, useEffect, useState, type FormEvent } from "react";

import {
  acknowledgeAlert,
  controlMonitoringTarget,
  getMonitoringAlerts,
  getMonitoringHistory,
  listMonitoringTargets,
  registerMonitoringTarget,
  triggerMonitoringScan,
  updateMonitoringTarget,
} from "../api";
import type {
  MonitoringAlert,
  MonitoringExecution,
  MonitoringTarget,
} from "../types";
import { AlertIcon, CheckIcon, RadarIcon, RefreshIcon } from "./Icons";

function TrendChart({ history }: { history: MonitoringExecution[] }) {
  const completed = [...history]
    .filter((item) => item.status === "completed")
    .slice(0, 12)
    .reverse();

  if (completed.length === 0) {
    return (
      <div className="panel-empty compact-empty">
        <p>Run at least one monitoring scan cycle to view issue trends over time.</p>
      </div>
    );
  }

  const maxIssues = Math.max(1, ...completed.map((ex) => ex.total_issues));
  const width = 420;
  const height = 140;
  const stepX = completed.length > 1 ? 340 / (completed.length - 1) : 0;

  const points = completed
    .map((ex, idx) => {
      const x = 40 + idx * stepX;
      const y = 110 - Math.round((ex.total_issues / maxIssues) * 80);
      return `${x},${y}`;
    })
    .join(" ");

  return (
    <div className="chart-card">
      <h3>Issue trend over monitoring cycles</h3>
      <p className="chart-subtitle">
        Showing the last {completed.length} completed scheduled scan(s)
      </p>
      <svg
        className="chart-svg"
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label="Line chart of accessibility violations across monitoring cycles"
      >
        <title>Monitoring issue count trend</title>
        <line x1="40" y1="110" x2="390" y2="110" stroke="#26374c" strokeWidth="1" />
        <polyline
          fill="none"
          stroke="#5bddff"
          strokeWidth="2.5"
          points={points}
        />
        {completed.map((ex, idx) => {
          const x = 40 + idx * stepX;
          const y = 110 - Math.round((ex.total_issues / maxIssues) * 80);
          return (
            <g key={ex.execution_id}>
              <circle cx={x} cy={y} r="4.5" fill="#5bddff" />
              <text
                x={x}
                y={Math.max(16, y - 9)}
                textAnchor="middle"
                fill="#e8f0fb"
                fontSize="11"
                fontWeight="700"
              >
                {ex.total_issues}
              </text>
              <text
                x={x}
                y="128"
                textAnchor="middle"
                fill="#9dafc4"
                fontSize="10"
              >
                #{idx + 1}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}

export function MonitoringPanel({
  sampleTarget,
  onAlertCountChange,
}: {
  sampleTarget: string;
  onAlertCountChange?: (count: number) => void;
}) {
  const [targets, setTargets] = useState<MonitoringTarget[]>([]);
  const [selectedId, setSelectedId] = useState<string>("");
  const [history, setHistory] = useState<MonitoringExecution[]>([]);
  const [alerts, setAlerts] = useState<MonitoringAlert[]>([]);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState("");
  const [error, setError] = useState("");

  const [name, setName] = useState("");
  const [targetUrl, setTargetUrl] = useState("");
  const [routes, setRoutes] = useState("/");
  const [wcagLevel, setWcagLevel] = useState("AA");
  const [frequencySeconds, setFrequencySeconds] = useState(300);
  const [allowPrivate, setAllowPrivate] = useState(false);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [nextTargets, nextAlerts] = await Promise.all([
        listMonitoringTargets(),
        getMonitoringAlerts(),
      ]);
      setTargets(nextTargets);
      setAlerts(nextAlerts);
      onAlertCountChange?.(nextAlerts.filter((a) => !a.acknowledged).length);
      const firstTarget = nextTargets[0];
      if (firstTarget && !nextTargets.some((t) => t.target_id === selectedId)) {
        setSelectedId(firstTarget.target_id);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load monitoring state.");
    } finally {
      setLoading(false);
    }
  }, [onAlertCountChange, selectedId]);

  const loadTargetHistory = useCallback(async (targetId: string) => {
    if (!targetId) {
      setHistory([]);
      return;
    }
    try {
      const nextHistory = await getMonitoringHistory(targetId);
      setHistory(nextHistory);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load scan history.");
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  useEffect(() => {
    if (selectedId) {
      void loadTargetHistory(selectedId);
    }
  }, [selectedId, loadTargetHistory]);

  const handleRegister = async (event: FormEvent) => {
    event.preventDefault();
    if (!name.trim() || !targetUrl.trim()) {
      setError("Enter both a monitor name and an authorized target URL or path.");
      return;
    }
    setError("");
    setBusyId("register");
    try {
      const created = await registerMonitoringTarget({
        name: name.trim(),
        target: targetUrl.trim(),
        routes: routes
          .split(/[\n,]/)
          .map((item) => item.trim())
          .filter(Boolean),
        wcag_level: wcagLevel,
        frequency_seconds: Math.max(5, Number(frequencySeconds) || 300),
        allow_private_network: allowPrivate,
      });
      setName("");
      setTargetUrl("");
      setSelectedId(created.target_id);
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not register monitoring target.");
    } finally {
      setBusyId("");
    }
  };

  const handleAction = async (
    targetId: string,
    action: "start" | "pause" | "resume" | "stop" | "scan",
  ) => {
    setBusyId(targetId);
    setError("");
    try {
      if (action === "scan") {
        await triggerMonitoringScan(targetId);
      } else {
        await controlMonitoringTarget(targetId, action);
      }
      await loadAll();
      await loadTargetHistory(targetId);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Monitoring action failed.");
    } finally {
      setBusyId("");
    }
  };

  const handleFrequencyChange = async (target: MonitoringTarget, nextSeconds: number) => {
    setBusyId(target.target_id);
    setError("");
    try {
      await updateMonitoringTarget(target.target_id, { frequency_seconds: nextSeconds });
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not update schedule.");
    } finally {
      setBusyId("");
    }
  };

  const handleAcknowledge = async (alertId: string) => {
    try {
      await acknowledgeAlert(alertId);
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not acknowledge alert.");
    }
  };

  const selectedTarget = targets.find((t) => t.target_id === selectedId);
  const latestCompleted = history.find((item) => item.status === "completed");

  return (
    <section className="monitoring-section" aria-labelledby="monitoring-title">
      <header className="panel-heading">
        <div>
          <p className="section-kicker">
            <span>Continuous compliance</span>
          </p>
          <h2 id="monitoring-title">Continuous Accessibility Monitoring Agent</h2>
          <p>
            Schedule recurring background scans, compare historical snapshots, and
            surface new, resolved, recurring, or regressed violations.
          </p>
        </div>
        <button
          className="button button-secondary"
          type="button"
          onClick={() => void loadAll()}
          disabled={loading}
        >
          <RefreshIcon className={loading ? "is-spinning" : ""} /> Refresh monitoring
        </button>
      </header>

      {error ? (
        <div className="error-notice" role="alert">
          <AlertIcon />
          <p>
            <strong>Monitoring notice</strong>
            {error}
          </p>
        </div>
      ) : null}

      <div className="monitoring-grid">
        <form className="workspace-panel monitoring-form" onSubmit={(e) => void handleRegister(e)}>
          <h3>Register monitoring target</h3>
          <div className="field">
            <label htmlFor="mon-name">Monitor name</label>
            <input
              id="mon-name"
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Production portal or Sample app"
            />
          </div>
          <div className="field">
            <label htmlFor="mon-target">Target URL or local path</label>
            <input
              id="mon-target"
              type="text"
              value={targetUrl}
              onChange={(e) => setTargetUrl(e.target.value)}
              placeholder="https://example.com or sample://vulnerable-app"
            />
            <button
              className="sample-target-button"
              type="button"
              onClick={() => {
                setName((curr) => curr || "Vulnerable Demo Monitor");
                setTargetUrl(sampleTarget);
                setAllowPrivate(true);
              }}
            >
              Use sample target ({sampleTarget})
            </button>
          </div>
          <div className="form-grid">
            <div className="field">
              <label htmlFor="mon-wcag">WCAG level</label>
              <select
                id="mon-wcag"
                value={wcagLevel}
                onChange={(e) => setWcagLevel(e.target.value)}
              >
                <option value="A">Level A</option>
                <option value="AA">Level AA</option>
                <option value="AAA">Level AAA</option>
              </select>
            </div>
            <div className="field">
              <label htmlFor="mon-freq">Frequency (seconds)</label>
              <input
                id="mon-freq"
                type="number"
                min={5}
                max={86400}
                value={frequencySeconds}
                onChange={(e) => setFrequencySeconds(Number(e.target.value))}
              />
            </div>
          </div>
          <div className="field">
            <label htmlFor="mon-routes">Routes</label>
            <input
              id="mon-routes"
              type="text"
              value={routes}
              onChange={(e) => setRoutes(e.target.value)}
              placeholder="/, /pricing"
            />
          </div>
          <label className="confirmation-check">
            <input
              type="checkbox"
              checked={allowPrivate}
              onChange={(e) => setAllowPrivate(e.target.checked)}
            />
            <span>
              Allow authorized private/loopback target (when server policy permits)
            </span>
          </label>
          <button
            className="button button-primary"
            type="submit"
            disabled={busyId === "register"}
          >
            <RadarIcon /> {busyId === "register" ? "Registering…" : "Register & start monitor"}
          </button>
        </form>

        <div className="workspace-panel">
          <header className="panel-heading">
            <div>
              <h3>Registered targets</h3>
              <p>Persisted schedules executed automatically by the background agent.</p>
            </div>
            <span className="count-badge">{targets.length} targets</span>
          </header>

          {targets.length > 0 ? (
            <ul className="monitor-target-list">
              {targets.map((target) => {
                const isSelected = target.target_id === selectedId;
                const isBusy = busyId === target.target_id;
                return (
                  <li
                    key={target.target_id}
                    className={`monitor-target-card${isSelected ? " is-selected" : ""}`}
                  >
                    <div className="monitor-target-head">
                      <button
                        type="button"
                        className="monitor-select-btn"
                        onClick={() => setSelectedId(target.target_id)}
                      >
                        <strong>{target.name}</strong>
                        <code>{target.target}</code>
                      </button>
                      <span className={`monitor-status-pill is-${target.status}`}>
                        {target.status}
                      </span>
                    </div>
                    <div className="monitor-meta-row">
                      <span>Every {target.frequency_seconds}s</span>
                      <span>WCAG {target.wcag_level}</span>
                      <span>
                        Last:{" "}
                        {target.last_scan_at
                          ? new Date(target.last_scan_at).toLocaleTimeString()
                          : "Pending"}
                      </span>
                      <span>
                        Next:{" "}
                        {target.next_scan_at && target.status === "active"
                          ? new Date(target.next_scan_at).toLocaleTimeString()
                          : "—"}
                      </span>
                    </div>
                    {target.last_error ? (
                      <p className="monitor-error">
                        Last error ({target.consecutive_failures}x): {target.last_error}
                      </p>
                    ) : null}
                    <div className="monitor-actions">
                      <button
                        className="button button-primary button-sm"
                        type="button"
                        disabled={isBusy}
                        onClick={() => void handleAction(target.target_id, "scan")}
                      >
                        {isBusy ? "Scanning…" : "Run scan cycle"}
                      </button>
                      {target.status === "active" ? (
                        <button
                          className="button button-secondary button-sm"
                          type="button"
                          disabled={isBusy}
                          onClick={() => void handleAction(target.target_id, "pause")}
                        >
                          Pause
                        </button>
                      ) : (
                        <button
                          className="button button-secondary button-sm"
                          type="button"
                          disabled={isBusy}
                          onClick={() =>
                            void handleAction(
                              target.target_id,
                              target.status === "paused" ? "resume" : "start",
                            )
                          }
                        >
                          {target.status === "paused" ? "Resume" : "Start"}
                        </button>
                      )}
                      {target.status !== "stopped" ? (
                        <button
                          className="button button-danger button-sm"
                          type="button"
                          disabled={isBusy}
                          onClick={() => void handleAction(target.target_id, "stop")}
                        >
                          Stop
                        </button>
                      ) : null}
                      <select
                        aria-label={`Scan frequency for ${target.name}`}
                        value={target.frequency_seconds}
                        disabled={isBusy}
                        onChange={(e) =>
                          void handleFrequencyChange(target, Number(e.target.value))
                        }
                      >
                        <option value={15}>15s</option>
                        <option value={60}>1m</option>
                        <option value={300}>5m</option>
                        <option value={1800}>30m</option>
                        <option value={3600}>1h</option>
                      </select>
                    </div>
                  </li>
                );
              })}
            </ul>
          ) : (
            <p className="inline-empty">
              No monitoring targets registered yet. Add a target on the left to begin
              continuous compliance tracking.
            </p>
          )}
        </div>
      </div>

      {selectedTarget ? (
        <div className="monitoring-detail-grid">
          <div className="workspace-panel">
            <header className="panel-heading">
              <div>
                <h3>History & Violation Delta — {selectedTarget.name}</h3>
                <p>Comparing consecutive scan executions in SQLite.</p>
              </div>
              {latestCompleted ? (
                <span className="count-badge">
                  {latestCompleted.total_issues} active issues
                </span>
              ) : null}
            </header>

            {latestCompleted ? (
              <div className="metrics-strip comparison-strip">
                <div>
                  <span>New</span>
                  <strong>{latestCompleted.comparison.new_issue_ids.length}</strong>
                  <small>first seen</small>
                </div>
                <div>
                  <span>Resolved</span>
                  <strong>{latestCompleted.comparison.resolved_issue_ids.length}</strong>
                  <small>cleared since prior</small>
                </div>
                <div>
                  <span>Recurring</span>
                  <strong>{latestCompleted.comparison.recurring_issue_ids.length}</strong>
                  <small>returned after fix</small>
                </div>
                <div>
                  <span>Persistent</span>
                  <strong>{latestCompleted.comparison.persistent_issue_ids.length}</strong>
                  <small>
                    {latestCompleted.comparison.severity_escalated_ids.length} escalated
                  </small>
                </div>
              </div>
            ) : null}

            <TrendChart history={history} />

            {history.length > 0 ? (
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Cycle</th>
                      <th>Status</th>
                      <th>Total</th>
                      <th>New / Resolved / Recurring</th>
                      <th>Started</th>
                    </tr>
                  </thead>
                  <tbody>
                    {history.map((ex) => (
                      <tr key={ex.execution_id}>
                        <td>
                          <code>{ex.execution_id.slice(0, 12)}</code>
                        </td>
                        <td>
                          <span className="tag-pill">{ex.status}</span>
                        </td>
                        <td>{ex.total_issues}</td>
                        <td>
                          +{ex.comparison.new_issue_ids.length} / −
                          {ex.comparison.resolved_issue_ids.length} / ↻
                          {ex.comparison.recurring_issue_ids.length}
                        </td>
                        <td>{new Date(ex.started_at).toLocaleString()}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="inline-empty">No scan cycles recorded for this target yet.</p>
            )}
          </div>

          <div className="workspace-panel">
            <header className="panel-heading">
              <div>
                <h3>Monitoring Alerts</h3>
                <p>Generated automatically for new, recurring, escalated, or regressed barriers.</p>
              </div>
              <span className="count-badge">
                {alerts.filter((a) => !a.acknowledged).length} unread
              </span>
            </header>

            {alerts.length > 0 ? (
              <ul className="alert-feed">
                {alerts.map((alert) => (
                  <li
                    key={alert.alert_id}
                    className={`alert-card severity-${alert.severity}${
                      alert.acknowledged ? " is-acked" : ""
                    }`}
                  >
                    <div className="alert-card-head">
                      <strong>{alert.title}</strong>
                      <span className="tag-pill">{alert.alert_type.replace(/_/g, " ")}</span>
                    </div>
                    <p>{alert.message}</p>
                    <div className="alert-card-foot">
                      <small>{new Date(alert.created_at).toLocaleString()}</small>
                      {!alert.acknowledged ? (
                        <button
                          className="button button-secondary button-sm"
                          type="button"
                          onClick={() => void handleAcknowledge(alert.alert_id)}
                        >
                          <CheckIcon /> Acknowledge
                        </button>
                      ) : (
                        <span className="acked-label">Acknowledged</span>
                      )}
                    </div>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="inline-empty">
                No monitoring alerts generated yet.
              </p>
            )}
          </div>
        </div>
      ) : null}
    </section>
  );
}
