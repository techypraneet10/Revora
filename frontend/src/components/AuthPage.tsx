import { FormEvent, useState } from "react";
import { AuthUser, loginAccount, registerAccount } from "../api/client";
import { RevoraWordmark } from "./RevoraWordmark";

interface AuthPageProps {
  mode: "login" | "register";
  onSuccess: (user: AuthUser) => void;
  onSwitchMode: (mode: "login" | "register") => void;
  onBack: () => void;
}

export function AuthPage({ mode, onSuccess, onSwitchMode, onBack }: AuthPageProps) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const isRegister = mode === "register";

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    const trimmedEmail = email.trim();
    if (!trimmedEmail || !trimmedEmail.includes("@")) {
      setError("Please enter a valid email address.");
      return;
    }
    if (isRegister && password.length < 8) {
      setError("Password must be at least 8 characters long.");
      return;
    }
    if (!password) {
      setError("Please enter your password.");
      return;
    }

    setSubmitting(true);
    setError(null);
    try {
      const user = isRegister
        ? await registerAccount(trimmedEmail, password)
        : await loginAccount(trimmedEmail, password);
      onSuccess(user);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Authentication failed.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="auth-page">
      <div className="auth-card" role="main" aria-label={isRegister ? "Create account" : "Sign in"}>
        <div className="auth-header">
          <a
            href="/"
            className="wordmark-link"
            onClick={(e) => {
              e.preventDefault();
              onBack();
            }}
            aria-label="Back to Revora"
          >
            <RevoraWordmark />
          </a>
          <button type="button" className="ws-btn" onClick={onBack}>
            Back
          </button>
        </div>

        <h1 className="auth-title">{isRegister ? "Create account" : "Sign in"}</h1>
        <p className="auth-subtitle">
          {isRegister
            ? "Create a local Revora account to save chats, workspace versions, and runs."
            : "Sign in with your Revora email and password."}
        </p>

        <form className="auth-form" onSubmit={handleSubmit} noValidate>
          <label className="modal-label" htmlFor="auth-email">
            Email address
            <input
              id="auth-email"
              type="email"
              className="modal-input"
              autoComplete="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@example.com"
              required
              autoFocus
            />
          </label>

          <div className="modal-label">
            <label htmlFor="auth-password">Password</label>
            <div className="password-input-row">
              <input
                id="auth-password"
                type={showPassword ? "text" : "password"}
                className="modal-input"
                autoComplete={isRegister ? "new-password" : "current-password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder={isRegister ? "At least 8 characters" : "Enter password"}
                required
              />
              <button
                type="button"
                className="ws-btn password-toggle-btn"
                onClick={() => setShowPassword((prev) => !prev)}
                aria-label={showPassword ? "Hide password" : "Show password"}
                aria-pressed={showPassword}
              >
                {showPassword ? "Hide" : "Show"}
              </button>
            </div>
          </div>

          {error && (
            <p className="modal-error" role="alert">
              {error}
            </p>
          )}

          <button type="submit" className="modal-btn-primary auth-submit-btn" disabled={submitting}>
            {submitting
              ? isRegister
                ? "Creating account…"
                : "Signing in…"
              : isRegister
                ? "Create account"
                : "Sign in"}
          </button>
        </form>

        <div className="auth-footer">
          {isRegister ? (
            <>
              <span>Already have an account?</span>
              <button
                type="button"
                className="inline-version-link"
                onClick={() => {
                  setError(null);
                  onSwitchMode("login");
                }}
              >
                Sign in
              </button>
            </>
          ) : (
            <>
              <span>Need an account?</span>
              <button
                type="button"
                className="inline-version-link"
                onClick={() => {
                  setError(null);
                  onSwitchMode("register");
                }}
              >
                Create account
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
