import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The custom-distribution apps' admin page. The backend serves it
// (routes/shopify_admin.py) only when a custom app opens the page; the public
// app keeps the frozen build in ../shopify-admin/dist.
//
//   GET /shopify/app and /shopify/app/<page>  -> dist/index.html
//   GET /shopify/custom-assets/<file>         -> dist/custom-assets/<file>
//
// Asset URLs stay relative (base "./"); the backend rewrites "./custom-assets/"
// to the right number of "../" for deep links. The assets folder name must
// match _CUSTOM_ASSETS_DIR in routes/shopify_admin.py.
export default defineConfig({
  plugins: [react()],
  base: "./",
  build: {
    outDir: "dist",
    assetsDir: "custom-assets",
    emptyOutDir: true,
  },
});
