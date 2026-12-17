/**
 * Two builds of one commit, in two folders, give the same files: updates and
 * locally built versions share files by content, so one that differs for no
 * reason is downloaded and stored again.
 */
import assert from "node:assert/strict";
import { execSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join, relative } from "node:path";
import { stringify } from "node:querystring";
import { after, test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const WEB = fileURLToPath(new URL("../../", import.meta.url));
const require = createRequire(import.meta.url);
const { webpack } = require("next/dist/compiled/webpack/webpack");
const { nameBuildByContent } = await import("../../scripts/runtime/name-build-by-content.mjs");
const { assignIds, stableName } = await import("../../scripts/runtime/stable-module-ids.mjs");

const scratch = realpathSync(mkdtempSync(join(tmpdir(), "builds-")));
after(() => rmSync(scratch, { recursive: true, force: true }));

function write(root, files) {
  for (const [name, text] of Object.entries(files)) {
    mkdirSync(dirname(join(root, name)), { recursive: true });
    writeFileSync(join(root, name), text);
  }
}

function tree(root, directory = root) {
  return Object.fromEntries(readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const path = join(directory, entry.name);
    return entry.isDirectory()
      ? Object.entries(tree(root, path))
      : [[relative(root, path).split("\\").join("/"), readFileSync(path, "utf8")]];
  }).sort(([a], [b]) => (a < b ? -1 : 1)));
}

/** The chunks our own Next config makes of a checkout in `root`, entered the way Next enters a page. */
async function chunks(root, sources = {}) {
  for (const name of ["next.config.mjs", "postcss.config.mjs", "scripts"]) {
    cpSync(join(WEB, name), join(root, "apps/web", name), { recursive: true });
  }
  write(root, {
    "apps/web/package.json": "{}",
    "apps/web/shell.js": 'import { label } from "./label.js"; document.title = label;',
    "apps/web/label.js": 'export const label = "Agents";',
    "apps/web/entry-loader.cjs":
      'module.exports = function () { return [].concat(this.getOptions().modules).map((item) =>\n' +
      '  `import(/* webpackMode: "eager" */ ${JSON.stringify(JSON.parse(item).request)});`).join("\\n"); };',
    ...sources,
  });
  const web = join(root, "apps/web");
  const { default: next } = await import(pathToFileURL(join(web, "next.config.mjs")).href);
  const query = stringify({ modules: [JSON.stringify({ request: join(web, "shell.js"), ids: [] })], server: false });
  const config = next.webpack({
    mode: "production",
    context: web,
    entry: { page: `${join(web, "entry-loader.cjs")}?${query}!` },
    output: { path: join(root, "built"), filename: "[name]-[contenthash].js" },
    optimization: { minimize: false, runtimeChunk: { name: "webpack" } },
    resolve: { alias: {} },
    plugins: [],
  }, { dev: false, isServer: false });
  config.devtool = false;
  await new Promise((resolve, reject) => {
    webpack(config, (error, stats) => {
      if (error || stats.hasErrors()) reject(error ?? new Error(stats.toString("errors-only")));
      else resolve();
    });
  });
  return tree(join(root, "built"));
}

test("a page's chunks do not depend on the folder the checkout is in", async () => {
  const here = await chunks(join(scratch, "here"));
  const there = await chunks(join(scratch, "some where", "else"));
  assert.ok(Object.keys(here).length >= 2);
  assert.deepEqual(there, here);
});

test("a module is named by its place in the repository, the same on every platform", () => {
  const loader = "/node_modules/next/dist/build/webpack/loaders/next-flight-client-entry-loader.js?modules=";
  const item = (path) => encodeURIComponent(JSON.stringify({ request: path, ids: [] }));
  const posix = stableName(`/Users/me/repo${loader}${item("/Users/me/repo/apps/web/a.tsx")}!`, "/Users/me/repo/");
  const windows = stableName(
    `C:\\work\\repo${loader.replaceAll("/", "\\")}${item("C:\\work\\repo\\apps\\web\\a.tsx")}!`, "C:\\work\\repo\\");
  assert.equal(posix, `${loader}{"request":"/apps/web/a.tsx","ids":[]}!`);
  assert.equal(windows, posix);
  assert.equal(stableName("/r/a.svg?100%", "/r/"), "/a.svg?100%", "a lone % is kept");
});

