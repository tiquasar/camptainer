import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const BACKEND = process.env.VITE_BACKEND_URL || "http://localhost:9096";
const WS_BACKEND = BACKEND.replace(/^http/, "ws");

export default defineConfig({
  plugins: [react()],
  server: {
    host: "0.0.0.0",
    port: 9095,
    // Proxy API + websocket to the backend so we avoid CORS entirely.
    proxy: {
      // /containers also serves the exec shell WebSocket
      // (/containers/{id}/exec/{exec_id}/attach), so upgrades must be
      // proxied here instead of being handled as plain HTTP.
      "/containers": { target: BACKEND, ws: true },
      "/networks": BACKEND,
      "/stacks": BACKEND,
      "/compose": BACKEND,
      "/health/compose": BACKEND,
      "/images": BACKEND,
      "/volumes": BACKEND,
      "/health": BACKEND,
      "/events": { target: WS_BACKEND, ws: true },
    },
  },
});
