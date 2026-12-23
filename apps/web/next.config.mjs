import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { bundleMade } from "./scripts/runtime/bundler-cache.mjs";

const require = createRequire(import.meta.url);
const loader = require.resolve("./scripts/runtime/bot-frame-clock.cjs");
const { PACKAGE_CLOCK } = require(loader);
const repository = fileURLToPath(new URL("../../", import.meta.url));

// The profiling build behind the interaction scenarios (scripts/testing/perf):
// React's profiling react-dom and <Profiler> marks around the shell parts
// (lib/perf/profiled.tsx), exported to out-profiling/. Its bundler cache is
// one of its own (scripts/runtime/bundler-cache.mjs).
const profiling = process.env.OPENPROGRAM_WEB_PROFILING === "1";
const liveDev = process.env.OPENPROGRAM_WEB_DEV_LIVE === "1";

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
  productionBrowserSourceMaps: true,
  reactProductionProfiling: profiling,
  compiler: { runAfterProductionCompile: async () => bundleMade(fileURLToPath(new URL("./", import.meta.url))) },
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
    // Joined into one scope, a module the React Compiler changed is mapped to
    // the compiler's output, and a slow line in the performance report would
    // name the wrong line. Apart, every module is mapped to its source.
    turbopackScopeHoisting: false,
    // Settings and the panels share components with the shell. Without a file
    // for a component on its own, each page brings a second copy of them:
    // 2 MB more on an idle page.
    turbopackChunking: {
      generateComponentChunks: true,
      minComponentChunkSize: 2_000,
      minChunkSize: 100_000,
      maxMergeChunkSize: 400_000,
    },
    // The style sheets are for the browsers the app supports as they are
    // written. Rewritten for older ones, light-dark() follows only a
    // color-scheme that a style sheet sets. Vendor prefixes are still added.
    lightningCssFeatures: {
      exclude: [
        "selectors", "media-queries", "colors", "nesting", "logical-properties", "light-dark",
        "text-decoration-thickness-percent", "double-position-gradients", "clamp-function", "font-family-system-ui",
      ],
    },
  },
  // TypeScript errors fail the build; ESLint runs separately (`npm run lint`)
  // so a stray lint warning does not block the worker's frontend export.
  // Always defined, so the production build inlines "0" and drops the marks.
  env: { NEXT_PUBLIC_OPENPROGRAM_PROFILING: profiling ? "1" : "0" },
  ...(profiling ? { distDir: "out-profiling" } : liveDev ? { agentRules: false } : {}),
  turbopack: {
    root: repository,
    // The renderer of the Agents' characters runs our frame loop instead of its own.
    rules: { [PACKAGE_CLOCK]: { loaders: [loader] } },
  },
};

export default nextConfig;
