"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { OperationToast } from "../../components/OperationFeedback";
import { saveAuthToken } from "../../lib/api";
import { loadCurrentUser } from "../../lib/currentUser";
import { useLocaleText } from "../../lib/i18n";

const LAST_USERNAME_KEY = "km_vms_last_username";
const CREDENTIALS_CHANGED_NOTICE_KEY = "km_vms_credentials_changed_notice";

function loadLastUsername() {
  if (typeof window === "undefined") return "";
  return window.localStorage.getItem(LAST_USERNAME_KEY) || "";
}

function saveLastUsername(value) {
  if (typeof window === "undefined") return;
  const username = String(value || "").trim();
  if (username) window.localStorage.setItem(LAST_USERNAME_KEY, username);
}

export default function LoginPage() {
  const router = useRouter();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [staySignedIn, setStaySignedIn] = useState(false);
  const [error, setError] = useState("");
  const [operationToast, setOperationToast] = useState(null);
  const [busy, setBusy] = useState(false);
  const text = useLocaleText("login");

  useEffect(() => {
    setUsername(loadLastUsername());
    try {
      if (window.sessionStorage.getItem(CREDENTIALS_CHANGED_NOTICE_KEY) === "credentials_changed") {
        window.sessionStorage.removeItem(CREDENTIALS_CHANGED_NOTICE_KEY);
        setOperationToast({
          id: "credentials-changed",
          title: text.credentialsChanged,
          tone: "info",
        });
      }
    } catch (_) {}
    fetch("/api/system/status")
      .then((response) => response.ok ? response.json() : null)
      .then((status) => {
        if (status?.setup_required) router.replace("/setup");
      })
      .catch(() => {});
  }, [router]);

  async function handleSubmit(e) {
    e.preventDefault();
    setError("");
    setBusy(true);
    const normalizedUsername = username.trim();

    try {
      const response = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-KMVMS-Web-Mode": "cookie" },
        body: JSON.stringify({
          username: normalizedUsername,
          password,
          stay_signed_in: staySignedIn,
        }),
      });

      const contentType = response.headers.get("content-type") || "";
      const data = contentType.includes("application/json") ? await response.json() : null;
      if (!response.ok) {
        throw new Error(typeof data?.detail === "string" ? data.detail : `HTTP ${response.status}`);
      }
      if (!/^ws_[a-f0-9]{64}$/.test(data?.web_session || "")) throw new Error(text.noToken);

      saveLastUsername(normalizedUsername);
      saveAuthToken(data.web_session, {
        persistent: staySignedIn,
        expiresAt: data.expires_at,
      });
      localStorage.removeItem("vms_login_redirect");
      sessionStorage.removeItem("vms_login_redirect");
      await loadCurrentUser({ force: true });
      router.replace("/");
    } catch (err) {
      setError(err?.message || text.error);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="authPage">
      <form onSubmit={handleSubmit} className="authCard">
        <h1 className="authTitle">{text.title}</h1>
        <div className="authSubtitle">{text.subtitle}</div>

        <label className="authLabel">
          <span>{text.username}</span>
          <input className="authInput" value={username} onChange={(e) => setUsername(e.target.value)} autoComplete="username" />
        </label>

        <label className="authLabel">
          <span>{text.password}</span>
          <input className="authInput" type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" />
        </label>

        <label className="authCheck">
          <input type="checkbox" checked={staySignedIn} onChange={(e) => setStaySignedIn(e.target.checked)} />
          <span>
            <b>{text.stay}</b>
            <small>{text.stayHint}</small>
          </span>
        </label>

        <div className={error ? "authError authFeedbackSlot" : "authFeedbackSlot"} role={error ? "alert" : undefined} style={error ? undefined : { visibility: "hidden" }}>{error || "\u00a0"}</div>

        <button type="submit" disabled={busy} className="authButton">
          {busy ? text.busy : text.submit}
        </button>
      </form>
      <OperationToast toast={operationToast} onClose={() => setOperationToast(null)} />
    </div>
  );
}
