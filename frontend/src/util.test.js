import { describe, expect, it } from "vitest";
import { kind, resolve } from "./util.js";
import { agentInstructions, defaultGrants } from "./ConnectAgent.jsx";

describe("resolve()", () => {
  it("maps every level", () => {
    expect(resolve("/")).toEqual({ level: "root" });
    expect(resolve("/ws")).toEqual({ level: "workspace", ws: "ws" });
    expect(resolve("/ws/ds")).toMatchObject({ level: "artifact", ws: "ws", alias: "ds", path: "" });
    expect(resolve("/ws/ds/a/b.txt")).toMatchObject({ level: "path", alias: "ds", path: "a/b.txt" });
  });
  it("walks collection children (@alias) and keeps file paths", () => {
    expect(resolve("/ws/coll/@plate/@well/img/x.tif")).toMatchObject({
      level: "path", ws: "ws", alias: "well", path: "img/x.tif", artifactId: "ws/coll/@plate/@well",
    });
  });
  it("only treats @ as a child marker directly after the artifact, not inside folders", () => {
    expect(resolve("/ws/ds/node_modules/@types/x.d.ts")).toMatchObject({
      alias: "ds", path: "node_modules/@types/x.d.ts",
    });
  });
});

describe("kind()", () => {
  it.each([
    ["png", "image"], ["SVG", "image"], ["tif", "tiff"], ["mp4", "video"], ["wav", "audio"], ["pdf", "pdf"],
    ["md", "markdown"], ["ipynb", "notebook"], ["csv", "table"], ["tsv", "table"], ["json", "json"],
    ["html", "html"], ["py", "code"], ["yaml", "code"], ["bin", "unknown"], ["", "unknown"], [undefined, "unknown"],
  ])("%s -> %s", (ext, k) => expect(kind(ext)).toBe(k));
});

describe("agent hand-off", () => {
  it("never grants admin by default and skips the wildcard", () => {
    expect(defaultGrants({ "aicell-lab": "rw", "ws-user-u-1": "a", "*": "r", empty: "" }))
      .toEqual([["aicell-lab", "rw"], ["ws-user-u-1", "rw"]]);
  });
  it("instructions carry the URL, the guide, the key and the access", () => {
    const t = agentInstructions({
      origin: "https://artifact.example", token: "TOKEN123",
      grants: [["aicell-lab", "rw"]], expiresAt: new Date("2030-01-01T00:00:00Z"),
    });
    expect(t).toContain("https://artifact.example/SKILL.md");
    expect(t).toContain("Authorization: Bearer TOKEN123");
    expect(t).toContain("`aicell-lab`: read + write");
    expect(t).toContain("2030-01-01T00:00:00.000Z");
    expect(t).toContain("/auth/whoami");
  });
});
