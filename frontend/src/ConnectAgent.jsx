import { useState } from "react";
import { mintToken } from "./api.js";

const LEVEL = { r: "read", rw: "read + write", a: "admin" };
const WEEK = 7 * 86400; // = the server's cap for agent credentials at artifact.aicell.io

// One-click hand-off to an AI agent: generate a scoped credential + complete instructions,
// copy, paste into the agent. Defaults: every workspace you can use, at your level but never
// above read+write, for 7 days. "Customize" goes to the Agent access tab.
export function defaultGrants(held) {
  return Object.entries(held || {})
    .filter(([w, p]) => w !== "*" && p)
    .map(([w, p]) => [w, p === "a" ? "rw" : p]);
}

export function agentInstructions({ origin, token, grants, expiresAt }) {
  const access = grants.map(([w, p]) => `  - workspace \`${w}\`: ${LEVEL[p] || p}`).join("\n");
  return `You can use the AICell lab data store (files on KTH S3) through its HTTP API at ${origin}

Setup (do this first):
1. Read the API guide and follow it: ${origin}/SKILL.md
2. Send this header on EVERY request (it is a secret: never print it, log it, or commit it):
   Authorization: Bearer ${token}
   Tip: export ARTIFACT_URL=${origin} ARTIFACT_TOKEN=<the token above> and use $ARTIFACT_TOKEN.
3. Confirm access: GET ${origin}/auth/whoami

Your access (expires ${expiresAt.toISOString()}):
${access}

Working rules:
- Files over 200 MB: use the multipart upload flow from SKILL.md (it supports resume).
- Big folders: list one level at a time with ?delimiter=/ instead of listing everything.
- Changes are staged, then committed as a version; do not delete data unless asked to.
- If a request returns 401, the credential expired: ask me for a new one.`;
}

export default function ConnectAgent({ session, onCustomize }) {
  const [state, setState] = useState({ status: "idle" }); // idle | busy | ready | error
  const [copied, setCopied] = useState(false);
  const grants = defaultGrants(session.user?.workspaces);

  async function generate() {
    setState({ status: "busy" });
    try {
      const [first, ...rest] = grants;
      const r = await mintToken({
        workspace: first[0], permission: first[1],
        permissions: Object.fromEntries(rest), expires_in: WEEK,
        name: `Connect an agent · ${new Date().toLocaleString()}`,
      });
      const text = agentInstructions({
        origin: location.origin, token: r.token, grants,
        expiresAt: new Date(Date.now() + r.expires_in * 1000),
      });
      setState({ status: "ready", text });
      setCopied(false);
    } catch (e) {
      setState({ status: "error", message: e.message });
    }
  }

  async function copy() {
    await navigator.clipboard.writeText(state.text);
    setCopied(true);
    setTimeout(() => setCopied(false), 4000);
  }

  if (!grants.length) return null;
  const summary = grants.map(([w, p]) => `${w} (${LEVEL[p]})`).join(", ");

  return (
    <section className="connect" aria-label="Connect an AI agent">
      <div className="connect-text">
        <h2>Connect an AI agent</h2>
        <p className="muted">
          One paste gives your agent the URL, the API guide and its own key — {summary}, for 7 days.
          Revoke it any time under <button className="link" onClick={onCustomize}>Agent access</button>.
        </p>
      </div>
      <div className="connect-actions">
        {state.status !== "ready" ? (
          <button className="primary" onClick={generate} disabled={state.status === "busy"}>
            {state.status === "busy" ? "Generating…" : "Generate agent instructions"}
          </button>
        ) : (
          <>
            <button className="primary" onClick={copy}>{copied ? "Copied — paste it to your agent" : "Copy instructions"}</button>
            <button onClick={generate} title="Make a new key (the previous one keeps working until it expires)">New key</button>
          </>
        )}
      </div>
      {state.status === "error" && <p className="error full">Could not create a key: {state.message}</p>}
      {state.status === "ready" && (
        <details className="full preview">
          <summary>Show what will be pasted</summary>
          <pre>{state.text}</pre>
        </details>
      )}
    </section>
  );
}
