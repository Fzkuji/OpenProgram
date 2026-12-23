/**
 * The export is named by its content, so two builds of one commit give the
 * same files: updates and locally built versions share files by content, and
 * one that differs for no reason is downloaded and stored again. That the
 * bundler's own files are the same is tested in bundle.test.mjs.
 */
import assert from "node:assert/strict";
import { execSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, relative } from "node:path";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";

const WEB = fileURLToPath(new URL("../../", import.meta.url));
const { nameBuildByContent } = await import("../../scripts/runtime/name-build-by-content.mjs");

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
