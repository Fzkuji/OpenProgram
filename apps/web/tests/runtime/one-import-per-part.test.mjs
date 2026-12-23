// Code read ahead is the code the click then uses. Turbopack picks the files
// of an import() by what the module around it is sure to have, so one
// component asked for from two modules is two sets of files: the read-ahead
// brings one, and the page stays empty while the click fetches the other.
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join, posix } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const WEB = fileURLToPath(new URL("../../", import.meta.url));
// `import("…").Name` with a capital is a type, and brings no code.
const IMPORT = /\bimport\(\s*"((?:@\/|\.)[^"]+)"\s*\)(?!\.[A-Z])/g;

function sources(folder) {
  return readdirSync(join(WEB, folder), { recursive: true })
    .filter((file) => /\.tsx?$/.test(file))
    .map((file) => `${folder}/${file.replaceAll("\\", "/")}`);
}

// What is on demand in both places (the PDF viewer) has nothing read ahead to miss.
const AHEAD = /^(?:app\/|lib\/abilities\/page-|components\/app-(?:shell|core)\.tsx$)/;

test("a component a route opens or the shell reads ahead is asked for by one module", () => {
  const callers = new Map();
  for (const file of ["app", "components", "lib"].flatMap(sources)) {
    for (const [, name] of readFileSync(join(WEB, file), "utf8").matchAll(IMPORT)) {
      const target = name.startsWith("@/") ? name.slice(2) : posix.join(posix.dirname(file), name);
      if (!target.startsWith("components/")) continue;
      callers.set(target, (callers.get(target) ?? new Set()).add(file));
    }
  }
  const ahead = [...callers].filter(([, files]) => [...files].some((file) => AHEAD.test(file)));
  assert.ok(ahead.length > 20, `only ${ahead.length} were found`);
  const twice = ahead.filter(([, files]) => files.size > 1).map(([target, files]) => [target, [...files].sort()]);
  assert.deepEqual(twice, [], "put the import() in one module, as lib/abilities/page-code.ts does");
});

test("the shell layout holds the pages' imports, so the shell and the routes share them", () => {
  assert.match(readFileSync(join(WEB, "app/(shell)/layout.tsx"), "utf8"), /^import "@\/lib\/abilities\/page-code";$/m);
});
