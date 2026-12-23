"use strict";

const path = require("node:path");
const url = require("node:url");

const escapeHtml = (text) =>
  text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

/** The href of a file or folder; pathToFileURL percent-encodes the path. */
function fileHref(target, isDirectory) {
  const address = url.pathToFileURL(target).href;
  return escapeHtml(isDirectory && !address.endsWith("/") ? `${address}/` : address);
}

/** The page that lists a folder opened as a file:// address.
 * `entries` are its rows in order: { name, isDirectory, size }. */
function directoryListingHtml(dirPath, entries, css) {
  const rows = entries.map(({ name, isDirectory, size }) =>
    `<li><a href="${fileHref(path.join(dirPath, name), isDirectory)}">${escapeHtml(name)}${isDirectory ? "/" : ""}</a><span class="size">${size}</span></li>`);
  const parent = path.dirname(dirPath);
  if (parent !== dirPath) {
    rows.unshift(`<li><a href="${fileHref(parent, true)}">..</a><span class="size"></span></li>`);
  }
  return `<!doctype html>
<meta charset="utf-8">
<title>${escapeHtml(dirPath)}</title>
<style>
${css}
</style>
<h1>${escapeHtml(dirPath)}</h1>
<ul>${rows.join("")}</ul>`;
}

module.exports = { directoryListingHtml };
