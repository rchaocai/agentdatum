import { fileURLToPath, URL } from "node:url";

import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vite";

// The console is deployed as its own origin. In development the Vite
// dev server proxies the five API paths to the local agentdatum service,
// so the browser sees one origin and no CORS is involved; in
// production the build output is served by whatever hosts the console
// and VITE_API_BASE names the service origin the client calls instead.
const service = process.env.AGENTDATUM_SERVICE ?? "http://127.0.0.1:8600";

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    port: 5173,
    proxy: {
      "/ask": { target: service, changeOrigin: true },
      "/sessions": { target: service, changeOrigin: true },
      "/api": { target: service, changeOrigin: true },
      "/healthz": { target: service, changeOrigin: true },
      "/readyz": { target: service, changeOrigin: true },
    },
  },
  test: {
    environment: "node",
    include: ["src/**/*.test.ts"],
  },
});
