"use strict";

// The folder page of an App web tab: every link leads to the path it names.
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { fileURLToPath } = require("node:url");
const { directoryListingHtml } = require("../main/files/directory-listing");

const targets = (html) => [...html.matchAll(/href="([^"]+)"/g)]
  .map(([, href]) => fileURLToPath(href.replace(/&amp;/g, "&").replace(/&quot;/g, '"')));

test("links to names with spaces, accents and reserved characters open", () => {
  const folder = path.resolve(path.sep, "Users", "José", "my docs");
  const names = ["a b.txt", "中文.md", "50% off #1.txt", "R&D's [x].txt"];
  const html = directoryListingHtml(
    folder,
    [{ name: "sub dir", isDirectory: true, size: "" }, ...names.map((name) => ({ name, isDirectory: false, size: "1 B" }))],
    "",
  );
  assert.deepEqual(targets(html), [
    path.dirname(folder) + path.sep,
    path.join(folder, "sub dir") + path.sep,
    ...names.map((name) => path.join(folder, name)),
  ]);
  assert.match(html, />R&amp;D's \[x\]\.txt</);
});

test("the root of a drive is linked once and has no parent row", () => {
  const root = path.parse(process.cwd()).root;
  assert.deepEqual(targets(directoryListingHtml(path.join(root, "a"), [], "")), [root]);
  assert.deepEqual(targets(directoryListingHtml(root, [], "")), []);
});
