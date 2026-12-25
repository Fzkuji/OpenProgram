/**
 * How much code and style the page loads before a person asked for anything,
 * by module: the root layout, then the desktop window or the phone's, of which a
 * device loads one. Printed as JSON for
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
/** What the entries of one device load, by module: `inputs` and `outputs` of esbuild's own report. */
async function built(entryPoints) {
  const { metafile } = await build({
    absWorkingDir: web, entryPoints, outdir: "never-written", write: false, metafile: true,
    bundle: true, splitting: true, format: "esm", minify: true, platform: "browser", jsx: "automatic", tsconfig: "tsconfig.json",
    define: { "process.env.NODE_ENV": '"production"', "process.env.NEXT_PUBLIC_OPENPROGRAM_PROFILING": '"0"' },
    loader: { ".css": "empty", ".module.css": "local-css", ".woff2": "empty", ".svg": "empty", ".png": "empty" }, logLevel: "error",
  });
  return metafile;
}
/** Everything ``entry`` imports, directly or not, without what it only loads on demand. */
function loadedBy(entry, inputs) {
  const found = new Set([entry]);
  for (const module of found) {
    for (const { path, kind } of inputs[module]?.imports ?? []) if (kind !== "dynamic-import" && inputs[path]) found.add(path);
  }
  return found;
}
/** A library by its name; the app's own modules by their path. */
const owner = (module) => /.*node_modules\/((?:@[^/]+\/)?[^/]+)/.exec(module)?.[1] ?? module;

const counted = {};
function count(name, modules, outputs) {
  const by = counted[name] = { script_bytes: {}, style_bytes: {} };
  // esbuild writes a style sheet again for every part that is loaded on demand and shows it; a page loads it once.
  const styled = new Set();
  for (const [file, { inputs: parts }] of Object.entries(outputs)) {
    const style = file.endsWith(".css");
    const kind = by[style ? "style_bytes" : "script_bytes"];
    for (const [module, { bytesInOutput }] of Object.entries(parts)) {
      if (!modules.has(module) || !bytesInOutput || (style && styled.has(module))) continue;
      if (style) styled.add(module);
      kind[owner(module)] = (kind[owner(module)] ?? 0) + bytesInOutput;
    }
  }
}
const ROOT = "app/providers.tsx";
for (const [name, window] of [["page_code_shell", "components/app-shell.tsx"], ["page_code_phone", "components/phone/phone-root.tsx"]]) {
  const { inputs, outputs } = await built({ root: ROOT, window });
  const root = loadedBy(ROOT, inputs);
  const shown = new Set([...loadedBy(window, inputs)].filter((module) => !root.has(module)));
  count(name, shown, outputs);
  if (name !== "page_code_shell") continue;
  count("page_code_root", root, outputs);
  count("page_code_on_demand", new Set(Object.keys(inputs).filter((module) => !root.has(module) && !shown.has(module))), outputs);
}
process.stdout.write(JSON.stringify(counted));
