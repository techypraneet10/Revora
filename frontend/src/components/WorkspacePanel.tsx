import { useEffect, useState } from "react";
import { VerificationStatus, WorkspaceVersion } from "../api/client";

type WorkspaceTab = "preview" | "diff" | "verification";

interface WorkspacePanelProps {
  versions: WorkspaceVersion[];
  selectedVersion: WorkspaceVersion;
  onSelectVersion: (versionId: string) => void;
  onVerifyVersion: (versionId: string) => void;
  verifyingVersionId: string | null;
  onDownloadZip: (version: WorkspaceVersion) => void;
  onOpenHandoff: (version: WorkspaceVersion) => void;
}

const STATUS_LABELS: Record<VerificationStatus, string> = {
  generated: "Generated",
  passed: "Passed",
  failed: "Failed",
  unverified: "Unverified",
};

export function WorkspacePanel({
  versions,
  selectedVersion,
  onSelectVersion,
  onVerifyVersion,
  verifyingVersionId,
  onDownloadZip,
  onOpenHandoff,
}: WorkspacePanelProps) {
  const [activeTab, setActiveTab] = useState<WorkspaceTab>("preview");
  const filePaths = selectedVersion.manifest.map((m) => m.path);
  const [selectedFile, setSelectedFile] = useState<string>(() => filePaths[0] ?? "");
  const [copiedFile, setCopiedFile] = useState(false);

  useEffect(() => {
    if (!filePaths.includes(selectedFile)) {
      setSelectedFile(filePaths[0] ?? "");
    }
    setCopiedFile(false);
  }, [selectedVersion.version_id, filePaths, selectedFile]);

  function handleCopyCode() {
    if (!selectedFile) return;
    const text = selectedVersion.files[selectedFile] ?? "";
    void navigator.clipboard?.writeText(text).then(() => {
      setCopiedFile(true);
      setTimeout(() => setCopiedFile(false), 1500);
    });
  }

  const isVerifying = verifyingVersionId === selectedVersion.version_id;
  const statusLabel = STATUS_LABELS[selectedVersion.verification_status];

  return (
    <section className="workspace-panel" aria-label="Versioned project workspace">
      <div className="workspace-panel-header">
        <div>
          <div className="workspace-panel-title">
            Workspace v{selectedVersion.version_number}
            <span className="status-badge" data-testid="version-language-badge">
              {selectedVersion.language}
            </span>
            <span
              className={`status-badge status-${selectedVersion.verification_status}`}
              data-testid="version-status-badge"
            >
              {statusLabel}
            </span>
          </div>
          <div className="workspace-panel-subtitle">
            {selectedVersion.summary}
            {selectedVersion.parent_version_id
              ? ` · parent ${selectedVersion.parent_version_id}`
              : " · initial version"}
            {selectedVersion.run_command ? ` · run: ${selectedVersion.run_command}` : ""}
          </div>
        </div>

        <div className="workspace-actions">
          <button
            type="button"
            className="ws-btn ws-btn-primary"
            onClick={() => onVerifyVersion(selectedVersion.version_id)}
            disabled={isVerifying}
          >
            {isVerifying ? "Verifying…" : "Verify version"}
          </button>
          <button
            type="button"
            className="ws-btn"
            onClick={() => onDownloadZip(selectedVersion)}
          >
            Download ZIP
          </button>
          <button
            type="button"
            className="ws-btn"
            onClick={() => onOpenHandoff(selectedVersion)}
          >
            Hand off to Repository Mode
          </button>
        </div>
      </div>

      <div className="version-history-bar" role="group" aria-label="Version history">
        <span className="version-history-label">Versions:</span>
        {versions.map((ver) => (
          <button
            key={ver.version_id}
            type="button"
            className={`version-pill${
              ver.version_id === selectedVersion.version_id ? " is-active" : ""
            }`}
            onClick={() => onSelectVersion(ver.version_id)}
          >
            <span>v{ver.version_number}</span>
            <span className={`mini-dot status-${ver.verification_status}`} aria-hidden="true" />
            <span className="version-pill-status">{STATUS_LABELS[ver.verification_status]}</span>
          </button>
        ))}
      </div>

      <div className="workspace-tabs" role="tablist" aria-label="Workspace views">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "preview"}
          className={`ws-tab${activeTab === "preview" ? " is-active" : ""}`}
          onClick={() => setActiveTab("preview")}
        >
          Preview ({filePaths.length})
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "diff"}
          className={`ws-tab${activeTab === "diff" ? " is-active" : ""}`}
          onClick={() => setActiveTab("diff")}
        >
          Diff (+{selectedVersion.diff.added.length} ~{selectedVersion.diff.changed.length} -
          {selectedVersion.diff.deleted.length})
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "verification"}
          className={`ws-tab${activeTab === "verification" ? " is-active" : ""}`}
          onClick={() => setActiveTab("verification")}
        >
          Verification
        </button>
      </div>

      {activeTab === "preview" && (
        <div className="workspace-preview-grid">
          <div className="file-tree" role="list" aria-label="Workspace files">
            {selectedVersion.manifest.map((entry) => (
              <button
                key={entry.path}
                type="button"
                className={`file-tree-item${selectedFile === entry.path ? " is-active" : ""}`}
                onClick={() => setSelectedFile(entry.path)}
              >
                <span className="file-tree-name">{entry.path}</span>
                <span className="file-tree-size">{entry.size_bytes} B</span>
              </button>
            ))}
          </div>
          <div className="file-code-pane">
            <div className="file-code-header" style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <span>{selectedFile || "Select a file"}</span>
              {selectedFile && (
                <button type="button" className="inline-version-link" onClick={handleCopyCode}>
                  {copiedFile ? "Copied" : "Copy code"}
                </button>
              )}
            </div>
            <pre className="code-pre">
              <code>{selectedFile ? selectedVersion.files[selectedFile] ?? "" : ""}</code>
            </pre>
          </div>
        </div>
      )}

      {activeTab === "diff" && (
        <div className="diff-pane" aria-label="Version diff">
          <div className="diff-summary-row">
            <span className="diff-chip">Added: {selectedVersion.diff.added.join(", ") || "none"}</span>
            <span className="diff-chip">Changed: {selectedVersion.diff.changed.join(", ") || "none"}</span>
            <span className="diff-chip">Deleted: {selectedVersion.diff.deleted.join(", ") || "none"}</span>
          </div>
          <pre className="code-pre">
            <code>{selectedVersion.diff.unified_diff || "No changes from parent version."}</code>
          </pre>
        </div>
      )}

      {activeTab === "verification" && (
        <div className="verification-pane" aria-label="Version verification">
          <p className="verif-row">
            <strong>Status:</strong> {statusLabel}
          </p>
          {!selectedVersion.verification ? (
            <p className="verif-row">
              This version is currently <strong>Generated</strong> and has not been verified yet. Run{" "}
              <strong>Verify version</strong> to execute checks in the isolated runner.
            </p>
          ) : (
            <>
              <p className="verif-row">
                <strong>Outcome:</strong> {selectedVersion.verification.outcome}
                {selectedVersion.verification.exit_code !== null &&
                  ` (exit ${selectedVersion.verification.exit_code})`}
              </p>
              <p className="verif-row">
                <strong>Checks performed:</strong>{" "}
                {selectedVersion.verification.checks_performed.join(", ") || "none"}
              </p>
              <p className="verif-row">
                <strong>Tests:</strong> total {selectedVersion.verification.tests_total}, passed{" "}
                {selectedVersion.verification.tests_passed}, failed{" "}
                {selectedVersion.verification.tests_failed}, errors{" "}
                {selectedVersion.verification.tests_errors}, skipped{" "}
                {selectedVersion.verification.tests_skipped}
              </p>
              {selectedVersion.verification.runtime_identity && (
                <p className="verif-row">
                  <strong>Runtime identity:</strong>{" "}
                  <code>{selectedVersion.verification.runtime_identity}</code>
                </p>
              )}
              {selectedVersion.verification.evidence_dir && (
                <p className="verif-row">
                  <strong>Evidence path:</strong>{" "}
                  <code>{selectedVersion.verification.evidence_dir}</code>
                </p>
              )}
              {selectedVersion.verification.detail && (
                <p className="verif-row">
                  <strong>Detail:</strong> {selectedVersion.verification.detail}
                </p>
              )}
              {(selectedVersion.verification.stdout || selectedVersion.verification.stderr) && (
                <pre className="code-pre">
                  <code>
                    {[
                      selectedVersion.verification.stdout
                        ? `STDOUT:\n${selectedVersion.verification.stdout}`
                        : "",
                      selectedVersion.verification.stderr
                        ? `STDERR:\n${selectedVersion.verification.stderr}`
                        : "",
                    ]
                      .filter(Boolean)
                      .join("\n\n")}
                  </code>
                </pre>
              )}
            </>
          )}
        </div>
      )}
    </section>
  );
}
