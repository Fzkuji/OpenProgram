/**
 * ESLint with a ratchet: fails when a file has more error-level violations
 * of a rule than scripts/lint/baseline.json allows.
 *
 *   node scripts/lint/ratchet.mjs <paths...>     lint these files (repo- or apps/web-relative)
 *   node scripts/lint/ratchet.mjs --all          lint app, pages, components, lib, src
 *   node scripts/lint/ratchet.mjs --lower ...    also lower the entries that fell
 *   node scripts/lint/ratchet.mjs --all --record <rule>
 *                                                start a new rule at today's counts
 *   node scripts/lint/ratchet.mjs --raises [--since "1 week ago"]
 *                                                list every commit that raised an entry
 *
 * Exit 0 clean, 1 a count rose or a file did not parse.
 */
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { compare, countViolations, formatBaseline, lower, raises } from "./ratchet-core.mjs";

const WEB = fileURLToPath(new URL("../../", import.meta.url));
const REPO = resolve(WEB, "../..");
const BASELINE = join(WEB, "scripts/lint/baseline.json");
const BASELINE_FROM_REPO = relative(REPO, BASELINE).split("\\").join("/"); // as Git names it
const LINTED_DIRS = ["app", "pages", "components", "lib", "src"];
const SOURCE = /\.(?:[cm]?[jt]sx?)$/;

function readBaseline(text) {
  return text ? JSON.parse(text) : {};
}

/** A path as the baseline keys it: relative to apps/web, with `/`. */
function webPath(path) {
  const absolute = isAbsolute(path) ? path : path.startsWith("apps/web/") ? resolve(REPO, path) : resolve(WEB, path);
  return relative(WEB, absolute).split("\\").join("/");
}

function inLintedDirs(path) {
  return LINTED_DIRS.some((dir) => path.startsWith(`${dir}/`)) && SOURCE.test(path);
}

function git(...args) {
  return execFileSync("git", args, {
    cwd: REPO, encoding: "utf8", maxBuffer: 64 * 1024 * 1024, stdio: ["ignore", "pipe", "ignore"],
  });
}

function listRaises(since) {
  const range = since ? [`--since=${since}`] : [];
  const commits = git("log", "--format=%H%x09%ad%x09%s", "--date=short", ...range, "--", BASELINE_FROM_REPO)
    .split("\n").filter(Boolean);
  let total = 0;
  for (const line of commits) {
    const [sha, date, subject] = line.split("\t");
    const show = (revision) => {
      try { return git("show", `${revision}:${BASELINE_FROM_REPO}`); } catch { return null; }
    };
    const beforeText = show(`${sha}^`);
    if (beforeText === null) continue; // the commit that created the baseline
    const found = raises(readBaseline(beforeText), readBaseline(show(sha)));
    if (!found.length) continue;
    total += found.length;
    console.log(`${sha.slice(0, 10)} ${date} ${subject}`);
    for (const entry of found) console.log(`  ${entry.rule} ${entry.path}: ${entry.was} -> ${entry.count}`);
  }
  console.log(total ? `${total} raised entries` : "no baseline raises");
  return 0;
}

async function main(argv) {
  const flags = new Set(argv.filter((arg) => arg.startsWith("--")));
  if (flags.has("--raises")) {
    const at = argv.indexOf("--since");
    return listRaises(at >= 0 ? argv[at + 1] : undefined);
  }
  const named = argv.filter((arg, index) => !arg.startsWith("--")
    && argv[index - 1] !== "--since" && argv[index - 1] !== "--record");
  const baseline = readBaseline(existsSync(BASELINE) ? readFileSync(BASELINE, "utf8") : "");
  const { ESLint } = await import("eslint");
  const eslint = new ESLint({ cwd: WEB, errorOnUnmatchedPattern: false });

  let scope;
  let targets;
  if (flags.has("--all")) {
    targets = LINTED_DIRS.filter((dir) => existsSync(join(WEB, dir)));
    scope = null; // decided by the results below
  } else {
    scope = [...new Set(named.map(webPath))].filter(inLintedDirs);
    targets = [];
    for (const path of scope) {
      if (existsSync(join(WEB, path)) && !(await eslint.isPathIgnored(join(WEB, path)))) targets.push(path);
    }
  }
  const started = Date.now();
  const results = targets.length ? await eslint.lintFiles(targets) : [];
  const toWeb = (filePath) => relative(WEB, filePath).split("\\").join("/");
  if (scope === null) {
    const baselined = Object.values(baseline).flatMap((byPath) => Object.keys(byPath));
    scope = [...new Set([...results.map((result) => toWeb(result.filePath)), ...baselined])];
  }
  const counts = countViolations(results, toWeb);
  const { raised, lowered } = compare(counts, baseline, scope);

  const fatal = results.flatMap((result) => result.messages
    .filter((message) => message.fatal || (message.severity === 2 && !message.ruleId))
    .map((message) => `${toWeb(result.filePath)}:${message.line}: ${message.message}`));
  for (const line of fatal) console.error(line);

  if (raised.length) {
    const byFile = new Map(results.map((result) => [toWeb(result.filePath), result]));
    console.error("\nNew lint violations (scripts/lint/baseline.json holds what existed when each rule was turned on):");
    for (const entry of raised) {
      console.error(`\n${entry.path}: ${entry.rule} ${entry.count}, the baseline allows ${entry.allowed}`);
      for (const message of byFile.get(entry.path)?.messages ?? []) {
        if (message.ruleId === entry.rule && message.severity === 2) {
          console.error(`  ${message.line}:${message.column} ${message.message.split("\n")[0]}`);
        }
      }
    }
    console.error("\nFix the new ones. The baseline is raised only by editing it, with the reason in the commit.");
  }
  const record = argv.indexOf("--record");
  if (record >= 0) {
    const rule = argv[record + 1];
    if (!flags.has("--all") || !rule) throw new Error("--record <rule> needs --all");
    writeFileSync(BASELINE, formatBaseline({ ...baseline, [rule]: counts[rule] ?? {} }));
    console.log(`recorded ${Object.keys(counts[rule] ?? {}).length} files for ${rule} in ${BASELINE_FROM_REPO}`);
    return 0;
  }
  if (lowered.length) {
    if (flags.has("--lower")) {
      writeFileSync(BASELINE, formatBaseline(lower(baseline, counts, scope)));
      console.log(`lowered ${lowered.length} baseline entries in ${BASELINE_FROM_REPO}`);
    } else {
      console.log(`\n${lowered.length} baseline entries fell; lower them so they cannot come back:`);
      for (const entry of lowered) console.log(`  ${entry.path}: ${entry.rule} ${entry.allowed} -> ${entry.count}`);
      const paths = [...new Set(lowered.map((entry) => entry.path))].join(" ");
      console.log(`  (cd apps/web && node scripts/lint/ratchet.mjs --lower ${paths})`);
    }
  }
  console.log(`lint ratchet: ${results.length} files in ${((Date.now() - started) / 1000).toFixed(1)} s, `
    + `${raised.length} raised, ${lowered.length} fell`);
  return raised.length || fatal.length ? 1 : 0;
}

process.exitCode = await main(process.argv.slice(2));
