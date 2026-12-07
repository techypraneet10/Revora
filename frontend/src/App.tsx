import { ChangeEvent, FormEvent, KeyboardEvent, useEffect, useRef, useState } from "react";
import {
  ChatSessionDetail,
  ChatSessionSummary,
  createChatSession,
  downloadWorkspaceZip,
  getChatSession,
  handoffToRepository,
  HandoffResult,
  listChatSessions,
  PREVIEW_CONVERSATIONS,
  streamChatMessage,
  verifyBearerToken,
  verifyWorkspaceVersion,
  WorkspaceVersion,
} from "./api/client";
import { RepositoryView } from "./components/RepositoryView";
import { RevoraWordmark } from "./components/RevoraWordmark";
import { WorkspacePanel } from "./components/WorkspacePanel";

type ActiveRoute = "chat" | "repository";

const QUICK_ACTIONS = [
  {
    id: "explain",
    label: "Explain code",
    prompt: "Explain how this function works and highlight any edge cases:\n",
  },
  {
    id: "debug",
    label: "Debug an issue",
    prompt: "Debug the failing test and identify the root cause:\n",
  },
  {
    id: "scaffold",
    label: "Generate a scaffold",
    prompt: "Generate a small FastAPI and SQLite scaffold with tests",
  },
] as const;

