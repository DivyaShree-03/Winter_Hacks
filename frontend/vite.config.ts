import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const LOCAL_API_TARGET = "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/health": {
        target: LOCAL_API_TARGET,
        changeOrigin: false,
      },
      "/locations": {
        target: LOCAL_API_TARGET,
        changeOrigin: false,
      },
      "/decisions": {
        target: LOCAL_API_TARGET,
        changeOrigin: false,
      },
      "/location": {
        target: LOCAL_API_TARGET,
        changeOrigin: false,
      },
    },
  },
  preview: {
    host: "127.0.0.1",
    port: 4173,
    strictPort: true,
  },
});
