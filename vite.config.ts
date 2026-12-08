import { defineConfig } from "vite";
import { resolve } from "node:path";

export default defineConfig({
  root: resolve(__dirname, "extension"),
  base: "./",
  publicDir: resolve(__dirname, "extension/public"),
  build: {
    outDir: resolve(__dirname, "extension/dist"),
    emptyOutDir: true,
    minify: false,
    rollupOptions: {
      input: {
        studio: resolve(__dirname, "extension/studio.html"),
        popup: resolve(__dirname, "extension/popup.html"),
      },
      output: {
        entryFileNames: "assets/[name]-[hash].js",
        chunkFileNames: "assets/[name]-[hash].js",
        assetFileNames: "assets/[name]-[hash][extname]",
        sanitizeFileName: (name) => name.replace(/^_+/, "m-").replace(/[^a-zA-Z0-9.-]/g, "-"),
      },
    },
  },
  test: {
    root: __dirname,
    include: ["extension/tests/**/*.test.ts"],
  },
});
