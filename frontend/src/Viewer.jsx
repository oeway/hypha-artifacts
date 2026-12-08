import { useEffect, useMemo, useRef, useState } from "react";
import DOMPurify from "dompurify";
import { marked } from "marked";
import hljs from "highlight.js/lib/common";
import julia from "highlight.js/lib/languages/julia";
import matlab from "highlight.js/lib/languages/matlab";
import latex from "highlight.js/lib/languages/latex";
import dockerfile from "highlight.js/lib/languages/dockerfile";
hljs.registerLanguage("julia", julia);
hljs.registerLanguage("matlab", matlab);
hljs.registerLanguage("latex", latex);
hljs.registerLanguage("dockerfile", dockerfile);
import Papa from "papaparse";
import * as UTIF from "utif2";
import * as pdfjs from "pdfjs-dist";
import pdfWorkerUrl from "pdfjs-dist/build/pdf.worker.min.mjs?url";

pdfjs.GlobalWorkerOptions.workerSrc = pdfWorkerUrl; // served from our own origin (CSP 'self')
import { fetchFile, presign } from "./api.js";
import { resolve } from "./Browser.jsx";

// In-browser rendering. Security model:
// - Media (img/video/audio) load from short-lived presigned S3 URLs (another origin) —
//   <img>/<video> never execute content, even for SVG.
// - Everything we must READ (text, markdown, notebooks, CSV, PDF, TIFF) is fetched same-origin
//   with the Bearer header, capped in size, and rendered as text, sanitized HTML (DOMPurify),
//   a canvas, or a blob: PDF in an iframe. User HTML only ever renders in an iframe with an
//   EMPTY sandbox (no scripts, opaque origin).

const MB = 1024 * 1024;
const kind = (ext) => {
  ext = (ext || "").toLowerCase();
  if (["png", "jpg", "jpeg", "gif", "webp", "bmp", "avif", "svg", "ico"].includes(ext)) return "image";
  if (["tif", "tiff"].includes(ext)) return "tiff";
  if (["mp4", "webm", "mov", "m4v", "ogv"].includes(ext)) return "video";
  if (["mp3", "wav", "ogg", "flac", "m4a", "aac", "opus"].includes(ext)) return "audio";
  if (ext === "pdf") return "pdf";
  if (["md", "markdown"].includes(ext)) return "markdown";
  if (ext === "ipynb") return "notebook";
  if (["csv", "tsv"].includes(ext)) return "table";
  if (["json", "geojson", "jsonl"].includes(ext)) return "json";
  if (["html", "htm"].includes(ext)) return "html";
  if (TEXT_EXT.has(ext)) return "code";
  return "unknown";
};
const TEXT_EXT = new Set(("txt log py js mjs ts tsx jsx css scss yaml yml toml ini cfg conf sh bash zsh r jl c h cpp hpp cc java kt go rs rb php pl sql xml " +
  "tex bib rst cmake makefile dockerfile env gitignore swift scala lua m mat proto graphql vue svelte").split(" "));
const LANG = { py: "python", js: "javascript", mjs: "javascript", jsx: "javascript", ts: "typescript", tsx: "typescript", yml: "yaml",
  sh: "bash", zsh: "bash", r: "r", jl: "julia", h: "c", hpp: "cpp", cc: "cpp", kt: "kotlin", rs: "rust", rb: "ruby", pl: "perl",
  htm: "xml", html: "xml", tex: "latex", m: "matlab", dockerfile: "dockerfile", makefile: "makefile", cfg: "ini", conf: "ini" };

DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName === "A") {
    node.setAttribute("target", "_blank");
    node.setAttribute("rel", "noopener noreferrer");
  }
});
const sanitize = (html) => DOMPurify.sanitize(html, { USE_PROFILES: { html: true }, FORBID_TAGS: ["style", "form"] });

