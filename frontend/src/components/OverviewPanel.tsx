import type { OverviewMetrics, RunSummary, RunView } from "../types";
import { CheckIcon, RefreshIcon, ShieldCheckIcon } from "./Icons";

interface OverviewPanelProps {
  overview: OverviewMetrics | null;
  runs: RunSummary[];
  currentRun: RunView | null;
  loading: boolean;
  onRefresh: () => void;
  onSelectRun: (runId: string) => void;
}

function SeverityChart({ overview }: { overview: OverviewMetrics }) {
  const items = [
    { label: "Critical", value: overview.severity_breakdown.critical, color: "#ff8f97" },
    { label: "Serious", value: overview.severity_breakdown.serious, color: "#f4c56b" },
    { label: "Moderate", value: overview.severity_breakdown.moderate, color: "#79c9f5" },
    { label: "Minor", value: overview.severity_breakdown.minor, color: "#73d6a4" },
  ];
  const maxValue = Math.max(1, ...items.map((item) => item.value));

  return (
    <div className="chart-card">
      <h3>Severity distribution</h3>
      <p className="chart-subtitle">Baseline findings recorded across all persisted runs</p>
      <svg
        className="chart-svg"
        viewBox="0 0 360 150"
        role="img"
        aria-label="Bar chart of accessibility issue severity distribution"
      >
        <title>Severity distribution across persisted assessments</title>
        {items.map((item, idx) => {
          const y = 14 + idx * 33;
          const barWidth = Math.round((item.value / maxValue) * 200);
          return (
            <g key={item.label}>
              <text x="4" y={y + 16} fill="#9dafc4" fontSize="12">
                {item.label}
              </text>
              <rect
                x="78"
                y={y + 3}
                width="200"
                height="16"
                rx="4"
                fill="#101d2f"
              />
              <rect
                x="78"
                y={y + 3}
                width={barWidth}
                height="16"
                rx="4"
                fill={item.color}
              />
              <text x="290" y={y + 16} fill="#e8f0fb" fontSize="12" fontWeight="700">
                {item.value}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}

function BeforeAfterChart({
  overview,
  currentRun,
}: {
  overview: OverviewMetrics;
  currentRun: RunView | null;
}) {
  const before = currentRun ? currentRun.beforeCount : overview.total_issues;
  const after = currentRun
    ? (currentRun.afterCount ?? currentRun.remainingCount)
    : overview.unresolved_issues;
  const fixed = currentRun ? currentRun.fixedCount : overview.verified_repairs;
  const maxVal = Math.max(1, before, after, fixed);

  const bars = [
    { label: "Baseline", value: before, color: "#f4c56b" },
    { label: "Verified fixed", value: fixed, color: "#73d6a4" },
    { label: "Remaining", value: after, color: "#ff8f97" },
  ];

  return (
    <div className="chart-card">
      <h3>
        {currentRun ? "Current run before vs. after" : "Aggregate repair effectiveness"}
      </h3>
      <p className="chart-subtitle">
        {currentRun
          ? `Run ${currentRun.id.slice(0, 8)} verified comparison`
          : "All verified runs stored in SQLite"}
      </p>
      <svg
        className="chart-svg"
        viewBox="0 0 360 150"
        role="img"
        aria-label="Before and after accessibility issue comparison chart"
      >
        <title>Before and after issue counts</title>
        {bars.map((bar, idx) => {
          const x = 35 + idx * 105;
          const height = Math.round((bar.value / maxVal) * 85);
          const y = 110 - height;
          return (
            <g key={bar.label}>
              <rect x={x} y="25" width="60" height="85" rx="6" fill="#101d2f" />
              <rect x={x} y={y} width="60" height={height} rx="6" fill={bar.color} />
              <text
                x={x + 30}
                y={Math.max(18, y - 5)}
                textAnchor="middle"
                fill="#e8f0fb"
                fontSize="12"
                fontWeight="700"
              >
                {bar.value}
              </text>
              <text
                x={x + 30}
                y="132"
                textAnchor="middle"
                fill="#9dafc4"
                fontSize="11"
              >
                {bar.label}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}

export function OverviewPanel({
  overview,
  runs,
  currentRun,
  loading,
  onRefresh,
  onSelectRun,
}: OverviewPanelProps) {
  return (
    <section className="overview-section" aria-labelledby="overview-title">
      <header className="panel-heading">
        <div>
          <p className="section-kicker">
            <span>Compliance overview</span>
          </p>
          <h2 id="overview-title">Persisted Accessibility & Repair Metrics</h2>
          <p>
            Aggregated directly from SQLite assessment records, verification reports,
            and continuous monitoring alerts.
          </p>
        </div>
        <button
          className="button button-secondary"
          type="button"
          onClick={onRefresh}
          disabled={loading}
        >
          <RefreshIcon className={loading ? "is-spinning" : ""} /> Refresh overview
        </button>
      </header>

      {overview ? (
        <>
          <div className="metrics-strip overview-strip">
            <div>
              <span>Total assessments</span>
              <strong>{overview.total_assessments}</strong>
              <small>Persisted in SQLite</small>
            </div>
            <div>
              <span>Total issues found</span>
              <strong>{overview.total_issues}</strong>
              <small>
                {overview.severity_breakdown.critical} critical ·{" "}
                {overview.severity_breakdown.serious} serious
              </small>
            </div>
            <div>
              <span>Verified repairs</span>
              <strong>{overview.verified_repairs}</strong>
              <small>{overview.unresolved_issues} unresolved remaining</small>
            </div>
            <div>
              <span>Compliance progress</span>
              <strong>{overview.compliance_progress_pct}%</strong>
              <small>
                {overview.active_monitors} active monitor(s) ·{" "}
                {overview.unacknowledged_alerts} alert(s)
              </small>
            </div>
          </div>

          <div className="charts-grid">
            <SeverityChart overview={overview} />
            <BeforeAfterChart overview={overview} currentRun={currentRun} />
          </div>
        </>
      ) : (
        <div className="panel-empty compact-empty">
          <p>Loading persisted overview metrics…</p>
        </div>
      )}

      <div className="history-panel workspace-panel">
        <header className="panel-heading">
          <div>
            <h3>Assessment History</h3>
            <p>Load any previous run across restarts for inspection or approval.</p>
          </div>
          <span className="count-badge">{runs.length} runs</span>
        </header>

        {runs.length > 0 ? (
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Run</th>
                  <th>Target</th>
                  <th>Engine</th>
                  <th>Status</th>
                  <th>Before / Fixed / Left</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {runs.map((item) => (
                  <tr key={item.run_id}>
                    <td>
                      <code>{item.run_id.slice(0, 8)}</code>
                    </td>
                    <td>
                      <span className="truncate-cell" title={item.target}>
                        {item.target}
                      </span>
                    </td>
                    <td>
                      <span className="tag-pill">{item.orchestrator}</span>
                    </td>
                    <td>
                      <span className="tag-pill">
                        {item.verification_passed ? <CheckIcon /> : <ShieldCheckIcon />}{" "}
                        {item.status.replace(/_/g, " ")}
                      </span>
                    </td>
                    <td>
                      {item.baseline_issue_count} / {item.fixed_issue_count} /{" "}
                      {item.remaining_issue_count}
                    </td>
                    <td>
                      <button
                        className="button button-secondary button-sm"
                        type="button"
                        onClick={() => onSelectRun(item.run_id)}
                      >
                        Open run
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="inline-empty">
            No assessments recorded yet. Start a scan in the Assessments tab.
          </p>
        )}
      </div>
    </section>
  );
}
