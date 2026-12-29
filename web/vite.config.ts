import { defineConfig } from "vite";

export default defineConfig({
  server: {
    port: 5173,
    // The state colours live next to the daemon, one level above this package.
    fs: { allow: [".."] },
    proxy: {
      "/api": "http://127.0.0.1:8847",
      "/ws": { target: "ws://127.0.0.1:8847", ws: true },
    },
  },
  build: { outDir: "dist", emptyOutDir: true },
});