export default function Viewer({ id, onClose, siblings, onNavigate }) {
  const r = resolve(id);
  const name = id.split("/").pop();
  const ext = name.includes(".") ? name.split(".").pop() : name.toLowerCase();
  const k = kind(ext);

  useEffect(() => {
    const onKey = (e) => {
      if (e.key === "Escape") onClose();
      if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
        const list = siblings();
        const i = list.indexOf(id);
        const next = list[i + (e.key === "ArrowRight" ? 1 : -1)];
        if (next) onNavigate(next);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [id, onClose, siblings, onNavigate]);

  async function download() {
    window.open(await presign(r.ws, r.alias, r.path), "_blank", "noopener");
  }
  async function copyLink() {
    await navigator.clipboard.writeText(await presign(r.ws, r.alias, r.path, 24 * 3600));
  }

  return (
    <div className="viewer-backdrop" onClick={onClose}>
      <div className="viewer" onClick={(e) => e.stopPropagation()}>
        <div className="viewer-head">
          <div className="viewer-title">
            <b>{name}</b>
            <span className="muted">{r.ws}/{r.alias}/{r.path}</span>
          </div>
          <div className="row">
            <button onClick={copyLink} title="Copy a direct download link (valid 24 h)">Copy link</button>
            <button onClick={download}>Download</button>
            <button onClick={onClose} aria-label="Close">✕</button>
          </div>
        </div>
        <div className="viewer-body">
          <Render key={id} r={r} kind={k} ext={ext} />
        </div>
        <div className="viewer-foot muted">← → previous / next file · Esc close</div>
      </div>
    </div>
  );
}

function Render({ r, kind: k, ext }) {
  const [state, setState] = useState({ loading: true });
  const [forceText, setForceText] = useState(false);
  const effective = forceText ? "code" : k;

  useEffect(() => {
    const ctl = new AbortController();
    (async () => {
      try {
        if (["image", "video", "audio"].includes(effective)) {
          setState({ url: await presign(r.ws, r.alias, r.path) });
        } else if (effective === "unknown") {
          setState({});
        } else {
          const res = await fetchFile(r.ws, r.alias, r.path, { signal: ctl.signal });
          const size = Number(res.headers.get("content-length") || 0);
          const cap = { pdf: 300 * MB, tiff: 600 * MB }[effective] ?? 20 * MB;
          if (size > cap) {
            ctl.abort();
            setState({ tooBig: size });
            return;
          }
          if (effective === "pdf") {
            setState({ buffer: await res.arrayBuffer() });
          } else if (effective === "tiff") {
            setState({ buffer: await res.arrayBuffer() });
          } else {
            setState({ text: await res.text() });
          }
        }
      } catch (e) {
        if (e.name !== "AbortError") setState({ error: e.message });
      }
    })();
    return () => ctl.abort();
  }, [r.ws, r.alias, r.path, effective]);

  useEffect(() => () => { if (state.url?.startsWith("blob:")) URL.revokeObjectURL(state.url); }, [state.url]);

  if (state.error) return <p className="error">{state.error}</p>;
  if (state.tooBig) return <p>File is {(state.tooBig / MB).toFixed(0)} MB — too large to render here. Use Download.</p>;
  if (effective === "unknown") {
    return (
      <div className="center">
        <p>No in-browser preview for <code>.{ext}</code> files.</p>
        <button onClick={() => setForceText(true)}>Show as text</button>
      </div>
    );
  }
  if (state.loading) return <div className="center"><span className="spinner" /></div>;

  switch (effective) {
    case "image": return <div className="center"><img className="media" src={state.url} alt={r.path} /></div>;
    case "video": return <div className="center"><video className="media" src={state.url} controls /></div>;
    case "audio": return <div className="center"><audio src={state.url} controls /></div>;
    case "pdf": return <Pdf buffer={state.buffer} />;
    case "tiff": return <Tiff buffer={state.buffer} />;
    case "markdown": return <div className="markdown" dangerouslySetInnerHTML={{ __html: sanitize(marked.parse(state.text)) }} />;
    case "notebook": return <Notebook text={state.text} />;
    case "table": return <Table text={state.text} tsv={ext === "tsv"} />;
    case "json": return <Code text={prettyJson(state.text)} lang="json" />;
    case "html": return <Html text={state.text} />;
    default: return <Code text={state.text} lang={LANG[ext] || ext} />;
  }
}

function prettyJson(text) {
  if (text.length > 5 * MB) return text;
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch { return text; }
}

function Code({ text, lang }) {
  const html = useMemo(() => {
    const t = text.length > 2 * MB ? text.slice(0, 2 * MB) : text;
    if (t.length > 512 * 1024) return null; // too big to highlight quickly: plain text
    try {
      return hljs.getLanguage(lang) ? hljs.highlight(t, { language: lang }).value : hljs.highlightAuto(t).value;
    } catch { return null; }
  }, [text, lang]);
  const truncated = text.length > 2 * MB;
  return (
    <>
      {truncated && <p className="muted">Showing the first 2 MB.</p>}
      {html !== null
        ? <pre className="code hljs"><code dangerouslySetInnerHTML={{ __html: html }} /></pre>
        : <pre className="code">{truncated ? text.slice(0, 2 * MB) : text}</pre>}
    </>
  );
}

function Table({ text, tsv }) {
  const { rows, total } = useMemo(() => {
    const res = Papa.parse(text, { delimiter: tsv ? "\t" : "", preview: 1001, skipEmptyLines: true });
    return { rows: res.data, total: text.split("\n").length };
  }, [text, tsv]);
  const [head, ...body] = rows;
  return (
    <div className="table-wrap">
      {total > 1001 && <p className="muted">Showing the first 1000 of ~{total.toLocaleString()} rows.</p>}
      <table className="data">
        <thead><tr>{(head || []).map((h, i) => <th key={i}>{h}</th>)}</tr></thead>
        <tbody>{body.map((row, i) => <tr key={i}>{row.map((c, j) => <td key={j}>{c}</td>)}</tr>)}</tbody>
      </table>
    </div>
  );
}

function Html({ text }) {
  const [source, setSource] = useState(false);
  return (
    <div className="html-view">
      <div className="row"><button onClick={() => setSource(!source)}>{source ? "Rendered" : "Source"}</button>
        <span className="muted">Rendered without scripts (sandboxed).</span></div>
      {source ? <Code text={text} lang="xml" /> : <iframe className="pdf" sandbox="" srcDoc={text} title="html" />}
    </div>
  );
}

function Notebook({ text }) {
  let nb;
  try { nb = JSON.parse(text); } catch { return <Code text={text} lang="json" />; }
  const lang = nb.metadata?.kernelspec?.language || nb.metadata?.language_info?.name || "python";
  const src = (s) => (Array.isArray(s) ? s.join("") : s || "");
  return (
    <div className="notebook">
      {(nb.cells || []).map((c, i) => (
        <div key={i} className={`cell ${c.cell_type}`}>
          {c.cell_type === "markdown"
            ? <div className="markdown" dangerouslySetInnerHTML={{ __html: sanitize(marked.parse(src(c.source))) }} />
            : <Code text={src(c.source)} lang={c.cell_type === "code" ? lang : "plaintext"} />}
          {(c.outputs || []).map((o, j) => <Output key={j} o={o} />)}
        </div>
      ))}
    </div>
  );
}

function Output({ o }) {
  const src = (s) => (Array.isArray(s) ? s.join("") : s || "");
  const d = o.data || {};
  if (d["image/png"]) return <img className="media" src={`data:image/png;base64,${src(d["image/png"]).trim()}`} alt="output" />;
  if (d["image/jpeg"]) return <img className="media" src={`data:image/jpeg;base64,${src(d["image/jpeg"]).trim()}`} alt="output" />;
  if (d["text/markdown"]) return <div className="markdown" dangerouslySetInnerHTML={{ __html: sanitize(marked.parse(src(d["text/markdown"]))) }} />;
  if (d["text/plain"]) return <pre className="output">{src(d["text/plain"])}</pre>;
  if (o.text) return <pre className="output">{src(o.text)}</pre>;
  if (o.ename) return <pre className="output error">{o.ename}: {o.evalue}</pre>;
  return null;
}

function Tiff({ buffer }) {
  const canvas = useRef(null);
  const [page, setPage] = useState(0);
  const [info, setInfo] = useState("");
  const ifds = useMemo(() => {
    try { return UTIF.decode(buffer).filter((x) => x.t256 && x.t257); } catch (e) { return { error: e.message }; }
  }, [buffer]);

  useEffect(() => {
    if (!Array.isArray(ifds) || !ifds.length) return;
    try {
      const ifd = ifds[page];
      UTIF.decodeImage(buffer, ifd);
      const rgba = grayAutoContrast(ifd) || UTIF.toRGBA8(ifd);
      const c = canvas.current;
      c.width = ifd.width;
      c.height = ifd.height;
      c.getContext("2d").putImageData(new ImageData(new Uint8ClampedArray(rgba.buffer), ifd.width, ifd.height), 0, 0);
      setInfo(`${ifd.width}×${ifd.height}${ifd.t258 ? ` · ${ifd.t258[0]}-bit` : ""}`);
    } catch (e) {
      setInfo(`Could not decode this TIFF page (${e.message}). Download it to view in a dedicated tool.`);
    }
  }, [ifds, page, buffer]);

  if (!Array.isArray(ifds)) return <p className="error">Not a readable TIFF: {ifds.error}</p>;
  if (!ifds.length) return <p>No image pages found.</p>;
  return (
    <div className="center col">
      <canvas ref={canvas} className="media" />
      <div className="row">
        {ifds.length > 1 && (
          <>
            <button disabled={page === 0} onClick={() => setPage(page - 1)}>‹</button>
            <span>page {page + 1} / {ifds.length}</span>
            <button disabled={page === ifds.length - 1} onClick={() => setPage(page + 1)}>›</button>
          </>
        )}
        <span className="muted">{info}</span>
      </div>
    </div>
  );
}

// PDF via pdf.js (Mozilla) — renders to canvas in every browser, no plugin needed. Pages are
// rendered lazily as they scroll into view; eval is disabled (CSP has no 'unsafe-eval').
function Pdf({ buffer }) {
  const [doc, setDoc] = useState(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let task;
    try {
      task = pdfjs.getDocument({ data: new Uint8Array(buffer), isEvalSupported: false });
      task.promise.then(setDoc, (e) => setError(e.message));
    } catch (e) { setError(e.message); }
    return () => { task?.destroy(); };
  }, [buffer]);
  if (error) return <p className="error">Could not render this PDF: {error}</p>;
  if (!doc) return <div className="center"><span className="spinner" /></div>;
  const n = Math.min(doc.numPages, 200);
  return (
    <div className="pdf-pages">
      {doc.numPages > n && <p className="muted">Showing the first {n} of {doc.numPages} pages.</p>}
      {Array.from({ length: n }, (_, i) => <PdfPage key={i} doc={doc} num={i + 1} />)}
    </div>
  );
}

function PdfPage({ doc, num }) {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    let cancelled = false, task;
    const io = new IntersectionObserver(async ([e]) => {
      if (!e.isIntersecting) return;
      io.disconnect();
      const page = await doc.getPage(num);
      if (cancelled) return;
      const base = page.getViewport({ scale: 1 });
      const scale = Math.min(2, (el.parentElement.clientWidth - 4) / base.width) * (window.devicePixelRatio || 1);
      const vp = page.getViewport({ scale });
      el.width = vp.width; el.height = vp.height;
      el.style.width = `${vp.width / (window.devicePixelRatio || 1)}px`;
      task = page.render({ canvasContext: el.getContext("2d"), viewport: vp, canvas: el });
      task.promise.catch(() => {});
    }, { rootMargin: "400px" });
    io.observe(el);
    return () => { cancelled = true; io.disconnect(); task?.cancel(); };
  }, [doc, num]);
  return <canvas ref={ref} className="pdf-page" data-page={num} />;
}