test("module numbers do not depend on the order modules were found in, and never repeat", () => {
  const names = Array.from({ length: 40 }, (_, index) => `/m${index}.ts`);
  const ids = assignIds(names, 50);
  assert.equal(new Set(ids.values()).size, 40);
  assert.deepEqual([...assignIds([...names].reverse(), 50)], [...ids]);
});

/** An export as Next leaves it: the random id is a folder's name and in every page and payload. */
function exported(name, id, { chunk = "run()", about = "About" } = {}) {
  const out = join(scratch, name);
  write(out, {
    [`_next/static/${id}/_buildManifest.js`]: "self.__BUILD_MANIFEST={}",
    "_next/static/chunks/main-1.js": chunk,
    "chat.html": `<script>self.__next_f.push([1,"0:{\\"b\\":\\"${id}\\"}"])</script>`,
    "chat.txt": `0:{"b":"${id}"}`,
    "about.txt": `0:{"b":"${id}","text":"${about}"}`,
    "icon.svg": "<svg/>",
  });
  mkdirSync(join(out, "_next", id), { recursive: true });
  return out;
}

test("the build id comes from the content: same chunks, same id and same files", () => {
  const first = exported("first", "T-_GUWSBw0uq0cDU677MV");
  const second = exported("second", "CO-eu55nVMmeqNLLORwp1");
  const { id, pages } = nameBuildByContent(first);
  assert.match(id, /^\d{21}$/);
  assert.equal(pages, 3);
  nameBuildByContent(second);
  assert.deepEqual(tree(second), tree(first));
  assert.ok(existsSync(join(first, "_next/static", id, "_buildManifest.js")));
  assert.deepEqual(readdirSync(join(second, "_next")).sort(), [id, "static"], "no folder keeps the random id");
  assert.equal(JSON.parse(readFileSync(join(first, "chat.txt"), "utf8").slice(2)).b, id);

  const before = tree(first);
  assert.equal(nameBuildByContent(first).id, id, "naming a named export changes nothing");
  assert.deepEqual(tree(first), before);
});

test("npm run build names the export", () => {
  const { postbuild } = JSON.parse(readFileSync(join(WEB, "package.json"), "utf8")).scripts;
  const built = ["T-_GUWSBw0uq0cDU677MV", "CO-eu55nVMmeqNLLORwp1"].map((id, index) => {
    const web = join(scratch, `web-${index}`);
    cpSync(join(WEB, "scripts/runtime"), join(web, "scripts/runtime"), { recursive: true });
    exported(`web-${index}/out`, id);
    execSync(postbuild, { cwd: web, stdio: "pipe" });
    return tree(join(web, "out"));
  });
  assert.deepEqual(built[1], built[0]);
});

test("a page that holds other chunks has another id, so the router loads it in full; a text change does not", () => {
  const { id } = nameBuildByContent(exported("base", "T-_GUWSBw0uq0cDU677MV"));
  assert.notEqual(nameBuildByContent(exported("code", "CO-eu55nVMmeqNLLORwp1", { chunk: "walk()" })).id, id);
  const text = exported("text", "CO-eu55nVMmeqNLLORwp1", { about: "More" });
  assert.equal(nameBuildByContent(text).id, id);
  const changed = Object.entries(tree(text)).filter(([name, body]) => tree(join(scratch, "base"))[name] !== body);
  assert.deepEqual(changed.map(([name]) => name), ["about.txt"]);
});

test("the step stops the build when Next no longer writes the id where it looks", () => {
  const out = exported("moved", "T-_GUWSBw0uq0cDU677MV");
  for (const name of ["chat.html", "chat.txt", "about.txt"]) writeFileSync(join(out, name), "no id");
  assert.throws(() => nameBuildByContent(out), /no page carries the build id/);
});
