"use strict";
const bar = document.getElementById("bar");
const fill = document.getElementById("fill");
const percent = document.getElementById("percent");
const retryRow = document.getElementById("retry-row");
const title = document.getElementById("title");
const copy = document.getElementById("copy");
// The same page brings a newer App's own version in (seed.js adopt).
if (query.get("mode") === "update") {
  title.textContent = text("Updating OpenProgram...", "正在更新 OpenProgram…");
  copy.textContent = text("Unpacking the new version. It takes about a minute and needs nothing from you.",
    "正在解压新版本。大约需要一分钟，无需你做任何操作。");
}
const ORIGINAL = { title: title.textContent, copy: copy.textContent };

function show({ percent: value, error }) {
  const clamped = Math.max(0, Math.min(100, Number(value) || 0));
  bar.setAttribute("aria-valuenow", String(clamped));
  fill.style.width = `${clamped}%`;
  percent.textContent = `${clamped}%`;
  bar.hidden = Boolean(error);
  percent.hidden = Boolean(error);
  retryRow.hidden = !error;
  title.textContent = error ? text("OpenProgram couldn't finish setting up", "OpenProgram 未能完成设置") : ORIGINAL.title;
  copy.textContent = error || ORIGINAL.copy;
}

document.getElementById("retry").addEventListener("click", () => window.openprogramShell.retrySetup());
window.openprogramShell.onSetup(show);
