import { useEffect, useState } from "react";
import { clearSession, loadSession, setUnauthorizedHandler } from "./api.js";
import Login from "./Login.jsx";
import Browser from "./Browser.jsx";
import AgentAccess from "./AgentAccess.jsx";
import ConnectAgent from "./ConnectAgent.jsx";

export default function App() {
  const [session, setSession] = useState(loadSession());
  const [tab, setTab] = useState(location.hash === "#agents" ? "agents" : "files");
  const [expired, setExpired] = useState(false);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      clearSession();
      setExpired(true);
      setSession(null);
    });
  }, []);

  useEffect(() => {
    const onHash = () => setTab(location.hash === "#agents" ? "agents" : "files");
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  function go(t) {
    setTab(t);
    history.replaceState(null, "", t === "agents" ? "#agents" : location.pathname + location.search);
  }

  if (!session) {
    return (
      <>
        {expired && <p className="banner" role="status">Your session ended. Sign in again to continue.</p>}
        <Login onSignedIn={() => { setExpired(false); setSession(loadSession()); }} />
      </>
    );
  }

  const u = session.user || {};
  return (
    <div className="app">
      <header className="topbar">
        <span className="wordmark">AICell Artifacts</span>
        <nav aria-label="Sections">
          <button className="tab" aria-current={tab === "files" ? "page" : undefined} onClick={() => go("files")}>Files</button>
          <button className="tab" aria-current={tab === "agents" ? "page" : undefined} onClick={() => go("agents")}>Agent access</button>
          <a className="tab wide-only" href="/SKILL.md" target="_blank" rel="noopener">API guide</a>
        </nav>
        <div className="who">
          <span title={`Signed in as ${u.user_id}`}>{(u.orgs || []).includes("aicell-lab") ? "aicell-lab" : shortId(u.user_id)}</span>
          <button className="link" onClick={() => { clearSession(); setSession(null); }}>Sign out</button>
        </div>
      </header>
      <main className="content">
        {tab === "files" ? (
          <>
            <ConnectAgent session={session} onCustomize={() => go("agents")} />
            <Browser session={session} />
          </>
        ) : (
          <AgentAccess session={session} />
        )}
      </main>
    </div>
  );
}

function shortId(id = "") {
  return id.length > 14 ? `${id.slice(0, 10)}…` : id;
}
