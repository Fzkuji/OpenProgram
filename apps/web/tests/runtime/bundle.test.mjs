/**
 * What `npm run build` makes of a small app with our own Next settings: the
 * same files in any folder (on Windows: in one folder) and with any cache
 * (updates and locally built versions share files by content), maps to our
 * source, and our styles.
 */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { cpSync, existsSync, linkSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { SourceMap } from "node:module";
import { dirname, join, relative } from "node:path";
import { before, test } from "node:test";
import { fileURLToPath } from "node:url";

import { scratchDir } from "../scratch-dir.mjs";

const WEB = fileURLToPath(new URL("../../", import.meta.url));
// Beside the packages, so that they can be linked instead of copied.
const scratch = scratchDir(WEB, "bundle");

/** The packages such an app is built with, and what they need. */
const MODULES = join(WEB, "../../node_modules");
const packages = new Set();
const wanted = ["next", "react", "react-dom", "babel-plugin-react-compiler", "tailwindcss", "@tailwindcss/postcss", "postcss-selector-parser",
  "open-bot-avatar", "typescript", "@types/node", "@types/react", "@types/react-dom"];
while (wanted.length) {
  const name = wanted.pop();
  if (packages.has(name) || !existsSync(join(MODULES, name, "package.json"))) continue;
  packages.add(name);
  const { dependencies, optionalDependencies } = JSON.parse(readFileSync(join(MODULES, name, "package.json"), "utf8"));
  wanted.push(...Object.keys({ ...dependencies, ...optionalDependencies }));
}

function link(from, to) {
  mkdirSync(to, { recursive: true });
  for (const entry of readdirSync(from, { withFileTypes: true })) {
    if (entry.isDirectory()) link(join(from, entry.name), join(to, entry.name));
    else if (entry.isFile()) linkSync(join(from, entry.name), join(to, entry.name));
  }
}

const long = (mark) => `export const ${mark} = "MODULE-${mark}-${mark.repeat(4000)}";`;
const page = (body) => `"use client";\n${body}`;
const SOURCES = {
  "app/layout.tsx": 'import "./globals.css";\nexport default function Root({ children }: { children: React.ReactNode }) { return <html><body>{children}</body></html>; }',
  "app/globals.css": '@import "tailwindcss" source(none);\n@import "./sheet.css";\n@source "./";\n:root { color-scheme: light dark; --ink: light-dark(#111, #eee); }\n.sheet { backdrop-filter: blur(4px); color: var(--ink); }',
  "app/sheet.css": ".row { color: var(--ink); }",
  "app/page.tsx": "export default function Page() { return null; }",
  "app/(shell)/layout.tsx": page(`import dynamic from "next/dynamic";
const Shell = dynamic(() => import("@/components/shell").then((m) => m.Shell), { ssr: false });
export default function Layout({ children }: { children: React.ReactNode }) { return <Shell>{children}</Shell>; }`),
  // More than one script is cut for, so that what is shared shows as a file of its own.
  "components/store.ts": long("store"),
  "components/form.ts": long("form"),
  "components/shell.tsx": page(`import { store } from "./store";
export function Shell({ children }: { children: React.ReactNode }) { return <main className="sheet p-[37px]" title={store}>{children}</main>; }`),
  // Used by one page alone, as most components are: the bundler could join the two.
  "components/toggle.tsx": page(`import { useState } from "react";
import { form } from "./form";
export function Toggle({ label }: { label: string }) {
  const [open, setOpen] = useState(false);
  const shown = open ? label.toUpperCase() : label;
  return <button data-line-seven={open} onClick={() => setOpen(!open)}>{shown}{form}</button>;
}`),
  "app/(shell)/a/page.tsx": page(`import { store } from "@/components/store";
import { Toggle } from "@/components/toggle";
export default function A() { return <Toggle label={store} />; }`),
  "app/(shell)/b/page.tsx": page(`import { store } from "@/components/store";
import { form } from "@/components/form";
export default function B() { return <p>{store}{form}</p>; }`),
  "app/avatar/page.tsx": page(`import { mountAvatar } from "open-bot-avatar/dom";
export default function Avatar() { return <button onClick={(event) => mountAvatar(event.currentTarget, { label: "" } as never)} />; }`),
  "tsconfig.json": JSON.stringify({
    compilerOptions: { target: "ES2022", lib: ["dom", "esnext"], jsx: "react-jsx", module: "esnext", moduleResolution: "bundler", strict: true, noEmit: true,
      skipLibCheck: true, esModuleInterop: true, isolatedModules: true, resolveJsonModule: true, allowJs: true, incremental: true, plugins: [{ name: "next" }], paths: { "@/*": ["./*"] } },
    include: ["next-env.d.ts", "**/*.ts", "**/*.tsx", ".next/types/**/*.ts"], exclude: ["node_modules"],
  }),
};

function checkout(name, changes = {}) {
  const root = join(scratch, name);
  const web = join(root, "apps/web");
  mkdirSync(web, { recursive: true });
  for (const file of ["package.json", "next.config.mjs", "postcss.config.mjs", "scripts", "components/avatar/bot/frame-clock.ts"]) {
    cpSync(join(WEB, file), join(web, file), { recursive: true });
  }
  for (const folder of packages) link(join(MODULES, folder), join(root, "node_modules", folder));
  put(web, { ...SOURCES, ...changes });
  return web;
}

function put(web, files) {
  for (const [name, text] of Object.entries(files)) {
    mkdirSync(dirname(join(web, name)), { recursive: true });
    writeFileSync(join(web, name), text);
  }
}

async function build(web) {
  const { build: command, postbuild } = JSON.parse(readFileSync(join(WEB, "package.json"), "utf8")).scripts;
  const run = async (line) => {
    const child = spawn(line.replace(/^next /, `"${process.execPath}" "${join(web, "../../node_modules/next/dist/bin/next")}" `), {
      cwd: web, shell: true, env: { ...process.env, HOME: scratch, NEXT_TELEMETRY_DISABLED: "1", NEXT_IGNORE_INCORRECT_LOCKFILE: "1", CI: "1" },
    });
    let said = "";
    for (const stream of [child.stdout, child.stderr]) stream.on("data", (data) => { said += data; });
    const code = await new Promise((resolve) => child.on("close", resolve));
    assert.equal(code, 0, `${line}\n${said}`);
    return said;
  };
  rmSync(join(web, "out"), { recursive: true, force: true });
  rmSync(join(web, "out-maps"), { recursive: true, force: true });
  const cache = await run("node scripts/runtime/bundler-cache.mjs");
  await run(command);
  await run(postbuild);
  return { cache, files: { ...tree(join(web, "out"), "out/"), ...tree(join(web, "out-maps"), "out-maps/") } };
}

function tree(root, prefix) {
  return Object.fromEntries(readdirSync(root, { recursive: true, withFileTypes: true }).filter((entry) => entry.isFile()).map((entry) => {
    const path = join(entry.parentPath, entry.name);
    return [prefix + relative(root, path).split("\\").join("/"), readFileSync(path, "utf8")];
  }).sort(([a], [b]) => (a < b ? -1 : 1)));
}

const here = checkout("here");
let files;
before(async () => { ({ files } = await build(here)); }, { timeout: 240_000 });
const scripts = () => Object.entries(files).filter(([name]) => /^out\/.*\.js$/.test(name));

test("the files are the same in another folder, and whether the bundler starts from a cache or from nothing", { timeout: 480_000 }, async () => {
  const change = { "components/form.ts": long("form").replace("MODULE", "CHANGED"), "components/new.css": ".new { color: red; }" };
  put(here, change);
  const warm = await build(here);
  // On Windows the maps Turbopack names the scripts by hold the folder (scripts/runtime/move-source-maps.mjs).
  if (process.platform === "win32") rmSync(join(here, ".next"), { recursive: true });
  const cold = await build(process.platform === "win32" ? here : checkout("some where/else", change));
  assert.match(warm.cache, /: used/);
  assert.match(cold.cache, /: none yet/);
  assert.deepEqual(Object.keys(warm.files), Object.keys(cold.files));
  for (const [name, text] of Object.entries(warm.files)) assert.ok(cold.files[name] === text, name);
  assert.ok(scripts().some(([name]) => !(name in warm.files)), "a change gives a script another name");
  const written = [scratch, scratch.replaceAll("\\", "/"), JSON.stringify(scratch).slice(1, -1)];
  assert.ok(!Object.values(files).some((text) => written.some((folder) => text.includes(folder))), "no file names the folder it was built in");
});

test("a style sheet that was refused builds once it is corrected", { timeout: 480_000 }, async () => {
  put(here, { "app/sheet.css": "body:has(.open) .row { color: red; }" });
  await assert.rejects(build(here), /openprogram-has-ancestor/);
  put(here, { "app/sheet.css": SOURCES["app/sheet.css"], "components/form.ts": SOURCES["components/form.ts"] });
  const again = (await build(here)).files;
  for (const [name, text] of Object.entries(files)) assert.ok(again[name] === text, name);
});

test("what pages share is also a file of its own, for a page that has the rest already", () => {
  for (const [own, other] of [["store", "form"], ["form", "store"]]) {
    assert.ok(scripts().some(([, text]) => text.includes(`MODULE-${own}-`) && !text.includes(`MODULE-${other}-`)), own);
  }
});

/** Where the text at `mark` in a script comes from, by the map beside its copy in out-maps/. */
function origin(mark) {
  const [name, text] = scripts().find(([, body]) => body.includes(mark));
  const before = text.slice(0, text.indexOf(mark)).split("\n");
  const map = new SourceMap(JSON.parse(files[`${name.replace(/^out/, "out-maps")}.map`]));
  const { originalSource, originalLine } = map.findEntry(before.length - 1, before.at(-1).length);
  return `${originalSource.replace(/^.*\[project\]\/apps\/web\//, "")}:${originalLine + 1}`;
}

test("a position in a script is a line of our source, not of what the React Compiler made of it", () => {
  assert.equal(origin("data-line-seven"), "components/toggle.tsx:7");
  assert.ok(!Object.keys(files).some((name) => /^out\/.*\.map$/.test(name)), "the maps are not served");
  assert.ok(!Object.entries(files).some(([name, text]) => name.startsWith("out/_next/") && text.includes("sourceMappingURL")));
});

test("the characters run our frame loop and not their package's", () => {
  const sources = Object.entries(files).filter(([name]) => name.endsWith(".map")).flatMap(([, text]) => {
    const map = JSON.parse(text);
    return (map.sections?.map((section) => section.map) ?? [map]).flatMap((part) => part.sources);
  });
  assert.ok(sources.some((name) => name.endsWith("/components/avatar/bot/frame-clock.ts")));
  assert.ok(sources.some((name) => name.includes("/open-bot-avatar/")) && !sources.some((name) => name.includes("/dom/clock.")));
});

test("styles keep light-dark(), get the prefix Safari needs", () => {
  const styles = Object.entries(files).filter(([name]) => /^out\/.*\.css$/.test(name)).map(([, text]) => text).join("");
  assert.match(styles, /light-dark\(/);
  assert.match(styles, /-webkit-backdrop-filter:blur\(4px\)/);
});

test("the app's own classes are looked for in its folders, not in every file Git does not ignore", () => {
  assert.match(readFileSync(join(WEB, "app/globals.css"), "utf8"), /^@import "tailwindcss" source\(none\);$/m);
  const named = [...readFileSync(join(WEB, "app/styles/design/tailwind.css"), "utf8").matchAll(/^@source "([^"]+)";$/gm)]
    .map(([, path]) => relative(WEB, join(WEB, "app/styles/design", path)));
  assert.deepEqual(named.sort(), ["app", "components", "lib"]);
});
