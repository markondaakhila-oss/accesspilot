import type { AgentExecutionStep, RunView } from "../types";
import { AlertIcon, CheckIcon, SparkIcon } from "./Icons";

function StepBadge({ status }: { status: AgentExecutionStep["status"] }) {
  if (status === "completed") {
    return (
      <span className="agent-step-badge status-completed">
        <CheckIcon /> Completed
      </span>
    );
  }
  if (status === "failed") {
    return (
      <span className="agent-step-badge status-failed">
        <AlertIcon /> Failed
      </span>
    );
  }
  if (status === "running") {
    return (
      <span className="agent-step-badge status-running">
        <span className="spinner" aria-hidden="true" /> Running
      </span>
    );
  }
  if (status === "skipped") {
    return <span className="agent-step-badge status-skipped">Skipped</span>;
  }
  return <span className="agent-step-badge status-pending">Pending</span>;
}

export function AgentTimeline({ run }: { run: RunView }) {
  const steps = run.agentSteps ?? [];

  return (
    <section
      id="agent-timeline"
      className="workspace-panel agent-timeline-panel"
      aria-labelledby="agent-timeline-title"
    >
      <header className="panel-heading">
        <div>
          <p className="section-kicker">
            <span>Multi-agent orchestration</span>
          </p>
          <h2 id="agent-timeline-title">AI Agent Execution Timeline</h2>
          <p>
            Step-by-step execution trace across specialized scanning, diagnosis,
            planning, repair, verification, and approval nodes.
          </p>
        </div>
        <span className="count-badge">
          {run.orchestrator ? run.orchestrator.toUpperCase() : "LANGGRAPH"} ·{" "}
          {steps.length} steps
        </span>
      </header>

      {steps.length > 0 ? (
        <ol className="agent-timeline-list">
          {steps.map((step, index) => (
            <li
              key={`${step.stage}-${step.agentName}-${index}`}
              className={`agent-timeline-item is-${step.status}`}
            >
              <div className="agent-timeline-head">
                <span className="agent-step-index">
                  {String(index + 1).padStart(2, "0")}
                </span>
                <div className="agent-step-meta">
                  <strong>{step.agentName}</strong>
                  <small>
                    Stage: <code>{step.stage}</code> · {step.progress}%
                  </small>
                </div>
                <StepBadge status={step.status} />
              </div>
              <p className="agent-step-output">
                {step.outputSummary || "Completed workflow transition."}
              </p>
            </li>
          ))}
        </ol>
      ) : (
        <div className="panel-empty compact-empty">
          <span aria-hidden="true">
            <SparkIcon />
          </span>
          <h3>Awaiting agent execution</h3>
          <p>Agent progress updates will stream here as nodes execute.</p>
        </div>
      )}
    </section>
  );
}
