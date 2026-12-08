export interface ConversationSummary {
  id: string;
  title: string;
  preview?: string;
}

export interface AuthUser {
  authenticated: boolean;
  account_id: string;
  email: string | null;
  scopes: string[];
  csrf_token: string | null;
}

export interface FileManifestEntry {
  path: string;
  sha256: string;
  size_bytes: number;
}

export interface VersionDiff {
  added: string[];
  changed: string[];
  deleted: string[];
  unified_diff: string;
}

export type VerificationStatus = "generated" | "passed" | "failed" | "unverified";

export interface VersionVerification {
  status: VerificationStatus;
  checks_performed: string[];
  outcome: string;
  exit_code: number | null;
  runtime_identity: string | null;
  tests_total: number;
  tests_passed: number;
  tests_failed: number;
  tests_errors: number;
  tests_skipped: number;
  stdout: string;
  stderr: string;
  evidence_dir: string | null;
  detail: string;
  verified_at: string;
}

export interface WorkspaceVersion {
  version_id: string;
  session_id: string;
  version_number: number;
  parent_version_id: string | null;
  language: string;
  run_command: string;
  summary: string;
  created_at: string;
  manifest: FileManifestEntry[];
  files: Record<string, string>;
  diff: VersionDiff;
  verification_status: VerificationStatus;
  verification: VersionVerification | null;
}

export interface ChatMessage {
  message_id: string;
  session_id: string;
  role: "user" | "assistant";
  content: string;
  version_id: string | null;
  created_at: string;
}

export interface ChatSessionSummary {
  session_id: string;
  owner_subject: string;
  title: string;
  created_at: string;
  updated_at: string;
  latest_version_id: string | null;
  version_count: number;
}

export interface ChatSessionDetail {
  session_id: string;
  owner_subject: string;
  title: string;
  created_at: string;
  updated_at: string;
  messages: ChatMessage[];
  versions: WorkspaceVersion[];
}

export interface HandoffResult {
  job_id: string;
  stage: string;
  repo_path: string;
  target_ref: string;
  task: string;
  confirmed: boolean;
}

export const PREVIEW_CONVERSATIONS: ConversationSummary[] = [
  { id: "conv-1", title: "Fix CSV blank date parser", preview: "Explain why export_csv fails on blank date strings." },
  { id: "conv-2", title: "Pagination boundary slice", preview: "Debug the off-by-one slice in paginate()." },
  { id: "conv-3", title: "Discount double-counting", preview: "Review calculate_total() discount logic." },
];

let activeCsrfToken: string | null = null;

function jsonMutationHeaders(): Record<string, string> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };
  if (activeCsrfToken) {
    headers["X-CSRF-Token"] = activeCsrfToken;
  }
  return headers;
}

function csrfOnlyHeaders(): Record<string, string> {
  const headers: Record<string, string> = {};
  if (activeCsrfToken) {
    headers["X-CSRF-Token"] = activeCsrfToken;
  }
  return headers;
}

async function extractErrorDetail(res: Response, fallback: string): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: string };
    if (body.detail) return body.detail;
  } catch {
    // ignore non-JSON error
  }
  return fallback;
}

export async function checkBackendHealth(): Promise<{ reachable: boolean; detail: string }> {
  try {
    const res = await fetch("/api/health", { credentials: "include" });
    if (!res.ok) {
      return { reachable: false, detail: `Backend returned HTTP ${res.status}` };
    }
    const data = (await res.json()) as { status?: string };
    return { reachable: data.status === "ok", detail: "Backend API connected (/api/health)" };
  } catch {
    return {
      reachable: false,
      detail: "Revora backend API is offline on 127.0.0.1:8000. Start uvicorn revora.api:create_default_app --factory.",
    };
  }
}

export async function fetchCurrentUser(): Promise<AuthUser | null> {
  try {
    const res = await fetch("/api/auth/me", { credentials: "include" });
    if (!res.ok) {
      activeCsrfToken = null;
      return null;
    }
    const user = (await res.json()) as AuthUser;
    activeCsrfToken = user.csrf_token ?? null;
    return user;
  } catch {
    activeCsrfToken = null;
    return null;
  }
}

export async function loginAccount(email: string, password: string): Promise<AuthUser> {
  const res = await fetch("/api/auth/login", {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password }),
  });
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `Sign in failed (HTTP ${res.status}).`));
  }
  const user = (await res.json()) as AuthUser;
  activeCsrfToken = user.csrf_token ?? null;
  return user;
}

export async function registerAccount(email: string, password: string): Promise<AuthUser> {
  const res = await fetch("/api/auth/register", {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password }),
  });
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `Registration failed (HTTP ${res.status}).`));
  }
  const user = (await res.json()) as AuthUser;
  activeCsrfToken = user.csrf_token ?? null;
  return user;
}

