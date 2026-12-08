import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Served by the FastAPI app: index at "/" (browsers) and "/ui/", assets under /ui/assets,
// vendored SVAR icons/font under /ui/vendor (no third-party CDN at runtime — strict CSP).
// SVAR's bundled CSS declares @font-face rules served from cdn.svar.dev. The page CSP only
// allows our own origin, so drop those declarations at build time (system fonts are used).
const stripCdnFonts = {
  postcssPlugin: "strip-svar-cdn-fonts",
  AtRule: {
    "font-face": (rule) => {
      if (rule.toString().includes("cdn.svar.dev")) rule.remove();
    },
  },
};

export default defineConfig({
  base: "/ui/",
  plugins: [react()],
  css: { postcss: { plugins: [stripCdnFonts] } },
  build: {
    outDir: "../hypha_artifacts/ui_dist",
    emptyOutDir: true,
    chunkSizeWarningLimit: 2000,
  },
  server: {
    // `npm run dev` against a local or remote API
    proxy: Object.fromEntries(
      ["/artifacts", "/files", "/auth", "/search", "/ui/login", "/SKILL.md"].map((p) => [
        p, { target: process.env.API || "http://localhost:8000", changeOrigin: true },
      ]),
    ),
  },
});
