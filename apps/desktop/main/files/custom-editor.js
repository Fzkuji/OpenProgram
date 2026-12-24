"use strict";
// An editor the user describes with a command line, for one the App does not
// know: a program, its arguments, and {file}, {line} and {column} where the
// position goes. The command starts without a shell, so nothing in a file's
// name can become part of it.

const ID = "custom";
const MAX_NAME = 60;
const MAX_COMMAND = 2000;

/** The words of a command line: quotes group, and on macOS and Linux a
 * backslash takes the next character as it is. Null for an open quote. */
function splitCommand(command, platform) {
  const windows = platform === "win32", words = [];
  let word = null, quote = "";
  for (let index = 0; index < command.length; index += 1) {
    const character = command[index];
    if (quote) {
      if (character === quote) quote = "";
      else if (!windows && quote === '"' && character === "\\" && /["\\]/.test(command[index + 1] || "")) word += command[++index];
      else word += character;
    } else if (character === '"' || (!windows && character === "'")) {
      quote = character;
      word ??= "";
    } else if (!windows && character === "\\" && index + 1 < command.length) {
      word = (word ?? "") + command[++index];
    } else if (/\s/.test(character)) {
      if (word !== null) words.push(word);
      word = null;
    } else word = (word ?? "") + character;
  }
  if (quote) return null;
  if (word !== null) words.push(word);
  return words;
}

/** The arguments for a file at a position; the first line where none is known. */
function customArguments(words, target, line, column) {
  const values = { "{file}": target, "{line}": String(line || 1), "{column}": String(column || 1) };
  const args = words.map((word) => word.replace(/\{(?:file|line|column)\}/g, (name) => values[name]));
  return words.some((word) => word.includes("{file}")) ? args : [...args, target];
}

/** The folders of PATH. */
const pathFolders = (env, { platform, path }) => (env[Object.keys(env).find((key) => key.toLowerCase() === "path") || "PATH"] || "")
  .split(platform === "win32" ? ";" : ":").map((folder) => folder.trim().replace(/^"|"$/g, ""))
  .filter((folder) => folder && path.isAbsolute(folder));

/** `%LOCALAPPDATA%\x.exe` or `~/bin/x` as a path; a name that is not set stays as it is typed. */
function writtenOut(program, { platform, env, home, path }) {
  if (platform !== "win32") return program.startsWith("~/") ? path.join(home, program.slice(2)) : program;
  return program.replace(/%([^%]+)%/g, (whole, name) =>
    env[Object.keys(env).find((key) => key.toLowerCase() === name.toLowerCase())] || whole);
}

/** How a Mac starts an App bundle, the thing a user picks there. `open` hands
 * it the file as Finder does; arguments of its own reach only a new instance. */
const openBundle = (bundle, words) => ({ program: "/usr/bin/open",
  words: words.length && words.join(" ") !== "{file}" ? ["-n", "-a", bundle, "--args", ...words] : ["-a", bundle, "{file}"] });

/** The program a command starts: an absolute path, or a name on PATH. */
async function findProgram(name, { platform, env, path, isFile }) {
  const endings = platform === "win32" && !path.extname(name) ? [".exe", ".com"] : [""];
  const places = path.isAbsolute(name) ? [name]
    : /[\\/]/.test(name) ? [] : pathFolders(env, { platform, path }).map((folder) => path.join(folder, name));
  for (const place of places) {
    for (const ending of endings) if (await isFile(place + ending)) return place + ending;
  }
  return null;
}

/** Check what the user typed: `{ editor }`, or `{ error }` with the reason. */
async function describeCustomEditor(value, place) {
  const name = typeof value?.name === "string" ? value.name.trim().slice(0, MAX_NAME) : "";
  const command = typeof value?.command === "string" ? value.command.trim() : "";
  if (!name) return { error: "name_missing" };
  if (!command || command.length > MAX_COMMAND || command.includes("\0")) return { error: "command_missing" };
  const words = splitCommand(command, place.platform);
  if (!words) return { error: "quote_open" };
  if (!words[0]) return { error: "command_missing" };
  // Windows runs these only through a command interpreter, which would read
  // a file's name as part of the command.
  if (place.platform === "win32" && /\.(?:bat|cmd)$/i.test(words[0])) return { error: "batch_file" };
  const named = writtenOut(words[0], place), given = { id: ID, name, command, folders: true };
  if (place.platform === "darwin" && /\.app\/?$/i.test(named) && place.path.isAbsolute(named)
    && await place.isFile(place.path.join(named, "Contents", "Info.plist"))) {
    return { editor: { ...given, ...openBundle(named, words.slice(1)) } };
  }
  const program = await findProgram(named, place);
  if (!program) return { error: "program_not_found" };
  return { editor: { ...given, program, words: words.slice(1) } };
}

module.exports = { CUSTOM_ID: ID, customArguments, describeCustomEditor, pathFolders, splitCommand };
