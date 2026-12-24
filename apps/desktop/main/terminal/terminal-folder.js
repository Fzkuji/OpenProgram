"use strict";
// The folder a terminal's shell is in, so that the terminal starts there again
// after a restart. On macOS the shell integration reports it, on Linux /proc
// names it, and elsewhere the prompt does: the sequence OSC 9;9 with the
// folder, which Windows terminals read too, or OSC 7, which fish writes by
// itself. A program can print the same sequence, so a report only ever names
// a folder on a drive, and a new shell starts in it only where it exists.

const os = require("node:os");

const MAX_REPORT = 4096;
// eslint-disable-next-line no-control-regex
const REPORT = /\x1b\](?:9;9;|7;)([^\x07\x1b]{1,4096})(?:\x07|\x1b\\)/g;

/** The PowerShell prompt, with the folder reported before the user's own
 * prompt. That one runs first: it may show whether the last command failed. */
const POWERSHELL_PROMPT = [
  "$global:OpenProgramPrompt = $function:prompt",
  "function global:prompt { $shown = & $global:OpenProgramPrompt;"
    + " $folder = $executionContext.SessionState.Path.CurrentFileSystemLocation.ProviderPath;"
    + " -join ([char]27, ']9;9;', $folder, [char]7, ($shown -join '')) }",
].join("; ");
const BASH_PROMPT = "printf '\\033]9;9;%s\\007' \"$PWD\"";
const CMD_PROMPT = "$e]9;9;$p$e\\";

/** The launch of a shell on Windows, whose prompt also reports its folder. */
function withFolderReports(launch, platform = process.platform) {
  if (platform !== "win32") return launch;
  const id = launch.shell?.id || "", env = launch.env || {};
  const variable = (name) => Object.entries(env).find(([key]) => key.toUpperCase() === name)?.[1];
  if (id === "pwsh" || id === "powershell") {
    return { ...launch, args: [...launch.args, "-NoExit", "-Command", POWERSHELL_PROMPT] };
  }
  if (id === "cmd") return { ...launch, env: { ...env, PROMPT: `${CMD_PROMPT}${variable("PROMPT") || "$p$g"}` } };
  // A prompt command of the user's own runs first: it may show whether the last command failed.
  const own = (variable("PROMPT_COMMAND") || "").replace(/[;\s]+$/, "");
  const PROMPT_COMMAND = own ? `${own}; ${BASH_PROMPT}` : BASH_PROMPT;
  if (id === "git-bash") return { ...launch, env: { ...env, PROMPT_COMMAND } };
  if (id.startsWith("wsl:")) {
    // WSLENV names the variables that a distribution takes over.
    // One set on Windows names nothing in the distribution.
    return { ...launch, env: { ...env, PROMPT_COMMAND: BASH_PROMPT,
      WSLENV: [variable("WSLENV"), "PROMPT_COMMAND/u"].filter(Boolean).join(":") } };
  }
  return launch;
}

/** A computer's name without its domain. */
const nameOf = (host) => host.toLowerCase().split(".")[0];

/** A reported folder as this computer, or the shell's distribution, writes it; null for anything else. */
function reportedFolder(value, { platform, shell = "", host = "" }) {
  let folder = value.replace(/^"(.*)"$/, "$1");
  const url = /^file:\/\/([^/]*)(\/.*)$/.exec(folder);
  // A shell reached through ssh names its own computer. A distribution may have another name than Windows.
  if (url && host && platform !== "win32" && !["", "localhost", nameOf(host)].includes(nameOf(url[1]))) return null;
  if (url) { try { folder = decodeURIComponent(url[2]); } catch { return null; } }
  // eslint-disable-next-line no-control-regex
  if (/[\x00-\x1f]/.test(folder)) return null;
  if (platform !== "win32" || shell.startsWith("wsl:")) return folder.startsWith("/") ? folder : null;
  // Git Bash writes C:\work as /c/work.
  const drive = /^\/([a-z])(\/.*)?$/i.exec(folder);
  if (drive) folder = `${drive[1].toUpperCase()}:${(drive[2] || "/").replace(/\//g, "\\")}`;
  // Never a network folder: opening one signs in to the computer it names.
  return /^[A-Za-z]:[\\/]/.test(folder) ? folder : null;
}

/** Reads the reports in a terminal's output, which comes in pieces. */
function createFolderReports({ platform, shell, host = os.hostname() }) {
  let held = "", folder = null;
  return {
    feed(chunk) {
      if (!held && !chunk.includes("\x1b")) return;
      const text = held + chunk;
      for (const match of text.matchAll(REPORT)) folder = reportedFolder(match[1], { platform, shell, host }) ?? folder;
      const start = text.lastIndexOf("\x1b]"), rest = start < 0 ? "" : text.slice(start);
      // eslint-disable-next-line no-control-regex
      held = rest && rest.length <= MAX_REPORT && !/\x07|\x1b\\/.test(rest) ? rest : text.endsWith("\x1b") ? "\x1b" : "";
    },
    folder: () => folder,
  };
}

module.exports = { createFolderReports, reportedFolder, withFolderReports };
