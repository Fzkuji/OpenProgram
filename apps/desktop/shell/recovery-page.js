"use strict";
const shell = window.openprogramShell;
const notice = document.getElementById("notice");
const list = document.getElementById("versions");

const TEXT = {
  failed: {
    title: text("OpenProgram can't start right now", "OpenProgram 目前无法启动"),
    copy: text("The newest version and the one before it both failed to start, so OpenProgram stopped trying. Your conversations and files are safe.",
      "最新版本和它之前的版本都未能启动，因此 OpenProgram 停止了尝试。你的对话和文件完好无损。"),
  },
  menu: {
    title: text("Go back to a previous version", "回到之前的版本"),
    copy: text("OpenProgram is running, but you can switch to a version kept on this computer if something isn't working.",
      "OpenProgram 正在运行。如果有功能不正常，你可以切换到这台电脑上保留的其他版本。"),
  },
  shift: {
    title: text("Go back to a previous version", "回到之前的版本"),
    copy: text("You held Shift while opening OpenProgram, so it stopped here. Pick a version kept on this computer, or pick the current one to carry on as usual.",
      "你在打开 OpenProgram 时按住了 Shift，因此它停在了这里。请选择这台电脑上保留的一个版本，或选择当前版本照常继续。"),
  },
};

function say(message) {
  notice.hidden = !message;
  notice.textContent = message || "";
}

function when(time) {
  const moment = new Date(time);
  if (Number.isNaN(moment.getTime())) return "";
  return moment.toLocaleString(text("en-US", "zh-CN"), {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
}

function element(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function setBusy(busy) {
  for (const button of document.querySelectorAll("button")) button.disabled = busy;
}

function versionRow(version, reason) {
  const row = element("div", "row");
  const content = element("div", "field-content");
  const title = element("div", "field-title", text(`Version ${version.number}`, `版本 ${version.number}`));
  if (version.current && reason === "menu") title.append(element("span", "badge badge-default", text("Running now", "正在运行")));
  else if (version.failed) title.append(element("span", "badge badge-destructive", text("Didn't start", "未能启动")));
  else if (version.current) title.append(element("span", "badge badge-default", text("Current", "当前")));
  content.append(title);
  content.append(element("div", "field-desc", [(version.summary || "").replace(/[.\s]+$/, ""), when(version.builtAt)].filter(Boolean).join(". ")));
  row.append(content);
  if (version.current && reason === "menu") return row;
  const controls = element("div", "controls");
  const button = element("button", "btn btn-elevated", text("Use this version", "使用此版本"));
  button.type = "button";
  button.addEventListener("click", async () => {
    setBusy(true);
    say("");
    button.textContent = text("Switching...", "正在切换…");
    const result = await shell.useVersion(version.id);
    if (!result.ok) {
      say(result.message);
      button.textContent = text("Use this version", "使用此版本");
      setBusy(false);
    }
  });
  controls.append(button);
  row.append(controls);
  return row;
}

async function load() {
  const state = await shell.state();
  const { title, copy } = TEXT[state.reason] || TEXT.failed;
  document.getElementById("title").textContent = title;
  document.getElementById("copy").textContent = copy;
  document.getElementById("log-path").textContent = state.logPath;
  list.replaceChildren(...state.versions.map((version) => versionRow(version, state.reason)));
  if (!state.versions.length) {
    const row = element("div", "row");
    row.append(element("div", "field-desc", text("No versions this App can start are kept on this computer.", "这台电脑上没有保留此 App 能启动的版本。")));
    list.replaceChildren(row);
  }
}

const copyLog = document.getElementById("copy-log");
copyLog.addEventListener("click", async () => {
  await shell.copyLogPath();
  copyLog.textContent = text("Copied", "已复制");
  setTimeout(() => { copyLog.textContent = text("Copy path", "复制路径"); }, 1500);
});

const restore = document.getElementById("restore");
restore.addEventListener("click", async () => {
  setBusy(true);
  say("");
  restore.textContent = text("Restoring...", "正在恢复…");
  const result = await shell.restoreBuiltIn();
  say(result.message);
  if (!result.ok) {
    restore.textContent = text("Restore", "恢复");
    setBusy(false);
  }
});

const appUpdate = document.getElementById("app-update");
const downloadApp = document.getElementById("download-app");
async function offerApp() {
  const offer = await shell.appUpdate();
  if (!offer) return;
  document.getElementById("app-update-title").textContent = text(`Download OpenProgram ${offer.version}`, `下载 OpenProgram ${offer.version}`);
  appUpdate.hidden = false;
}
shell.onDownload(({ downloaded, total }) => {
  if (total > 0) downloadApp.textContent = `${Math.floor((downloaded / total) * 100)}%`;
});
downloadApp.addEventListener("click", async () => {
  setBusy(true);
  say("");
  downloadApp.textContent = "0%";
  const result = await shell.downloadApp();
  if (result.ok) {
    downloadApp.textContent = text("Restarting...", "正在重新启动…");
    return;
  }
  say(result.message);
  downloadApp.textContent = text("Download", "下载");
  setBusy(false);
});

void load();
void offerApp();
