/**
 * How much code and style the page loads before a person asked for anything,
 * by module: the root layout, then the app shell. Printed as JSON for
 * `scripts/testing/perf/page_work.py`.
 *
 * esbuild follows the same static imports as the production build and takes
 * seconds instead of minutes, so this can be held for every change. What the
 * production build makes of them (chunks, compression, Tailwind's sheet) is
 * held at the deployment by scripts/runtime/check-static-resource-budget.mjs.
 */
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const web = fileURLToPath(new URL("../../", import.meta.url));
const ENTRIES = { root: "app/providers.tsx", shell: "components/app-shell.tsx" };
const { metafile: { inputs, outputs } } = await build({
  absWorkingDir: web, entryPoints: ENTRIES, outdir: "never-written", write: false, metafile: true,
  bundle: true, splitting: true, format: "esm", minify: true, platform: "browser", jsx: "automatic", tsconfig: "tsconfig.json",
  define: { "process.env.NODE_ENV": '"production"', "process.env.NEXT_PUBLIC_OPENPROGRAM_PROFILING": '"0"' },
  loader: { ".css": "empty", ".module.css": "local-css", ".woff2": "empty", ".svg": "empty", ".png": "empty" }, logLevel: "error",
});

/** Everything ``entry`` imports, directly or not, without what it only loads on demand. */
function loadedBy(entry) {
  const found = new Set([entry]);
  for (const module of found) {
    for (const { path, kind } of inputs[module]?.imports ?? []) if (kind !== "dynamic-import" && inputs[path]) found.add(path);
  }
  return found;
}
/** A library by its name; the app's own modules by their path. */
const owner = (module) => /.*node_modules\/((?:@[^/]+\/)?[^/]+)/.exec(module)?.[1] ?? module;

const root = loadedBy(ENTRIES.root);
const shell = new Set([...loadedBy(ENTRIES.shell)].filter((module) => !root.has(module)));
const later = new Set(Object.keys(inputs).filter((module) => !root.has(module) && !shell.has(module)));
const counted = {};
for (const [name, modules] of Object.entries({ page_code_root: root, page_code_shell: shell, page_code_on_demand: later })) {
  const by = counted[name] = { script_bytes: {}, style_bytes: {} };
  for (const [file, { inputs: parts }] of Object.entries(outputs)) {
    const kind = by[file.endsWith(".css") ? "style_bytes" : "script_bytes"];
    for (const [module, { bytesInOutput }] of Object.entries(parts)) {
      if (modules.has(module) && bytesInOutput) kind[owner(module)] = (kind[owner(module)] ?? 0) + bytesInOutput;
    }
  }
}
process.stdout.write(JSON.stringify(counted));
