/**
 * One copy of a module for everything that is on the page together.
 *
 * Webpack gives each entry and each on-demand import its own chunk and knows
 * only which chunks come before it through imports. Two layers come before a
 * page without being imported by it: the root layout, which every window
 * loads, and the app shell, which a route under app/(shell) is drawn inside.
 * A page that used a button or a store of the shell therefore carried its own
 * copy of it, unless a set of modules shared by exactly the same chunks was
 * large enough to be cut out.
 *
 * Each group below takes the modules of one layer that other chunks use too
 * into a chunk of its own. The layer loads it at the start, so a page names a
 * file that is already there and brings only what is its own.
 *
 * The overlay windows (app/menu-overlay) have no shell. They share the root
 * layout's modules and keep their own copy of the rest, so that opening one
 * does not load the shell.
 */

/** The name of the shell's chunk, given where it is imported (app/(shell)/layout.tsx). */
export const SHELL_CHUNK = "app-shell";
const ROOT_LAYOUT = "app/layout";
const SHELL_ROUTES = "app/(shell)/";

/** The names of the routes' entries a chunk is loaded from, through any number
 *  of imports. Next starts every one of them after its own runtime entry, so
 *  the walk stops at the route. */
function entriesOf(chunk, cache) {
  const known = cache.get(chunk);
  if (known) return known;
  const entries = new Set();
  const seen = new Set();
  const open = [...chunk.groupsIterable];
  while (open.length) {
    const group = open.pop();
    if (seen.has(group)) continue;
    seen.add(group);
    const parents = [...group.parentsIterable];
    if (parents.length && !group.name?.startsWith("app/")) open.push(...parents);
    else entries.add(group.name);
  }
  cache.set(chunk, entries);
  return entries;
}

/** The cache groups for `optimization.splitChunks` of the browser bundle. */
export function sharedLayers(maxSize) {
  const entries = new WeakMap();
  const inShell = (chunk) => [...entriesOf(chunk, entries)].every((name) => name?.startsWith(SHELL_ROUTES));
  // The order of style sheets is the order of their chunks: they stay where they are.
  const script = (module) => !module.type?.startsWith("css");
  const heldBy = (name) => (module, { chunkGraph }) =>
    script(module) && [...chunkGraph.getModuleChunksIterable(module)].some((chunk) => chunk.name === name);
  const group = { minChunks: 2, enforce: true, maxSize };
  return {
    everywhere: { ...group, name: "everywhere", priority: 26, chunks: "all", test: heldBy(ROOT_LAYOUT) },
    shell: { ...group, name: "shell-shared", priority: 25, chunks: inShell, test: heldBy(SHELL_CHUNK) },
    // What several pages or panes use and the shell does not, cut by which of
    // them use it, so that one does not bring what only others need. Libraries
    // are left to webpack's own groups: most belong to one preview's parts.
    pages: {
      minChunks: 2, minSize: 8 * 1024, maxAsyncRequests: 40, maxInitialRequests: 40, maxSize,
      reuseExistingChunk: true, priority: 24, chunks: inShell,
      test: (module) => script(module) && !/[\\/]node_modules[\\/]/.test(module.nameForCondition?.() ?? "/node_modules/"),
    },
  };
}
