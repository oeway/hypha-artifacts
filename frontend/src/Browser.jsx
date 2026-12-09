import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Filemanager, Willow } from "@svar-ui/react-filemanager";
import { listArtifacts, listChildren, listDir, MAX_FOLDER_ENTRIES, presign } from "./api.js";
import { resolve } from "./util.js";
const Viewer = lazy(() => import("./Viewer.jsx"));

// Path model shown in the file manager (ids are paths, as SVAR expects):
//   /<workspace>                                   workspace
//   /<workspace>/<alias>                           artifact (collection or not)
//   /<workspace>/<alias>/@<child>                  child artifact of a collection (same workspace)
//   /<workspace>/<alias>[/@<child>…]/<dir>/<file>  files inside the artifact (latest version)

const KNOWN_ICONS = new Set("7z rar zip css html js php md xml sql aif mid mp3 waw wma doc docx txt avi mov mp4 mpeg mpg pdf xls xlsx gif jpg jpeg png psd tiff svg folder file multiple search none".split(" "));
const ICON_ALIASES = { tif: "tiff", htm: "html", markdown: "md", csv: "xls", tsv: "xls", json: "js", ts: "js", py: "file", ipynb: "file", wav: "waw", webm: "mp4", mkv: "avi", ome: "tiff", webp: "png", bmp: "png", gz: "zip", tar: "zip" };

function icon(file, size) {
  const { type, ext } = file;
  if (type === "folder") return false; // built-in folder icon
  let name = type && type !== "file" && KNOWN_ICONS.has(type) ? type : (ext || "").toLowerCase();
  name = ICON_ALIASES[name] || name;
  if (!KNOWN_ICONS.has(name)) name = name ? "file" : "none";
  if (size === "small" && ["multiple", "search", "none"].includes(name)) name = "file";
  return `/ui/vendor/svar/icons/${size}/${name}.svg`;
}

