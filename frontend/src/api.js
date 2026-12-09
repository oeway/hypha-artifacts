// Thin client for the hypha-artifacts HTTP API (same origin).
// The browser session is a hypha-mesh access token (24 h) kept in localStorage and sent as a
// Bearer header — never in URLs. The page's CSP only runs our own scripts, and user content is
// never rendered as HTML on this origin, so XSS has no foothold to read it.

const SESSION_KEY = "hart_session";
const BROWSER_ID_KEY = "hart_browser_id";

export function loadSession() {
  try {
    const s = JSON.parse(localStorage.getItem(SESSION_KEY) || "null");
    if (s && s.token && s.expiresAt > Date.now() + 60_000) return s;
  } catch {}
  localStorage.removeItem(SESSION_KEY);
  return null;
}

export function saveSession(s) {
  localStorage.setItem(SESSION_KEY, JSON.stringify(s));
}

export function clearSession() {
  localStorage.removeItem(SESSION_KEY);
}

export function browserId() {
  let id = localStorage.getItem(BROWSER_ID_KEY);
  if (!id) {
    id = crypto.randomUUID().replace(/-/g, "");
    localStorage.setItem(BROWSER_ID_KEY, id);
  }
  return id;
}

export class ApiError extends Error {
  constructor(status, detail) {
    super(detail || `HTTP ${status}`);
    this.status = status;
  }
}

let onUnauthorized = () => {};
export function setUnauthorizedHandler(fn) {
  onUnauthorized = fn;
}

export async function api(path, { method = "GET", body, token, raw = false, signal } = {}) {
  const headers = {};
  const t = token ?? loadSession()?.token;
  if (t) headers.Authorization = `Bearer ${t}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const r = await fetch(path, {
    method, headers, signal,
    body: body !== undefined ? JSON.stringify(body) : undefined,
    credentials: "same-origin",
  });
  if (r.status === 401 && t) onUnauthorized();
  if (!r.ok) {
    let detail = "";
    try { detail = (await r.json()).detail; } catch {}
    throw new ApiError(r.status, typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return raw ? r : r.json();
}

export const enc = (s) => s.split("/").map(encodeURIComponent).join("/");

// ── sign-in (device flow, see hypha_artifacts/web_login.py) ──
export const loginBegin = () => api("/ui/login/begin", { method: "POST", body: { browser_id: browserId() }, token: "" });
export const loginPoll = () => api("/ui/login/poll", { method: "POST", body: {}, token: "" });

// ── data ──
export async function listArtifacts(ws) {
  const out = [];
  for (let offset = 0; offset < 20000; offset += 1000) {
    const page = await api(`/artifacts/${enc(ws)}?limit=1000&offset=${offset}&order_by=last_modified&stage=all`);
    out.push(...page);
    if (page.length < 1000) break;
  }
  return out;
}

export async function listChildren(ws, alias) {
  const out = [];
  for (let offset = 0; offset < 20000; offset += 1000) {
    const page = await api(`/artifacts/${enc(ws)}/${enc(alias)}/children?limit=1000&offset=${offset}&stage=all`);
    out.push(...page);
    if (page.length < 1000) break;
  }
  return out;
}

export const readArtifact = (ws, alias) => api(`/artifacts/${enc(ws)}/${enc(alias)}?silent=true`);
// One folder level of an artifact, paged by server cursor (one storage request per 1000
// entries at any depth). onPage(entries) lets the view fill in while big folders load.
export const MAX_FOLDER_ENTRIES = 200000;
export async function listDir(ws, alias, prefix = "", onPage) {
  const out = [];
  let cursor = "";
  while (out.length < MAX_FOLDER_ENTRIES) {
    const q = new URLSearchParams({ delimiter: "/", limit: "1000", cursor });
    if (prefix) q.set("prefix", prefix);
    const res = await api(`/files/${enc(ws)}/${enc(alias)}?${q}`, { raw: true });
    const page = await res.json();
    out.push(...page);
    onPage?.(out);
    cursor = res.headers.get("x-next-cursor");
    if (!cursor) return { entries: out, truncated: false };
  }
  return { entries: out, truncated: true };
}

export async function presign(ws, alias, path, expires = 3600) {
  const r = await api(`/artifacts/${enc(ws)}/${enc(alias)}/presigned-url`, {
    method: "POST", body: { file_path: path, expires_in: expires },
  });
  return r.url;
}

// Same-origin fetch of file bytes (for renderers that must read content).
export async function fetchFile(ws, alias, path, { signal } = {}) {
  return api(`/files/${enc(ws)}/${enc(alias)}/${enc(path)}?silent=true`, { raw: true, signal });
}

export const mintToken = (body) => api("/auth/token", { method: "POST", body });

// ── agent keys (revocable delegated credentials) ──
export const listKeys = () => api("/auth/keys");
export const revokeKey = (id) => api(`/auth/keys/${encodeURIComponent(id)}`, { method: "DELETE" });
export const revokeAllKeys = () => api("/auth/keys/revoke-all", { method: "POST" });
