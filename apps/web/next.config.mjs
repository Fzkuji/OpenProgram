import { fileURLToPath } from "node:url";

// The profiling build behind the interaction scenarios (scripts/testing/perf):
// React's profiling react-dom and <Profiler> marks around the shell parts
// (lib/perf/profiled.tsx), exported to out-profiling/ with its own bundler
// cache, so the production export in out/ and its cache are left alone.
const profiling = process.env.OPENPROGRAM_WEB_PROFILING === "1";
const reactDomProfiling = "next/dist/compiled/react-dom/profiling";

/** @type {import('next').NextConfig} */
const nextConfig = {
  // Static export: `next build` emits plain HTML/JS/CSS into apps/web/out/,
  // served by the Python worker (single-port architecture — see
  // docs/reference/design/cli/single-port.html). No rewrites, no baked
  // backend port: the app talks to its own origin (/api, /ws) at runtime.
  output: "export",
  // Required for `output: "export"` on Next 15 (no Image Optimization server).
  images: { unoptimized: true },
  reactStrictMode: false,
  // React Compiler (babel-plugin-react-compiler) caches calculations and JSX
  // inside every component it can prove safe and skips the rest; see
  // docs/reference/design/ui/performance-architecture.html.
  reactCompiler: true,
  // Lint is a dev-time gate (`npm run lint` / editor), not a build blocker.
  // A stray unused-var or `<img>` warning must not fail the production
  // build the worker depends on (it was, silently breaking the build →
  // the frontend never came up while `next dev` masked it).
  typescript: { ignoreBuildErrors: true },
  // Always defined, so the production build inlines "0" and drops the marks.
  env: { NEXT_PUBLIC_OPENPROGRAM_PROFILING: profiling ? "1" : "0" },
  ...(profiling ? { distDir: "out-profiling" } : {}),
  webpack(config, { dev, isServer }) {
    // Hidden source maps for the browser bundle: written beside each chunk
    // without a sourceMappingURL comment, so the browser never fetches them.
    // scripts/runtime/move-source-maps.mjs moves them out of out/ after the
    // export; `openprogram performance report` maps long-frame scripts through them.
    if (!dev && !isServer) config.devtool = "hidden-source-map";
    // The app shell is one dynamic import of about 1.5 MB of code. Webpack
    // cuts an on-demand chunk past this size into several files of the same
    // chunk group, fetched and compiled in parallel when the import runs, so
    // no single script holds the main thread for the whole shell (the
    // per-chunk cap in scripts/runtime/check-static-resource-budget.mjs).
    // Raw bytes: about 700 KB of this code is 250 KB gzip.
    if (!dev && !isServer && config.optimization?.splitChunks) {
      config.optimization.splitChunks.maxAsyncSize = 700 * 1024;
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
    // Webpack must invalidate cached CSS when our local PostCSS plugin changes.
    if (config.cache && typeof config.cache === "object") {
      const dependencies = config.cache.buildDependencies ?? {};
      config.cache.buildDependencies = {
        ...dependencies,
        config: [...(dependencies.config ?? []),
          fileURLToPath(new URL("./postcss.config.mjs", import.meta.url)),
          fileURLToPath(new URL("./scripts/postcss-katex-fonts.cjs", import.meta.url))],
      };
    }
    return config;
  },
};

export default nextConfig;
