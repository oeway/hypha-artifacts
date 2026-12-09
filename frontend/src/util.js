// Pure helpers (no React, no DOM) — unit-tested in util.test.js.

// Path model shown in the file manager (ids are paths, as SVAR expects):
//   /<workspace>                                   workspace
//   /<workspace>/<alias>                           artifact (collection or not)
//   /<workspace>/<alias>/@<child>                  child artifact of a collection (same workspace)
//   /<workspace>/<alias>[/@<child>…]/<dir>/<file>  files inside the artifact (latest version)
export function resolve(id) {
  const seg = id.split("/").filter(Boolean);
  if (seg.length === 0) return { level: "root" };
  const ws = seg[0];
  if (seg.length === 1) return { level: "workspace", ws };
  let alias = seg[1];
  let i = 2;
  while (i < seg.length && seg[i].startsWith("@")) alias = seg[i++].slice(1);
  const path = seg.slice(i).join("/");
  return { level: path ? "path" : "artifact", ws, alias, path, artifactId: seg.slice(0, i).join("/") };
}

const TEXT_EXT = new Set(("txt log py js mjs ts tsx jsx css scss yaml yml toml ini cfg conf sh bash zsh r jl c h cpp hpp cc java kt go rs rb php pl sql xml " +
  "tex bib rst cmake makefile dockerfile env gitignore swift scala lua m mat proto graphql vue svelte").split(" "));

export const kind = (ext) => {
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
