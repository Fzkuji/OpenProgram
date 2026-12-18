import { fileURLToPath } from "node:url";
import { sharedLayers } from "./scripts/runtime/shared-layers.mjs";
import { StableModuleIds } from "./scripts/runtime/stable-module-ids.mjs";

// The profiling build behind the interaction scenarios (scripts/testing/perf):
// React's profiling react-dom and <Profiler> marks around the shell parts
// (lib/perf/profiled.tsx), exported to out-profiling/ with its own bundler
// cache, so the production export in out/ and its cache are left alone.
const profiling = process.env.OPENPROGRAM_WEB_PROFILING === "1";
const liveDev = process.env.OPENPROGRAM_WEB_DEV_LIVE === "1";
const reactDomProfiling = "next/dist/compiled/react-dom/profiling";

/** @type {import('next').NextConfig} */
const nextConfig = {
  // Static export: `next build` emits plain HTML/JS/CSS into apps/web/out/,
  // served by the Python worker (single-port architecture — see
  // docs/reference/design/cli/single-port.html). Live Dev mode disables static
  // export so `next dev` serves HMR over the Dev worker proxy.
  ...(liveDev ? {} : { output: "export" }),
  // Required for `output: "export"` on Next 15 (no Image Optimization server).
  images: { unoptimized: true },
  reactStrictMode: false,
  // React Compiler (babel-plugin-react-compiler) caches calculations and JSX
  // inside every component it can prove safe and skips the rest; see
  // docs/reference/design/ui/performance-architecture.html.
  reactCompiler: true,
  // How long the client router keeps a page's payload (out/<route>.txt). The
  // export never changes under a running page, yet by default a route read
  // more than five minutes ago was asked of the Worker again on its next
  // click, and nothing on screen moved until the answer came. Kept for a
  // week: a page open that long still has what it read; a new build reloads.
  // A conversation's route (/s/<id>) keeps the default, read again on each
  // open: kept, it committed before the right panel had resolved that
  // conversation's project, and the file tree was dropped and built again.
  experimental: {
    staleTimes: { static: 7 * 24 * 60 * 60 },
  },
  // TypeScript errors fail the build; ESLint runs separately (`npm run lint`)
  // so a stray lint warning does not block the worker's frontend export.
  // Always defined, so the production build inlines "0" and drops the marks.
  env: { NEXT_PUBLIC_OPENPROGRAM_PROFILING: profiling ? "1" : "0" },
  ...(profiling ? { distDir: "out-profiling" } : liveDev ? { agentRules: false } : {}),
  webpack(config, { dev, isServer }) {
    // Hidden source maps for the browser bundle: written beside each chunk
    // without a sourceMappingURL comment, so the browser never fetches them.
    // scripts/runtime/move-source-maps.mjs moves them out of out/ after the
    // export; `openprogram performance report` maps long-frame scripts through them.
    if (!dev && !isServer) config.devtool = "hidden-source-map";
    // The same commit builds to the same chunks in any folder. The build id is
    // the other half: scripts/runtime/name-build-by-content.mjs, after the export.
    if (!dev && !isServer) config.plugins.push(new StableModuleIds(fileURLToPath(new URL("../../", import.meta.url))));
    // The app shell is one dynamic import of about 1.5 MB of code. Webpack
    // cuts an on-demand chunk past this size into several files of the same
    // chunk group, fetched and compiled in parallel when the import runs, so
    // no single script holds the main thread for the whole shell (the
    // per-chunk cap in scripts/runtime/check-static-resource-budget.mjs).
    // Raw bytes: about 700 KB of this code is 250 KB gzip.
    if (!dev && !isServer && config.optimization?.splitChunks) {
      config.optimization.splitChunks.minSize = 60 * 1024;
      config.optimization.splitChunks.maxAsyncRequests = 16;
      config.optimization.splitChunks.maxAsyncSize = 700 * 1024;
      // A module of the root layout or the shell is in one file, whichever
      // pages use it too.
      Object.assign(config.optimization.splitChunks.cacheGroups, sharedLayers(700 * 1024));
    }
    if (profiling) {
      if (config.cache && typeof config.cache === "object") config.cache.name = `${config.cache.name ?? "webpack"}-profiling`;
      if (!isServer) {
        // Only the client entry: the profiling build reads react-dom's
        // shared internals from the plain react-dom module itself.
        config.resolve.alias = {
          ...config.resolve.alias,
          "react-dom/client$": reactDomProfiling,
          "next/dist/compiled/react-dom/client$": reactDomProfiling,
        };
      }
    }
    // Webpack must invalidate its cache when our local plugins change.
    if (config.cache && typeof config.cache === "object") {
      const dependencies = config.cache.buildDependencies ?? {};
      config.cache.buildDependencies = {
        ...dependencies,
        config: [...(dependencies.config ?? []),
          fileURLToPath(new URL("./postcss.config.mjs", import.meta.url)),
          fileURLToPath(new URL("./scripts/postcss-has-ancestor.cjs", import.meta.url)),
          fileURLToPath(new URL("./scripts/postcss-katex-fonts.cjs", import.meta.url)),
          fileURLToPath(new URL("./scripts/runtime/shared-layers.mjs", import.meta.url)),
          fileURLToPath(new URL("./scripts/runtime/stable-module-ids.mjs", import.meta.url))],
      };
    }
    return config;
  },
};

export default nextConfig;
