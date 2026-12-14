import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: { "/api": "http://127.0.0.1:8000" },
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          // Keep the canvas renderer separate from the lazy chart without preloading either.
          if (id.includes("/node_modules/zrender/")) return "zrender";
        },
      },
    },
  },
});
