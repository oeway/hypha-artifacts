import { useMemo, useState } from "react";
import { mintToken } from "./api.js";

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
  { s: 7 * 86400, label: "7 days" }, // = server cap (MAX_DELEGATED_TOKEN_TTL) at artifact.aicell.io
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
  const origin = location.origin;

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
      });
      setResult({ token: r.token, expiresAt: new Date(Date.now() + r.expires_in * 1000), grants: chosen });
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  const instructions = useMemo(() => {
    if (!result) return "";
    const access = result.grants.map(([w, p]) => `  - workspace \`${w}\`: ${LEVELS.find((l) => l.v === p).label}`).join("\n");
    return `You have access to the AICell lab data store (KTH S3) through the hypha-artifacts HTTP API.

1. First read the API guide and follow it: ${origin}/SKILL.md
2. Authenticate EVERY request with this header (keep the token secret, never print or commit it):
   Authorization: Bearer ${result.token}
3. Your access (expires ${result.expiresAt.toISOString()}):
${access}
4. Check your access: curl -s -H "Authorization: Bearer $ARTIFACT_TOKEN" ${origin}/auth/whoami

Use multipart upload for files over 200 MB, stage changes and commit them, and do not delete
data unless explicitly asked.`;
  }, [result, origin]);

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
          Treat it like a password. It cannot be revoked individually before it expires, so prefer short
          lifetimes and read-only access.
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