export async function logoutAccount(): Promise<void> {
  const res = await fetch("/api/auth/logout", {
    method: "POST",
    credentials: "include",
    headers: csrfOnlyHeaders(),
  });
  activeCsrfToken = null;
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `Sign out failed (HTTP ${res.status}).`));
  }
}

export async function listChatSessions(): Promise<ChatSessionSummary[]> {
  const res = await fetch("/api/chat/sessions", { credentials: "include" });
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `Failed to list chat sessions (HTTP ${res.status}).`));
  }
  return (await res.json()) as ChatSessionSummary[];
}

export async function createChatSession(title = "New chat"): Promise<ChatSessionSummary> {
  const res = await fetch("/api/chat/sessions", {
    method: "POST",
    credentials: "include",
    headers: jsonMutationHeaders(),
    body: JSON.stringify({ title }),
  });
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `Failed to create chat session (HTTP ${res.status}).`));
  }
  return (await res.json()) as ChatSessionSummary;
}

export async function getChatSession(sessionId: string): Promise<ChatSessionDetail> {
  const res = await fetch(`/api/chat/sessions/${encodeURIComponent(sessionId)}`, {
    credentials: "include",
  });
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `Failed to load chat session (HTTP ${res.status}).`));
  }
  return (await res.json()) as ChatSessionDetail;
}

export async function streamChatMessage(
  sessionId: string,
  prompt: string,
  attachments: string[],
  baseVersionId: string | null,
  callbacks: {
    onDelta: (text: string) => void;
    onVersion: (version: WorkspaceVersion) => void;
    onDone: (session: ChatSessionDetail) => void;
  },
): Promise<void> {
  const res = await fetch(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/messages/stream`,
    {
      method: "POST",
      credentials: "include",
      headers: jsonMutationHeaders(),
      body: JSON.stringify({
        prompt,
        attachments,
        base_version_id: baseVersionId,
      }),
    },
  );
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `Chat request failed (HTTP ${res.status}).`));
  }
  if (!res.body) {
    throw new Error("Streaming response body missing.");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  const processBlock = (block: string) => {
    const lines = block.split(/\r?\n/);
    let eventName = "message";
    const dataLines: string[] = [];
    for (const line of lines) {
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trim());
      }
    }
    if (dataLines.length === 0) return;
    const rawData = dataLines.join("\n");
    const parsed = JSON.parse(rawData) as Record<string, unknown>;
    if (eventName === "delta" && typeof parsed.text === "string") {
      callbacks.onDelta(parsed.text);
    } else if (eventName === "version") {
      callbacks.onVersion(parsed as unknown as WorkspaceVersion);
    } else if (eventName === "done" && parsed.session) {
      callbacks.onDone(parsed.session as ChatSessionDetail);
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let sepIdx = buffer.indexOf("\n\n");
    while (sepIdx !== -1) {
      const block = buffer.slice(0, sepIdx).trim();
      buffer = buffer.slice(sepIdx + 2);
      if (block) {
        processBlock(block);
      }
      sepIdx = buffer.indexOf("\n\n");
    }
  }
  const trailing = buffer.trim();
  if (trailing) {
    processBlock(trailing);
  }
}

export async function verifyWorkspaceVersion(
  sessionId: string,
  versionId: string,
): Promise<WorkspaceVersion> {
  const res = await fetch(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/versions/${encodeURIComponent(versionId)}/verify`,
    {
      method: "POST",
      credentials: "include",
      headers: csrfOnlyHeaders(),
    },
  );
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `Verification request failed (HTTP ${res.status}).`));
  }
  return (await res.json()) as WorkspaceVersion;
}

export async function downloadWorkspaceZip(
  sessionId: string,
  versionId: string,
  versionNumber: number,
): Promise<void> {
  const res = await fetch(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/versions/${encodeURIComponent(versionId)}/zip`,
    { credentials: "include" },
  );
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `ZIP export failed (HTTP ${res.status}).`));
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `revora-workspace-v${versionNumber}.zip`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}

export async function handoffToRepository(
  sessionId: string,
  payload: {
    repo_path: string;
    target_ref: string;
    task: string;
    version_id: string | null;
    confirmed: boolean;
  },
): Promise<HandoffResult> {
  const res = await fetch(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/handoff`,
    {
      method: "POST",
      credentials: "include",
      headers: jsonMutationHeaders(),
      body: JSON.stringify(payload),
    },
  );
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `Handoff failed (HTTP ${res.status}).`));
  }
  return (await res.json()) as HandoffResult;
}

export async function getRunStatus(
  jobId: string,
): Promise<{ job_id: string; stage: string; error_detail: string | null }> {
  const res = await fetch(`/api/runs/${encodeURIComponent(jobId)}`, {
    credentials: "include",
  });
  if (!res.ok) {
    throw new Error(await extractErrorDetail(res, `Failed to fetch run status (HTTP ${res.status}).`));
  }
  return (await res.json()) as { job_id: string; stage: string; error_detail: string | null };
}
