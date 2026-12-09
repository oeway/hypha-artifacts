import { useCallback, useEffect, useMemo, useState } from "react";
import { listKeys, mintToken, revokeAllKeys, revokeKey } from "./api.js";
import { agentInstructions } from "./ConnectAgent.jsx";

const LEVELS = [
  { v: "", label: "no access" },
  { v: "r", label: "read" },
  { v: "rw", label: "read + write" },
  { v: "a", label: "admin" },
];
const RANK = { r: 1, rw: 2, a: 3 };
const EXPIRY = [
  { s: 3600, label: "1 hour" },
  { s: 86400, label: "1 day" },
  { s: 7 * 86400, label: "7 days" },
  { s: 30 * 86400, label: "30 days" }, // = server cap (MAX_DELEGATED_TOKEN_TTL) at artifact.aicell.io
];

// Generate a scoped credential for an AI agent / script, plus ready-to-paste instructions.
// The server only ever delegates rights you hold (POST /auth/token) and the token carries
// EXACTLY the rights chosen here.
export default function AgentAccess({ session }) {
  const held = session.user?.workspaces || {};
  const wsList = Object.keys(held).filter((w) => w !== "*");
  const defaultWs = wsList.includes("aicell-lab") ? "aicell-lab" : wsList[0];
  const [grants, setGrants] = useState(() => Object.fromEntries(wsList.map((w) => [w, w === defaultWs ? "r" : ""])));
  const [expiry, setExpiry] = useState(86400);
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [name, setName] = useState("");
  const [keys, setKeys] = useState(null);
  const origin = location.origin;
  const refresh = useCallback(() => listKeys().then(setKeys).catch(() => setKeys([])), []);
  useEffect(() => { refresh(); }, [refresh]);

  const chosen = Object.entries(grants).filter(([, p]) => p);

  async function generate() {
    setError("");
    setBusy(true);
    try {
      const [first, ...rest] = chosen;
      const r = await mintToken({
        workspace: first[0],
        permission: first[1],
        permissions: Object.fromEntries(rest),
        expires_in: expiry,
        name: name.trim() || "agent key",
      });
      refresh();
      setResult({ token: r.token, expiresAt: new Date(Date.now() + r.expires_in * 1000), grants: chosen });
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  const instructions = useMemo(() => (result
    ? agentInstructions({ origin, token: result.token, grants: result.grants, expiresAt: result.expiresAt })
    : ""), [result, origin]);

  const env = result ? `export ARTIFACT_URL=${origin}\nexport ARTIFACT_TOKEN=${result.token}` : "";

  return (
    <div className="agent">
      <section className="card">
        <h2>Give an agent access</h2>
        <p className="muted">
          Generates a credential for an AI agent or script, limited to the workspaces and rights you pick
          (never more than you have). Paste the instructions into the agent's prompt, or the variables into its environment.
        </p>
        <table className="grants">
          <thead><tr><th>Workspace</th><th>You have</th><th>Agent gets</th></tr></thead>
          <tbody>
            {wsList.map((w) => (
              <tr key={w}>
                <td><code>{w}</code></td>
                <td>{LEVELS.find((l) => l.v === held[w])?.label || held[w]}</td>
                <td>
                  <select value={grants[w]} onChange={(e) => setGrants({ ...grants, [w]: e.target.value })}>
                    {LEVELS.filter((l) => !l.v || RANK[l.v] <= RANK[held[w]]).map((l) => (
                      <option key={l.v} value={l.v}>{l.label}</option>
                    ))}
                  </select>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <div className="row">
          <label>Name{" "}
            <input value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. lab notebook agent" maxLength={120} />
          </label>
          <label>Expires after{" "}
            <select value={expiry} onChange={(e) => setExpiry(Number(e.target.value))}>
              {EXPIRY.map((x) => <option key={x.s} value={x.s}>{x.label}</option>)}
            </select>
          </label>
          <button className="primary" disabled={!chosen.length || busy} onClick={generate}>
            {busy ? "Generating…" : "Generate credential"}
          </button>
        </div>
        {error && <p className="error">{error}</p>}
        <p className="muted small">
          Treat it like a password. You can revoke it below at any time; revocation applies everywhere within ~30 seconds.
        </p>
      </section>

      {result && (
        <section className="card">
          <h3>Agent instructions</h3>
          <Copyable text={instructions} />
          <h3>Environment variables</h3>
          <Copyable text={env} />
          <p className="muted small">Expires {result.expiresAt.toLocaleString()}.</p>
        </section>
      )}

      <section className="card">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h3 style={{ margin: 0 }}>Your agent keys</h3>
          {keys?.length > 0 && (
            <button onClick={async () => {
              if (confirm(`Revoke all ${keys.length} agent keys? Agents using them lose access.`)) {
                await revokeAllKeys(); refresh();
              }
            }}>Revoke all</button>
          )}
        </div>
        {keys === null && <p className="muted">Loading…</p>}
        {keys?.length === 0 && <p className="muted">No active agent keys. Keys you generate appear here until they expire.</p>}
        {keys?.length > 0 && (
          <table className="grants">
            <thead><tr><th>Name</th><th>Access</th><th>Created</th><th>Expires</th><th /></tr></thead>
            <tbody>
              {keys.map((k) => (
                <tr key={k.id}>
                  <td>{k.name}</td>
                  <td>{Object.entries(k.workspaces || {}).map(([w, p]) => `${w}: ${(LEVELS.find((l) => l.v === p) || {}).label || p}`).join(", ")}</td>
                  <td>{new Date(k.created_at * 1000).toLocaleDateString()}</td>
                  <td>{new Date(k.expires_at * 1000).toLocaleDateString()}</td>
                  <td><button onClick={async () => { await revokeKey(k.id); refresh(); }}>Revoke</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section className="card">
        <h3>Without a generated credential</h3>
        <p className="muted">
          Agents on a Mycolab machine can mint their own token instead (needs your passkey once):
        </p>
        <Copyable text={`myco token create --service hypha-artifacts --expires-in 2592000`} />
        <p className="muted">Full API guide for agents: <a href={`${origin}/SKILL.md`} target="_blank" rel="noopener">{origin}/SKILL.md</a></p>
      </section>
    </div>
  );
}

function Copyable({ text }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="copyable">
      <pre>{text}</pre>
      <button onClick={async () => { await navigator.clipboard.writeText(text); setCopied(true); setTimeout(() => setCopied(false), 1500); }}>
        {copied ? "Copied" : "Copy"}
      </button>
    </div>
  );
}
