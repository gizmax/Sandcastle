import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "path";

const isGitHubPages = !!process.env.GITHUB_PAGES;

export default defineConfig({
  base: isGitHubPages ? "/Sandcastle/" : "/",
  define: {
    __GITHUB_PAGES__: JSON.stringify(isGitHubPages),
  },
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(import.meta.dirname, "./src"),
    },
  },
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: "http://localhost:8080",
        changeOrigin: true,
      },
    },
  },
});