export default function Browser({ session }) {
  const apiRef = useRef(null);
  const meta = useRef(new Map()); // artifactId -> artifact json
  const [viewing, setViewing] = useState(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  // The info pane is useful beside the list; on a phone it would cover the list entirely.
  const [wide, setWide] = useState(() => window.matchMedia("(min-width: 900px)").matches);
  useEffect(() => {
    const mq = window.matchMedia("(min-width: 900px)");
    const on = () => setWide(mq.matches);
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, []);
  const [extra, setExtra] = useState([]);
  const [goto, setGoto] = useState("");

  const workspaces = useMemo(() => {
    const own = Object.keys(session.user?.workspaces || {}).filter((w) => w !== "*");
    return [...new Set([...own, ...extra])];
  }, [session, extra]);

  const rootData = useMemo(
    () => workspaces.map((ws) => ({ id: `/${ws}`, type: "folder", lazy: true })),
    [workspaces],
  );

  const artifactEntries = useCallback((parentId, list, ws) =>
    list.map((a) => {
      meta.current.set(`${ws}/${a.alias}`, a);
      return {
        id: `${parentId}/${parentId.split("/").length > 2 ? "@" : ""}${a.alias}`,
        type: "folder",
        lazy: true,
        date: new Date((a.last_modified || a.created_at || 0) * 1000),
      };
    }), []);

  const load = useCallback(async (id) => {
    const r = resolve(id);
    if (r.level === "workspace") {
      return artifactEntries(id, await listArtifacts(r.ws), r.ws);
    }
    const key = `${r.ws}/${r.alias}`;
    const out = [];
    if (r.level === "artifact") {
      const a = meta.current.get(key);
      const isCollection = a && (a.type === "collection" || a.config?.is_collection);
      if (isCollection) {
        const kids = await listChildren(r.ws, r.alias).catch(() => []);
        kids.forEach((k) => meta.current.set(`${r.ws}/${k.alias}`, k));
        out.push(...kids.map((k) => ({
          id: `${id}/@${k.alias}`, type: "folder", lazy: true,
          date: new Date((k.last_modified || k.created_at || 0) * 1000),
        })));
      }
    }
    let listing = { entries: [], truncated: false };
    try {
      listing = await listDir(r.ws, r.alias, r.path ? `${r.path}/` : "");
    } catch (e) {
      if (e.status !== 403) throw e; // a listable-but-not-readable artifact: show children only
    }
    for (const f of listing.entries) {
      if (f.type === "directory") {
        out.push({ id: `${id}/${f.name}`, type: "folder", lazy: true });
      } else {
        out.push({ id: `${id}/${f.name}`, type: "file", size: f.size, date: new Date(f.last_modified), path: f.path });
      }
    }
    if (listing.truncated) {
      setNotice(`${id.split("/").pop()}: showing the first ${MAX_FOLDER_ENTRIES.toLocaleString()} entries. ` +
        "Use the API with ?delimiter=/&offset= to page through the rest (see API guide).");
    }
    return out;
  }, [artifactEntries]);

  const init = useCallback((api) => {
    apiRef.current = api;
    api.on("request-data", async ({ id }) => {
      try {
        setError("");
        api.exec("provide-data", { id, data: await load(id) });
      } catch (e) {
        setError(`Could not load ${id}: ${e.message}`);
        api.exec("provide-data", { id, data: [] });
      }
    });
    api.intercept("open-file", ({ id }) => {
      const f = api.getFile(id);
      if (f && f.type !== "folder") {
        setViewing(id);
        return false;
      }
    });
    api.intercept("download-file", ({ id }) => {
      const r = resolve(id);
      if (r.level === "path") {
        presign(r.ws, r.alias, r.path).then((url) => window.open(url, "_blank", "noopener"))
          .catch((e) => setError(e.message));
      }
      return false;
    });
  }, [load]);

  const extraInfo = useCallback((file) => {
    const r = resolve(file.id);
    if (r.level === "artifact") {
      const a = meta.current.get(`${r.ws}/${r.alias}`);
      if (!a) return null;
      const m = a.manifest || {};
      return {
        Name: m.name || a.alias,
        Type: a.type || "generic",
        Versions: String((a.versions || []).length),
        ...(m.description ? { Description: String(m.description).slice(0, 300) } : {}),
        Id: `${a.workspace}/${a.alias}`,
      };
    }
    return null;
  }, []);

  const menuOptions = useCallback((mode) => {
    if (mode === "file") {
      return [
        { id: "open-file", text: "Open", icon: "wxi-eye" },
        { id: "download-file", text: "Download", icon: "wxi-download", hotkey: "Ctrl+D" },
      ];
    }
    return []; // read-only: no add/rename/delete menus (SVAR maps over this, so never `false`)
  }, []);

  function addWorkspace(e) {
    e.preventDefault();
    const ws = goto.trim().replace(/^\/+|\/+$/g, "");
    if (ws && !workspaces.includes(ws)) setExtra((x) => [...x, ws]);
    setGoto("");
  }

  return (
    <div className="browser">
      <div className="toolbar">
        <form onSubmit={addWorkspace}>
          <label className="sr-only" htmlFor="goto-ws">Open a workspace by name</label>
          <input id="goto-ws" value={goto} onChange={(e) => setGoto(e.target.value)} placeholder="Open a workspace by name, e.g. bioimage-io" />
          <button type="submit">Open</button>
        </form>
        {error && <span className="error inline" role="alert">{error}</span>}
        {!error && notice && <span className="muted inline">{notice}</span>}
      </div>
      <div className="fm">
        <Willow fonts={false}>
          <Filemanager
            key={workspaces.join("|") + (wide ? ":w" : ":n")}
            data={rootData}
            init={init}
            readonly
            preview={wide}
            mode="table"
            icons={icon}
            extraInfo={extraInfo}
            menuOptions={menuOptions}
          />
        </Willow>
      </div>
      {viewing && (
        <Suspense fallback={null}>
        <Viewer
          id={viewing}
          onClose={() => setViewing(null)}
          siblings={() => siblingFiles(apiRef.current, viewing)}
          onNavigate={setViewing}
        />
        </Suspense>
      )}
    </div>
  );
}

function maxDate(d, iso) {
  const t = new Date(iso);
  return !d || t > d ? t : d;
}

function siblingFiles(api, id) {
  const f = api?.getFile(id);
  const parent = f && api.getFile(f.parent);
  return (parent?.data || []).filter((x) => x.type !== "folder").map((x) => x.id);
}
