/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// In development the viewer proxies /api to the FastAPI server.
// A static build uses relative asset paths so it works under any path, such as a GitHub Pages project site.
export default defineConfig({
  base: process.env.VITE_STATIC === "1" ? "./" : "/",
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": process.env.AGENTPROOF_API ?? "http://127.0.0.1:8000" },
  },
  test: {
    environment: "jsdom",
    globals: true,
  },
});
