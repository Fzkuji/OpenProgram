"use strict";
// Every text the App shows stands beside its Chinese (main/app-language.js). The
// finder is the web page's, apps/web/scripts/lint/texts.mjs, which says how a
// text that is the same in every language is marked.
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const APP = path.join(__dirname, "..");
const FINDER = path.join(APP, "..", "web", "scripts", "lint", "texts.mjs");
const files = ["main", "shell"].flatMap((folder) => fs.readdirSync(path.join(APP, folder), { recursive: true })
  .filter((name) => name.endsWith(".js")).map((name) => path.join(folder, name)));

import(pathToFileURL(FINDER).href).then(({ untranslated }) => {
  const found = ["main.js", ...files].flatMap((file) => untranslated(fs.readFileSync(path.join(APP, file), "utf8"), file))
    .filter((text) => text.shown);
  for (const { file, line, text } of found) console.error(`${file}:${line} has no Chinese beside it: ${text}`);
  if (found.length) process.exit(1);
  console.log("texts: both languages everywhere OK");
}).catch((error) => { console.error(error); process.exit(1); });