// Single-channel microscopy images (8/16-bit int, 32-bit float) usually use a small part of
// their range and look black when naively scaled — stretch between the 1st and 99.8th
// percentile. Returns null for anything else (RGB, palette, …) → UTIF.toRGBA8.
function grayAutoContrast(ifd) {
  const spp = ifd.t277 ? ifd.t277[0] : 1;
  const bps = ifd.t258 ? ifd.t258[0] : 8;
  const fmt = ifd.t339 ? ifd.t339[0] : 1; // 1 uint, 2 int, 3 float
  if (spp !== 1 || ![8, 16, 32].includes(bps) || ifd.t262?.[0] === 3) return null;
  const n = ifd.width * ifd.height;
  const buf = ifd.data.buffer.slice(ifd.data.byteOffset, ifd.data.byteOffset + ifd.data.byteLength);
  let px;
  if (bps === 8) px = new Uint8Array(buf, 0, n);
  else if (bps === 16) px = fmt === 2 ? new Int16Array(buf, 0, n) : new Uint16Array(buf, 0, n);
  else px = fmt === 3 ? new Float32Array(buf, 0, n) : fmt === 2 ? new Int32Array(buf, 0, n) : new Uint32Array(buf, 0, n);
  const step = Math.max(1, Math.floor(n / 200000));
  const sample = [];
  for (let i = 0; i < n; i += step) if (Number.isFinite(px[i])) sample.push(px[i]);
  sample.sort((a, b) => a - b);
  const lo = sample[Math.floor(sample.length * 0.01)] ?? 0;
  const hi = sample[Math.min(sample.length - 1, Math.floor(sample.length * 0.998))] ?? 1;
  const scale = hi > lo ? 255 / (hi - lo) : 1;
  const invert = ifd.t262?.[0] === 0; // WhiteIsZero
  const out = new Uint8Array(n * 4);
  for (let i = 0; i < n; i++) {
    let v = (px[i] - lo) * scale;
    v = v < 0 ? 0 : v > 255 ? 255 : v;
    if (invert) v = 255 - v;
    out[i * 4] = out[i * 4 + 1] = out[i * 4 + 2] = v;
    out[i * 4 + 3] = 255;
  }
  return out;
}
