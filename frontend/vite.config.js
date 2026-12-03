import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import legacy from "@vitejs/plugin-legacy";

export default defineConfig({
  base: '/',
  plugins: [
    react(),
    legacy({
      targets: ["defaults", "not IE 11"],
    }),
  ],
  server: {
    port: 5173,
  },
  esbuild: {
    drop: ["console", "debugger"],
    legalComments: "none",
  },
  build: {
    target: "es2015",
    sourcemap: false,
    minify: "esbuild",
    rollupOptions: {
      output: {
        manualChunks(id) {
          const normId = id.replace(/\\/g, "/");
          if (
            normId.includes("country-state-city/lib/city") ||
            normId.includes("country-state-city/lib/assets/city.json")
          ) {
            return "geo-cities";
          }
          if (normId.includes("country-state-city/")) {
            return "geo-base";
          }
          if (normId.includes("node_modules/firebase") || normId.includes("node_modules/@firebase")) {
            return "vendor-firebase";
          }
          if (normId.includes("node_modules/recharts") || normId.includes("node_modules/d3-")) {
            return "vendor-charts";
          }
          if (
            normId.includes("node_modules/react/") ||
            normId.includes("node_modules/react-dom/") ||
            normId.includes("node_modules/react-router")
          ) {
            return "vendor-react";
          }
        },
      },
    },
  },
});