export function App() {
  const [route, setRoute] = useState<ActiveRoute>(() =>
    window.location.pathname.startsWith("/repository") ? "repository" : "chat",
  );
  const [sidebarOpen, setSidebarOpen] = useState(false);

  const [token, setToken] = useState<string | null>(null);
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [tokenDraft, setTokenDraft] = useState("");
  const [authError, setAuthError] = useState<string | null>(null);
  const [authChecking, setAuthChecking] = useState(false);

  const [sessions, setSessions] = useState<ChatSessionSummary[]>([]);
  const [activeSession, setActiveSession] = useState<ChatSessionDetail | null>(null);
  const [selectedVersionId, setSelectedVersionId] = useState<string | null>(null);
  const [streamingReply, setStreamingReply] = useState<string | null>(null);
  const [optimisticUserPrompt, setOptimisticUserPrompt] = useState<string | null>(null);

  const [prompt, setPrompt] = useState("");
  const [attachments, setAttachments] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [verifyingVersionId, setVerifyingVersionId] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const [handoffModalVersion, setHandoffModalVersion] = useState<WorkspaceVersion | null>(null);
  const [handoffRepo, setHandoffRepo] = useState("d:\\DiffSeal\\fixtures\\csv-blank-date");
  const [handoffRef, setHandoffRef] = useState("HEAD");
  const [handoffTask, setHandoffTask] = useState("");
  const [handoffError, setHandoffError] = useState<string | null>(null);
  const [handoffSubmitting, setHandoffSubmitting] = useState(false);
  const [activeHandoff, setActiveHandoff] = useState<HandoffResult | null>(null);

  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!token) {
      setSessions([]);
      setActiveSession(null);
      setSelectedVersionId(null);
      return;
    }
    void listChatSessions(token)
      .then(setSessions)
      .catch((err) => {
        setStatusMessage(err instanceof Error ? err.message : "Failed to load sessions.");
      });
  }, [token]);

  function navigate(next: ActiveRoute) {
    setRoute(next);
    const nextPath = next === "repository" ? "/repository" : "/";
    if (window.location.pathname !== nextPath) {
      window.history.pushState({}, "", nextPath);
    }
  }

  function handleNewChat() {
    setActiveSession(null);
    setSelectedVersionId(null);
    setStreamingReply(null);
    setOptimisticUserPrompt(null);
    setPrompt("");
    setAttachments([]);
    setStatusMessage(null);
    navigate("chat");
    setSidebarOpen(false);
    textareaRef.current?.focus();
  }

  async function handleSelectSession(sessionId: string) {
    if (!token) return;
    setStatusMessage(null);
    try {
      const detail = await getChatSession(token, sessionId);
      setActiveSession(detail);
      const latest = detail.versions[detail.versions.length - 1] ?? null;
      setSelectedVersionId(latest ? latest.version_id : null);
      navigate("chat");
      setSidebarOpen(false);
    } catch (err) {
      setStatusMessage(err instanceof Error ? err.message : "Failed to load session.");
    }
  }

  function handleSelectPreviewConversation(previewText?: string) {
    if (previewText) {
      setPrompt(previewText);
      textareaRef.current?.focus();
    }
    setSidebarOpen(false);
  }

  function handleQuickAction(prefill: string) {
    setPrompt(prefill);
    navigate("chat");
    requestAnimationFrame(() => {
      textareaRef.current?.focus();
    });
  }

  function handleFileChange(e: ChangeEvent<HTMLInputElement>) {
    const files = e.target.files;
    if (!files || files.length === 0) return;
    const names = Array.from(files).map((f) => f.name);
    setAttachments((prev) => Array.from(new Set([...prev, ...names])));
    e.target.value = "";
  }

  async function submitPrompt() {
    const trimmed = prompt.trim();
    if (!trimmed || submitting) return;
    if (!token) {
      setStatusMessage("Sign in with a valid bearer token to start an authenticated chat session.");
      setAuthError(null);
      setAuthModalOpen(true);
      return;
    }

    setSubmitting(true);
    setStatusMessage(null);
    setOptimisticUserPrompt(trimmed);
    setStreamingReply("");
    const currentAttachments = [...attachments];
    setPrompt("");
    setAttachments([]);

    try {
      let targetSessionId = activeSession?.session_id ?? null;
      if (!targetSessionId) {
        const created = await createChatSession(token);
        targetSessionId = created.session_id;
      }

      const baseVersionId =
        selectedVersionId ??
        (activeSession?.versions.length
          ? activeSession.versions[activeSession.versions.length - 1].version_id
          : null);

      await streamChatMessage(
        token,
        targetSessionId,
        trimmed,
        currentAttachments,
        baseVersionId,
        {
          onDelta: (chunk) => {
            setStreamingReply((prev) => (prev ?? "") + chunk);
          },
          onVersion: (version) => {
            setSelectedVersionId(version.version_id);
          },
          onDone: (detail) => {
            setActiveSession(detail);
            setOptimisticUserPrompt(null);
            setStreamingReply(null);
            if (detail.versions.length > 0) {
              const latest = detail.versions[detail.versions.length - 1];
              setSelectedVersionId(latest.version_id);
            }
          },
        },
      );

      const refreshed = await listChatSessions(token);
      setSessions(refreshed);
    } catch (err) {
      setOptimisticUserPrompt(null);
      setStreamingReply(null);
      setStatusMessage(err instanceof Error ? err.message : "Chat request failed.");
    } finally {
      setSubmitting(false);
    }
  }

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    void submitPrompt();
  }

  function handleKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void submitPrompt();
    }
  }

  async function handleVerifyVersion(versionId: string) {
    if (!token || !activeSession) return;
    setVerifyingVersionId(versionId);
    setStatusMessage(null);
    try {
      const updatedVersion = await verifyWorkspaceVersion(
        token,
        activeSession.session_id,
        versionId,
      );
      setActiveSession((prev) =>
        prev
          ? {
              ...prev,
              versions: prev.versions.map((v) =>
                v.version_id === updatedVersion.version_id ? updatedVersion : v,
              ),
            }
          : prev,
      );
    } catch (err) {
      setStatusMessage(err instanceof Error ? err.message : "Verification failed.");
    } finally {
      setVerifyingVersionId(null);
    }
  }

  async function handleDownloadZip(version: WorkspaceVersion) {
    if (!token || !activeSession) return;
    setStatusMessage(null);
    try {
      await downloadWorkspaceZip(
        token,
        activeSession.session_id,
        version.version_id,
        version.version_number,
      );
    } catch (err) {
      setStatusMessage(err instanceof Error ? err.message : "ZIP download failed.");
    }
  }

  function handleOpenHandoff(version: WorkspaceVersion) {
    setHandoffModalVersion(version);
    setHandoffTask(`Verify or repair based on workspace v${version.version_number}: ${version.summary}`);
    setHandoffError(null);
  }

  async function handleConfirmHandoff(e: FormEvent) {
    e.preventDefault();
    if (!token || !activeSession || !handoffModalVersion || handoffSubmitting) return;
    setHandoffSubmitting(true);
    setHandoffError(null);
    try {
      const result = await handoffToRepository(token, activeSession.session_id, {
        repo_path: handoffRepo.trim(),
        target_ref: handoffRef.trim(),
        task: handoffTask.trim(),
        version_id: handoffModalVersion.version_id,
        confirmed: true,
      });
      setActiveHandoff(result);
      setHandoffModalVersion(null);
      navigate("repository");
    } catch (err) {
      setHandoffError(err instanceof Error ? err.message : "Handoff failed.");
    } finally {
      setHandoffSubmitting(false);
    }
  }

  async function handleSignInSubmit(e: FormEvent) {
    e.preventDefault();
    const cleaned = tokenDraft.trim();
    if (!cleaned || authChecking) return;
    setAuthChecking(true);
    setAuthError(null);
    const result = await verifyBearerToken(cleaned);
    setAuthChecking(false);
    if (!result.valid) {
      setAuthError(result.error ?? "Invalid bearer token.");
      return;
    }
    setToken(cleaned);
    setTokenDraft("");
    setAuthError(null);
    setAuthModalOpen(false);
    setStatusMessage(null);
  }

  const versions = activeSession?.versions ?? [];
  const selectedVersion =
    versions.find((v) => v.version_id === selectedVersionId) ??
    versions[versions.length - 1] ??
    null;

  const hasConversation =
    (activeSession !== null && activeSession.messages.length > 0) ||
    optimisticUserPrompt !== null;

  const composerForm = (
    <form className="composer-card" onSubmit={handleSubmit}>
      <input
        ref={fileInputRef}
        type="file"
        multiple
        hidden
        onChange={handleFileChange}
        aria-label="Upload attachment"
      />
      <button
        type="button"
        className="attach-btn"
        onClick={() => fileInputRef.current?.click()}
        aria-label="Attach file"
        title="Attach file"
      >
        <svg width="18" height="18" viewBox="0 0 20 20" fill="none" aria-hidden="true">
          <path
            d="M14.5 9.5L8.6 15.4C7.2 16.8 4.9 16.8 3.5 15.4C2.1 14 2.1 11.7 3.5 10.3L10.6 3.2C11.5 2.3 13 2.3 13.9 3.2C14.8 4.1 14.8 5.6 13.9 6.5L7.4 13C7 13.4 6.3 13.4 5.9 13C5.5 12.6 5.5 11.9 5.9 11.5L11.4 6"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
          />
        </svg>
      </button>

      <div className="composer-sep" aria-hidden="true" />

      <div className="composer-input-wrap">
        <textarea
          ref={textareaRef}
          rows={1}
          className="composer-textarea"
          placeholder={
            hasConversation ? "Request a change or ask a follow-up…" : "Ask Revora about code…"
          }
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          onKeyDown={handleKeyDown}
          aria-label="Chat prompt"
        />
        {attachments.length > 0 && (
          <div className="attachment-chips">
            {attachments.map((name) => (
              <span key={name} className="attachment-chip">
                {name}
                <button
                  type="button"
                  className="attachment-remove"
                  aria-label={`Remove ${name}`}
                  onClick={() =>
                    setAttachments((prev) => prev.filter((item) => item !== name))
                  }
                >
                  ×
                </button>
              </span>
            ))}
          </div>
        )}
      </div>

      <button
        type="submit"
        className="send-btn"
        disabled={!prompt.trim() || submitting}
        aria-label="Send message"
      >
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M2.5 3.2L13.8 8L2.5 12.8L4.6 8.8L9.6 8L4.6 7.2L2.5 3.2Z"
            fill="#FFFFFF"
          />
        </svg>
      </button>
    </form>
  );

  return (
    <div className="app-shell">
      {sidebarOpen && (
        <div
          className="drawer-backdrop"
          onClick={() => setSidebarOpen(false)}
          aria-hidden="true"
        />
      )}

      <aside className={`sidebar${sidebarOpen ? " is-open" : ""}`} aria-label="Sidebar">
        <div className="sidebar-top">
          <a
            href="/"
            className="wordmark-link"
            onClick={(e) => {
              e.preventDefault();
              handleNewChat();
            }}
            aria-label="Revora home"
          >
            <RevoraWordmark />
          </a>
          <button
            type="button"
            className="sidebar-close-btn"
            onClick={() => setSidebarOpen(false)}
            aria-label="Close sidebar"
          >
            ✕
          </button>
        </div>

        <button type="button" className="new-chat-btn" onClick={handleNewChat}>
          <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M8 3V13M3 8H13" stroke="#111111" strokeWidth="1.6" strokeLinecap="round" />
          </svg>
          <span>New chat</span>
        </button>

        <div className="sidebar-divider" />

        <div className="sidebar-section-label">Recent conversations</div>
        <ul className="conversation-list">
          {token ? (
            sessions.length === 0 ? (
              <li className="conversation-empty">No sessions yet</li>
            ) : (
              sessions.map((sess) => (
                <li key={sess.session_id}>
                  <button
                    type="button"
                    className={`conversation-item-btn${
                      activeSession?.session_id === sess.session_id ? " is-active" : ""
                    }`}
                    onClick={() => void handleSelectSession(sess.session_id)}
                  >
                    <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                      <path
                        d="M2.5 3.5C2.5 2.95 2.95 2.5 3.5 2.5H12.5C13.05 2.5 13.5 2.95 13.5 3.5V10.5C13.5 11.05 13.05 11.5 12.5 11.5H6L3 14V11.5H3.5C2.95 11.5 2.5 11.05 2.5 10.5V3.5Z"
                        stroke="#333437"
                        strokeWidth="1.25"
                        strokeLinejoin="round"
                      />
                    </svg>
                    <span className="conversation-title">{sess.title}</span>
                  </button>
                </li>
              ))
            )
          ) : (
            PREVIEW_CONVERSATIONS.map((conv) => (
              <li key={conv.id}>
                <button
                  type="button"
                  className="conversation-item-btn"
                  onClick={() => handleSelectPreviewConversation(conv.preview)}
                >
                  <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                    <path
                      d="M2.5 3.5C2.5 2.95 2.95 2.5 3.5 2.5H12.5C13.05 2.5 13.5 2.95 13.5 3.5V10.5C13.5 11.05 13.05 11.5 12.5 11.5H6L3 14V11.5H3.5C2.95 11.5 2.5 11.05 2.5 10.5V3.5Z"
                      stroke="#333437"
                      strokeWidth="1.25"
                      strokeLinejoin="round"
                    />
                  </svg>
                  <span className="conversation-title">{conv.title}</span>
                </button>
              </li>
            ))
          )}
        </ul>
      </aside>

      <div className="main-pane">
        <header className="app-header">
          <div className="header-left">
            <button
              type="button"
              className="menu-toggle-btn"
              onClick={() => setSidebarOpen(true)}
              aria-label="Open sidebar"
            >
              <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
                <path
                  d="M2.5 4.5H15.5M2.5 9H15.5M2.5 13.5H15.5"
                  stroke="#111111"
                  strokeWidth="1.5"
                  strokeLinecap="round"
                />
              </svg>
            </button>
            <nav aria-label="Primary navigation" style={{ display: "flex", gap: "8px" }}>
              <button
                type="button"
                className={`nav-tab${route === "chat" ? " is-active" : ""}`}
                onClick={() => navigate("chat")}
              >
                <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                  <path
                    d="M2.5 3.5C2.5 2.95 2.95 2.5 3.5 2.5H12.5C13.05 2.5 13.5 2.95 13.5 3.5V10.5C13.5 11.05 13.05 11.5 12.5 11.5H6L3 14V11.5H3.5C2.95 11.5 2.5 11.05 2.5 10.5V3.5Z"
                    stroke="currentColor"
                    strokeWidth="1.35"
                    strokeLinejoin="round"
                  />
                </svg>
                <span>Chat</span>
              </button>
              <button
                type="button"
                className={`nav-tab${route === "repository" ? " is-active" : ""}`}
                onClick={() => navigate("repository")}
              >
                <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                  <path
                    d="M5.5 4.5L2 8L5.5 11.5M10.5 4.5L14 8L10.5 11.5M9 3.5L7 12.5"
                    stroke="currentColor"
                    strokeWidth="1.35"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
                <span>Repository</span>
              </button>
            </nav>
          </div>

          <button
            type="button"
            className="sign-in-btn"
            onClick={() => {
              if (token) {
                setToken(null);
                setActiveSession(null);
                setSelectedVersionId(null);
              } else {
                setAuthError(null);
                setAuthModalOpen(true);
              }
            }}
          >
            {token ? "Signed in" : "Sign in"}
          </button>
        </header>

        <main className={`workspace${hasConversation && route === "chat" ? " is-active-chat" : ""}`}>
          {route === "repository" ? (
            <RepositoryView token={token} activeHandoff={activeHandoff} />
          ) : !hasConversation ? (
            <div className="welcome-group">
              <h1 className="welcome-heading">What are you building?</h1>

              {composerForm}

              <div className="quick-actions" role="group" aria-label="Quick actions">
                {QUICK_ACTIONS.map((action) => (
                  <button
                    key={action.id}
                    type="button"
                    className="quick-action-btn"
                    onClick={() => handleQuickAction(action.prompt)}
                  >
                    {action.id === "explain" && (
                      <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                        <path
                          d="M5.5 4.5L2 8L5.5 11.5M10.5 4.5L14 8L10.5 11.5"
                          stroke="#111111"
                          strokeWidth="1.4"
                          strokeLinecap="round"
                          strokeLinejoin="round"
                        />
                      </svg>
                    )}
                    {action.id === "debug" && (
                      <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                        <ellipse cx="8" cy="9.2" rx="3.2" ry="3.8" stroke="#111111" strokeWidth="1.3" />
                        <path
                          d="M6.3 5.7C6.3 4.6 7 3.8 8 3.8C9 3.8 9.7 4.6 9.7 5.7M5.5 4L6.6 5.1M10.5 4L9.4 5.1M3 7.5L4.9 8.2M13 7.5L11.1 8.2M2.8 10.2H4.8M11.2 10.2H13.2M3.6 12.6L5.3 11.6M12.4 12.6L10.7 11.6"
                          stroke="#111111"
                          strokeWidth="1.2"
                          strokeLinecap="round"
                        />
                      </svg>
                    )}
                    {action.id === "scaffold" && (
                      <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                        <path
                          d="M8 2.5L13.5 5.5L8 8.5L2.5 5.5L8 2.5Z"
                          stroke="#111111"
                          strokeWidth="1.25"
                          strokeLinejoin="round"
                        />
                        <path
                          d="M2.5 8.2L8 11.2L13.5 8.2M2.5 10.8L8 13.8L13.5 10.8"
                          stroke="#111111"
                          strokeWidth="1.25"
                          strokeLinecap="round"
                          strokeLinejoin="round"
                        />
                      </svg>
                    )}
                    <span>{action.label}</span>
                  </button>
                ))}
              </div>

              {statusMessage && (
                <div className="status-banner" role="status">
                  {statusMessage}
                </div>
              )}
            </div>
          ) : (
            <div className={`chat-layout${selectedVersion ? " has-workspace" : ""}`}>
              <section className="chat-thread-col" aria-label="Conversation">
                <div className="chat-messages">
                  {activeSession?.messages.map((msg) => (
                    <div key={msg.message_id} className={`chat-bubble role-${msg.role}`}>
                      <div className="chat-role-label">
                        {msg.role === "user" ? "You" : "Revora"}
                        {msg.version_id && (
                          <button
                            type="button"
                            className="inline-version-link"
                            onClick={() => setSelectedVersionId(msg.version_id)}
                          >
                            Open workspace
                          </button>
                        )}
                      </div>
                      <div className="chat-bubble-body">{msg.content}</div>
                    </div>
                  ))}
                  {optimisticUserPrompt && (
                    <div className="chat-bubble role-user">
                      <div className="chat-role-label">You</div>
                      <div className="chat-bubble-body">{optimisticUserPrompt}</div>
                    </div>
                  )}
                  {streamingReply !== null && (
                    <div className="chat-bubble role-assistant" aria-live="polite">
                      <div className="chat-role-label">Revora (streaming…)</div>
                      <div className="chat-bubble-body">{streamingReply || "…"}</div>
                    </div>
                  )}
                </div>

                {statusMessage && (
                  <div className="status-banner" role="status">
                    {statusMessage}
                  </div>
                )}

                <div className="chat-composer-dock">{composerForm}</div>
              </section>

              {selectedVersion && (
                <WorkspacePanel
                  versions={versions}
                  selectedVersion={selectedVersion}
                  onSelectVersion={(vid) => setSelectedVersionId(vid)}
                  onVerifyVersion={(vid) => void handleVerifyVersion(vid)}
                  verifyingVersionId={verifyingVersionId}
                  onDownloadZip={(ver) => void handleDownloadZip(ver)}
                  onOpenHandoff={handleOpenHandoff}
                />
              )}
            </div>
          )}
        </main>
      </div>

      {authModalOpen && (
        <div className="modal-backdrop" role="dialog" aria-modal="true" aria-label="Sign in">
          <form className="modal-card" onSubmit={handleSignInSubmit}>
            <h3>Sign in to Revora</h3>
            <p>Enter a bearer token configured on the local backend (for example revora-dev-token).</p>
            <input
              type="password"
              className="modal-input"
              value={tokenDraft}
              onChange={(e) => setTokenDraft(e.target.value)}
              placeholder="Bearer token"
              autoFocus
            />
            {authError && (
              <p className="modal-error" role="alert">
                {authError}
              </p>
            )}
            <div className="modal-actions">
              <button
                type="button"
                className="modal-btn-secondary"
                onClick={() => {
                  setAuthError(null);
                  setAuthModalOpen(false);
                }}
              >
                Cancel
              </button>
              <button type="submit" className="modal-btn-primary" disabled={authChecking}>
                {authChecking ? "Checking…" : "Save token"}
              </button>
            </div>
          </form>
        </div>
      )}

      {handoffModalVersion && (
        <div
          className="modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label="Confirm Repository Mode handoff"
        >
          <form className="modal-card" onSubmit={handleConfirmHandoff}>
            <h3>Confirm Repository Mode handoff</h3>
            <p>Review the target repository, base revision, and task before starting a run.</p>
            <label className="modal-label">
              Repository
              <input
                type="text"
                className="modal-input"
                value={handoffRepo}
                onChange={(e) => setHandoffRepo(e.target.value)}
                required
              />
            </label>
            <label className="modal-label">
              Base revision
              <input
                type="text"
                className="modal-input"
                value={handoffRef}
                onChange={(e) => setHandoffRef(e.target.value)}
                required
              />
            </label>
            <label className="modal-label">
              Task
              <textarea
                rows={3}
                className="modal-input"
                value={handoffTask}
                onChange={(e) => setHandoffTask(e.target.value)}
                required
              />
            </label>
            {handoffError && (
              <p className="modal-error" role="alert">
                {handoffError}
              </p>
            )}
            <div className="modal-actions">
              <button
                type="button"
                className="modal-btn-secondary"
                onClick={() => setHandoffModalVersion(null)}
              >
                Cancel
              </button>
              <button type="submit" className="modal-btn-primary" disabled={handoffSubmitting}>
                {handoffSubmitting ? "Starting…" : "Confirm & Start Run"}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}

export default App;
