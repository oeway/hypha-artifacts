import { useEffect, useState } from "react";
import { clearSession, loadSession, setUnauthorizedHandler } from "./api.js";
import Login from "./Login.jsx";
import Browser from "./Browser.jsx";
import AgentAccess from "./AgentAccess.jsx";

export default function App() {
  const [session, setSession] = useState(loadSession());
  const [tab, setTab] = useState(location.hash === "#agents" ? "agents" : "files");

  useEffect(() => {
    setUnauthorizedHandler(() => {
      clearSession();
      setSession(null);
    });
  }, []);

  useEffect(() => {
    history.replaceState(null, "", tab === "agents" ? "#agents" : location.pathname + location.search);
  }, [tab]);

  if (!session) return <Login onSignedIn={() => setSession(loadSession())} />;

  const u = session.user || {};
  return (
    <div className="app">
      <header>
        <div className="brand small">
          <span className="logo">◆</span>
          <b>AICell Artifacts</b>
        </div>
        <nav>
          <button className={tab === "files" ? "tab active" : "tab"} onClick={() => setTab("files")}>Files</button>
          <button className={tab === "agents" ? "tab active" : "tab"} onClick={() => setTab("agents")}>Agent access</button>
          <a className="tab" href="/SKILL.md" target="_blank" rel="noopener">API guide</a>
        </nav>
        <div className="who">
          <span title={u.user_id}>{(u.orgs || []).includes("aicell-lab") ? "aicell-lab · " : ""}{shortId(u.user_id)}</span>
          <button className="link" onClick={() => { clearSession(); setSession(null); }}>Sign out</button>
        </div>
      </header>
      <main>
        {tab === "files" ? <Browser session={session} /> : <AgentAccess session={session} />}
      </main>
    </div>
  );
}

function shortId(id = "") {
  return id.length > 14 ? `${id.slice(0, 10)}…` : id;
}
