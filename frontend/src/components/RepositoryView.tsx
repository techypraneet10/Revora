import { useEffect, useState } from "react";
import { AuthUser, checkBackendHealth, getRunStatus, HandoffResult } from "../api/client";

interface RepositoryViewProps {
  user: AuthUser | null;
  activeHandoff?: HandoffResult | null;
}

export function RepositoryView({ user, activeHandoff = null }: RepositoryViewProps) {
  const [health, setHealth] = useState<{ reachable: boolean; detail: string }>({
    reachable: false,
    detail: "Checking backend connection…",
  });
  const [liveStage, setLiveStage] = useState<string | null>(activeHandoff?.stage ?? null);
  const [runError, setRunError] = useState<string | null>(null);

  useEffect(() => {
    void checkBackendHealth().then(setHealth);
  }, []);

  useEffect(() => {
    setLiveStage(activeHandoff?.stage ?? null);
    setRunError(null);
  }, [activeHandoff?.job_id, activeHandoff?.stage]);

  async function handleRefreshRun() {
    if (!user || !activeHandoff) return;
    try {
      const status = await getRunStatus(activeHandoff.job_id);
      setLiveStage(status.stage);
      setRunError(status.error_detail);
    } catch (err) {
      setRunError(err instanceof Error ? err.message : "Failed to refresh run status.");
    }
  }

  return (
    <section className="repo-panel" aria-label="Repository Mode">
      <h2>Repository Mode</h2>
      <p className="repo-meta">
        Status: <strong>{health.reachable ? "Connected" : "Unavailable"}</strong> — {health.detail}
      </p>
      <p className="repo-meta">
        Auth session:{" "}
        {user
          ? `Signed in as ${user.email ?? user.account_id}`
          : "Signed out — use Sign in to authenticate runs."}
      </p>
      <p className="repo-meta">
        CLI equivalent: <code>revora repair --input request.json</code>
      </p>

      {activeHandoff && (
        <div className="handoff-summary-card" aria-label="Handed off repository run">
          <div className="handoff-summary-header">
            <strong>Run {activeHandoff.job_id}</strong>
            <span className="status-badge status-generated">{liveStage ?? activeHandoff.stage}</span>
          </div>
          <p className="repo-meta">
            <strong>Repository:</strong> <code>{activeHandoff.repo_path}</code>
          </p>
          <p className="repo-meta">
            <strong>Base revision:</strong> <code>{activeHandoff.target_ref}</code>
          </p>
          <p className="repo-meta">
            <strong>Task:</strong> {activeHandoff.task}
          </p>
          {runError && (
            <p className="repo-meta" role="alert">
              <strong>Error:</strong> {runError}
            </p>
          )}
          {user && (
            <div>
              <button type="button" className="ws-btn" onClick={() => void handleRefreshRun()}>
                Refresh run status
              </button>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
