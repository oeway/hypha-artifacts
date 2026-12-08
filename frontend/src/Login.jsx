import { useEffect, useRef, useState } from "react";
import { loginBegin, loginPoll, saveSession } from "./api.js";

// Sign in with hypha-mesh: start the device flow on our server (which keeps the secret
// device_code in an HttpOnly cookie), send the person to approve on hypha.run, poll until done.
export default function Login({ onSignedIn }) {
  const [flow, setFlow] = useState(null); // {user_code, verification_url, interval, same_tab}
  const [status, setStatus] = useState("idle"); // idle | starting | waiting | error
  const [message, setMessage] = useState("");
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
      window.open(f.verification_url, "_blank", "noopener");
      schedule(f.interval);
    } catch (e) {
      setStatus("error");
      setMessage(e.message || "Could not start sign-in.");
    }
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
      if (r.status === "ok") {
        saveSession({ token: r.access_token, expiresAt: Date.now() + r.expires_in * 1000, user: r.user });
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
    <div className="login">
      <div className="login-card">
        <div className="brand">
          <span className="logo">◆</span>
          <div>
            <h1>AICell Artifacts</h1>
            <p className="muted">Lab data on the KTH S3 store — for the aicell-lab organization on Mycolab.</p>
          </div>
        </div>

        {status !== "waiting" && (
          <button className="primary big" onClick={start} disabled={status === "starting"}>
            {status === "starting" ? "Starting…" : "Sign in with Hypha"}
          </button>
        )}

        {status === "waiting" && flow && (
          <div className="waiting">
            <p>Approve this sign-in on <b>hypha.run</b> (a new tab opened). Check that it shows this code:</p>
            <div className="code">{flow.user_code}</div>
            <div className="row">
              <a className="button" href={flow.verification_url} target="_blank" rel="noopener noreferrer">
                Open hypha.run again
              </a>
              <span className="spinner" /> <span className="muted">Waiting for approval…</span>
            </div>
          </div>
        )}

        {message && <p className="error">{message}</p>}

        <div className="footnote">
          <p>
            Agents and scripts: read <a href="/SKILL.md">/SKILL.md</a> — the full HTTP API guide.
            After signing in you can generate a scoped credential for an agent.
          </p>
        </div>
      </div>
    </div>
  );
}
