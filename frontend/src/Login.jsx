import { useEffect, useRef, useState } from "react";
import { loginBegin, loginPoll, saveSession } from "./api.js";

// Sign in with hypha-mesh: start the device flow on our server (which keeps the secret
// device_code in an HttpOnly cookie), send the person to approve on hypha.run, poll until done.
export default function Login({ onSignedIn }) {
  const [flow, setFlow] = useState(null); // {user_code, verification_url, interval, same_tab}
  const [status, setStatus] = useState("idle"); // idle | starting | waiting | error
  const [message, setMessage] = useState("");
  const [blocked, setBlocked] = useState(false);
  const timer = useRef(null);
  const deadline = useRef(0);

  useEffect(() => () => clearTimeout(timer.current), []);

  async function start() {
    setStatus("starting");
    setMessage("");
    try {
      const f = await loginBegin();
      setFlow(f);
      deadline.current = Date.now() + f.expires_in * 1000;
      setStatus("waiting");
      if (f.same_tab) {
        window.location.assign(f.verification_url);
        return;
      }
      openApproval(f.verification_url);
      schedule(f.interval);
    } catch (e) {
      setStatus("error");
      setMessage(e.message || "Could not start sign-in.");
    }
  }

  // A real popup we keep a handle to, so it can be closed for the user once they approve.
  // (hypha.run is our own identity provider, so letting it see window.opener is fine.)
  const popup = useRef(null);
  function openApproval(url) {
    const w = 520, h = 760;
    const left = Math.max(0, window.screenX + (window.outerWidth - w) / 2);
    const top = Math.max(0, window.screenY + (window.outerHeight - h) / 2);
    popup.current = window.open(url, "hypha-signin", `popup,width=${w},height=${h},left=${left},top=${top}`);
    setBlocked(!popup.current);
  }
  function closePopup() {
    try { popup.current?.close(); } catch {}
    popup.current = null;
  }

  function schedule(interval) {
    clearTimeout(timer.current);
    timer.current = setTimeout(poll, (interval + 1) * 1000);
  }

  async function poll() {
    if (Date.now() > deadline.current) {
      setStatus("error");
      setMessage("The sign-in request expired. Start again.");
      return;
    }
    try {
      const r = await loginPoll();
      if (r.status === "pending") return schedule(flow?.interval ?? 5);
      if (r.status !== "pending") closePopup();
      if (r.status === "ok") {
        saveSession({ token: r.access_token, expiresAt: Date.now() + r.expires_in * 1000, user: r.user });
        window.focus();
        onSignedIn();
        return;
      }
      setStatus("error");
      setMessage({
        forbidden: `Signed in, but this account is not admitted here. ${r.detail || ""} Ask a lab admin to add you.`,
        denied: "The sign-in was declined.",
        expired: "The sign-in request expired. Start again.",
      }[r.status] || r.detail || "Sign-in failed.");
    } catch {
      schedule(flow?.interval ?? 5); // transient network error: keep waiting
    }
  }

  // Same-tab return (when the mesh allow-lists this origin): resume polling on arrival.
  useEffect(() => {
    if (new URLSearchParams(location.search).has("signin")) {
      history.replaceState(null, "", "/");
      deadline.current = Date.now() + 600_000;
      setStatus("waiting");
      poll();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <main className="login">
      <div className="login-panel">
        <p className="wordmark">AICell Artifacts</p>
        <h1>The lab's research data on KTH storage</h1>
        <p className="lede">
          Browse and preview datasets, models and results — and hand them to your AI agent with one paste.
          For members of the <b>aicell-lab</b> organization on Mycolab.
        </p>

        {status !== "waiting" && (
          <button className="primary big" onClick={start} disabled={status === "starting"}>
            {status === "starting" ? "Opening hypha.run…" : "Sign in with Hypha"}
          </button>
        )}

        {status === "waiting" && flow && (
          <div className="waiting" role="status">
            <p>
              {blocked
                ? "Your browser blocked the sign-in window. Open it, then approve:"
                : "Approve the sign-in in the hypha.run window. It closes by itself when you're done."}
            </p>
            <p className="code-label">The window should show this code</p>
            <div className="code">{flow.user_code}</div>
            <div className="row">
              <button onClick={() => openApproval(flow.verification_url)}>
                {blocked ? "Open hypha.run" : "Reopen the window"}
              </button>
              <span className="spinner" aria-hidden="true" />
              <span className="muted">Waiting for approval</span>
            </div>
          </div>
        )}

        {message && <p className="error" role="alert">{message}</p>}

        <p className="aside">
          Agents and scripts: the full HTTP API is described in <a href="/SKILL.md">/SKILL.md</a>.
        </p>
      </div>
    </main>
  );
}
